"""Observe pending SAGE operational-event receipts after an ordinary HIVE wake.

The always-online receipt is authoritative independently of this optional
correlation; this code never dispatches a repair or grants execution authority.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings
from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES, canonical_governed_repository_id
from app.services.autonomous_recovery_coordinator import RecoveryCoordinator
from app.services.autonomous_recovery_signals import correlate_failure
from app.storage.d1 import D1MetadataStore, RecoveryD1Store
from app.storage.r2 import R2Storage

_LANE = "ops_event_correlation"
_HASH = re.compile(r"^[a-f0-9]{64}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:/+=-]{1,160}$")


class _JSONNumber(str):
    """Retain the ECMAScript JSON.stringify number lexeme from SAGE's stored row."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate SAGE event key")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ValueError("Invalid SAGE event number")


def _js_string(value: str) -> str:
    # JSON.stringify emits Unicode directly but escapes an isolated UTF-16
    # surrogate. Python combines valid pairs during JSON parsing.
    return re.sub(r"[\ud800-\udfff]", lambda m: f"\\u{ord(m.group()):04x}",
                  json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _canonical(value: Any) -> str:
    if isinstance(value, _JSONNumber):
        # SAGE persists the output of JSON.stringify, not arbitrary input JSON.
        # Its number spelling is already ECMAScript's shortest representation;
        # retaining it avoids Python float rounding and exponent differences.
        return str(value)
    if isinstance(value, str):
        return _js_string(value)
    if isinstance(value, list):
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        keys = sorted(value, key=lambda key: key.encode("utf-16-be", "surrogatepass"))
        return "{" + ",".join(_js_string(key) + ":" + _canonical(value[key]) for key in keys) + "}"
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    raise ValueError("Invalid SAGE event value")


def sage_event_digest(event_json: str) -> str:
    """Hash SAGE's persisted normalized JSON, matching src/ops-events.js v1.

    This is deliberately not the general maintenance ledger identity hash.
    Only the two top-level timestamps are excluded; the event ID is included.
    Noncanonical numeric spellings in a changed row fail closed.
    """
    if len(event_json.encode("utf-8")) > 16384:
        raise ValueError("Oversized SAGE event")
    event = json.loads(event_json, parse_int=_JSONNumber, parse_float=_JSONNumber,
                       parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    if not isinstance(event, dict):
        raise ValueError("Invalid SAGE event envelope")
    identity = {key: value for key, value in event.items() if key not in {"received_at", "occurred_at"}}
    return hashlib.sha256(_canonical(identity).encode("utf-8")).hexdigest()


def _rows(result: dict[str, object]) -> list[dict[str, Any]]:
    raw = result.get("result")
    if result.get("ok") is not True or not isinstance(raw, list) or len(raw) != 1:
        raise RuntimeError("SAGE event custody readback unavailable")
    item = raw[0]
    if not isinstance(item, dict) or item.get("success") is not True or not isinstance(item.get("results"), list):
        raise RuntimeError("SAGE event custody readback invalid")
    rows = item["results"]
    if any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("SAGE event custody row malformed")
    return rows


def _observe(settings: Settings, event: dict[str, Any]) -> str:
    repo = canonical_governed_repository_id(str(event.get("service") or ""))
    if repo is None:
        return "signal_not_eligible"
    coordinator = RecoveryCoordinator(
        RecoveryD1Store(settings, repository=repo), R2Storage(settings), settings.cf_r2_bucket,
    )
    result = correlate_failure(
        event, coordinator, allowed_repositories=frozenset(DEFAULT_GITHUB_SOURCES.values()),
    )
    reason = result.get("reason")
    if reason not in {"recorded", "signal_not_eligible"}:
        raise RuntimeError("SAGE event correlation remains unresolved")
    return str(reason)


def _backlog_counts(store: D1MetadataStore) -> dict[str, int | None]:
    """Read only queue counts and age; no event payload leaves the actor."""
    rows = _rows(store.query(
        """WITH custody AS (
               SELECT CASE WHEN json_valid(metadata_json)
                           THEN COALESCE(json_extract(metadata_json,'$.state'),'') ELSE '' END AS state,
                      COALESCE(julianday(CASE WHEN json_valid(metadata_json)
                                             THEN json_extract(metadata_json,'$.received_at') END),
                               julianday(created_at)) AS receipt_day
               FROM hive_ecosystem_metadata
               WHERE lane=? AND source_type='pending_correlation'
           )
           SELECT COUNT(CASE WHEN state<>'processed' THEN 1 END) AS pending,
                  COUNT(CASE WHEN state='processed' THEN 1 END) AS processed_total,
                  MAX(0,CAST((julianday('now')-MIN(CASE WHEN state<>'processed'
                                                       THEN receipt_day END))*86400 AS INTEGER))
                    AS oldest_pending_age_seconds
           FROM custody""", [_LANE],
    ))
    if len(rows) != 1:
        raise RuntimeError("SAGE event backlog counts unavailable")
    row = rows[0]
    for key in ("pending", "processed_total", "oldest_pending_age_seconds"):
        value = row.get(key)
        if key == "oldest_pending_age_seconds" and value is None:
            continue
        if type(value) is not int or value < 0:
            raise RuntimeError("SAGE event backlog counts invalid")
    return {key: row[key] for key in ("pending", "processed_total", "oldest_pending_age_seconds")}


def _rotate_held(store: D1MetadataStore, row: dict[str, Any]) -> bool:
    """Fairly revisit held rows; never alter their evidence or acknowledge them."""
    now = datetime.now(UTC).isoformat()
    rotated = _rows(store.query(
        """UPDATE hive_ecosystem_metadata SET updated_at=?
           WHERE id=? AND lane=? AND source_type='pending_correlation'
             AND metadata_json=? AND updated_at=?
           RETURNING id""",
        [now, row["id"], _LANE, row["custody_json"], row["custody_updated_at"]],
    ))
    return rotated == [{"id": row["id"]}]


def drain_pending_correlations(settings: Settings, *, limit: int = 50) -> dict[str, int | None]:
    """Bounded fair event matching; never acknowledge a superseded revision."""
    if not settings.hive_sage_ops_correlation_enabled or not settings.recovery_signal_ingest_enabled:
        return {"inspected": 0, "processed": 0, "held": 0, "rotated": 0,
                "pending": 0, "processed_total": 0, "oldest_pending_age_seconds": None}
    store = D1MetadataStore(settings)
    if not store.enabled:
        raise RuntimeError("SAGE event custody is unconfigured")
    rows = _rows(store.query(
        """SELECT c.id,c.source_id,c.metadata_json AS custody_json,c.updated_at AS custody_updated_at,
                  e.id AS event_row_id,e.metadata_json AS event_json
           FROM hive_ecosystem_metadata c
           LEFT JOIN hive_ecosystem_metadata e
             ON e.id = 'ops-event:' || CASE WHEN json_valid(c.metadata_json)
                        THEN json_extract(c.metadata_json,'$.event_id') END AND e.lane='ops_events'
           WHERE c.lane=? AND c.source_type='pending_correlation'
             AND CASE WHEN json_valid(c.metadata_json)
                      THEN COALESCE(json_extract(c.metadata_json,'$.state'),'') ELSE '' END <> 'processed'
           ORDER BY c.updated_at ASC,c.id ASC LIMIT ?""", [_LANE, max(1, min(limit, 100))],
    ))
    counts = {"inspected": len(rows), "processed": 0, "held": 0, "rotated": 0}
    for row in rows:
        try:
            marker = json.loads(row["custody_json"])
            event = json.loads(row["event_json"])
            if not isinstance(marker, dict) or not isinstance(event, dict):
                raise ValueError("invalid custody envelope")
            event_id = marker.get("event_id")
            digest = marker.get("event_digest")
            producer = marker.get("producer")
            if (marker.get("version") != 1 or marker.get("state") != "pending"
                    or not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id)
                    or not isinstance(digest, str) or not _HASH.fullmatch(digest)
                    or digest != sage_event_digest(row["event_json"])
                    or producer not in {"aims", "mast", "github", "rams"}
                    or row["id"] != f"ops-event-correlation:{event_id}"
                    or row["event_row_id"] != f"ops-event:{event_id}"
                    or event.get("event_id") != event_id or event.get("service") != row["source_id"]):
                raise ValueError("event custody identity mismatch")
            source = str(event.get("source") or "").lower()
            if ((producer == "aims" and source != "aims_runtime")
                    or (producer == "mast" and source != "mast_runtime")
                    or (producer == "rams" and (source != "rams_runtime" or event.get("service") != "RAMS"
                         or event.get("environment") != "production"
                         or event.get("event_type") != "audit_bucket_verification_failed"
                         or not re.fullmatch(r"rams:r2-verification:[A-Za-z0-9._:/+=-]{1,139}", event_id)))
                    or (producer == "github" and source not in {
                        "github", "github_actions", "koyeb", "koyeb_deployment_watcher", "cloudflare", "hive",
                    })):
                raise ValueError("event producer scope mismatch")
            reason = _observe(settings, event)
            now = datetime.now(UTC).isoformat()
            # Existing coordinator is idempotent on incident/revision. If the
            # event was replaced while processing, preserve the newer pending
            # marker; never acknowledge an old receipt against new evidence.
            updated = _rows(store.query(
                """UPDATE hive_ecosystem_metadata
                   SET metadata_json=json_set(metadata_json,'$.state','processed','$.processed_at',?,
                                              '$.correlation_reason',?), updated_at=?
                   WHERE id=? AND lane=? AND metadata_json=?
                     AND EXISTS(SELECT 1 FROM hive_ecosystem_metadata e
                                WHERE e.id=? AND e.lane='ops_events' AND e.metadata_json=?)
                   RETURNING id""",
                [now, reason, now, row["id"], _LANE, row["custody_json"],
                 row["event_row_id"], row["event_json"]],
            ))
            if updated != [{"id": row["id"]}]:
                raise RuntimeError("SAGE event revision changed before correlation acknowledgement")
            counts["processed"] += 1
        except (KeyError, TypeError, ValueError, RuntimeError):
            counts["held"] += 1
            # A failed compare-and-swap means the marker changed; leave the
            # current revision alone. A held row never gains execution authority.
            if _rotate_held(store, row):
                counts["rotated"] += 1
    return {**counts, **_backlog_counts(store)}

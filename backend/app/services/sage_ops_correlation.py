"""Observe pending SAGE operational-event receipts after an ordinary HIVE wake.

The always-online receipt is authoritative independently of this optional
correlation; this code never dispatches a repair or grants execution authority.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings
from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES, canonical_governed_repository_id
from app.services.autonomous_recovery_coordinator import RecoveryCoordinator
from app.services.autonomous_recovery_signals import correlate_failure
from app.services.maintenance_ledger import event_digest
from app.storage.d1 import D1MetadataStore, RecoveryD1Store
from app.storage.r2 import R2Storage

_LANE = "ops_event_correlation"
_HASH = re.compile(r"^[a-f0-9]{64}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:/+=-]{1,160}$")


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


def drain_pending_correlations(settings: Settings, *, limit: int = 50) -> dict[str, int]:
    """Bounded exact event matching; never mark a superseded revision processed."""
    if not settings.hive_sage_ops_correlation_enabled or not settings.recovery_signal_ingest_enabled:
        return {"inspected": 0, "processed": 0, "held": 0}
    store = D1MetadataStore(settings)
    if not store.enabled:
        raise RuntimeError("SAGE event custody is unconfigured")
    rows = _rows(store.query(
        """SELECT c.id,c.source_id,c.metadata_json AS custody_json,
                  e.id AS event_row_id,e.metadata_json AS event_json
           FROM hive_ecosystem_metadata c
           LEFT JOIN hive_ecosystem_metadata e
             ON e.id = 'ops-event:' || json_extract(c.metadata_json,'$.event_id') AND e.lane='ops_events'
           WHERE c.lane=? AND c.source_type='pending_correlation'
             AND json_extract(c.metadata_json,'$.state')='pending'
           ORDER BY c.updated_at ASC,c.id ASC LIMIT ?""", [_LANE, max(1, min(limit, 100))],
    ))
    counts = {"inspected": len(rows), "processed": 0, "held": 0}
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
                    or digest != event_digest(event)
                    or producer not in {"aims", "mast", "github"}
                    or row["id"] != f"ops-event-correlation:{event_id}"
                    or row["event_row_id"] != f"ops-event:{event_id}"
                    or event.get("event_id") != event_id or event.get("service") != row["source_id"]):
                raise ValueError("event custody identity mismatch")
            source = str(event.get("source") or "").lower()
            if ((producer == "aims" and source != "aims_runtime")
                    or (producer == "mast" and source != "mast_runtime")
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
    return counts

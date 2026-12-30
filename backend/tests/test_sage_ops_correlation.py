import json
import sqlite3
from datetime import UTC, datetime, timedelta

from app.core.config import Settings
from app.services import sage_ops_correlation as correlation
from app.services.maintenance_ledger import event_digest as ledger_event_digest
from app.services.sage_ops_correlation import sage_event_digest

EVENT_ID = "aims:newsletter:2026-12-28:failed"
MARKER_ID = "ops-event-correlation:" + EVENT_ID
EVENT_ROW = "ops-event:" + EVENT_ID


def fixture(monkeypatch, *, superseded=False, invalid_role=False, event_json=None, custody_json=None):
    marker = {"version": 1, "event_id": EVENT_ID, "event_digest": sage_event_digest(json.dumps({"event_id": EVENT_ID, "source": "aims_runtime", "service": "AIMS"})),
              "producer": "mast" if invalid_role else "aims", "state": "pending"}
    event = {"event_id": EVENT_ID, "source": "aims_runtime", "service": "AIMS"}
    row = {"id": MARKER_ID, "source_id": "AIMS", "event_row_id": EVENT_ROW,
           "custody_json": custody_json or json.dumps(marker), "event_json": event_json or json.dumps(event),
           "custody_updated_at": "2026-12-28T08:00:00Z"}
    calls = []
    observations = []

    class Store:
        enabled = True

        def __init__(self, settings):
            pass

        def query(self, sql, params):
            calls.append((sql, params))
            if "SELECT c.id" in sql:
                result = [row]
            elif "WITH custody" in sql:
                result = [{"pending": 1, "processed_total": 0, "oldest_pending_age_seconds": 3600}]
            else:
                result = [] if superseded else [{"id": MARKER_ID}]
            return {"ok": True, "result": [{"success": True, "results": result}]}

    monkeypatch.setattr(correlation, "D1MetadataStore", Store)

    def observe(settings, event):
        observations.append(event)
        return "recorded"

    monkeypatch.setattr(correlation, "_observe", observe)
    return calls, observations


def enabled():
    return Settings(_env_file=None, hive_sage_ops_correlation_enabled=True, recovery_signal_ingest_enabled=True)


def test_correlation_only_acks_exact_matched_pending_event_revision(monkeypatch):
    calls, observations = fixture(monkeypatch)
    assert correlation.drain_pending_correlations(enabled()) == {
        "inspected": 1, "processed": 1, "held": 0, "rotated": 0,
        "pending": 1, "processed_total": 0, "oldest_pending_age_seconds": 3600,
    }
    assert len(observations) == 1 and observations[0]["event_id"] == EVENT_ID
    assert "metadata_json=?" in calls[1][0] and "EXISTS" in calls[1][0]
    assert calls[1][1][3] == MARKER_ID and calls[1][1][6] == EVENT_ROW


def test_superseded_or_mismatched_event_cannot_be_acknowledged(monkeypatch):
    calls, observations = fixture(monkeypatch, superseded=True)
    assert correlation.drain_pending_correlations(enabled())["held"] == 1
    assert len(observations) == 1
    calls, observations = fixture(monkeypatch, invalid_role=True)
    assert correlation.drain_pending_correlations(enabled())["held"] == 1
    assert len(calls) == 3 and not observations


def test_mismatched_digest_is_held(monkeypatch):
    calls, observations = fixture(monkeypatch)
    monkeypatch.setattr(correlation, "sage_event_digest", lambda raw: "b" * 64)
    result = correlation.drain_pending_correlations(enabled())
    assert result["held"] == 1
    assert not observations or len(observations) == 0


def test_disabled_correlation_does_not_read_or_dispatch(monkeypatch):
    calls, observations = fixture(monkeypatch)
    assert correlation.drain_pending_correlations(Settings(_env_file=None))["inspected"] == 0
    assert not calls and not observations


# Exact synthetic rows from SAGE opsEventIngress -> in-memory SQLite D1 adapter
# (src/ops-events.js blob 6508a1e46020687c677de4d1588890a5b5fa9c58, HTTP 202).
# The event deliberately exercises UTF-16 key ordering, non-BMP characters,
# isolated surrogate, redacted whitespace, ECMAScript numerical spellings.
SAGE_EVENT = "{\"event_id\":\"aims:newsletter:2026-12-28:failed\",\"source\":\"aims_runtime\",\"service\":\"AIMS\",\"environment\":\"production\",\"severity\":\"critical\",\"event_type\":\"scheduled_job_failure\",\"title\":\"Unicode 🧪\",\"summary\":\"Fixture\",\"status\":\"open\",\"release_id\":null,\"occurred_at\":\"2026-12-28T08:00:00Z\",\"received_at\":\"2026-12-29T12:02:25.934Z\",\"url\":null,\"details\":{\"𐀀\":0.000001,\"\":1e+21,\"a\":[0,0,1.12,1e-7,1000000000000000100,9007199254740992,true,null,\"\\ud800\",\"\",\"é\",\"line space\"],\"nested\":{\"z\":2,\"a\":3}}}"
SAGE_MARKER = "{\"version\":1,\"event_id\":\"aims:newsletter:2026-12-28:failed\",\"event_digest\":\"b625370fa19f96040ec8a38aef173fe1893ed68a8bdf801020671c715183c6c4\",\"producer\":\"aims\",\"state\":\"pending\",\"received_at\":\"2026-12-29T12:02:25.934Z\"}"


def test_actual_sage_marker_cross_language_correlation(monkeypatch):
    expected = json.loads(SAGE_MARKER)["event_digest"]
    assert sage_event_digest(SAGE_EVENT) == expected
    ordinary = '{"event_id":"fixture","occurred_at":"2026-12-28T08:00:00Z"}'
    assert ledger_event_digest(json.loads(ordinary)) != sage_event_digest(ordinary)
    calls, observations = fixture(monkeypatch, event_json=SAGE_EVENT, custody_json=SAGE_MARKER)
    assert correlation.drain_pending_correlations(enabled()) == {
        "inspected": 1, "processed": 1, "held": 0, "rotated": 0,
        "pending": 1, "processed_total": 0, "oldest_pending_age_seconds": 3600,
    }
    assert len(observations) == 1 and len(calls) == 3


def test_sage_digest_identity_and_timestamp_semantics():
    old = sage_event_digest(SAGE_EVENT)
    assert sage_event_digest(SAGE_EVENT.replace("2026-12-28T08:00:00Z", "2026-12-28T09:00:00Z")) == old
    assert sage_event_digest(SAGE_EVENT.replace(EVENT_ID, EVENT_ID + ":other")) != old
    assert sage_event_digest(SAGE_EVENT.replace("1e+21", "1e+22")) != old
    assert sage_event_digest(SAGE_EVENT.replace("1e+21", "1E21")) != old


def test_duplicate_key_row_is_held(monkeypatch):
    changed = SAGE_EVENT.replace('"summary":"Fixture"', '"summary":"Changed","summary":"Fixture"')
    calls, observations = fixture(monkeypatch, event_json=changed, custody_json=SAGE_MARKER)
    assert correlation.drain_pending_correlations(enabled())["held"] == 1
    assert len(calls) == 3 and not observations


def test_fair_bounded_rotation_preserves_held_evidence_and_reaches_later_valid_event(monkeypatch):
    sql = sqlite3.connect(":memory:")
    sql.row_factory = sqlite3.Row
    sql.execute("""CREATE TABLE hive_ecosystem_metadata
                (id TEXT PRIMARY KEY,lane TEXT,source_type TEXT,source_id TEXT,metadata_json TEXT,
                 created_at TEXT,updated_at TEXT)""")
    old = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    newer = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    held = {}
    for ix in range(50):
        identity = f"held:{ix:02}"
        marker_id = "ops-event-correlation:" + identity
        # Include invalid JSON, missing event rows and wrong digests.
        payload = "malformed{" if ix == 0 else json.dumps({
            "version": 1, "state": "pending", "producer": "aims",
            "event_id": identity, "event_digest": "b" * 64, "received_at": old,
        })
        held[marker_id] = payload
        sql.execute("INSERT INTO hive_ecosystem_metadata VALUES (?,?,?,?,?,?,?)",
                    (marker_id, "ops_event_correlation", "pending_correlation", "AIMS", payload, old, old))
    sql.execute("INSERT INTO hive_ecosystem_metadata VALUES (?,?,?,?,?,?,?)",
                (MARKER_ID, "ops_event_correlation", "pending_correlation", "AIMS", SAGE_MARKER, newer, newer))
    sql.execute("INSERT INTO hive_ecosystem_metadata VALUES (?,?,?,?,?,?,?)",
                (EVENT_ROW, "ops_events", "scheduled_job_failure", "AIMS", SAGE_EVENT, newer, newer))
    observations = []

    class Store:
        enabled = True

        def __init__(self, settings):
            pass

        def query(self, statement, params):
            rows = [dict(row) for row in sql.execute(statement, params).fetchall()]
            return {"ok": True, "result": [{"success": True, "results": rows}]}

    monkeypatch.setattr(correlation, "D1MetadataStore", Store)
    monkeypatch.setattr(correlation, "_observe", lambda settings, event: observations.append(event) or "recorded")
    first = correlation.drain_pending_correlations(enabled())
    assert first["inspected"] == first["held"] == first["rotated"] == 50
    assert first["pending"] == 51 and first["processed_total"] == 0
    assert first["oldest_pending_age_seconds"] >= 3 * 3600 - 1
    assert not observations
    second = correlation.drain_pending_correlations(enabled())
    assert second["inspected"] == 50 and second["processed"] == 1 and second["held"] == 49
    assert second["pending"] == 50 and second["processed_total"] == 1
    assert second["oldest_pending_age_seconds"] >= 3 * 3600 - 1
    assert [event["event_id"] for event in observations] == [EVENT_ID]
    for marker_id, payload in held.items():
        row = sql.execute("SELECT metadata_json,created_at FROM hive_ecosystem_metadata WHERE id=?", (marker_id,)).fetchone()
        assert row["metadata_json"] == payload and row["created_at"] == old
    assert sql.execute("SELECT COUNT(*) FROM hive_ecosystem_metadata").fetchone()[0] == 52
    assert sql.execute("SELECT metadata_json FROM hive_ecosystem_metadata WHERE id=?", (EVENT_ROW,)).fetchone()[0] == SAGE_EVENT
    sql.close()


def test_exact_rams_custody_is_observation_only_and_wrong_scope_is_held(monkeypatch):
    sql = sqlite3.connect(":memory:")
    sql.row_factory = sqlite3.Row
    sql.execute("""CREATE TABLE hive_ecosystem_metadata
                (id TEXT PRIMARY KEY,lane TEXT,source_type TEXT,source_id TEXT,metadata_json TEXT,
                 created_at TEXT,updated_at TEXT)""")
    now = datetime.now(UTC).isoformat()
    observations = []
    for ix, (source, service, environment, event_type) in enumerate((
        ("rams_runtime", "RAMS", "production", "audit_bucket_verification_failed"),
        ("github_actions", "RAMS", "production", "audit_bucket_verification_failed"),
        ("rams_runtime", "AIMS", "production", "audit_bucket_verification_failed"),
        ("rams_runtime", "RAMS", "production", "other"),
        ("rams_runtime", "RAMS", "development", "audit_bucket_verification_failed"),
    )):
        event_id = f"rams:r2-verification:2026-12-30T00:10:0{ix}+00:00"
        event = {"event_id": event_id, "source": source, "service": service,
                 "environment": environment, "event_type": event_type}
        raw = json.dumps(event)
        marker = json.dumps({"version": 1, "state": "pending", "producer": "rams",
                             "event_id": event_id, "event_digest": sage_event_digest(raw)})
        sql.execute("INSERT INTO hive_ecosystem_metadata VALUES (?,?,?,?,?,?,?)",
                    ("ops-event-correlation:" + event_id, "ops_event_correlation", "pending_correlation", service,
                     marker, now, now))
        sql.execute("INSERT INTO hive_ecosystem_metadata VALUES (?,?,?,?,?,?,?)",
                    ("ops-event:" + event_id, "ops_events", event_type, service, raw, now, now))

    class Store:
        enabled = True
        def __init__(self, settings):
            pass
        def query(self, statement, params):
            rows = [dict(row) for row in sql.execute(statement, params).fetchall()]
            return {"ok": True, "result": [{"success": True, "results": rows}]}

    monkeypatch.setattr(correlation, "D1MetadataStore", Store)
    monkeypatch.setattr(correlation, "_observe", lambda settings, event: observations.append(event) or "signal_not_eligible")
    result = correlation.drain_pending_correlations(enabled())
    assert result["processed"] == 1 and result["held"] == 4
    assert len(observations) == 1 and observations[0]["service"] == "RAMS"
    assert sql.execute("SELECT COUNT(*) FROM hive_ecosystem_metadata WHERE lane='ops_events'").fetchone()[0] == 5
    sql.close()

from __future__ import annotations

import sqlite3

import pytest

from app.services import ops_workflow_reconciliation as reconciliation


def run_for(workflow=272592474, **overrides):
    path, triggers, _ = reconciliation.WORKFLOWS[workflow]
    return {"id": 123, "run_attempt": 1, "workflow_id": workflow, "path": path,
            "repository": {"id": reconciliation.REPO_ID}, "head_repository": {"id": reconciliation.REPO_ID},
            "head_branch": "main", "head_sha": "a" * 40, "event": "push" if "push" in triggers else "workflow_run",
            "status": "completed", "conclusion": "failure", "updated_at": "2026-12-21T18:04:20Z", **overrides}


class Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""CREATE TABLE hive_ecosystem_metadata (
            id TEXT PRIMARY KEY, lane TEXT, source_type TEXT, source_id TEXT, title TEXT,
            url TEXT, metadata_json TEXT, created_at TEXT, updated_at TEXT)""")

    def query(self, sql, params):
        self.db.execute(sql, params)
        self.db.commit()
        return {"ok": True}


def test_exact_ci_event_id_and_observation_only():
    event = reconciliation.event_for_run(run_for(), 272592474)
    assert event["event_id"] == "github:Jonathan-Harris1975/RAMS:123:1"
    assert event["status"] == "open"
    assert event["details"]["observationOnly"] is True
    assert reconciliation.event_for_run(run_for(conclusion="success"), 272592474) is None


@pytest.mark.parametrize("field,value", [
    ("head_repository", {"id": 1}), ("repository", {"id": 1}), ("head_branch", "fix/untrusted"),
    ("path", ".github/workflows/other.yml"), ("event", "pull_request"), ("head_sha", "bad"),
])
def test_untrusted_run_cannot_create_alert(field, value):
    with pytest.raises(ValueError):
        reconciliation.event_for_run(run_for(**{field: value}), 272592474)


def test_atomic_receipt_prevents_duplicate_and_resurrection():
    store = Store()
    event = reconciliation.event_for_run(run_for(), 272592474)
    reconciliation.record_once(store, event)
    reconciliation.record_once(store, event)
    assert store.db.execute("SELECT count(*) FROM hive_ecosystem_metadata").fetchone()[0] == 2
    store.db.execute("DELETE FROM hive_ecosystem_metadata WHERE lane='ops_events'")
    reconciliation.record_once(store, event)
    assert store.db.execute("SELECT lane FROM hive_ecosystem_metadata").fetchall() == [
        ("ops_workflow_reconciliation",)]
    store.db.close()


def test_existing_push_event_is_not_overwritten():
    store = Store()
    event = reconciliation.event_for_run(run_for(), 272592474)
    store.db.execute("INSERT INTO hive_ecosystem_metadata(id,lane,title) VALUES (?, 'ops_events', 'provider original')",
                     ("ops-event:" + event["event_id"],))
    reconciliation.record_once(store, event)
    assert store.db.execute("SELECT title FROM hive_ecosystem_metadata WHERE lane='ops_events'").fetchone()[0] == "provider original"
    assert store.db.execute("SELECT count(*) FROM hive_ecosystem_metadata").fetchone()[0] == 2
    store.db.close()


def test_probe_is_not_a_repairable_failure():
    event = reconciliation.event_for_run(run_for(462843446), 462843446)
    assert event["event_type"] == "ops_probe_observation"
    assert event["severity"] == "warning"
    assert event["status"] == "open"

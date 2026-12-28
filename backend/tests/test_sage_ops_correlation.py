import json

from app.core.config import Settings
from app.services import sage_ops_correlation as correlation

EVENT_ID = "aims:newsletter:2026-12-28:failed"
MARKER_ID = "ops-event-correlation:" + EVENT_ID
EVENT_ROW = "ops-event:" + EVENT_ID


def fixture(monkeypatch, *, superseded=False, invalid_role=False):
    marker = {"version": 1, "event_id": EVENT_ID, "event_digest": "a"*64,
              "producer": "mast" if invalid_role else "aims", "state": "pending"}
    event = {"event_id": EVENT_ID, "source": "aims_runtime", "service": "AIMS"}
    row = {"id": MARKER_ID, "source_id": "AIMS", "event_row_id": EVENT_ROW,
           "custody_json": json.dumps(marker), "event_json": json.dumps(event)}
    calls = []
    observations = []

    class Store:
        enabled = True

        def __init__(self, settings):
            pass

        def query(self, sql, params):
            calls.append((sql, params))
            result = [row] if "SELECT c.id" in sql else [] if superseded else [{"id": MARKER_ID}]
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
    assert correlation.drain_pending_correlations(enabled()) == {"inspected": 1, "processed": 1, "held": 0}
    assert len(observations) == 1 and observations[0]["event_id"] == EVENT_ID
    assert "metadata_json=?" in calls[1][0] and "EXISTS" in calls[1][0]
    assert calls[1][1][3] == MARKER_ID and calls[1][1][6] == EVENT_ROW


def test_superseded_or_mismatched_event_cannot_be_acknowledged(monkeypatch):
    calls, observations = fixture(monkeypatch, superseded=True)
    assert correlation.drain_pending_correlations(enabled())["held"] == 1
    assert len(observations) == 1
    calls, observations = fixture(monkeypatch, invalid_role=True)
    assert correlation.drain_pending_correlations(enabled())["held"] == 1
    assert len(calls) == 1 and not observations


def test_disabled_correlation_does_not_read_or_dispatch(monkeypatch):
    calls, observations = fixture(monkeypatch)
    assert correlation.drain_pending_correlations(Settings(_env_file=None))["inspected"] == 0
    assert not calls and not observations

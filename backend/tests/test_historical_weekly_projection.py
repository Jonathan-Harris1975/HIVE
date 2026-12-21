import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.lifecycle_reports import (
    REPOSITORIES, WEEKLY_REPORT_MAX_BYTES, _with_autonomy_measurement, read_latest_weekly_report,
)

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("historical_projection", SCRIPTS / "compact_historical_weekly_report.py")
assert spec and spec.loader
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_only_completed_exact_weeks_can_be_projected():
    assert migration.source_key("2026-W51", today=dt.date(2026, 12, 21)) == "reports/weekly/2026-W51.json"
    for period in ("2026-W52", "2026-W99", "../W51"):
        with pytest.raises(ValueError):
            migration.source_key(period, today=dt.date(2026, 12, 21))


def test_projection_preserves_original_measurement_and_is_source_bound():
    key = "reports/weekly/2026-W51.json"
    original = _with_autonomy_measurement({
        "report_id": "weekly-2026-W51", "period": {"iso_year": 2026, "iso_week": 51},
        "generated_at": "2026-12-20T18:00:00Z", "scope": "current_heads_at_observation",
        "repositories": [{"repository": name, "status": "UNKNOWN"} for name in REPOSITORIES],
        "maintenance_ledger": {"schema_version": 1, "start": "2026-12-14T00:00:00+00:00",
            "end": "2026-12-21T00:00:00+00:00", "covered_repositories": [],
            "events": [{"bad": "x" * WEEKLY_REPORT_MAX_BYTES}]},
    })
    raw = json.dumps(original).encode()
    projected = migration.build_projection(raw, key, "etag-1")
    assert len(projected) < WEEKLY_REPORT_MAX_BYTES
    compact = json.loads(projected)
    assert compact["generated_at"] == original["generated_at"]
    assert compact["maintenance_autonomy"] == {
        k: v for k, v in original["maintenance_autonomy"].items() if k != "operations"}
    assert compact["historical_source"]["size"] == len(raw)

    class Storage:
        etag = "etag-1"

        def read_object(self, name, **kwargs):
            if name == key:
                raise ValueError(f"Object is {len(raw)} bytes; max read size is {WEEKLY_REPORT_MAX_BYTES} bytes")
            assert name == key[:-5] + ".compact.json"
            return SimpleNamespace(content=projected)

        def head_object(self, name, **kwargs):
            return SimpleNamespace(size_bytes=len(raw), etag=self.etag)

    storage = Storage()
    read_key, report = read_latest_weekly_report(storage, 2026, 51)
    assert read_key == key
    assert report["maintenance_autonomy"] == compact["maintenance_autonomy"]
    storage.etag = "new-source"
    with pytest.raises(ValueError, match="retained source"):
        read_latest_weekly_report(storage, 2026, 51)


def test_mismatched_historical_measurement_cannot_be_migrated():
    key = "reports/weekly/2026-W51.json"
    report = {"report_id": "weekly-2026-W51", "period": {"iso_year": 2026, "iso_week": 51},
        "generated_at": "2026-12-20T18:00:00Z", "scope": "current_heads_at_observation",
        "repositories": [{"repository": name} for name in REPOSITORIES],
        "maintenance_ledger": {"schema_version": 1, "start": "2026-12-14T00:00:00Z",
            "end": "2026-12-21T00:00:00Z", "events": [{"bad": "x" * WEEKLY_REPORT_MAX_BYTES}]},
        "maintenance_autonomy": {"target_met": True}}
    with pytest.raises(ValueError, match="recorded summary"):
        migration.build_projection(json.dumps(report).encode(), key, "etag-1")


def test_tampered_projection_is_rejected_despite_matching_source_etag_and_size():
    key = "reports/weekly/2026-W51.json"
    original = _with_autonomy_measurement({
        "report_id": "weekly-2026-W51", "period": {"iso_year": 2026, "iso_week": 51},
        "generated_at": "2026-12-20T18:00:00Z", "scope": "current_heads_at_observation",
        "repositories": [{"repository": name, "status": "UNKNOWN"} for name in REPOSITORIES],
        "maintenance_ledger": {"schema_version": 1, "start": "2026-12-14T00:00:00+00:00",
            "end": "2026-12-21T00:00:00+00:00", "covered_repositories": [],
            "events": [{"bad": "x" * WEEKLY_REPORT_MAX_BYTES}]},
    })
    raw = json.dumps(original).encode()
    projected = migration.build_projection(raw, key, "etag-1")
    compact = json.loads(projected)

    # Tamper the projection content while leaving the source-binding fields
    # (key, etag, size) and the format-valid sha256 exactly as the migration
    # recorded them. A reader that only checks ETag+size+sha256-format would
    # accept this; the digest comparison must reject it.
    tampered = dict(compact)
    tampered["repositories"][0]["status"] = "GREEN"
    tampered_bytes = (json.dumps(tampered, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")) + "\n").encode()

    class Storage:
        etag = "etag-1"

        def read_object(self, name, **kwargs):
            if name == key:
                raise ValueError(f"Object is {len(raw)} bytes; max read size is {WEEKLY_REPORT_MAX_BYTES} bytes")
            assert name == key[:-5] + ".compact.json"
            return SimpleNamespace(content=tampered_bytes)

        def head_object(self, name, **kwargs):
            return SimpleNamespace(size_bytes=len(raw), etag=self.etag)

    with pytest.raises(ValueError, match="retained source"):
        read_latest_weekly_report(Storage(), 2026, 51)

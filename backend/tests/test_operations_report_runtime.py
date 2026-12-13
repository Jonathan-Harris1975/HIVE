"""Fixed current-week recovery must preserve evidence and its real provenance."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/restore_operations_report.py"
spec = importlib.util.spec_from_file_location("operations_report_runtime", SCRIPT)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_explicit_refresh_is_one_preserving_generation_and_authoritative_read():
    storage = object()
    report = {"generated_at": "2026-12-13T17:00:00Z"}
    generate = Mock(return_value={"deleted_evidence_objects": 0})
    read = Mock(return_value=("current", report))
    assert module.report_operation(storage, 2026, 50, "refresh", generate=generate,
        read=read) == ("current", report, True)
    generate.assert_called_once_with(storage, 2026, 50, preserve_evidence=True)
    read.assert_called_once_with(storage, 2026, 50)


def test_inspection_never_generates_even_when_current_report_missing():
    generate = Mock()
    with pytest.raises(FileNotFoundError):
        module.report_operation(object(), 2026, 50, "inspect", generate=generate,
            read=Mock(side_effect=FileNotFoundError))
    generate.assert_not_called()


def test_legacy_restore_leaves_existing_report_untouched():
    generate = Mock()
    module.report_operation(object(), 2026, 50, "restore", generate=generate,
        read=Mock(return_value=("current", {})))
    generate.assert_not_called()


def test_legacy_restore_generates_only_missing_report():
    generate = Mock(return_value={"deleted_evidence_objects": 0})
    result = module.report_operation(object(), 2026, 50, "restore", generate=generate,
        read=Mock(side_effect=[FileNotFoundError, ("current", {})]))
    assert result == ("current", {}, True)
    assert generate.call_count == 1


def test_ambiguous_refresh_is_not_retried():
    generate = Mock(side_effect=TimeoutError)
    read = Mock()
    with pytest.raises(TimeoutError):
        module.report_operation(object(), 2026, 50, "refresh", generate=generate, read=read)
    assert generate.call_count == 1
    read.assert_not_called()


def test_source_deletion_cannot_be_reported_as_verified():
    read = Mock()
    with pytest.raises(RuntimeError):
        module.report_operation(object(), 2026, 50, "refresh",
            generate=Mock(return_value={"deleted_evidence_objects": 1}), read=read)
    read.assert_not_called()


@pytest.mark.parametrize("missing", ["KOYEB_GIT_SHA", "KOYEB_SERVICE_ID", "KOYEB_INSTANCE_ID"])
def test_refresh_rejects_missing_or_different_runtime_before_service_import(monkeypatch, missing):
    sha = "a" * 40
    service = "11111111-1111-1111-1111-111111111111"
    instance = "22222222-2222-2222-2222-222222222222"
    for name, value in [("KOYEB_GIT_SHA", sha), ("KOYEB_SERVICE_ID", service),
                        ("KOYEB_INSTANCE_ID", instance)]:
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError):
        module.restore(action="refresh", expected_sha=sha, expected_service=service,
            expected_instance=instance)
    monkeypatch.setenv(missing, "mismatch")
    with pytest.raises(RuntimeError):
        module.restore(action="refresh", expected_sha=sha, expected_service=service,
            expected_instance=instance)


def test_exact_runtime_binding_accepts_only_all_three_platform_values(monkeypatch):
    sha = "a" * 40
    service = "11111111-1111-1111-1111-111111111111"
    instance = "22222222-2222-2222-2222-222222222222"
    monkeypatch.setenv("KOYEB_GIT_SHA", sha)
    monkeypatch.setenv("KOYEB_SERVICE_ID", service)
    monkeypatch.setenv("KOYEB_INSTANCE_ID", instance)
    module.verify_runtime(sha, service, instance)


def test_measurement_keeps_unknown_counts_and_omits_private_operation_data():
    measurement = module.compact_measurement({"maintenance_autonomy": {
        "status": "unverified", "eligible_operations": None, "autonomous_operations": 0,
        "autonomy_percent": None, "target_met": False,
        "operations": [{"private": "not included"}], "credential": "not included",
    }})
    assert measurement["eligible_operations"] is None
    assert measurement["autonomous_operations"] == 0
    assert measurement["autonomy_percent"] is None
    assert measurement["target_met"] is False
    assert "operations" not in measurement
    assert "credential" not in measurement


@pytest.mark.parametrize("bad_identity", ["wrong_period", "wrong_id", "duplicate_repository", "foreign_repository"])
def test_report_identity_cannot_claim_wrong_week_or_duplicate_repository(bad_identity):
    from app.services.maintenance_ledger import REPOSITORIES

    report = {"report_id": "weekly-2026-W50", "period": {"iso_year": 2026, "iso_week": 50},
              "repositories": [{"repository": name} for name in REPOSITORIES]}
    module.verify_report_identity(report, 2026, 50)
    if bad_identity == "wrong_period":
        report["period"]["iso_week"] = 49
    elif bad_identity == "wrong_id":
        report["report_id"] = "weekly-2026-W49"
    elif bad_identity == "duplicate_repository":
        report["repositories"][-1] = dict(report["repositories"][0])
    else:
        report["repositories"][-1]["repository"] = "foreign"
    with pytest.raises(RuntimeError):
        module.verify_report_identity(report, 2026, 50)

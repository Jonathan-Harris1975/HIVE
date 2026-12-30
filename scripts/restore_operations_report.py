"""Restore the missing current-week overview using the deployed HIVE runtime.

No model calls, repair dispatches, publications or evidence cleanup are performed.
Credentials stay in the runtime and only a compact outcome is printed.
"""
from __future__ import annotations

import datetime as dt
import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


def verify_runtime(expected_sha: str, expected_service: str, expected_instance: str) -> None:
    """Bind an explicit inspection/refresh to the independently verified instance."""
    uuid_pattern = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    bindings = (
        (expected_sha, r"[0-9a-f]{40}", "KOYEB_GIT_SHA"),
        (expected_service, uuid_pattern, "KOYEB_SERVICE_ID"),
        (expected_instance, uuid_pattern, "KOYEB_INSTANCE_ID"),
    )
    if any(not re.fullmatch(pattern, value) or os.environ.get(name) != value
           for value, pattern, name in bindings):
        raise RuntimeError("Verified runtime binding is required")


def report_operation(storage, year: int, week: int, action: str, *, generate, read):
    """Use the established report generator once; never dispatch repairs or models."""
    generated = False
    if action == "refresh":
        result = generate(storage, year, week, preserve_evidence=True)
        if result.get("deleted_evidence_objects") != 0:
            raise RuntimeError("Report recovery must preserve source evidence")
        generated = True
    try:
        key, report = read(storage, year, week)
    except FileNotFoundError:
        if action != "restore":
            raise
        result = generate(storage, year, week, preserve_evidence=True)
        if result.get("deleted_evidence_objects") != 0:
            raise RuntimeError("Report recovery must preserve source evidence")
        generated = True
        key, report = read(storage, year, week)
    return key, report, generated


def compact_measurement(report: dict) -> dict[str, object]:
    """Keep only nonsecret measurement fields; omit operation/actor payloads."""
    measurement = report.get("maintenance_autonomy")
    if not isinstance(measurement, dict):
        return {"status": "unverified"}
    count_fields = (
        "all_operations", "eligible_operations", "autonomous_operations",
        "human_assisted_operations", "required_owner_operations", "failed_operations",
        "pending_operations", "unknown_operations", "unclassified_operations",
        "cancelled_operations", "superseded_operations", "carried_operations",
        "verified_terminal_operations", "unresolved_operations", "excluded_no_op_operations",
        "excluded_duplicate_events", "invalid_events", "future_events", "governed_repositories",
    )
    result: dict[str, object] = {
        name: value if type(value := measurement.get(name)) is int and value >= 0 else None
        for name in count_fields
    }
    result["status"] = "verified" if measurement.get("status") == "verified" else "unverified"
    for name in ("autonomy_percent", "all_work_autonomy_percent", "target_percent"):
        value = measurement.get(name)
        result[name] = value if type(value) in (int, float) and 0 <= value <= 100 else None
    result["target_met"] = measurement.get("target_met") is True
    cohort = measurement.get("cohort")
    if isinstance(cohort, dict):
        result["cohort"] = {name: cohort.get(name) for name in
                            ("basis", "start_inclusive", "end_exclusive")}
    return result


def verify_report_identity(report: dict, year: int, week: int) -> list[dict]:
    from app.services.maintenance_ledger import REPOSITORIES

    rows = report.get("repositories")
    if (report.get("report_id") != f"weekly-{year}-W{week:02d}"
            or report.get("period") != {"iso_year": year, "iso_week": week}
            or not isinstance(rows, list) or len(rows) != len(REPOSITORIES)
            or any(not isinstance(row, dict) for row in rows)
            or {row.get("repository") for row in rows} != set(REPOSITORIES)):
        raise RuntimeError("Exact current-week governed repository report is required")
    return rows


def load_report_defaults(path: Path) -> None:
    """Load non-routing defaults; live routing is never inherited from the shared file."""
    from dotenv import dotenv_values

    runtime_routes = {"RAMS_PRIVATE_MESH", "RAMS_BASE_URL", "RAMS_HEALTH_URL", "RAMS_READINESS_URL"}
    for name, value in dotenv_values(path).items():
        if value is not None and name.upper() not in runtime_routes:
            os.environ.setdefault(name, value)


def restore(*, action: str = "restore", expected_sha: str = "", expected_service: str = "",
            expected_instance: str = "") -> dict[str, object]:
    if action not in {"restore", "inspect", "refresh"}:
        raise ValueError("Unsupported report action")
    if action != "restore":
        verify_runtime(expected_sha, expected_service, expected_instance)
    load_report_defaults(Path(__file__).resolve().parents[1] / "HIVE-PRODUCTION-SHARED.env")
    from app.core.config import get_settings
    from app.services.lifecycle_reports import generate_and_store_weekly_report, read_latest_weekly_report
    from app.storage.r2 import R2Storage

    now = dt.datetime.now(dt.timezone.utc).isocalendar()
    storage = R2Storage(get_settings())
    key, report, restored = report_operation(storage, now.year, now.week, action,
        generate=generate_and_store_weekly_report, read=read_latest_weekly_report)
    rows = verify_report_identity(report, now.year, now.week)
    return {
        "event": "operations.weekly_report.verified", "restored": restored,
        "action": action, "verified_runtime_sha": expected_sha or None,
        "report_id": report.get("report_id"), "key": key,
        "observed_at": report.get("generated_at"),
        "overall_status": report.get("overall_status"),
        "evidence_complete": report.get("evidence_complete"),
        "maintenance_autonomy": compact_measurement(report),
        "repositories": [{"repository": row.get("repository"), "status": row.get("status"),
                          "evidence_issue": row.get("evidence_issue")} for row in rows],
    }


if __name__ == "__main__":
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--action", choices=("restore", "inspect", "refresh"), default="restore")
        parser.add_argument("--expected-sha", default="")
        parser.add_argument("--expected-service", default="")
        parser.add_argument("--expected-instance", default="")
        args = parser.parse_args()
        print(json.dumps(restore(action=args.action, expected_sha=args.expected_sha,
            expected_service=args.expected_service, expected_instance=args.expected_instance),
            separators=(",", ":")))
    except Exception as exc:
        response = getattr(exc, "response", {})
        code = str(response.get("Error", {}).get("Code", "")) if isinstance(response, dict) else ""
        print(json.dumps({"event": "operations.weekly_report.failed", "error_type": type(exc).__name__,
                          "provider_code": code}), file=sys.stderr)
        raise SystemExit(1) from None

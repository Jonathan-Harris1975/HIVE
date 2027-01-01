"""Deterministic HIVE lifecycle report assembly and compact R2 persistence."""
from __future__ import annotations

import datetime as dt
import json
import re
import hashlib
import html
import threading
from typing import TYPE_CHECKING, Any, Iterable, Mapping
from app.services import sage_github_read
from app.services.maintenance_ledger import POLICY, approval_intervention_events, measure_operations, valid_event

if TYPE_CHECKING:
    from app.storage.r2 import R2Storage

REPOSITORIES = (
    "AIMS", "AIMS-UI", "HIVE", "HIVE-UI", "IRS", "RAMS", "MAST", "jonathan-harris-website",
)
BUCKET = "hive-repositories"
WEEKLY_REPORT_MAX_BYTES = 2 * 1024 * 1024
STATUSES = {"pass", "fail", "running", "unknown", "not_applicable"}
WEEKLY_REQUIRED_CHECKS = ("ci_gate", "socket_status", "codeql_status", "gitleaks_status", "trivy_status")
FINAL_STATES = {"GREEN", "RECOVERING", "REVIEW_REQUIRED", "SERVICE_BLOCKED", "UNKNOWN"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _valid_private_run_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9]+", value) is not None
_WEEKLY_REPORT_LOCK = threading.Lock()
_SNAPSHOT_METRIC_ALIASES = {
    "prs_processed": "pull_request_observations",
    "autonomous_merges": "merge_flag_observations",
    "autofix_repairs": "autofix_flag_observations",
    "kilo_repairs": "kilo_trigger_observations",
    "fallback_repairs": "fallback_flag_observations",
    "failed_or_exhausted_repairs": "review_required_or_service_blocked_observations",
    "human_interventions": "human_hold_observations",
}
_MEASUREMENT_NOTE = (
    "Unverified. Current-head records are snapshots, not a complete ledger of eligible "
    "maintenance actions. A merge flag or Kilo trigger does not establish an unattended "
    "outcome, and a human hold is not evidence that an operator acted."
)


def _valid_record(value: Any, repository: str) -> bool:
    reasons = value.get("not_applicable_reasons") if isinstance(value, dict) else None
    private = value.get("private_api_security") if isinstance(value, dict) else None
    security_coverage = value.get("security_coverage_status") if isinstance(value, dict) else None
    private_scan = (private.get("isolated_full_scan", private.get("isolatedFullScan"))
                    if isinstance(private, dict) else None)
    private_run_id = (private.get("evidence_run_id", private.get("evidenceRunId"))
                      if isinstance(private, dict) else None)
    return (
        isinstance(value, dict)
        and value.get("repository") == repository
        and bool(SHA_RE.fullmatch(str(value.get("head_sha") or "")))
        and value.get("final_state") in FINAL_STATES
        and all(value.get(field) in STATUSES for field in ("ci_gate", "socket_status", "codeql_status", "gitleaks_status", "trivy_status", "codecov_status", "dast_status", "deployment_status"))
        and (security_coverage is None or security_coverage in STATUSES)
        and all(value.get(field) != "not_applicable" or bool((reasons or {}).get(field)) for field in ("ci_gate", "socket_status", "codeql_status", "gitleaks_status", "trivy_status", "codecov_status", "dast_status", "deployment_status"))
        and (security_coverage != "not_applicable" or bool((reasons or {}).get("security_coverage_status")))
        and (security_coverage is None or repository == "RAMS" or security_coverage == value.get("dast_status"))
        and (security_coverage != "pass" or value.get("dast_status") != "fail")
        and (private is None or (
            isinstance(private, dict)
            and private.get("boundary") in STATUSES
            and private_scan in STATUSES
            and (private_run_id is None
                 or (isinstance(private.get("evidence_run_id"), str)
                     and _valid_private_run_id(private.get("evidence_run_id"))))
            and (private.get("scope") == "isolated fixture; not live ingress evidence"
                 or (private.get("scope") == "not collected" and private.get("evidence_run_id") is None))
        ))
        and (not (isinstance(private, dict) and private.get("boundary") == "pass"
                  and private.get("isolated_full_scan") == "pass")
             or (isinstance(private.get("evidence_run_id"), str)
                 and _valid_private_run_id(private.get("evidence_run_id"))))
        and (repository != "RAMS" or security_coverage != "pass" or value.get("dast_status") == "pass"
             or (isinstance(private, dict) and private.get("boundary") == "pass"
                 and private.get("isolated_full_scan") == "pass"
                 and isinstance(private.get("evidence_run_id"), str)
                 and _valid_private_run_id(private.get("evidence_run_id"))))
        and (value.get("deployment_status") != "not_applicable" or bool(value.get("deployment_not_applicable_reason")))
        and (value.get("fallback_used") is not True or bool(value.get("fallback_reason")))
        and (value.get("kilo_triggered") is not True or bool(value.get("kilo_trigger_reason")))
        and value.get("merge_authority") == "github_native_auto_merge"
    )


def _state(record: dict[str, Any] | None, *, include_coverage: bool = True) -> str:
    if not record:
        return "UNKNOWN"
    state = record.get("final_state", "UNKNOWN")
    if state not in FINAL_STATES:
        return "UNKNOWN"
    # DAST runs monthly, so it is reported but does not gate weekly CI completeness.
    if record.get("security_coverage_status", record.get("dast_status")) == "fail":
        return "SERVICE_BLOCKED"
    statuses: tuple[str, ...] = ("ci_gate", "socket_status", "codeql_status", "gitleaks_status", "trivy_status", "codecov_status", "deployment_status")
    if "security_coverage_status" in record:
        statuses += ("security_coverage_status",)
    if not include_coverage:
        statuses = tuple(field for field in statuses if field != "codecov_status")
    raw_reasons = record.get("not_applicable_reasons")
    reasons: dict[str, Any] = raw_reasons if isinstance(raw_reasons, dict) else {}
    if any(record.get(field) not in {"pass", "not_applicable"} for field in statuses):
        return state if state in {"RECOVERING", "REVIEW_REQUIRED", "SERVICE_BLOCKED"} else "UNKNOWN"
    if any(record.get(field) == "not_applicable" and not reasons.get(field) for field in statuses):
        return "UNKNOWN"
    if record.get("human_hold") is True:
        return "UNKNOWN"
    if record.get("deployment_status") == "pass" and (record.get("deployment_verified") is not True or record.get("deployed_sha") != record.get("head_sha")):
        return "UNKNOWN"
    if record.get("deployment_status") == "not_applicable" and not record.get("deployment_not_applicable_reason"):
        return "UNKNOWN"
    if state in {"REVIEW_REQUIRED", "SERVICE_BLOCKED", "RECOVERING"}:
        return state
    return "GREEN"


def _weekly_overall(states: list[str]) -> str:
    for status in ("SERVICE_BLOCKED", "REVIEW_REQUIRED", "RECOVERING"):
        if status in states:
            return status
    if states and all(state == "GREEN" for state in states):
        return "GREEN"
    if "COVERAGE_UNVERIFIED" in states and all(state in {"GREEN", "COVERAGE_UNVERIFIED"} for state in states):
        return "COVERAGE_UNVERIFIED"
    return "UNKNOWN"


def _weekly_coverage_detail(row: dict[str, Any]) -> dict[str, Any]:
    """Clarify a coverage-only gap, without upgrading any evidence or gate."""
    record: Any = row.get("latest_evidence")
    repository_name = row.get("repository")
    if (row.get("status") == "UNKNOWN"
            and row.get("evidence_issue") == "incomplete_evidence"
            and row.get("missing_fields") == ["codecov_status"]
            and isinstance(repository_name, str)
            and _valid_record(record, repository_name)
            and isinstance(record, dict)
            and record.get("head_sha") == row.get("current_sha")
            and record.get("codecov_status") == "unknown"
            and _state(record, include_coverage=False) == "GREEN"):
        return {**row, "status": "COVERAGE_UNVERIFIED", "evidence_issue": "coverage_not_verified"}
    return row


def _weekly_evidence_summary(row: dict[str, Any]) -> dict[str, str]:
    """Describe separate observations, not a present-day availability claim."""
    unknown = {"deployment": "unverified", "required_checks": "unverified", "coverage": "unverified"}
    record = row.get("latest_evidence")
    repository = row.get("repository")
    if (not isinstance(repository, str) or repository not in REPOSITORIES
            or not isinstance(record, dict) or record.get("head_sha") != row.get("current_sha")
            or not _valid_record(record, repository)):
        return unknown

    deployment = record["deployment_status"]
    if deployment == "pass" and record.get("deployment_verified") is True and record.get("deployed_sha") == record["head_sha"]:
        deployment = "verified"
    elif deployment not in {"fail", "running", "not_applicable"}:
        deployment = "unverified"

    checks = [record[field] for field in WEEKLY_REQUIRED_CHECKS]
    if "fail" in checks:
        required_checks = "fail"
    elif all(value == "not_applicable" for value in checks):
        required_checks = "not_applicable"
    elif all(value in {"pass", "not_applicable"} for value in checks):
        required_checks = "pass"
    elif "running" in checks:
        required_checks = "running"
    else:
        required_checks = "unverified"

    coverage = record["codecov_status"]
    return {"deployment": deployment, "required_checks": required_checks,
            "coverage": "unverified" if coverage == "unknown" else coverage}


def _weekly_row_detail(row: dict[str, Any]) -> dict[str, Any]:
    return {**_weekly_coverage_detail(row), "evidence_summary": _weekly_evidence_summary(row)}


def _with_autonomy_measurement(report: dict[str, Any]) -> dict[str, Any]:
    """Legacy summary flags cannot establish an attributable operation denominator."""
    metrics = dict(report["metrics"]) if isinstance(report.get("metrics"), dict) else {}
    for previous, observation in _SNAPSHOT_METRIC_ALIASES.items():
        if previous in metrics:
            value = metrics.pop(previous)
            if report.get("scope") == "current_heads_at_observation":
                metrics.setdefault(observation, value)
    rows = report.get("repositories")
    observed: set[str] = set()
    if report.get("scope") == "current_heads_at_observation" and isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            repository, record = row.get("repository"), row.get("latest_evidence")
            if (isinstance(repository, str) and repository in REPOSITORIES
                    and isinstance(record, dict) and record.get("head_sha") == row.get("current_sha")
                    and _valid_record(record, repository)):
                observed.add(repository)
    ledger = report.get("maintenance_ledger")
    if isinstance(ledger, dict) and ledger.get("schema_version") == 1:
        measurement = measure_operations(ledger.get("events", []), start=ledger["start"], end=ledger["end"],
            observed_at=report["generated_at"], covered_repositories=ledger.get("covered_repositories", []),
            excluded_no_ops=ledger.get("excluded_no_ops", 0))
        return {**report, "metrics": metrics, "maintenance_autonomy": measurement}
    if isinstance(ledger, dict) and ledger.get("schema_version") == 2:
        persisted_measurement = report.get("maintenance_autonomy")
        if (isinstance(persisted_measurement, dict) and persisted_measurement.get("metric_policy") == POLICY
                and persisted_measurement.get("observed_at") == report.get("generated_at")
                and persisted_measurement.get("cohort") == {"basis": "operation_created_at",
                    "start_inclusive": ledger.get("start"), "end_exclusive": ledger.get("end")}
                and ledger.get("measurement_sha256") == _measurement_digest(persisted_measurement)):
            return {**report, "metrics": metrics, "maintenance_autonomy": persisted_measurement}
        # Missing or inconsistent persisted summary must never certify autonomy.
    return {
        **report, "metrics": metrics,
        "maintenance_autonomy": {
            "status": "unverified",
            "exact_head_snapshot_repositories": len(observed),
            "governed_repositories": len(REPOSITORIES),
            "eligible_operations": None,
            "autonomous_operations": None,
            "human_assisted_operations": None,
            "unresolved_operations": None,
            "excluded_no_op_operations": None,
            "autonomy_percent": None,
            "reason": "operation_ledger_with_actor_and_terminal_evidence_unavailable",
        },
    }


def _measurement_digest(measurement: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(measurement, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def _compact_weekly_report(report: dict[str, Any]) -> dict[str, Any]:
    """Persist a bounded operator index, not a second copy of immutable source observations.

    The original lifecycle run objects and durable owner receipts remain in their
    existing storage/retention lanes. The complete ledger is measured before this
    projection; no event is discarded from the calculation.
    """
    compact = dict(report)
    compact["repositories"] = [
        {**row, "latest_evidence": {
            key: value for key, value in row["latest_evidence"].items()
            if key != "maintenance_events"
        } if isinstance(row.get("latest_evidence"), dict) else row.get("latest_evidence")}
        for row in report["repositories"]
    ]
    ledger = report.get("maintenance_ledger")
    if isinstance(ledger, dict) and ledger.get("schema_version") == 1:
        measurement = {key: value for key, value in report["maintenance_autonomy"].items()
                       if key != "operations"}
        compact["maintenance_autonomy"] = measurement
        compact["maintenance_ledger"] = {
            **{key: value for key, value in ledger.items() if key != "events"},
            "schema_version": 2,
            "detail_storage": "immutable_lifecycle_run_evidence_and_durable_owner_receipts",
            "source_event_count": len(ledger["events"]),
            "measurement_sha256": _measurement_digest(measurement),
        }
    return compact


def _project_stored_weekly_details(report: dict[str, Any]) -> dict[str, Any]:
    """Project independent evidence observations onto historical snapshots without rewriting R2."""
    rows = report.get("repositories")
    if report.get("scope") != "current_heads_at_observation" or not isinstance(rows, list):
        return report
    if any(not isinstance(row, dict) for row in rows):
        return report
    detailed = [_weekly_row_detail(row) for row in rows]
    if detailed == rows:
        return report
    overall = report.get("overall_status")
    if overall == "UNKNOWN" and len(detailed) == len(REPOSITORIES) and {row.get("repository") for row in detailed} == set(REPOSITORIES):
        overall = _weekly_overall([str(row.get("status")) for row in detailed])
    return {**report, "repositories": detailed, "overall_status": overall}


def _status_label(status: Any) -> Any:
    return "Coverage not verified" if status == "COVERAGE_UNVERIFIED" else status


def build_weekly_overview(records_by_repository: Mapping[str, Iterable[dict[str, Any]]], year: int, week: int, generated_at: str | None = None, *, current_heads: Mapping[str, str] | None = None, incomplete_repositories: set[str] | None = None) -> dict[str, Any]:
    observed_at = generated_at or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    observation = dt.datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    if observation.tzinfo is None:
        raise ValueError("Report observation time must include a timezone")
    repositories: list[dict[str, Any]] = []
    flattened: list[dict[str, Any]] = []
    operation_events: list[dict[str, Any]] = []
    covered: list[str] = []
    ledger_available = False
    for name in REPOSITORIES:
        collection_incomplete = name in (incomplete_repositories or set())
        valid = [item for item in records_by_repository.get(name, ()) if _valid_record(item, name)]
        operation_records = [item for item in valid if item.get("schema_version") == 2
                             and isinstance(item.get("maintenance_events"), list)]
        if operation_records:
            ledger_available = True
            for item in operation_records:
                operation_events.extend(item["maintenance_events"])
            newest = max(operation_records, key=lambda item: str((item.get("maintenance_collection") or {}).get("observed_at") or ""))
            collection = newest.get("maintenance_collection") or {}
            if not collection_incomplete and collection.get("complete") is True and str(collection.get("observed_at") or "") <= observed_at:
                covered.append(name)
        current_sha = str((current_heads or {}).get(name) or "")
        current: list[tuple[dt.datetime, dict[str, Any]]] = []
        for item in valid:
            if not SHA_RE.fullmatch(current_sha) or item["head_sha"] != current_sha:
                continue
            try:
                completed = dt.datetime.fromisoformat(str(item.get("completed_at") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if completed.tzinfo is None or completed > observation:
                continue
            period = completed.astimezone(dt.timezone.utc).isocalendar()
            if (period.year, period.week) == (year, week):
                current.append((completed, item))
        current.sort(key=lambda item: item[0])
        latest = current[-1][1] if current else None
        status = _state(latest)
        if collection_incomplete and status == "GREEN":
            status = "UNKNOWN"
        issue = (
            "source_evidence_incomplete" if collection_incomplete
            else "current_head_unavailable" if not SHA_RE.fullmatch(current_sha)
            else "missing_evidence" if not valid
            else "stale_or_undated_evidence" if latest is None
            else "incomplete_evidence" if status == "UNKNOWN"
            else None
        )
        fields: tuple[str, ...] = ("ci_gate", "socket_status", "codeql_status", "gitleaks_status", "trivy_status", "codecov_status", "deployment_status")
        if latest and "security_coverage_status" in latest:
            fields += ("security_coverage_status",)
        repositories.append({
            "repository": name, "status": status, "current_sha": current_sha or None,
            "head_observed_at": observed_at, "evidence_count": len(valid),
            "missing_evidence": latest is None, "evidence_issue": issue,
            "missing_fields": [field for field in fields if not latest or latest.get(field) in {"unknown", "running"}],
            "latest_evidence": latest,
        })
        if latest:
            flattened.append(latest)
    repositories = [_weekly_row_detail(row) for row in repositories]
    overall = _weekly_overall([str(row["status"]) for row in repositories])
    security_failures = sum(1 for rec in flattened for key in ("socket_status", "codeql_status", "gitleaks_status", "trivy_status") if rec.get(key) == "fail")
    security_failures += sum(1 for rec in flattened if rec.get("security_coverage_status", rec.get("dast_status")) == "fail")
    start = dt.datetime.combine(dt.date.fromisocalendar(year, week, 1), dt.time(), tzinfo=dt.timezone.utc)
    ledger = {"schema_version": 1, "start": start.isoformat(), "end": (start + dt.timedelta(days=7)).isoformat(),
              "covered_repositories": covered, "events": operation_events, "excluded_no_ops": 0}
    return _with_autonomy_measurement({
        "schema_version": 1,
        "report_id": f"weekly-{year}-W{week:02d}",
        "period": {"iso_year": year, "iso_week": week},
        "generated_at": observed_at,
        "scope": "current_heads_at_observation",
        "overall_status": overall,
        "evidence_complete": len(flattened) == len(REPOSITORIES) and all(row["status"] == "GREEN" and not row["missing_fields"] for row in repositories),
        "repositories": repositories,
        **({"maintenance_ledger": ledger} if ledger_available else {}),
        "metrics": {
            "pull_request_observations": sum(1 for rec in flattened if rec.get("pr_number") is not None),
            "merge_flag_observations": sum(1 for rec in flattened if rec.get("merged") is True),
            "autofix_flag_observations": sum(1 for rec in flattened if rec.get("autofix_used") is True),
            "kilo_trigger_observations": sum(1 for rec in flattened if rec.get("kilo_triggered") is True),
            "fallback_flag_observations": sum(1 for rec in flattened if rec.get("fallback_used") is True),
            "review_required_or_service_blocked_observations": sum(
                1 for rec in flattened if rec.get("final_state") in {"REVIEW_REQUIRED", "SERVICE_BLOCKED"}
            ),
            "security_blockers": security_failures,
            "deployment_failures": sum(1 for rec in flattened if rec.get("deployment_status") == "fail"),
            "human_hold_observations": sum(1 for rec in flattened if rec.get("human_hold") is True),
            "stale_automation_state": sum(1 for rec in flattened if rec.get("failure_class") == "stale_automation_state"),
        },
    })


def render_weekly_html(report: dict[str, Any]) -> str:
    """Render the stored report as a self-contained, script-free HTML document."""
    report = _with_autonomy_measurement(report)
    period = report["period"]
    title = f"{report.get('repository_focus') or 'HIVE'} weekly overview · {period['iso_year']} W{period['iso_week']:02d}"
    def esc(value: Any) -> str:
        return html.escape(str(value if value is not None else ""), quote=True)
    repositories = []
    issues = []
    labels = {
        "verified": "Verified at observation", "unverified": "Not verified", "running": "Pending",
        "pass": "Passed", "fail": "Failed", "not_applicable": "Not applicable",
    }
    for row in report.get("repositories", []):
        repository = row.get("repository")
        report_link = "Not available"
        if repository in REPOSITORIES:
            expected_href = (
                "/v1/system/lifecycle-reports/repository-html"
                f"?year={period['iso_year']}&week={period['iso_week']}&repository={repository}"
            )
            if row.get("report_url") == expected_href:
                report_link = f'<a href="/api{esc(expected_href)}">Open report</a>'
        summary = _weekly_evidence_summary(row)
        observations = "<br>".join(
            f"{label}: <strong>{esc(labels[summary[key]])}</strong>"
            for key, label in (("deployment", "Deployment"), ("required_checks", "Required CI/security"), ("coverage", "Coverage"))
        )
        repositories.append(
            "<tr><th scope=\"row\">{}</th><td><span class=\"status\">{}</span></td>"
            "<td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                esc(repository), esc(_status_label(row.get("status"))), observations,
                esc(row.get("evidence_count", 0)), esc(row.get("current_sha") or "unavailable"),
                report_link,
            )
        )
        if row.get("evidence_issue"):
            fields = ", ".join(row.get("missing_fields", [])) or "current head or observation"
            issues.append(f"<li><strong>{esc(row.get('repository'))}</strong>: {esc(row['evidence_issue'])} ({esc(fields)})</li>")
    focused_row: dict[str, Any] | None = None
    if report.get("repository_focus"):
        rows = report.get("repositories")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            focused_row = rows[0]
    if focused_row is not None:
        raw_latest = focused_row.get("latest_evidence")
        latest: dict[str, Any] = {}
        if isinstance(raw_latest, dict):
            latest = raw_latest
        metric_values = {
            "CI gate": latest.get("ci_gate", "unknown"),
            "Socket": latest.get("socket_status", "unknown"),
            "CodeQL": latest.get("codeql_status", "unknown"),
            "Gitleaks": latest.get("gitleaks_status", "unknown"),
            "Trivy": latest.get("trivy_status", "unknown"),
            "Codecov": latest.get("codecov_status", "unknown"),
            "Security coverage": latest.get("security_coverage_status", latest.get("dast_status", "unknown")),
            "Deployment": latest.get("deployment_status", "unknown"),
        }
        private = latest.get("private_api_security")
        if isinstance(private, dict) and latest.get("repository") == "RAMS":
            metric_values["Private API boundary"] = private.get("boundary", "unknown")
            metric_values["Private full scan"] = private.get("isolated_full_scan", private.get("isolatedFullScan", "unknown"))
            metric_values["Private evidence run"] = private.get("evidence_run_id", private.get("evidenceRunId")) or "unknown"
    else:
        metric_values = {
            key.replace("_", " ").capitalize(): value
            for key, value in report.get("metrics", {}).items()
        }
    metrics = "".join(
        f"<li><span>{esc(key)}</span><strong>{esc(value)}</strong></li>"
        for key, value in metric_values.items()
    )
    council_items = [
        item for item in report.get("council_evidence", [])
        if not report.get("repository_focus") or item.get("repository") == report.get("repository_focus")
    ]
    council = "".join(
        f"<li><strong>{esc(item.get('repository'))}</strong> · {esc(item.get('status'))} · "
        f"run {esc(item.get('workflow_run_id'))} · <code>{esc(item.get('head_sha'))}</code></li>"
        for item in council_items
    )
    issue_section = f"<h2>Missing or stale evidence</h2><ul>{''.join(issues)}</ul>" if issues else ""
    council_section = f"<h2>Council evidence</h2><ul>{council}</ul>" if council else ""
    autonomy = report.get("maintenance_autonomy") or {}
    autonomy_note = _MEASUREMENT_NOTE
    autonomy_table = ""
    if autonomy.get("schema_version") == 1:
        cohort = autonomy.get("cohort") or {}
        rate = autonomy.get("autonomy_percent")
        autonomy_note = (
            f"{autonomy.get('status', 'unverified').capitalize()}. Eligible operations created from "
            f"{cohort.get('start_inclusive')} to {cohort.get('end_exclusive')} (exclusive). "
            f"Verified autonomous completions / all eligible operations: {rate:.2f}%. " if rate is not None else
            "Unverified. No eligible operation denominator is available. "
        ) + "Pending and unknown work remains in the denominator. Required owner work and unclassified work are disclosed separately."
        autonomy_fields = ("all_operations", "eligible_operations", "autonomous_operations", "human_assisted_operations",
            "required_owner_operations", "failed_operations", "pending_operations", "unknown_operations",
            "unclassified_operations", "cancelled_operations", "superseded_operations", "excluded_duplicate_events")
        autonomy_table = '<ul class="metrics">' + "".join(
            f"<li><span>{esc(field.replace('_', ' ').capitalize())}</span><strong>{esc(autonomy.get(field))}</strong></li>"
            for field in autonomy_fields) + "</ul>"
    return f"""<!doctype html>
<html lang="en" data-evidence-summary="1" data-autonomy-measurement="1" data-report-id="{esc(report.get('report_id'))}" data-generated-at="{esc(report.get('generated_at'))}">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light"><title>{esc(title)}</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:1120px;margin:2rem auto;padding:0 1rem;color:#172033;background:#f5f7fb}}
h1{{margin-bottom:.25rem}} .meta{{color:#526078}} .summary{{display:flex;gap:1rem;align-items:center;margin:1rem 0;padding:1rem;background:white;border:1px solid #dbe2ee;border-radius:.75rem}}
.status{{font-weight:700}} table{{width:100%;border-collapse:collapse;background:white}} th,td{{text-align:left;padding:.7rem;border-bottom:1px solid #dbe2ee;overflow-wrap:anywhere}}
th{{background:#eaf0f8}} ul{{padding-left:1.4rem}} li{{margin:.35rem 0}} code{{overflow-wrap:anywhere}} .metrics{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));list-style:none;padding:0;gap:.5rem}}
.metrics li{{display:flex;justify-content:space-between;gap:.5rem;background:white;border:1px solid #dbe2ee;border-radius:.5rem;padding:.65rem}}
</style></head><body>
<h1>{esc(title)}</h1><p class="meta">All eight repositories · Generated {esc(report.get('generated_at'))} · Scope: {esc(report.get('scope'))}</p>
<div class="summary"><strong>Lifecycle evidence: {esc(_status_label(report.get('overall_status')))}</strong><span>Evidence complete: {('yes' if report.get('evidence_complete') else 'no')}</span></div>
<p>Historical observations for the recorded commits. Council findings are shown separately and do not determine deployment status.</p>
<h2>Repository overview</h2><table><thead><tr><th>Repository</th><th>Lifecycle status</th><th>Release evidence</th><th>Evidence records</th><th>Current head SHA</th><th>Report</th></tr></thead><tbody>{''.join(repositories)}</tbody></table>
{issue_section}<h2>Maintenance autonomy</h2><p>{esc(autonomy_note)}</p>{autonomy_table}
<h2>Lifecycle observations</h2><ul class="metrics">{metrics}</ul>{council_section}
</body></html>\n"""



def render_repository_html(report: dict[str, Any], row: dict[str, Any]) -> str:
    """Render one repository's weekly overview using the shared report template."""
    repository = str(row.get("repository") or "")
    status = row.get("status", "UNKNOWN")
    focused = {
        **report,
        "report_id": f"{report.get('report_id')}-{repository}",
        "repository_focus": repository,
        "overall_status": status,
        "evidence_complete": status == "GREEN" and not row.get("missing_fields"),
        "repositories": [row],
    }
    return render_weekly_html(focused)


def read_repository_html(storage: R2Storage, year: int, week: int, repository: str) -> str:
    """Read one of the eight flat per-repository weekly overview files."""
    if repository not in REPOSITORIES:
        raise ValueError("Unknown governed repository")
    key = f"reports/weekly/{year}-W{week:02d}-{repository}.html"
    try:
        body = storage.read_object(key, max_bytes=2 * 1024 * 1024, bucket=BUCKET).content.decode("utf-8")
    except FileNotFoundError:
        body = None
    try:
        _, report = read_latest_weekly_report(storage, year, week)
    except (FileNotFoundError, RuntimeError, ValueError):
        if body is not None:
            return body
        raise
    rows = report.get("repositories")
    row = next(
        (row for row in rows if isinstance(row, dict) and row.get("repository") == repository),
        None,
    ) if isinstance(rows, list) else None
    if row is not None and (body is None
                            or 'data-evidence-summary="1"' not in body
                            or 'data-autonomy-measurement="1"' not in body
                            or _report_observation_marker(report) not in body):
        return render_repository_html(report, row)
    if body is None:
        raise FileNotFoundError(key)
    return body


def _requires_human_review(record: dict[str, Any]) -> bool:
    """A failed check alone is an operational incident, not a human decision."""
    if record.get("human_hold") is True or record.get("final_state") == "REVIEW_REQUIRED":
        return True
    if record.get("failure_class") in {"repair_exhausted", "unsafe_repair", "manual_decision_required"}:
        return True
    if record.get("final_state") != "SERVICE_BLOCKED":
        return False
    attempts = record.get("repair_attempts")
    if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0:
        return True
    pr_number = record.get("pr_number")
    return (
        isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0
        and bool(record.get("proposed_solution")) and bool(record.get("repair_prompt"))
    )


def _recovered_failed_check(original: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Close a specific historical failure only on later exact-SHA verified recovery.

    An optional Codecov gap still makes the overall lifecycle UNKNOWN. It does
    not invalidate affirmative recovery of the original CI/security failure.
    """
    repository = str(original.get("repository") or "")
    if original.get("human_hold") is True or not _valid_record(candidate, repository):
        return False
    if candidate.get("pr_number") != original.get("pr_number"):
        return False
    try:
        earlier = dt.datetime.fromisoformat(str(original.get("completed_at") or original.get("started_at")).replace("Z", "+00:00"))
        later = dt.datetime.fromisoformat(str(candidate.get("completed_at") or candidate.get("started_at")).replace("Z", "+00:00"))
    except ValueError:
        return False
    if earlier.tzinfo is None or later.tzinfo is None or later <= earlier:
        return False
    if candidate.get("source_workflow_conclusion") != "success":
        return False
    if candidate.get("final_state") in {"SERVICE_BLOCKED", "REVIEW_REQUIRED"}:
        return False
    if candidate.get("human_hold") is True or candidate.get("dast_status") == "fail":
        return False
    if any(candidate.get(field) != "pass" for field in (
        "ci_gate", "socket_status", "codeql_status", "gitleaks_status",
        "trivy_status", "deployment_status",
    )):
        return False
    if candidate.get("deployment_verified") is not True or candidate.get("deployed_sha") != candidate.get("head_sha"):
        return False
    # Only checks whose affirmative result is actually represented in the
    # lifecycle record are eligible. A generic/unknown failure is never cleared.
    failed_check = str(original.get("failed_check") or "")
    return failed_check in {
        "ci_gate", "Trivy, Gitleaks and actionlint", "socket_status",
        "codeql_status", "gitleaks_status", "trivy_status",
    }


def build_review_objects(record: dict[str, Any], year: int, *, include_operational: bool = False) -> tuple[str, dict[str, bytes]] | None:
    """Build immutable evidence; only actionable findings become open reviews."""
    if not include_operational and not _requires_human_review(record):
        return None
    if record.get("final_state") not in {"REVIEW_REQUIRED", "SERVICE_BLOCKED"} and record.get("human_hold") is not True:
        return None
    repository = str(record.get("repository") or "")
    sha = str(record.get("head_sha") or "")
    pr_number = record.get("pr_number")
    failure = str(record.get("failure_class") or "unclassified")
    if repository not in REPOSITORIES or not SHA_RE.fullmatch(sha):
        return None
    stable = hashlib.sha256(f"{repository}:{pr_number or 0}:{sha}:{failure}".encode()).hexdigest()[:24]
    review_id = f"review-{stable}"
    repair_prompt = record.get("repair_prompt") if isinstance(record.get("repair_prompt"), str) else None
    proposed_solution = record.get("proposed_solution") if isinstance(record.get("proposed_solution"), str) else None
    review = {
        "schema_version": 1, "review_id": review_id, "source": repository,
        "severity": "critical" if record.get("final_state") == "SERVICE_BLOCKED" else "review_required",
        "category": failure, "title": str(record.get("failed_check") or f"{repository} requires a decision"),
        "summary": str(record.get("failure_class") or "A governed automation state requires human review."),
        "requires_action": True, "action_url": f"https://github.com/{record['repository_slug']}/pull/{pr_number}" if isinstance(record.get("repository_slug"), str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", record["repository_slug"]) and isinstance(pr_number, int) and pr_number > 0 else None,
        "pr_number": pr_number, "head_sha": sha, "created_at": record.get("completed_at") or record.get("started_at"),
        "status": "open", "accept_fix_enabled": False, "repair_dispatch_owner": "AIMS",
    }
    proposal = {"proposed_solution": proposed_solution, "repair_prompt": repair_prompt, "risk_impact": record.get("risk_impact"), "failed_check": record.get("failed_check")}
    lines = [f"# Review required: {repository} PR #{pr_number or 'unknown'}", "", f"- Review ID: `{review_id}`", f"- Head SHA: `{sha}`", f"- Failure class: `{failure}`", f"- Failed check: {record.get('failed_check') or 'Evidence did not identify a single failed check.'}", f"- Repair attempts: {record.get('repair_attempts', 0)}", f"- Human hold: {record.get('human_hold')}", f"- Repair dispatch owner: {review['repair_dispatch_owner']}", "", "## Proposed solution", proposed_solution or "No safe proposed solution is recorded; this review remains read-only.", "", "## Repair prompt", repair_prompt or "No repair prompt is recorded.", "", "## Risk / impact", record.get("risk_impact") or "No risk statement was supplied in the evidence.", "", "## Evidence", f"`ci-reports/{repository}/.../{sha}/lifecycle/.../evidence.json`", ""]
    return review_id, {
        "review.json": (json.dumps(review, indent=2, sort_keys=True) + "\n").encode(),
        "evidence.json": (json.dumps(record, indent=2, sort_keys=True) + "\n").encode(),
        "proposed-fix.json": (json.dumps(proposal, indent=2, sort_keys=True) + "\n").encode(),
        "review.md": "\n".join(lines).encode(),
    }


def collect_weekly_evidence(storage: R2Storage, year: int, week: int, *, incomplete_repositories: set[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Retain readable evidence while explicitly fencing incomplete inventories."""
    records: dict[str, list[dict[str, Any]]] = {name: [] for name in REPOSITORIES}
    for repository in REPOSITORIES:
        prefix = f"ci-reports/{repository}/{year}/{week:02d}/"
        cursor = None
        seen_cursors: set[str] = set()
        scanned = 0
        while True:
            page = storage.list_objects_page(prefix=prefix, bucket=BUCKET, limit=1000, cursor=cursor, delimiter=None, max_scan_keys=50_000)
            for obj in page.objects:
                scanned += 1
                if scanned > 50_000:
                    raise RuntimeError(f"Evidence object limit exceeded for {repository}")
                key = getattr(obj, "key", "")
                if not key.endswith("/lifecycle/") and "/lifecycle/" not in key:
                    continue
                if not key.endswith("/evidence.json"):
                    continue
                try:
                    object_path = key
                    payload = storage.read_object(object_path, max_bytes=WEEKLY_REPORT_MAX_BYTES, bucket=BUCKET).content
                    row = json.loads(payload)
                    if _valid_record(row, repository):
                        records[repository].append(row)
                        continue
                except (FileNotFoundError, RuntimeError, ValueError, TypeError, AttributeError):
                    pass
                if incomplete_repositories is not None:
                    incomplete_repositories.add(repository)
            cursor = page.next_cursor
            if not cursor:
                break
            if cursor in seen_cursors:
                raise RuntimeError(f"Evidence pagination repeated for {repository}")
            seen_cursors.add(cursor)
    return records


def _put_immutable(storage: R2Storage, key: str, body: bytes, content_type: str) -> bool:
    try:
        storage.client().put_object(Bucket=BUCKET, Key=key, Body=body, ContentType=content_type, IfNoneMatch="*")
        return True
    except Exception as exc:
        response = getattr(exc, "response", {})
        code = str(response.get("Error", {}).get("Code", "")) if isinstance(response, dict) else ""
        if code in {"PreconditionFailed", "412", "ConditionalRequestConflict"}:
            return False
        raise RuntimeError(f"R2 report write failed for {key}: {code or 'provider_error'}") from exc


def collect_council_references(storage: R2Storage, year: int, week: int) -> list[dict[str, Any]]:
    references: list[dict[str, Any]] = []
    for repository in REPOSITORIES:
        prefix = f"ci-reports/{repository}/{year}/{week:02d}/"
        cursor = None
        while True:
            page = storage.list_objects_page(prefix=prefix, bucket=BUCKET, limit=1000, cursor=cursor, delimiter=None, max_scan_keys=50_000)
            for obj in page.objects:
                key = getattr(obj, "key", "")
                if "/council/" not in key or not key.endswith("/evidence-manifest.json"):
                    continue
                try:
                    object_path = key
                    manifest = json.loads(storage.read_object(object_path, max_bytes=256 * 1024, bucket=BUCKET).content)
                except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError):
                    continue
                run_id = str(manifest.get("workflow_run_id") or "")
                sha = str(manifest.get("default_branch_sha") or "")
                reference = {"repository": repository, "head_sha": sha, "workflow_run_id": run_id, "status": manifest.get("status", "UNKNOWN"), "source_manifest_key": key}
                references.append(reference)
            cursor = page.next_cursor
            if not cursor:
                break
    return references


def _current_repository_heads(storage: R2Storage) -> dict[str, str]:
    """Read each governed default branch through the existing GitHub credential."""
    settings = getattr(storage, "settings", None)
    token = sage_github_read.token(settings)
    if not settings or not sage_github_read.configured(settings):
        return {}
    import httpx
    from app.core.governed_repositories import canonical_governed_repository_id
    from app.services.repository_refresh import github_sources

    try:
        sources = github_sources(settings)
    except ValueError:
        return {}
    from concurrent.futures import ThreadPoolExecutor

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    with httpx.Client(timeout=httpx.Timeout(5.0, connect=3.0), headers=headers, **sage_github_read.options(settings)) as raw_client:
        client = sage_github_read.wrap_sync(settings, raw_client)
        def lookup(repository: str) -> tuple[str, str | None]:
            slug = sources.get(canonical_governed_repository_id(repository) or "")
            if not slug or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
                return repository, None
            try:
                response = client.get(f"https://api.github.com/repos/{slug}/commits", params={"per_page": 1})
                payload = response.json() if response.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                return repository, None
            sha = str(payload[0].get("sha") or "") if isinstance(payload, list) and payload and isinstance(payload[0], dict) else ""
            return repository, sha if SHA_RE.fullmatch(sha) else None

        with ThreadPoolExecutor(max_workers=4) as pool:
            heads = {repository: sha for repository, sha in pool.map(lookup, REPOSITORIES) if sha}
    return heads


def _read_legacy_weekly_report(storage: R2Storage, year: int, week: int) -> tuple[str, dict[str, Any]]:
    """Read old nested reports for history only; never use them for the current report."""
    prefix = f"reports/weekly/{year}/{week:02d}"
    snapshots: list[str] = []
    cursor = None
    while True:
        page = storage.list_objects_page(prefix=f"{prefix}/snapshots/", bucket=BUCKET,
                                         limit=1000, cursor=cursor, delimiter="/", max_scan_keys=50_000)
        for candidate in page.prefixes:
            suffix = candidate.removeprefix(f"{prefix}/snapshots/").rstrip("/")
            if re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{16}", suffix):
                snapshots.append(candidate.rstrip("/"))
        cursor = page.next_cursor
        if not cursor:
            break
    report = None
    invalid = 0
    for snapshot in sorted(snapshots, reverse=True):
        try:
            marker = json.loads(storage.read_object(f"{snapshot}/manifest.json", max_bytes=32 * 1024, bucket=BUCKET).content)
            body = storage.read_object(f"{snapshot}/overview.json", max_bytes=2 * 1024 * 1024, bucket=BUCKET).content
            if marker.get("overview_sha256") != hashlib.sha256(body).hexdigest():
                raise ValueError("Legacy report digest mismatch")
            report = json.loads(body)
            key = f"{snapshot}/overview.json"
            break
        except (FileNotFoundError, ValueError, AttributeError):
            invalid += 1
    if report is None:
        key = f"{prefix}/overview.json"
        report = json.loads(storage.read_object(key, max_bytes=2 * 1024 * 1024, bucket=BUCKET).content)
        report["overall_status"] = "UNKNOWN"
        report["evidence_complete"] = False
        report["evidence_issue"] = "legacy_report_without_current_head_validation"
        report["repositories"] = [
            {**item, "status": "UNKNOWN", "evidence_issue": report["evidence_issue"]}
            for item in report.get("repositories", []) if isinstance(item, dict)
        ]
    elif invalid:
        report["overall_status"] = "UNKNOWN"
        report["evidence_complete"] = False
        report["evidence_issue"] = "newer_legacy_snapshot_unavailable"
        report["unavailable_snapshot_count"] = invalid
        report["repositories"] = [
            {**item, "status": "UNKNOWN", "evidence_issue": report["evidence_issue"]}
            for item in report.get("repositories", []) if isinstance(item, dict)
        ]
    if not isinstance(report, dict):
        raise ValueError("Legacy weekly report must be an object")
    return key, _with_autonomy_measurement(report)


def read_latest_weekly_report(storage: R2Storage, year: int, week: int) -> tuple[str, dict[str, Any]]:
    """Read the single current JSON report for an ISO week."""
    key = f"reports/weekly/{year}-W{week:02d}.json"
    try:
        raw = storage.read_object(key, max_bytes=WEEKLY_REPORT_MAX_BYTES, bucket=BUCKET).content
    except ValueError as exc:
        # R2 read_object reports either a HEAD size limit or an overflow limit.
        # Ordinary validation errors must continue to propagate unchanged.
        if not re.fullmatch(r"Object (?:is [0-9]+ bytes; max read size is|exceeds max read size of) [0-9]+ bytes", str(exc)):
            raise
        head = storage.head_object(key, bucket=BUCKET)
        size = head.size_bytes
        etag = head.etag
        if type(size) is not int or size <= WEEKLY_REPORT_MAX_BYTES or not etag:
            raise
        projection_key = key[:-5] + ".compact.json"
        projection = json.loads(storage.read_object(projection_key,
            max_bytes=WEEKLY_REPORT_MAX_BYTES, bucket=BUCKET).content)
        if not isinstance(projection, dict):
            raise ValueError("Invalid historical report projection")
        # The protected create-only migration hashes the full source and verifies
        # its readback. Here ETag and size bind the projection to its retained R2
        # object version; the SHA-256 is an audit field, not a reader-recomputed
        # digest. A live read intentionally does not download the oversized source.
        provenance = projection.get("historical_source")
        if (not isinstance(provenance, dict) or provenance.get("key") != key
                or provenance.get("etag") != etag or provenance.get("size") != size
                or not re.fullmatch(r"[0-9a-f]{64}", str(provenance.get("sha256", "")))
                or projection.get("period") != {"iso_year": year, "iso_week": week}
                or projection.get("report_id") != f"weekly-{year}-W{week:02d}"):
            raise ValueError("Historical report projection does not match its retained source")
        return key, _with_autonomy_measurement(_project_stored_weekly_details(projection))
    report = json.loads(raw)
    if not isinstance(report, dict):
        raise ValueError("Weekly report must be an object")
    return key, _with_autonomy_measurement(_project_stored_weekly_details(report))


def _report_observation_marker(report: dict[str, Any]) -> str:
    return f'data-generated-at="{html.escape(str(report.get("generated_at") or ""), quote=True)}"'


def read_weekly_html(storage: R2Storage, year: int, week: int) -> str:
    """Read the HTML paired with the current JSON, rebuilding it if a write was interrupted."""
    _, report = read_latest_weekly_report(storage, year, week)
    key = f"reports/weekly/{year}-W{week:02d}.html"
    try:
        body = storage.read_object(key, max_bytes=2 * 1024 * 1024, bucket=BUCKET).content.decode("utf-8")
    except (FileNotFoundError, RuntimeError, AttributeError, UnicodeDecodeError):
        return render_weekly_html(report)
    if ('data-evidence-summary="1"' in body and 'data-autonomy-measurement="1"' in body
            and _report_observation_marker(report) in body):
        return body
    return render_weekly_html(report)


def _generate_and_store_weekly_report(storage: R2Storage, year: int, week: int, *, preserve_evidence: bool = False) -> dict[str, Any]:
    if not (2000 <= year <= 9999 and 1 <= week <= 53):
        raise ValueError("ISO year/week is out of range")
    observation = dt.datetime.now(dt.timezone.utc)
    current_heads = _current_repository_heads(storage)
    incomplete_repositories: set[str] = set()
    records = collect_weekly_evidence(storage, year, week, incomplete_repositories=incomplete_repositories)
    report = build_weekly_overview(records, year, week, observation.isoformat().replace("+00:00", "Z"),
        current_heads=current_heads, incomplete_repositories=incomplete_repositories)
    ledger = report.get("maintenance_ledger")
    if isinstance(ledger, dict):
        from app.storage.d1 import D1MetadataStore
        settings = getattr(storage, "settings", None)
        approvals: dict[str, Any] = {"ok": False}
        if settings:
            source_ids = {f"{event['repository_slug']}#{event['pr_number']}"
                          for event in ledger["events"] if valid_event(event)}
            approvals = D1MetadataStore(settings).list_metadata_for_sources(
                lane="github_pr_risk_approvals", source_type="github_pr_risk_approval",
                source_ids=source_ids)
        items = approvals.get("items")
        complete = approvals.get("ok") is True and isinstance(items, list)
        ledger["intervention_collection"] = {"complete": complete,
            "reason": "durable_owner_receipts" if complete else "owner_receipt_inventory_unavailable_or_truncated"}
        if complete and isinstance(items, list):
            ledger["events"].extend(approval_intervention_events(ledger["events"], items))
        else:
            # Missing operator evidence cannot make the remaining known subset
            # an unconditional estate autonomy certification.
            ledger["covered_repositories"] = []
        report = _with_autonomy_measurement(report)
    council_references = collect_council_references(storage, year, week)
    # Preserve source evidence. The governed storage maintenance job owns
    # archive-before-removal retention, independently of report generation.
    report["council_evidence"] = [
        {key: value for key, value in item.items() if key != "source_manifest_key"}
        for item in council_references
    ]
    report["metrics"]["council_evidence_bundles"] = len(council_references)
    json_key = f"reports/weekly/{year}-W{week:02d}.json"
    repository_report_keys: dict[str, str] = {}
    for row in report["repositories"]:
        repository = str(row["repository"])
        key = f"reports/weekly/{year}-W{week:02d}-{repository}.html"
        row["report_key"] = key
        row["report_url"] = (
            f"/v1/system/lifecycle-reports/repository-html?year={year}&week={week}&repository={repository}"
        )
        row["report_created"] = True
        repository_report_keys[repository] = key
    # Build the bounded JSON before publishing any of the paired HTML objects.
    report = _compact_weekly_report(report)
    json_body = (json.dumps(report, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n").encode()
    if len(json_body) > WEEKLY_REPORT_MAX_BYTES:
        raise ValueError("Compact weekly report exceeds its reader bound")
    # Write the eight user-facing reports first; the compact JSON index is the commit marker.
    for row in report["repositories"]:
        body = render_repository_html(report, row).encode()
        storage.client().put_object(
            Bucket=BUCKET, Key=repository_report_keys[str(row["repository"])],
            Body=body, ContentType="text/html; charset=utf-8",
        )
    storage.client().put_object(Bucket=BUCKET, Key=json_key, Body=json_body, ContentType="application/json")
    review_ids: set[str] = set()
    open_review_count = 0
    all_records = [record for group in records.values() for record in group]
    for record in all_records:
        # Include legacy operational failures solely to record proven recovery.
        # Never recreate them as human-review items in R2.
        bundle = build_review_objects(record, year, include_operational=True)
        if not bundle:
            continue
        review_id, review_files = bundle
        if review_id in review_ids:
            continue
        review_ids.add(review_id)
        repository = record["repository"]
        pr_number = record.get("pr_number")
        started = str(record.get("completed_at") or record.get("started_at") or "")
        resolution = next((
            item for item in all_records
            if item.get("repository") == repository
            and item.get("pr_number") == pr_number
            and item is not record
            and str(item.get("completed_at") or item.get("started_at") or "") > started
            and (_state(item) == "GREEN" or _recovered_failed_check(record, item))
        ), None)
        if resolution:
            resolved_prefix = f"reports/review-required/resolved/{year}/{review_id}"
            source_evidence = review_files["evidence.json"]
            try:
                # Keep the operator's original Accept Fix/hold decision alongside
                # the later evidence that closed the review.
                decision = storage.read_object(
                    f"reports/review-required/open/{review_id}/decision.json",
                    max_bytes=32 * 1024,
                    bucket=BUCKET,
                ).content
            except Exception:
                decision = json.dumps(
                    {"schema_version": 1, "review_id": review_id, "decision": "resolved_by_owning_system_evidence", "source": "lifecycle_evidence", "recorded_at": resolution.get("completed_at") or resolution.get("started_at")},
                    indent=2,
                    sort_keys=True,
                ).encode()
            outcome = {"schema_version": 1, "review_id": review_id, "state": "resolved", "resolution_kind": "complete_green_evidence" if _state(resolution) == "GREEN" else "verified_failed_check_recovered", "resolution_head_sha": resolution.get("head_sha"), "merged": resolution.get("merged") is True, "deployment_verified": resolution.get("deployment_verified") is True, "resolved_at": resolution.get("completed_at") or resolution.get("started_at")}
            _put_immutable(storage, f"{resolved_prefix}/evidence.json", source_evidence, "application/json")
            _put_immutable(storage, f"{resolved_prefix}/decision.json", decision, "application/json")
            _put_immutable(storage, f"{resolved_prefix}/outcome.json", (json.dumps(outcome, indent=2, sort_keys=True) + "\n").encode(), "application/json")
            continue
        if not _requires_human_review(record):
            continue
        review_prefix = f"reports/review-required/open/{review_id}"
        for filename, body in review_files.items():
            _put_immutable(storage, f"{review_prefix}/{filename}", body, "text/markdown" if filename.endswith(".md") else "application/json")
        open_review_count += 1
    review_count = open_review_count
    return {
        "ok": True,
        "report": report,
        "r2_keys": [json_key],
        "repository_report_keys": repository_report_keys,
        "objects_written_or_preserved": 9,
        "deleted_evidence_objects": 0,
        "cleanup_complete": False,
        "retention_owner": "storage-housekeeping-weekly",
        "open_review_records": review_count,
    }


def generate_and_store_weekly_report(storage: R2Storage, year: int, week: int, *, preserve_evidence: bool = False) -> dict[str, Any]:
    """Serialise report builds so the weekly JSON/HTML pair cannot interleave in-process."""
    with _WEEKLY_REPORT_LOCK:
        return _generate_and_store_weekly_report(storage, year, week, preserve_evidence=preserve_evidence)


def list_open_reviews(storage: R2Storage, limit: int = 100) -> list[dict[str, Any]]:
    page = storage.list_objects_page(prefix="reports/review-required/open/", bucket=BUCKET, limit=1000, delimiter="/", max_scan_keys=20_000)
    if getattr(page, "next_cursor", None) or len(page.prefixes) > min(limit, 500):
        raise RuntimeError("Review inventory is incomplete; cannot report a verified queue")
    items: list[dict[str, Any]] = []
    for prefix in page.prefixes:
        review_path = f"{prefix.rstrip('/')}/review.json"
        try:
            payload = json.loads(storage.read_object(review_path, max_bytes=32 * 1024, bucket=BUCKET).content)
        except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("Review evidence inventory is incomplete") from exc
        if not isinstance(payload, dict) or payload.get("status") not in {"open", "resolved", "closed"}:
            raise RuntimeError("Stored review has an invalid lifecycle state")
        if payload.get("status") == "open":
            current_year = dt.datetime.now(dt.timezone.utc).isocalendar().year
            resolved = False
            for resolved_year in (current_year, current_year - 1, current_year - 2):
                try:
                    storage.read_object(f"reports/review-required/resolved/{resolved_year}/{payload.get('review_id')}/outcome.json", max_bytes=32 * 1024, bucket=BUCKET)
                    resolved = True
                    break
                except FileNotFoundError:
                    continue
                except (RuntimeError, ValueError) as exc:
                    raise RuntimeError("Review-resolution evidence could not be verified") from exc
            if resolved:
                continue
            try:
                proposal = json.loads(storage.read_object(f"{prefix.rstrip('/')}/proposed-fix.json", max_bytes=64 * 1024, bucket=BUCKET).content)
                payload["proposal"] = proposal
            except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError):
                payload["proposal"] = {}
            try:
                evidence = json.loads(storage.read_object(f"{prefix.rstrip('/')}/evidence.json", max_bytes=256 * 1024, bucket=BUCKET).content)
                # Legacy immutable SERVICE_BLOCKED bundles may have no PR, hold,
                # exhausted repair or proposed decision. They belong in the
                # operational history, not the human-decision queue.
                if _valid_record(evidence, str(payload.get("source") or "")) and not _requires_human_review(evidence):
                    continue
                payload["evidence"] = {key: evidence.get(key) for key in ("failed_check", "failure_class", "repair_attempts", "human_hold", "started_at", "completed_at", "source_workflow", "source_workflow_conclusion")}
            except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError):
                payload["evidence"] = {}
            try:
                decision = json.loads(storage.read_object(f"{prefix.rstrip('/')}/decision.json", max_bytes=32 * 1024, bucket=BUCKET).content)
                payload["decision_recorded"] = decision.get("decision") == "accept_fix"
            except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError):
                payload["decision_recorded"] = False
            try:
                outcome = json.loads(storage.read_object(f"{prefix.rstrip('/')}/outcome.json", max_bytes=32 * 1024, bucket=BUCKET).content)
                payload["dispatch_status"] = outcome.get("dispatch")
            except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError):
                payload["dispatch_status"] = "not_started"
            items.append(payload)
    return items


def _current_review_source_heads(storage: R2Storage, reviews: list[dict[str, Any]]) -> dict[tuple[str, int | None], str]:
    """Verify only reviewed source heads with bounded, authenticated GitHub reads.

    For pull requests, the PR's exact head is authoritative, not main.
    A failed or missing lookup never falls back to a cached R2 SHA.
    """
    settings = getattr(storage, "settings", None)
    token = sage_github_read.token(settings)
    if not settings or not sage_github_read.configured(settings):
        return {}
    import httpx
    from concurrent.futures import ThreadPoolExecutor
    from app.core.governed_repositories import canonical_governed_repository_id
    from app.services.repository_refresh import github_sources

    try:
        sources = github_sources(settings)
    except ValueError:
        return {}
    targets: dict[tuple[str, int | None], str] = {}
    for review in reviews[:100]:
        source = review.get("source")
        number = review.get("pr_number")
        if not isinstance(source, str) or source not in REPOSITORIES:
            continue
        if number is not None and (not isinstance(number, int) or isinstance(number, bool) or number <= 0):
            continue
        slug = sources.get(canonical_governed_repository_id(source) or "")
        if isinstance(slug, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
            targets[(source, number)] = slug
    # Bounded unique reads; extra reviews remain unverified rather than
    # exhausting GitHub quota or HIVE's request time budget.
    selected = list(targets.items())[:20]
    result: dict[tuple[str, int | None], str] = {}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    with httpx.Client(timeout=httpx.Timeout(4.0, connect=2.0), headers=headers, **sage_github_read.options(settings)) as raw_client:
        client = sage_github_read.wrap_sync(settings, raw_client)
        def lookup(item: tuple[tuple[str, int | None], str]) -> tuple[tuple[str, int | None], str | None]:
            key, slug = item
            number = key[1]
            path = f"https://api.github.com/repos/{slug}/pulls/{number}" if number is not None else f"https://api.github.com/repos/{slug}/commits"
            try:
                response = client.get(path, params=None if number is not None else {"per_page": 1})
                payload = response.json() if response.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                return key, None
            if number is None:
                sha = str(payload[0].get("sha") or "") if isinstance(payload, list) and payload and isinstance(payload[0], dict) else ""
            elif isinstance(payload, dict) and payload.get("state") == "open" and (
                (payload.get("base") or {}).get("repo") or {}).get("full_name") == slug:
                head_repo = ((payload.get("head") or {}).get("repo") or {}).get("full_name")
                if head_repo == slug:
                    sha = str((payload.get("head") or {}).get("sha") or "")
                else:
                    try:
                        response = client.get(f"https://api.github.com/repos/{slug}/commits", params={"per_page": 1})
                        commits = response.json() if response.status_code == 200 else None
                    except (httpx.HTTPError, ValueError):
                        return key, None
                    sha = str(commits[0].get("sha") or "") if isinstance(commits, list) and commits and isinstance(commits[0], dict) else ""
            else:
                sha = ""
            return key, sha if SHA_RE.fullmatch(sha) else None

        with ThreadPoolExecutor(max_workers=4) as pool:
            for key, sha in pool.map(lookup, selected):
                if sha:
                    result[key] = sha
    return result


def verified_open_review_snapshot(storage: R2Storage, limit: int = 100) -> dict[str, Any]:
    """Never pass a superseded or unverifiable review as a *current* human task.

    Unverified records remain in a separate diagnostic collection and R2 history.
    An empty R2 queue is not a claim that every current GitHub workflow is green.
    """
    reviews = list_open_reviews(storage, limit)
    sources = _current_review_source_heads(storage, reviews) if reviews else {}
    observed = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    current: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for item in reviews:
        source = item.get("source")
        number = item.get("pr_number")
        head = item.get("head_sha")
        observed_head = sources.get((source, number)) if isinstance(source, str) and (
            number is None or (isinstance(number, int) and not isinstance(number, bool) and number > 0)
        ) else None
        if isinstance(head, str) and SHA_RE.fullmatch(head) and head == observed_head:
            current.append({**item, "source_verification": "exact_head_match"})
        else:
            unverified.append({
                "review_id": item.get("review_id"), "source": source,
                "pr_number": number, "head_sha": head, "title": item.get("title"),
                "reason": "source_head_mismatch" if observed_head else "source_head_unavailable",
                "source_verification": "unknown",
            })
    return {
        "ok": True,
        "scope": "persisted_human_review_records",
        "observed_at": observed,
        "verification_status": "verified" if not unverified else "unknown",
        "count": len(current),
        "items": current,
        "unverified_count": len(unverified),
        "unverified_items": unverified,
    }


def list_weekly_reports(storage: R2Storage, limit: int = 12) -> list[dict[str, Any]]:
    """List compact report summaries from the flat JSON/HTML weekly pairs."""
    limit = max(1, min(int(limit), 52))
    cursor = None
    flat_periods: set[tuple[int, int]] = set()
    legacy_periods: set[tuple[int, int]] = set()
    summaries: list[dict[str, Any]] = []
    while True:
        page = storage.list_objects_page(prefix="reports/weekly/", bucket=BUCKET, limit=1000, cursor=cursor, delimiter="/", max_scan_keys=5000)
        for obj in page.objects:
            key = str(getattr(obj, "key", ""))
            match = re.fullmatch(r"reports/weekly/(\d{4})-W(\d{2})\.json", key)
            if match:
                flat_periods.add((int(match.group(1)), int(match.group(2))))
        for year_prefix in page.prefixes:
            year_match = re.fullmatch(r"reports/weekly/(\d{4})/", year_prefix)
            if not year_match:
                continue
            year_page = storage.list_objects_page(prefix=year_prefix, bucket=BUCKET, limit=1000, delimiter="/", max_scan_keys=5000)
            for week_prefix in year_page.prefixes:
                week_match = re.fullmatch(r"reports/weekly/(\d{4})/(\d{2})/", week_prefix)
                if week_match:
                    legacy_periods.add((int(week_match.group(1)), int(week_match.group(2))))
        cursor = page.next_cursor
        if not cursor:
            break
    for year, week in flat_periods | (legacy_periods - flat_periods):
        try:
            key, report = (
                read_latest_weekly_report(storage, year, week)
                if (year, week) in flat_periods
                else _read_legacy_weekly_report(storage, year, week)
            )
        except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(report.get("period"), dict):
            summary = {"report_id": report.get("report_id"), "period": report["period"], "overall_status": report.get("overall_status", "UNKNOWN"), "evidence_complete": report.get("evidence_complete") is True, "r2_key": key}
            if (year, week) in flat_periods:
                summary["html_r2_key"] = key[:-5] + ".html"
            summaries.append(summary)
    summaries.sort(key=lambda item: (int(item.get("period", {}).get("iso_year", 0)), int(item.get("period", {}).get("iso_week", 0))), reverse=True)
    return summaries[:limit]

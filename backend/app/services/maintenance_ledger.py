"""Versioned, deterministic maintenance measurement over immutable evidence events.

This module does not authorise a merge. Records come from the existing private
lifecycle evidence lane; unknown origin or release proof never becomes autonomy.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

POLICY = "eligible-created-cohort-v1"
SHA = re.compile(r"^[0-9a-f]{40}$")
PROVIDER_CAPTURE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
REPOSITORIES = ("AIMS", "AIMS-UI", "HIVE", "HIVE-UI", "IRS", "RAMS", "MAST", "jonathan-harris-website")


def timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except ValueError:
        return None


def event_digest(event: dict[str, Any]) -> str:
    body = {key: value for key, value in event.items() if key != "event_id"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def approval_intervention_events(events: Iterable[dict[str, Any]], approvals: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join real owner receipts to existing operations; approval is never a new task."""
    operations: dict[str, dict[str, Any]] = {}
    for event in events:
        if valid_event(event):
            identity = event["operation_id"]
            observed = timestamp(event["observed_at"])
            prior_observed = timestamp(operations[identity]["observed_at"]) if identity in operations else None
            if observed is not None and (prior_observed is None or observed > prior_observed):
                operations[identity] = event
    result = []
    for row in approvals:
        metadata = row.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("state") != "submitted" or metadata.get("github_review_verified") is not True:
            continue
        slug, number = metadata.get("repository"), metadata.get("pull_request")
        identity = f"github:{slug}:pr:{number}"
        source = operations.get(identity)
        submitted = timestamp(metadata.get("submitted_at"))
        source_observed = timestamp(source.get("observed_at")) if source else None
        if source is None or submitted is None or source_observed is None:
            continue
        if str(metadata.get("authenticated_actor") or "").casefold() != "jonathan-harris1975":
            continue
        risk = (metadata.get("review_detail") or {}).get("risk") or {}
        required = (risk.get("eligibility") == "required_owner" and risk.get("head_sha") == metadata.get("head_sha")
                    and risk.get("policy_version") == metadata.get("policy_version"))
        event = {**source, "source": {"type": "owner_decision_receipt", "audit_id": row.get("id")},
            "interventions": [*source["interventions"], {"kind": "required_owner_decision" if required else "operator_decision",
                "actor": metadata["authenticated_actor"], "created_at": metadata["submitted_at"],
                "decision": metadata.get("decision"), "head_sha": metadata.get("head_sha"),
                "receipt_id": metadata.get("review_id"), "evidence_url": metadata.get("review_url")}],
            "observed_at": max(source_observed, submitted).isoformat()}
        if not required:
            event["attribution"] = {"mode": "operator_assisted", "verified": True, "origin": "authenticated_owner_decision",
                                    "evidence_url": metadata.get("review_url")}
        event["event_id"] = event_digest(event)
        result.append(event)
    return result


def valid_event(event: Any) -> bool:
    if not isinstance(event, dict) or event.get("schema_version") != 1:
        return False
    repository = event.get("repository")
    slug = f"Jonathan-Harris1975/{repository}"
    number = event.get("pr_number")
    created, observed = timestamp(event.get("created_at")), timestamp(event.get("observed_at"))
    return (
        repository in REPOSITORIES and event.get("repository_slug") == slug
        and type(number) is int and number > 0
        and event.get("operation_id") == f"github:{slug}:pr:{number}"
        and event.get("event_id") == event_digest(event)
        and created is not None and observed is not None and created <= observed
        and bool(SHA.fullmatch(str(event.get("head_sha") or "")))
        and event.get("operation_type") in {"dependency_update", "repair", "unclassified"}
        and isinstance(event.get("classification"), dict)
        and event["classification"].get("eligibility") in {"eligible", "required_owner", "unknown"}
        and isinstance(event.get("attribution"), dict)
        and event["attribution"].get("mode") in {"autonomous", "operator_assisted", "required_owner", "unknown"}
        and isinstance(event.get("interventions"), list)
        and event.get("stage") in {"pending", "failed", "cancelled", "superseded", "merged", "verified", "unknown"}
    )


def _terminal_success(event: dict[str, Any]) -> bool:
    if event.get("stage") != "verified":
        return False
    checks = event.get("checks") or {}
    merge = event.get("merge") or {}
    deployment = event.get("deployment") or {}
    merge_sha = merge.get("sha")
    merged_at = timestamp(merge.get("merged_at"))
    verified_at = timestamp(deployment.get("verified_at"))
    observed_at = timestamp(event.get("observed_at"))
    if not (
        checks.get("verified") is True and checks.get("head_sha") == event["head_sha"]
        and merge.get("verified") is True and SHA.fullmatch(str(merge_sha or ""))
        and merge.get("reviewed_head_sha") == event["head_sha"]
        and merged_at is not None
        and merge.get("evidence_url")
    ):
        return False
    if deployment.get("status") == "not_applicable":
        return bool(deployment.get("reason") and deployment.get("policy_evidence"))
    return (
        deployment.get("status") == "verified" and deployment.get("revision") == merge_sha
        and deployment.get("runtime_verified") is True and bool(deployment.get("evidence_url"))
        and verified_at is not None and observed_at is not None
        and merged_at <= verified_at <= observed_at
    )


def _provider_captures(history: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve dispatch correlation only; never infer provider completion."""
    captures: dict[tuple[str, str, int, int], dict[str, Any]] = {}
    for record in history:
        origins = record.get("origins")
        if not isinstance(origins, list):
            continue
        for origin in origins:
            if not isinstance(origin, dict) or origin.get("verified") is not True:
                continue
            request_id = origin.get("provider_capture_request_id")
            head = origin.get("source_head_sha")
            run, attempt = origin.get("run_id"), origin.get("run_attempt")
            if (not isinstance(request_id, str) or not PROVIDER_CAPTURE_ID.fullmatch(request_id)
                    or not isinstance(head, str) or not SHA.fullmatch(head)
                    or origin.get("operation_id") != record["operation_id"]
                    or origin.get("repository_slug") != record["repository_slug"]
                    or origin.get("pr_number") != record["pr_number"]
                    or type(run) is not int or run < 1 or type(attempt) is not int or attempt < 1):
                continue
            captures[(request_id, head, run, attempt)] = {
                "request_id": request_id, "source_head_sha": head,
                "run_id": run, "run_attempt": attempt, "status": "accepted_only"}
    return [captures[key] for key in sorted(captures)]


def measure_operations(events: Iterable[dict[str, Any]], *, start: str, end: str,
                       observed_at: str, covered_repositories: Iterable[str] = (),
                       excluded_no_ops: int = 0) -> dict[str, Any]:
    """Count the fixed creation cohort, retaining pending/unknown in denominator."""
    beginning, ending, observation = timestamp(start), timestamp(end), timestamp(observed_at)
    if not beginning or not ending or not observation or beginning >= ending:
        raise ValueError("A bounded, timezone-aware reporting cohort is required")
    indexed: dict[str, dict[str, Any]] = {}
    invalid = duplicates = future = 0
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        if not valid_event(event):
            invalid += 1
            continue
        event_observation = timestamp(event["observed_at"])
        if event_observation is None or event_observation > observation:
            future += 1
            continue
        identity = event["event_id"]
        if identity in indexed:
            duplicates += 1
            continue
        indexed[identity] = event
        grouped[event["operation_id"]].append(event)
    counts = {key: 0 for key in ("all_operations", "eligible_operations", "autonomous_operations",
        "human_assisted_operations", "required_owner_operations", "failed_operations", "pending_operations",
        "unknown_operations", "unclassified_operations", "cancelled_operations", "superseded_operations",
        "carried_operations", "verified_terminal_operations")}
    coverage = set(covered_repositories).intersection(REPOSITORIES)
    rows: list[dict[str, Any]] = []
    per_repo: dict[str, dict[str, Any]] = {repo: {"collection_complete": repo in coverage,
        "all_operations": 0, "eligible_operations": 0, "autonomous_operations": 0,
        "unknown_operations": 0, "unclassified_operations": 0} for repo in REPOSITORIES}
    for identity, history in sorted(grouped.items()):
        history.sort(key=lambda item: (timestamp(item["observed_at"]), item["event_id"]))
        current = dict(history[-1])
        retained_receipt = None
        if current["stage"] in {"merged", "verified"} and (current.get("deployment") or {}).get("status") in {"awaiting_evidence", "unknown", None}:
            # A later main snapshot cannot erase the actual earlier release.
            # Retain only proof of this same reviewed head AND actual merge SHA.
            matches = [item for item in history if _terminal_success(item)
                and item["head_sha"] == current["head_sha"]
                and (item.get("merge") or {}).get("sha") == (current.get("merge") or {}).get("sha")]
            if matches:
                retained_receipt = matches[-1]
                current["deployment"] = retained_receipt["deployment"]
                current["checks"] = retained_receipt["checks"]
                current["stage"] = "verified"
                if current["classification"].get("eligibility") == "unknown":
                    current["classification"] = retained_receipt["classification"]
                if current["attribution"].get("mode") == "unknown":
                    current["attribution"] = retained_receipt["attribution"]
        created_dates = {item["created_at"] for item in history}
        classification = current["classification"]
        eligible = classification["eligibility"]
        # A classification is usable only with a revision-bound local policy receipt.
        if (current["operation_type"] == "unclassified" or len(created_dates) != 1
                or not classification.get("policy_version") or not classification.get("evidence_url")
                or classification.get("head_sha") != current["head_sha"]):
            eligible = "unknown"
        created = timestamp(current["created_at"])
        if created is None:
            invalid += 1
            continue
        in_cohort = beginning <= created < ending
        if not in_cohort:
            counts["carried_operations"] += 1
            continue
        counts["all_operations"] += 1
        repo_counts = per_repo[current["repository"]]
        repo_counts["all_operations"] += 1
        intervention_history = list({json.dumps(item, sort_keys=True, separators=(",", ":")): item
            for record in history for item in record["interventions"]
            if isinstance(item, dict) and item.get("kind") != "read_only_monitoring"}.values())
        assisted = any(item.get("kind") != "required_owner_decision" for item in intervention_history)
        attributable = current["attribution"]
        success = _terminal_success(current)
        if success:
            counts["verified_terminal_operations"] += 1
        if eligible == "required_owner" and classification.get("reason"):
            outcome = "required_owner"
            counts["required_owner_operations"] += 1
        elif eligible == "unknown":
            outcome = "unclassified"
            counts["unclassified_operations"] += 1
            repo_counts["unclassified_operations"] += 1
        else:
            counts["eligible_operations"] += 1
            repo_counts["eligible_operations"] += 1
            if success and (assisted or attributable["mode"] == "operator_assisted"):
                outcome = "human_assisted"
            elif (success and attributable["mode"] == "autonomous" and not intervention_history
                  and attributable.get("verified") is True and attributable.get("evidence_url")
                  and attributable.get("origin") == "unattended_automation"):
                outcome = "autonomous"
            elif current["stage"] in {"failed", "cancelled", "superseded"}:
                outcome = current["stage"]
            elif current["stage"] in {"pending", "merged"} and not success:
                outcome = "pending"
            else:
                outcome = "unknown"
            counts[f"{outcome}_operations"] += 1
            if outcome in {"autonomous", "unknown"}:
                repo_counts[f"{outcome}_operations"] += 1
        rows.append({"operation_id": identity, "repository": current["repository"],
            "pr_number": current["pr_number"], "created_at": current["created_at"],
            "outcome": outcome, "stage": current["stage"], "event_count": len(history),
            "latest_event_id": current["event_id"], "head_sha": current["head_sha"],
            "retained_release_event_id": retained_receipt["event_id"] if retained_receipt else None,
            "merge": current.get("merge"), "deployment": current.get("deployment"),
            "classification_history": [item["classification"] for item in history],
            "provider_captures": _provider_captures(history),
            "interventions": intervention_history, "reason": current.get("reason")})
    denominator = counts["eligible_operations"]
    percent = counts["autonomous_operations"] / denominator * 100 if denominator else None
    complete = len(coverage) == len(REPOSITORIES) and not invalid and not future and not counts["unclassified_operations"]
    return {"schema_version": 1, "metric_policy": POLICY, "status": "verified" if complete and denominator else "unverified",
        "cohort": {"basis": "operation_created_at", "start_inclusive": start, "end_exclusive": end},
        "observed_at": observed_at, **counts,
        "unresolved_operations": counts["pending_operations"] + counts["unknown_operations"],
        "excluded_no_op_operations": excluded_no_ops, "excluded_duplicate_events": duplicates,
        "invalid_events": invalid, "future_events": future, "autonomy_percent": percent,
        "all_work_autonomy_percent": counts["autonomous_operations"] / counts["all_operations"] * 100 if counts["all_operations"] else None,
        "target_percent": 95, "target_met": bool(complete and percent is not None and percent >= 95),
        "governed_repositories": len(REPOSITORIES), "repositories": per_repo, "operations": rows,
        "reason": "complete_attributable_cohort" if complete and denominator else "incomplete_collection_classification_or_empty_cohort"}

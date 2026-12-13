"""Read-only, exact-revision review details and approval outcome projections."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

SHA = re.compile(r"^[0-9a-f]{40}$")


def _time(value: Any) -> datetime | None:
    try:
        result = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except ValueError:
        return None


def snapshot_id(repository: str, number: int, head: str, base: str, policy: str | None) -> str:
    return hashlib.sha256(json.dumps([repository, number, head, base, policy], separators=(",", ":")).encode()).hexdigest()


def admission_detail(rows: list[dict[str, Any]], repository: str, number: int, head: str, base: str) -> dict[str, Any]:
    matches = [row for row in rows if row.get("name") == "Trusted autonomy admission"
               and row.get("head_sha") == head and row.get("app", {}).get("slug") == "github-actions"
               and row.get("external_id") == f"trusted-autonomy-admission:{number}:{head}"]
    check = max(matches, key=lambda row: int(row.get("id") or 0), default={})
    markers = re.findall(r"<!-- maintenance-classification-v1:([A-Za-z0-9+/=]+) -->", str(check.get("output", {}).get("summary") or ""))
    if len(markers) == 1:
        try:
            evidence = json.loads(base64.b64decode(markers[0], validate=True))
        except (ValueError, TypeError):
            evidence = None
        if (isinstance(evidence, dict) and evidence.get("repository_slug") == repository
                and evidence.get("pr_number") == number and evidence.get("head_sha") == head
                and evidence.get("base_sha") == base and evidence.get("policy_version")
                and evidence.get("eligibility") in {"eligible", "required_owner"}):
            return {"status": "current", **evidence, "evidence_url": check.get("html_url") or check.get("details_url"),
                    "admission_state": check.get("conclusion"), "check_id": check.get("id"),
                    "check_completed_at": check.get("completed_at")}
    return {"status": "unavailable", "risk": "unknown", "policy_version": None,
            "reason": "Exact-head/base repository-local classification receipt is unavailable.",
            "evidence_url": check.get("html_url") or check.get("details_url")}


async def collect_review_detail(repository: str, number: int, pr: dict[str, Any],
                                read: Callable[[str], Awaitable[Any]]) -> dict[str, Any]:
    head, base = str(pr.get("head", {}).get("sha") or ""), str(pr.get("base", {}).get("sha") or "")
    if not SHA.fullmatch(head) or not SHA.fullmatch(base):
        raise ValueError("Immutable review head/base is unavailable")
    prefix = f"/repos/{repository}"
    files: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    for target, path in ((files, f"/pulls/{number}/files"), (reviews, f"/pulls/{number}/reviews")):
        for page in range(1, 11):
            rows = await read(f"{prefix}{path}?per_page=100&page={page}")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError("Review evidence pagination is incomplete")
            target.extend(rows)
            if len(rows) < 100:
                break
        else:
            raise ValueError("Review evidence exceeds the bounded collection limit")
    total = None
    for page in range(1, 11):
        payload = await read(f"{prefix}/commits/{head}/check-runs?filter=latest&per_page=100&page={page}")
        if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
            raise ValueError("Exact-head checks unavailable")
        if total is not None and total != payload.get("total_count"):
            raise ValueError("Check inventory changed")
        total = payload.get("total_count")
        checks.extend(payload["check_runs"])
        if type(total) is not int or len(checks) > total:
            raise ValueError("Invalid exact-head check inventory")
        if len(checks) == total:
            break
    else:
        raise ValueError("Check inventory exceeds bounded limit")
    statuses = await read(f"{prefix}/commits/{head}/status")
    if (not isinstance(statuses, dict) or not isinstance(statuses.get("statuses"), list)
            or statuses.get("total_count") != len(statuses["statuses"])):
        raise ValueError("Exact-head commit statuses unavailable")
    policy = admission_detail(checks, repository, number, head, base)
    paths = [{"path": str(row.get("filename") or ""), "status": row.get("status"),
              "additions": row.get("additions"), "deletions": row.get("deletions"),
              "url": row.get("blob_url")} for row in files]
    now = datetime.now(timezone.utc).isoformat()
    blocked = []
    if policy["status"] != "current":
        blocked.append(policy["reason"])
    if pr.get("state") != "open" or pr.get("draft"):
        blocked.append("The pull request is closed or draft.")
    if pr.get("base", {}).get("ref") != "main":
        blocked.append("The pull request must target main.")
    latest_reviews: dict[str, dict[str, Any]] = {}
    for row in sorted(reviews, key=lambda item: str(item.get("submitted_at") or "")):
        actor = (row.get("user") or {}).get("login")
        if actor and row.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest_reviews[actor] = row
    return {"schema_version": 1, "repository": repository, "number": number, "head_sha": head, "base_sha": base,
        "title": str(pr.get("title") or "")[:300], "url": pr.get("html_url"),
        "author": (pr.get("user") or {}).get("login"), "observed_at": now,
        "snapshot_id": snapshot_id(repository, number, head, base, policy.get("policy_version")),
        "snapshot_expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
        "risk": policy, "changed_paths": paths,
        "change_summary": f"{len(paths)} changed paths at the displayed head and base.",
        "checks": [{"name": row.get("name"), "head_sha": row.get("head_sha"), "status": row.get("status"),
                    "conclusion": row.get("conclusion"), "app": row.get("app", {}).get("slug"), "url": row.get("html_url")}
                   for row in checks],
        "statuses": [{"name": row.get("context"), "state": row.get("state"), "url": row.get("target_url"),
                      "actor": row.get("creator", {}).get("login")} for row in statuses["statuses"]],
        "check_requirements": {"status": "unavailable", "observed_check_scope": "all_reported",
            "reason": "Reported exact-head checks are shown; the complete native branch/ruleset requirement inventory is not independently verified here."},
        "reviews": [{"actor": actor, "state": row.get("state"), "head_sha": row.get("commit_id"),
                     "submitted_at": row.get("submitted_at"), "url": row.get("html_url"),
                     "findings": str(row.get("body") or "")[:2000]} for actor, row in latest_reviews.items()],
        "independent_review_requirements": {"status": "unavailable", "reason": "Repository protections remain authoritative; unresolved review threads are enforced by native merge."},
        "deployment_impact": {"status": "unavailable", "reason": "No revision-bound deployment-impact receipt has been supplied by the repository."},
        "rollback": {"status": "unavailable", "reason": "No revision-bound rollback or forward-repair receipt has been supplied by the repository."},
        "eligible_for_decision": not blocked, "blocked_reasons": blocked, "evidence_state": "current" if not blocked else "incomplete"}


def decision_projection(metadata: dict[str, Any], pr: dict[str, Any] | None, *, now: datetime | None = None,
                        latest_owner_decision: dict[str, Any] | None = None, policy_version: str | None = None,
                        owner_decision_at_merge: dict[str, Any] | None = None,
                        policy_verified_at_merge: bool = False) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    submitted = _time(metadata.get("submitted_at"))
    expires = submitted + timedelta(days=7) if submitted else None
    state = "unknown"
    if metadata.get("state") == "superseded_before_submission":
        state = "superseded"
    if metadata.get("github_review_verified") is True and metadata.get("state") == "submitted":
        state = "approved" if metadata.get("decision") == "approve" else "rejected"
        if submitted is None or expires is None or now < submitted:
            state = "unknown"
        elif now > expires:
            state = "expired"
        elif not pr:
            state = "unknown"
        elif pr.get("head", {}).get("sha") != metadata.get("head_sha"):
            state = "superseded"
        elif metadata.get("policy_version") and policy_version != metadata["policy_version"]:
            state = "superseded" if policy_version else "unknown"
        elif latest_owner_decision is None:
            state = "unknown"
        elif latest_owner_decision.get("id") != metadata.get("review_id"):
            state = "superseded"
        elif (latest_owner_decision.get("decision_kind") == "review"
              and latest_owner_decision.get("state") != ("APPROVED" if metadata.get("decision") == "approve" else "CHANGES_REQUESTED")):
            state = "superseded"
    merge_state = "unknown"
    merge_sha = None
    if pr:
        if pr.get("merged") is True:
            merge_state, merge_sha = "merged", pr.get("merge_commit_sha")
        elif pr.get("state") == "closed":
            merge_state = "closed_without_merge"
        elif pr.get("auto_merge"):
            merge_state = "queued"
        elif pr.get("mergeable_state") in {"blocked", "dirty", "behind"}:
            merge_state = "blocked"
        else:
            merge_state = "not_requested"
    merged_at = _time(pr.get("merged_at")) if pr else None
    historical = bool(metadata.get("github_review_verified") is True and metadata.get("state") == "submitted"
                      and metadata.get("policy_version") and policy_verified_at_merge
                      and submitted and expires and merged_at and submitted <= merged_at <= expires
                      and pr and pr.get("head", {}).get("sha") == metadata.get("head_sha")
                      and owner_decision_at_merge and owner_decision_at_merge.get("id") == metadata.get("review_id")
                      and (owner_decision_at_merge.get("decision_kind") == "owner_approval_comment" or owner_decision_at_merge.get("state") == "APPROVED")
                      and metadata.get("decision") == "approve")
    return {"schema_version": 1, "observed_at": now.isoformat(), "decision": {"state": state,
        "recorded_decision": metadata.get("decision"), "currently_valid": state == "approved",
        "head_sha": metadata.get("head_sha"), "expires_at": expires.isoformat() if expires else None,
        "receipt_url": metadata.get("review_url"), "verified_at_merge": historical},
        "merge": {"state": merge_state, "sha": merge_sha, "merged_at": pr.get("merged_at") if pr else None,
                  "actor": (pr.get("merged_by") or {}).get("login") if pr else None},
        "deployment": {"state": "awaiting_evidence", "revision": None},
        "evidence": {"state": "current" if pr and latest_owner_decision else "incomplete"}}

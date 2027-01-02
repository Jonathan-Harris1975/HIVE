#!/usr/bin/env python3
"""Enable GitHub native auto-merge only for trusted, exact-head admissions.

This runs from the trusted default-branch workflow. It reads PR metadata only,
never checks out or executes PR code, and disables an existing request when a
current admission or hold condition no longer authorizes merging.
"""
from __future__ import annotations

import ast
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from native_merge_receipt import retain_direct_receipt

API = "https://api.github.com"
TOKEN = os.environ.get("NATIVE_MERGE_TOKEN", "")
REPO = os.environ.get("REPO", "")
DEFAULT_BRANCH = os.environ.get("DEFAULT_BRANCH", "main")
ADMISSION_CHECK = "Trusted autonomy admission"
DEFERRED_RETRY_DELAYS = (3, 12, 30)
MAX_DEFERRED_PRS = 5
DEFERRED_RETRY_BUDGET = 90
BLOCKING_LABELS = {
    "autonomy:human-hold",
    "autonomy:risk-approval-required",
    "autonomy:council-freeze",
    "autonomy:superseded",
    "autonomy:obsolete",
    "do-not-merge",
    "do not merge",
    "hold",
    "needs-manual-review",
    "needs-human-review",
}


def request(method: str, path: str, data: dict[str, Any] | None = None) -> Any:
    url = path if path.startswith("http") else f"{API}{path}"
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else None
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"GitHub API HTTP {exc.code}: {message[:500]}") from exc


def graphql(query: str, variables: dict[str, Any]) -> Any:
    result = request("POST", "https://api.github.com/graphql", {"query": query, "variables": variables})
    if result.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {result['errors']}")
    return result.get("data", {})


def pages(path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, 11):
        batch = request("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}") or []
        items.extend(batch)
        if len(batch) < 100:
            return items
    raise RuntimeError("Open PR listing exceeded the 1,000-item safety limit")


def admission_check(number: int, sha: str) -> tuple[bool, bool]:
    """Return whether exact-head trusted admission has a successful commit status."""
    sha = str(sha).lower()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return False, False
    statuses = request("GET", f"/repos/{REPO}/commits/{sha}/statuses?per_page=100") or []
    exact = [
        status for status in statuses
        if status.get("context") == ADMISSION_CHECK
        and status.get("target_url") == f"https://github.com/{REPO}/pull/{number}"
        and (status.get("creator") or {}).get("login") == "github-actions[bot]"
    ]
    exact.sort(key=lambda status: status.get("created_at") or "", reverse=True)
    if not exact:
        return False, False
    # The status endpoint returns the latest status per context; fail closed
    # unless GitHub Actions reports success for this exact PR and commit.
    return exact[0].get("state") == "success", True


def merge_request(pr_node_id: str) -> dict[str, Any] | None:
    result = graphql(
        "query($id: ID!) { node(id: $id) { ... on PullRequest { autoMergeRequest { enabledAt mergeMethod } } } }",
        {"id": pr_node_id},
    )
    node = result.get("node") or {}
    return node.get("autoMergeRequest")


def merge_method() -> str:
    settings = request("GET", f"/repos/{REPO}")
    for setting, method in (
        ("allow_squash_merge", "SQUASH"),
        ("allow_merge_commit", "MERGE"),
        ("allow_rebase_merge", "REBASE"),
    ):
        if settings.get(setting):
            return method
    # The installation token may not expose these repository settings. Prefer
    # the controller's first choice; GitHub still rejects the mutation if
    # squash merging is disabled for this repository.
    return "SQUASH"


def required_admission_rule_active() -> bool:
    branch = urllib.parse.quote(DEFAULT_BRANCH, safe="")
    rules = request("GET", f"/repos/{REPO}/rules/branches/{branch}?per_page=100")
    return (
        isinstance(rules, list)
        and len(rules) < 100
        and any(rule.get("type") == "pull_request" for rule in rules)
        and any(
            rule.get("type") == "required_status_checks" and any(
                check.get("context") == ADMISSION_CHECK and check.get("integration_id") == 15368
                for check in rule.get("parameters", {}).get("required_status_checks", [])
            )
            for rule in rules
        )
    )


def merge_refusal(exc: RuntimeError) -> str | None:
    """Recognize only GitHub's exact native enablement race/clean responses."""
    errors = getattr(exc, "errors", None)
    if errors is None and str(exc).startswith("GitHub GraphQL error: "):
        # Older copies wrap the GraphQL envelope in RuntimeError.
        try:
            errors = ast.literal_eval(str(exc).split(": ", 1)[1])
        except (ValueError, SyntaxError):
            return None
    for state in ("unstable", "clean"):
        reason = f"pull request is in {state} status"
        valid_messages = {reason, f"pull request {reason}"}
        if isinstance(errors, list) and len(errors) == 1:
            error = errors[0]
            if (
                isinstance(error, dict)
                and error.get("type", "UNPROCESSABLE") == "UNPROCESSABLE"
                and error.get("path", ["enablePullRequestAutoMerge"]) == ["enablePullRequestAutoMerge"]
                and str(error.get("message", "")).strip().rstrip(".").casefold() in valid_messages
            ):
                return state
        prefix = "GitHub API HTTP 422: "
        if str(exc).startswith(prefix) and str(exc)[len(prefix):].strip().rstrip(".").casefold() in valid_messages:
            return state
    return None


def protected_clean_merge(number: int, sha: str, method: str) -> str:
    # An already-clean PR cannot have native auto-merge armed. Re-read the
    # PR and the protection; do not use the earlier snapshot to merge.
    path = f"/repos/{REPO}/pulls/{number}"
    fresh = request("GET", path)
    labels = {label["name"] for label in fresh.get("labels", [])}
    if (
        fresh.get("state") != "open"
        or fresh.get("draft")
        or fresh.get("base", {}).get("ref") != DEFAULT_BRANCH
        or (fresh.get("head") or {}).get("sha") != sha
        or fresh.get("mergeable") is not True
        or fresh.get("mergeable_state") != "clean"
        or "autonomy:admitted" not in labels
        or bool(labels & BLOCKING_LABELS)
        or not admission_check(number, sha)[0]
        or not required_admission_rule_active()
    ):
        return "deferred"
    # The repository-scoped Actions token goes through the ordinary protected
    # GitHub merge endpoint; never use a caller/owner token, or admin bypass.
    receipt = request("PUT", path + "/merge", {"sha": sha, "merge_method": method.lower()})
    if not isinstance(receipt, dict) or receipt.get("merged") is not True:
        raise RuntimeError(f"GitHub declined protected merge for PR #{number}")
    retain_direct_receipt(fresh, receipt, method, REPO)
    return "merged"


def enable(pr_node_id: str, number: int, sha: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Native merge requires the exact admitted head SHA")
    method = merge_method()
    try:
        result = graphql(
            "mutation($id: ID!, $sha: GitObjectID!, $method: PullRequestMergeMethod!) { "
            "enablePullRequestAutoMerge(input: {pullRequestId: $id, expectedHeadOid: $sha, mergeMethod: $method}) "
            "{ pullRequest { number } } }",
            {"id": pr_node_id, "sha": sha, "method": method},
        )
    except RuntimeError as exc:
        refusal = merge_refusal(exc)
        if refusal == "unstable":
            return "deferred"
        if refusal == "clean":
            return protected_clean_merge(number, sha, method)
        raise
    response = (result or {}).get("enablePullRequestAutoMerge") or {}
    if (response.get("pullRequest") or {}).get("number") != number:
        raise RuntimeError("GitHub did not confirm native auto-merge enablement for this PR")
    return "armed"


def disable(pr_node_id: str) -> None:
    graphql(
        "mutation($id: ID!) { disablePullRequestAutoMerge(input: {pullRequestId: $id}) { pullRequest { number } } }",
        {"id": pr_node_id},
    )


def reconcile(pr_summary: dict[str, Any], *, retry_head: str | None = None) -> str | None:
    """Return the exact admitted head only when GitHub explicitly deferred."""
    number = int(pr_summary["number"])
    labels = {label["name"] for label in pr_summary.get("labels", [])}
    node_id = str(pr_summary.get("node_id") or "")
    if not node_id:
        return None
    active_request = merge_request(node_id)

    # Ignore PRs outside the trusted admission system, including a user's
    # unrelated native auto-merge request.
    if "autonomy:admitted" not in labels and active_request is None:
        return None

    pr = request("GET", f"/repos/{REPO}/pulls/{number}")
    if pr.get("state") != "open":
        # A PR may merge after the open-PR listing but before this detail read.
        # Its native auto-merge request is no longer actionable.
        print(f"Skipping auto-merge reconciliation for closed PR #{number}.")
        return None
    current_labels = {label["name"] for label in pr.get("labels", [])}
    sha = str((pr.get("head") or {}).get("sha") or "")
    # Follow-up reads stay pinned to the admitted head in this run. Never
    # cancel or replace an already-active native request during this retry.
    if retry_head is not None and (sha != retry_head or active_request is not None):
        return None
    exact_admission, _has_admission_evidence = admission_check(number, sha) if sha else (False, False)
    if retry_head is not None and not exact_admission:
        return None
    blocked = bool(current_labels.intersection(BLOCKING_LABELS))
    eligible_except_mergeability = (
        pr.get("state") == "open"
        and not pr.get("draft")
        and pr.get("base", {}).get("ref") == DEFAULT_BRANCH
        and "autonomy:admitted" in current_labels
        and not blocked
        and exact_admission
    )
    if eligible_except_mergeability and pr.get("mergeable") is None:
        # GitHub computes mergeability asynchronously. Preserve active requests
        # until the result is known instead of flapping them during that window.
        return sha if active_request is None and exact_admission else None
    eligible = eligible_except_mergeability and pr.get("mergeable") is True

    if eligible:
        if active_request is None:
            if retry_head is not None and not required_admission_rule_active():
                return None
            outcome = enable(node_id, number, sha)
            if outcome == "armed":
                print(f"Enabled GitHub native auto-merge for admitted PR #{number} at {sha}.")
            elif outcome == "merged":
                print(f"GitHub confirmed protected merge for admitted PR #{number} at {sha}.")
            elif outcome == "deferred":
                print(f"Deferred native auto-merge for admitted PR #{number}; awaiting GitHub reconciliation.")
                return sha if exact_admission else None
        return None

    # Only cancel requests associated with an autonomy admission label or
    # exact-head admission evidence. This leaves unrelated user requests alone.
    if active_request is not None and "autonomy:admitted" in current_labels:
        # The required check blocks unadmitted PRs; only cancel requests explicitly owned by this controller.
        disable(node_id)
        print(f"Disabled GitHub native auto-merge for admitted PR #{number}; admission or hold conditions no longer pass.")
    return None


def retry_deferred(deferred: list[tuple[dict[str, Any], str]]) -> None:
    # Only a known no-write deferral (including a null mergeability read)
    # reaches this queue. HTTP failures, unconfirmed writes, and policy
    # changes are never retried as transient acceptance.
    deadline = time.monotonic() + DEFERRED_RETRY_BUDGET
    for delay in DEFERRED_RETRY_DELAYS:
        if not deferred or time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        pending = []
        for pr, sha in deferred:
            if time.monotonic() >= deadline:
                pending.append((pr, sha))
                continue
            if reconcile(pr, retry_head=sha) == sha:
                pending.append((pr, sha))
        deferred = pending
    for pr, sha in deferred:
        print(f"Native auto-merge still deferred for PR #{pr['number']} at {sha}; another trusted event is required.")


def main() -> int:
    if not REPO or not TOKEN:
        raise RuntimeError("REPO and NATIVE_MERGE_TOKEN are required")
    prs = pages(f"/repos/{REPO}/pulls?state=open")
    deferred = []
    for pr in prs:
        sha = reconcile(pr)
        if sha is not None and len(deferred) < MAX_DEFERRED_PRS:
            deferred.append((pr, sha))
        elif sha is not None:
            print(f"Native auto-merge retry queue is full for PR #{pr['number']} at {sha}; another trusted event is required.")
    retry_deferred(deferred)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

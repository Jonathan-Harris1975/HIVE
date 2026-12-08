#!/usr/bin/env python3
"""Restore missing required gate evidence for the current main commit.

Trusted default-branch code only. A failed or pending CI run is evidence and is
never retried here; this repairs only GitHub's suppressed merge push events.
"""
import json
import os
import urllib.parse
import urllib.request

REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
REQUIRED_WORKFLOWS = (
    ("CI", "ci.yml"),
    ("CodeQL", "codeql.yml"),
    ("Security and repository quality", "security.yml"),
    ("Item 6 hardening", "item6-hardening.yml"),
)


def api(method, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", "Bearer " + TOKEN)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def recover():
    if not REPO or not TOKEN:
        raise RuntimeError("GITHUB_REPOSITORY and GITHUB_TOKEN are required")
    sha = api("GET", f"/repos/{REPO}/git/ref/heads/main")["object"]["sha"]
    recorded = set()
    for event in ("push", "workflow_dispatch"):
        query = urllib.parse.urlencode({"head_sha": sha, "event": event, "per_page": 100})
        runs = api("GET", f"/repos/{REPO}/actions/runs?{query}")
        if runs["total_count"] > len(runs["workflow_runs"]):
            # Never infer an absent gate from a partial run listing.
            print(f"Main {sha}: {event} workflow listing incomplete; no dispatch")
            return False
        recorded.update(run["name"] for run in runs["workflow_runs"])
    missing = [(name, workflow) for name, workflow in REQUIRED_WORKFLOWS if name not in recorded]
    if not missing:
        print(f"Main {sha}: every required exact-commit workflow is recorded; no dispatch")
        return False
    # A race can move main during the read. A dispatched run checks out the new
    # main and is assessed against its own exact SHA, never the previous one.
    for name, workflow in missing:
        api("POST", f"/repos/{REPO}/actions/workflows/{workflow}/dispatches", {"ref": "main"})
        print(f"Dispatched {name} for unevaluated main {sha}; release remains pending")
    return True


if __name__ == "__main__":
    recover()

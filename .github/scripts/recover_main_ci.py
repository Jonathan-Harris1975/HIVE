#!/usr/bin/env python3
"""Recover only absent native main checks after a protected Actions-token merge.

Existing failed, cancelled and pending runs are never retried. Successful CI may
be re-emitted once under a separate claim when its native deployment consumer is
absent. The caller serialises jobs across existing trusted workflows and retains
the attempt receipt even on failure. A dispatch acceptance is not CI or deployment
success; every downstream workflow remains responsible for its actual source SHA.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from datetime import datetime, timezone

REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
COMMON = ("codeql.yml", "security.yml", "item6-hardening.yml")
REQUIRED_WORKFLOWS = {
    "Jonathan-Harris1975/AIMS": ("ci.yml", *COMMON),
    "Jonathan-Harris1975/AIMS-UI": ("ci.yml", *COMMON),
    "Jonathan-Harris1975/HIVE": ("ci.yml", *COMMON),
    "Jonathan-Harris1975/HIVE-UI": ("ci.yml", *COMMON),
    "Jonathan-Harris1975/IRS": ("ci.yml", *COMMON),
    "Jonathan-Harris1975/MAST": ("ci.yml", "codeql.yml", "security.yml"),
    "Jonathan-Harris1975/RAMS": ("ci.yml", *COMMON),
    "Jonathan-Harris1975/jonathan-harris-website": (
        "production-readiness.yml", *COMMON, "ebook-subsystem-ci.yml",
    ),
}
DOWNSTREAM_WORKFLOWS = {
    "Jonathan-Harris1975/AIMS": "koyeb-deployment-watch.yml",
    "Jonathan-Harris1975/AIMS-UI": "deployed-integration.yml",
    "Jonathan-Harris1975/HIVE": "koyeb-deployment-watch.yml",
    "Jonathan-Harris1975/HIVE-UI": "deployed-integration.yml",
    "Jonathan-Harris1975/MAST": "koyeb-deployment-watch.yml",
    "Jonathan-Harris1975/RAMS": "koyeb-deployment-watch.yml",
    "Jonathan-Harris1975/jonathan-harris-website": "deployed-integration.yml",
}
TRUSTED_RECOVERY_JOBS = {
    ".github/workflows/trusted-automation.yml": "recover_main_ci",
    ".github/workflows/exact-main-evidence-reconciler.yml": "reconcile",
}
TRUSTED_EVENTS = {
    "issue_comment", "pull_request_target", "workflow_run", "schedule", "workflow_dispatch",
}
JOB_NAME = "Recover missing exact-main gate evidence"
RECEIPT_FILE = "main-ci-recovery.json"
SHA_RE = re.compile(r"^[a-f0-9]{40}$")


class RecoveryHold(RuntimeError):
    """The available evidence does not authorise another dispatch."""


def api(method, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request("https://api.github.com" + path, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Authorization", "Bearer " + TOKEN)
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise RecoveryHold("GitHub response exceeds the bounded evidence limit")
        return json.loads(raw) if raw else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download_receipt(artifact_id):
    """Read one small JSON member; never forward GitHub credentials to storage."""
    request = urllib.request.Request(f"https://api.github.com/repos/{REPO}/actions/artifacts/{artifact_id}/zip")
    request.add_header("Authorization", "Bearer " + TOKEN)
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        response = urllib.request.build_opener(NoRedirect).open(request, timeout=20)
    except urllib.error.HTTPError as exc:
        if exc.code != 302:
            raise RecoveryHold("Prior attempt artifact could not be read") from None
        location = exc.headers.get("Location", "")
        parsed = urllib.parse.urlparse(location)
        hostname = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not hostname.endswith((".blob.core.windows.net", ".actions.githubusercontent.com", ".githubusercontent.com"))):
            raise RecoveryHold("Unexpected artifact storage location") from None
        response = urllib.request.urlopen(location, timeout=20)
    with response:
        raw = response.read(131_073)
    if len(raw) > 131_072:
        raise RecoveryHold("Prior attempt artifact is oversized")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if archive.namelist() != [RECEIPT_FILE] or archive.getinfo(RECEIPT_FILE).file_size > 65_536:
                raise RecoveryHold("Prior attempt artifact has an unexpected shape")
            return json.loads(archive.read(RECEIPT_FILE))
    except (ValueError, KeyError, zipfile.BadZipFile):
        raise RecoveryHold("Prior attempt receipt is malformed") from None


def complete_rows(payload, key):
    if not isinstance(payload, dict):
        raise RecoveryHold("GitHub inventory is unavailable")
    total, rows = payload.get("total_count"), payload.get(key)
    if (type(total) is not int or total < 0 or not isinstance(rows, list)
            or total != len(rows) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows)):
        raise RecoveryHold("GitHub inventory is partial or malformed; no absence may be inferred")
    return rows


def current_main():
    value = api("GET", f"/repos/{REPO}/git/ref/heads/main")
    sha = (value.get("object") or {}).get("sha") if isinstance(value, dict) else None
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise RecoveryHold("Current main revision is unavailable")
    return sha


def recorded_runs(workflow, sha, *, downstream=False):
    query = urllib.parse.urlencode({"branch": "main", "head_sha": sha, "per_page": 100})
    rows = complete_rows(api("GET", f"/repos/{REPO}/actions/workflows/{workflow}/runs?{query}"), "workflow_runs")
    trusted = []
    for run in rows:
        if run.get("head_sha") != sha or run.get("head_branch") != "main":
            raise RecoveryHold("Workflow inventory contains another revision or branch")
        if run.get("event") not in (("workflow_run", "workflow_dispatch") if downstream else ("push", "workflow_dispatch")):
            continue
        if (type(run.get("id")) is not int or run["id"] <= 0
                or not isinstance(run.get("path"), str)
                or run["path"].split("@", 1)[0] != f".github/workflows/{workflow}"
                or not isinstance(run.get("head_repository"), dict)
                or run["head_repository"].get("full_name") != REPO
                or not isinstance(run.get("status"), str)):
            raise RecoveryHold("Exact-main workflow provenance is incomplete")
        trusted.append(run)
    return trusted


def claim_name(sha, kind):
    if kind not in ("main_checks", "deployment_chain"):
        raise RecoveryHold("Unknown recovery claim kind")
    return ("main-ci-recovery-" if kind == "main_checks" else "main-release-recovery-") + sha


def validate_claim(artifact, sha, workflows, kind, *, current=False):
    provenance = artifact.get("workflow_run") or {} if isinstance(artifact, dict) else {}
    if (not isinstance(artifact, dict) or artifact.get("name") != claim_name(sha, kind)
            or artifact.get("expired") is not False or type(artifact.get("id")) is not int
            or not isinstance(provenance, dict) or type(provenance.get("id")) is not int
            or not isinstance(provenance.get("head_branch"), str) or not provenance.get("repository_id")
            or provenance.get("repository_id") != provenance.get("head_repository_id")):
        raise RecoveryHold("Prior recovery artifact has untrusted or missing provenance")
    run_id = provenance["id"]
    run = api("GET", f"/repos/{REPO}/actions/runs/{run_id}")
    path = run.get("path") if isinstance(run, dict) else None
    path = path.split("@", 1)[0] if isinstance(path, str) else ""
    job_id = TRUSTED_RECOVERY_JOBS.get(path)
    if (not job_id or run.get("id") != run_id or run.get("head_branch") != provenance["head_branch"]
            or run.get("event") not in TRUSTED_EVENTS
            or (run.get("event") == "workflow_dispatch" and run.get("head_branch") != "main")
            or not isinstance(run.get("head_repository"), dict)
            or run["head_repository"].get("full_name") != REPO
            or not SHA_RE.fullmatch(str(run.get("head_sha", "")))):
        raise RecoveryHold("Prior recovery receipt was not produced by trusted main automation")
    if not current:
        jobs = complete_rows(api("GET", f"/repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100"), "jobs")
        matched = [job for job in jobs if job.get("name") == JOB_NAME]
        if len(matched) != 1 or not any(
            step.get("name") == "Claim exact-main recovery attempt" and step.get("conclusion") == "success"
            for step in matched[0].get("steps", []) if isinstance(step, dict)
        ):
            raise RecoveryHold("Prior recovery receipt has no completed trusted claim step")
    receipt = download_receipt(artifact["id"])
    requests = receipt.get("requested_workflows") if isinstance(receipt, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("repository") != REPO or receipt.get("observed_main_sha") != sha
            or receipt.get("recovery_job") != job_id or receipt.get("stage") != "planned"
            or receipt.get("kind") != kind
            or receipt.get("workflow_ref") != f"{REPO}/{path}@refs/heads/main"
            or str(receipt.get("workflow_run_id")) != str(run_id)
            or str(receipt.get("workflow_run_attempt")) != str(run.get("run_attempt"))
            or not isinstance(requests, list) or not requests or any(not isinstance(item, str) for item in requests)
            or len(set(requests)) != len(requests) or any(item not in workflows for item in requests)
            or (kind == "deployment_chain" and (REPO not in DOWNSTREAM_WORKFLOWS or requests != [workflows[0]]))
            or receipt.get("attempts") != [] or receipt.get("release_verified") is not False):
        raise RecoveryHold("Prior recovery receipt has missing or incompatible exact-revision claims")
    return receipt


def prior_attempt(sha, workflows, kind):
    query = urllib.parse.urlencode({"name": claim_name(sha, kind), "per_page": 100})
    artifacts = complete_rows(api("GET", f"/repos/{REPO}/actions/artifacts?{query}"), "artifacts")
    for artifact in artifacts:
        validate_claim(artifact, sha, workflows, kind)
    return bool(artifacts)


def write_receipt(receipt):
    destination = Path(os.environ.get("MAIN_CI_RECOVERY_RECEIPT_PATH", RECEIPT_FILE))
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)


def recovery_context():
    workflows = REQUIRED_WORKFLOWS.get(REPO)
    if not workflows or not TOKEN:
        raise RecoveryHold("A governed repository and its existing Actions token are required")
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    path = workflow_ref.removeprefix(REPO + "/").removesuffix("@refs/heads/main")
    if (workflow_ref != f"{REPO}/{path}@refs/heads/main" or path not in TRUSTED_RECOVERY_JOBS
            or os.environ.get("GITHUB_JOB") != TRUSTED_RECOVERY_JOBS[path]
            or not os.environ.get("GITHUB_RUN_ID", "").isdigit()
            or not os.environ.get("GITHUB_RUN_ATTEMPT", "").isdigit()):
        raise RecoveryHold("Recovery must run in its trusted default-branch job")
    return workflows


def missing_downstream(sha, inventory):
    workflow = DOWNSTREAM_WORKFLOWS.get(REPO)
    if not workflow:
        return False
    latest = [max(rows, key=lambda row: row["id"]) for rows in inventory.values()]
    if any(row.get("status") != "completed" or row.get("conclusion") != "success" for row in latest):
        return False
    downstream = recorded_runs(workflow, sha, downstream=True)
    if downstream:
        if not all(row.get("status") == "completed" and row.get("conclusion") == "skipped"
                   and row.get("event") == "workflow_run" for row in downstream):
            return False
        # This controller has no passive direct verification allowlist.
        # Preserve the existing hold; do not re-emit CI on skipped-only evidence.
        print(f"Main {sha}: skipped-only downstream evidence missing; automatic recovery held")
        return False
    # Give the native workflow_run consumer time to appear. Existing schedules
    # reconcile later; no polling loop or fresh schedule is introduced.
    for row in latest:
        try:
            timestamp = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            raise RecoveryHold("Native CI completion time is unavailable") from None
        if timestamp.tzinfo is None:
            raise RecoveryHold("Native CI completion time is unqualified")
        if (datetime.now(timezone.utc) - timestamp).total_seconds() < 180:
            return False
    return True


def recover():
    """Plan only. The workflow must retain this claim before dispatch_claimed."""
    workflows = recovery_context()
    sha = current_main()
    inventory = {workflow: recorded_runs(workflow, sha) for workflow in workflows}
    missing = [workflow for workflow, rows in inventory.items() if not rows]
    kind = "main_checks"
    if not missing:
        if not missing_downstream(sha, inventory):
            print(f"Main {sha}: existing CI/outcome evidence is retained; no dispatch or retry")
            return False
        # One separately claimed re-emission preserves the existing successful-CI
        # deployment path when its workflow_run event was lost. Never dispatch a
        # deployment or provider operation independently of that CI chain.
        kind, missing = "deployment_chain", [workflows[0]]
    if prior_attempt(sha, workflows, kind):
        raise RecoveryHold("A trusted exact-main attempt receipt exists; reconcile its outcome before any retry")
    if current_main() != sha:
        print(f"Observed main {sha} was superseded before dispatch; no request sent")
        return False
    receipt = {"schema_version": 1, "repository": REPO, "observed_main_sha": sha,
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID"),
        "workflow_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "workflow_ref": os.environ.get("GITHUB_WORKFLOW_REF"), "recovery_job": os.environ.get("GITHUB_JOB"),
        "requested_workflows": missing, "attempts": [], "release_verified": False, "stage": "planned", "kind": kind}
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"sha={sha}\nreceipt_name={claim_name(sha, kind)}\n")
    write_receipt(receipt)
    return True


def dispatch_claimed():
    """Dispatch only after the exact claim is durably readable from Actions."""
    workflows = recovery_context()
    receipt = json.loads(Path(os.environ.get("MAIN_CI_RECOVERY_RECEIPT_PATH", RECEIPT_FILE)).read_text(encoding="utf-8"))
    sha = receipt.get("observed_main_sha") if isinstance(receipt, dict) else None
    artifact_id = os.environ.get("MAIN_CI_CLAIM_ARTIFACT_ID", "")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or not artifact_id.isdigit() or int(artifact_id) <= 0:
        raise RecoveryHold("A retained exact-main claim is required before dispatch")
    artifact = api("GET", f"/repos/{REPO}/actions/artifacts/{artifact_id}")
    kind = receipt.get("kind")
    claim = validate_claim(artifact, sha, workflows, kind, current=True)
    if (claim != receipt or claim["workflow_run_id"] != os.environ.get("GITHUB_RUN_ID")
            or claim["workflow_run_attempt"] != os.environ.get("GITHUB_RUN_ATTEMPT")):
        raise RecoveryHold("The retained claim does not belong to this exact recovery attempt")
    receipt["stage"] = "dispatching"
    write_receipt(receipt)
    dispatched = False
    for workflow in receipt["requested_workflows"]:
        if current_main() != sha:
            receipt["superseded_before_remaining_dispatches"] = True
            write_receipt(receipt)
            break
        # A natural push may have arrived since the complete initial inventory.
        if kind == "deployment_chain":
            inventory = {name: recorded_runs(name, sha) for name in workflows}
            if any(not rows for rows in inventory.values()) or not missing_downstream(sha, inventory):
                break
        elif recorded_runs(workflow, sha):
            continue
        attempt = {"workflow": workflow, "ref": "main", "state": "acceptance_unknown"}
        receipt["attempts"].append(attempt)
        write_receipt(receipt)
        try:
            api("POST", f"/repos/{REPO}/actions/workflows/{workflow}/dispatches", {"ref": "main"})
        except Exception:
            write_receipt(receipt)
            raise RecoveryHold("Dispatch acceptance is unknown; no automatic retry was attempted") from None
        attempt["state"] = "accepted_not_verified"
        write_receipt(receipt)
        dispatched = True
        print(f"Requested {workflow} on main observed at {sha}; exact run and release remain unverified")
    receipt["stage"] = "finished"
    write_receipt(receipt)
    return dispatched


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--dispatch-claimed", action="store_true")
    arguments = parser.parse_args()
    try:
        recover() if arguments.plan else dispatch_claimed()
    except (RecoveryHold, urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
        message = str(exc) if isinstance(exc, RecoveryHold) else "Recovery evidence could not be verified"
        print(f"::error::{message}")
        raise SystemExit(1) from None

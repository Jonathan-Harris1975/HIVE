#!/usr/bin/env python3
"""Read-only operation observations for the existing private lifecycle lane.

Only repository-local admission output may classify risk. GitHub authorship,
labels and workflow_dispatch alone never establish unattended execution.
"""
from __future__ import annotations

import copy
import hashlib
import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from native_merge_receipt import verify_receipt

PREFIX = "<!-- maintenance-classification-v1:"
SHA = re.compile(r"^[0-9a-f]{40}$")
INVENTORY_PAGE_SIZE = 20
INVENTORY_MAX_PAGES = 20  # Keep the existing maximum of 400 PRs.


PROVIDER_CAPTURE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
PROVIDER_CAPTURE_PREFIX = "<!-- maintenance-provider-capture-v1:"


def capture_provider_request_id(response):
    """Read only Kilo's bounded acknowledgement UUID; never a terminal result."""
    try:
        raw = response.read(16385)
        if not isinstance(raw, bytes) or len(raw) > 16384:
            return None
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or envelope.get("success") is not True:
            return None
        data = envelope.get("data")
        value = data.get("requestId") if isinstance(data, dict) else None
        return value if isinstance(value, str) and PROVIDER_CAPTURE_ID.fullmatch(value) else None
    except Exception:
        # A read error after HTTP acceptance must not create a retry opportunity.
        return None


def provider_capture_marker(request_id):
    """The opaque capture receipt does not identify the account or repaired head."""
    if isinstance(request_id, str) and PROVIDER_CAPTURE_ID.fullmatch(request_id):
        return "\n" + PROVIDER_CAPTURE_PREFIX + request_id + " -->"
    return ""


def repair_origin_receipt(pr, kind):
    """Capture the existing dispatch's actual trusted job context before contact.

    The consumer independently verifies the run. This receipt proves a dispatch
    origin, never provider completion, merge authority or an autonomous outcome.
    """
    slug = os.environ.get("GITHUB_REPOSITORY", "")
    run_id, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not run_id.isdigit() or not attempt.isdigit() or not isinstance(pr, dict):
        return ""
    event = {}
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path:
        try:
            path = Path(event_path)
            if path.stat().st_size <= 1_000_000:
                event = json.loads(path.read_text())
        except (OSError, ValueError):
            event = {}
    comment = event.get("comment") or event.get("review") or {}
    source_run = event.get("workflow_run") or {}
    value = {"schema_version": 1, "operation_id": f"github:{slug}:pr:{pr.get('number')}",
        "repository_slug": slug, "pr_number": pr.get("number"),
        "source_head_sha": (pr.get("head") or {}).get("sha"), "target_branch": (pr.get("head") or {}).get("ref"),
        "base_sha": (pr.get("base") or {}).get("sha"), "kind": kind,
        "run_id": int(run_id), "run_attempt": int(attempt), "event": os.environ.get("GITHUB_EVENT_NAME"),
        "actor": os.environ.get("GITHUB_ACTOR"), "triggering_actor": os.environ.get("GITHUB_TRIGGERING_ACTOR"),
        "interactive_actor": (comment.get("user") or {}).get("login"),
        "source_run_id": source_run.get("id"), "source_run_event": source_run.get("event"),
        "recorded_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    return "<!-- maintenance-origin-v1:" + base64.b64encode(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).decode() + " -->"


def collect_operation_attribution(pr, read, event):
    """Verify real dispatch origins and explicit interventions, without bot inference."""
    comments = []
    for page in range(1, 6):
        rows = read(f"/issues/{pr['number']}/comments?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("operation_comment_inventory_unavailable")
        comments.extend(rows)
        if len(rows) < 100:
            break
    else:
        raise ValueError("operation_comment_inventory_incomplete")
    origins = []
    for comment in comments:
        body = str(comment.get("body") or "")
        actor = (comment.get("user") or {}).get("login")
        if actor == event["repository_slug"].split("/", 1)[0] and body.strip() in {
            f"/risk-approve {event['head_sha']}", f"/risk-approve-and-merge {event['head_sha']}"}:
            required = event["classification"].get("eligibility") == "required_owner"
            event["interventions"].append({"kind": "required_owner_decision" if required else "operator_approval",
                "actor": actor, "created_at": comment.get("created_at"), "evidence_url": comment.get("html_url"),
                "receipt_id": comment.get("id")})
        if actor != "github-actions[bot]":
            continue
        markers = re.findall(r"<!-- maintenance-origin-v1:([A-Za-z0-9+/=]+) -->", body)
        if len(markers) != 1:
            continue
        try:
            origin = json.loads(base64.b64decode(markers[0], validate=True))
        except (ValueError, TypeError):
            continue
        if (not isinstance(origin, dict) or origin.get("operation_id") != event["operation_id"]
                or origin.get("repository_slug") != event["repository_slug"] or origin.get("pr_number") != pr["number"]
                or origin.get("target_branch") != pr.get("head", {}).get("ref")
                or not SHA.fullmatch(str(origin.get("source_head_sha") or ""))
                or type(origin.get("run_id")) is not int or type(origin.get("run_attempt")) is not int):
            continue
        run = read(f"/actions/runs/{origin['run_id']}/attempts/{origin['run_attempt']}")
        if (not isinstance(run, dict) or run.get("id") != origin["run_id"]
                or run.get("run_attempt") != origin["run_attempt"]
                or run.get("head_repository", {}).get("full_name") != event["repository_slug"]
                or str(run.get("path", "")).split("@", 1)[0] != ".github/workflows/pr-issue-repair.yml"
                or run.get("event") != origin.get("event")):
            continue
        observed_actor = (run.get("triggering_actor") or {}).get("login")
        if observed_actor != origin.get("triggering_actor"):
            continue
        # An accepted request UUID is correlation evidence only, not provider completion.
        origin.pop("provider_capture_request_id", None)
        captures = re.findall(re.escape(PROVIDER_CAPTURE_PREFIX) + r"([0-9a-f-]+) -->", body)
        if ("dispatch-state: accepted" in body.replace("\\n", "\n").splitlines()
                and len(captures) == 1 and PROVIDER_CAPTURE_ID.fullmatch(captures[0])):
            origin["provider_capture_request_id"] = captures[0]
        origin["verified"] = True
        origin["evidence_url"] = run.get("html_url")
        origin["reservation_url"] = comment.get("html_url")
        origin["mode"] = "unattended_automation" if run.get("event") == "schedule" and origin["run_attempt"] == 1 else "unknown"
        if run.get("event") in {"issue_comment", "pull_request_review", "pull_request_review_comment"} and origin.get("interactive_actor") == event["repository_slug"].split("/", 1)[0]:
            origin["mode"] = "operator_assisted"
            event["interventions"].append({"kind": "operator_repair_request", "actor": origin["interactive_actor"],
                "created_at": origin.get("recorded_at"), "evidence_url": comment.get("html_url"), "run_id": origin["run_id"]})
        origins.append(origin)
    event["origins"] = origins
    if origins:
        event["operation_type"] = "repair"
    if any(item.get("kind") != "required_owner_decision" for item in event["interventions"]):
        event["attribution"] = {"mode": "operator_assisted", "verified": True,
            "origin": "explicit_operator_action", "evidence_url": event["interventions"][0].get("evidence_url")}
    elif origins:
        # A scheduled dispatcher proves origin. The original task's provider
        # result and intervening changes still need a complete receipt chain.
        event["attribution"] = {"mode": "unknown", "verified": False,
            "origin": origins[0]["mode"], "origin_verified": True, "evidence_url": origins[0].get("evidence_url"),
            "reason": "provider_result_and_complete_intervention_chain_required"}
    native_attribution = verify_receipt(pr, event, read, comments)
    if native_attribution is not None:
        event["attribution"] = native_attribution
    event["event_id"] = digest({key: value for key, value in event.items() if key != "event_id"})


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def classification_from_checks(checks, slug, number, sha):
    expected = f"trusted-autonomy-admission:{number}:{sha}"
    candidates = [row for row in checks if isinstance(row, dict) and row.get("name") == "Trusted autonomy admission"
                  and row.get("external_id") == expected and row.get("head_sha") == sha
                  and row.get("app", {}).get("slug") == "github-actions"]
    latest = max(candidates, key=lambda row: int(row.get("id") or 0), default=None)
    if latest:
        summary = str((latest.get("output") or {}).get("summary") or "")
        matches = re.findall(re.escape(PREFIX) + r"([A-Za-z0-9+/=]+) -->", summary)
        if len(matches) == 1:
            import base64
            try:
                evidence = json.loads(base64.b64decode(matches[0], validate=True))
            except (ValueError, TypeError):
                evidence = None
            if (isinstance(evidence, dict) and evidence.get("repository_slug") == slug
                    and evidence.get("pr_number") == number and evidence.get("head_sha") == sha
                    and evidence.get("eligibility") in {"eligible", "required_owner"}
                    and evidence.get("policy_version") and evidence.get("base_sha")):
                return {**evidence, "admission_state": latest.get("conclusion"),
                        "evidence_url": latest.get("html_url") or latest.get("details_url")}
    return {"eligibility": "unknown", "risk": "unknown", "head_sha": sha,
            "policy_version": None, "reason": "repository_local_classification_receipt_unavailable", "evidence_url": None}


def operation_event(pr, checks, record, *, observed_at, source):
    slug = record["repository_slug"]
    number = pr.get("number")
    head = pr.get("head") or {}
    sha = head.get("sha")
    if (type(number) is not int or not SHA.fullmatch(str(sha or ""))
            or (pr.get("base", {}).get("repo") or {}).get("full_name") != slug
            or not pr.get("created_at")):
        raise ValueError("Incomplete canonical pull request identity")
    classification = classification_from_checks(checks, slug, number, sha)
    if classification.get("base_sha") != pr.get("base", {}).get("sha"):
        classification = {"eligibility": "unknown", "risk": "unknown", "head_sha": sha,
            "policy_version": None, "reason": "repository_local_classification_base_changed", "evidence_url": None}
    merged = pr.get("merged") is True
    merge_sha = pr.get("merge_commit_sha") if merged else None
    exact_release = (merged and record.get("head_sha") == merge_sha and record.get("deployment_verified") is True
                     and record.get("deployed_sha") == merge_sha and record.get("deployment_status") == "pass")
    check_pass = [item for item in checks if item.get("name") == "ci-gate" and item.get("head_sha") == sha
                  and item.get("app", {}).get("slug") == "github-actions"]
    ci = max(check_pass, key=lambda item: int(item.get("id") or 0), default={})
    url = f"https://github.com/{slug}/pull/{number}"
    event = {
        "schema_version": 1, "operation_id": f"github:{slug}:pr:{number}",
        "repository": record["repository"], "repository_slug": slug, "pr_number": number,
        "created_at": pr["created_at"], "observed_at": observed_at,
        "operation_type": classification.get("operation_type", "unclassified"),
        "head_sha": sha, "base_sha": (pr.get("base") or {}).get("sha"),
        "source": source, "classification": classification,
        "attribution": {"mode": "unknown", "verified": False,
                        "reason": "complete_trigger_and_intervention_history_unavailable"},
        "interventions": [],
        "checks": {"verified": ci.get("conclusion") == "success" and ci.get("status") == "completed"
                   and classification.get("admission_state") == "success", "head_sha": sha, "evidence_url": ci.get("html_url")},
        "merge": {"verified": merged and bool(SHA.fullmatch(str(merge_sha or ""))),
                  "sha": merge_sha, "reviewed_head_sha": sha, "merged_at": pr.get("merged_at"),
                  "actor": (pr.get("merged_by") or {}).get("login"), "evidence_url": url},
        "deployment": {"status": "verified" if exact_release else "awaiting_evidence", "revision": merge_sha if exact_release else None,
                       "runtime_verified": exact_release, "verified_at": record.get("completed_at") if exact_release else None,
                       "evidence_url": source.get("evidence_url") if exact_release else None},
        "stage": "verified" if exact_release else "merged" if merged else "cancelled" if pr.get("state") == "closed" else "pending",
        "reason": "attribution_not_inferred_from_actor_or_workflow_name",
    }
    event["event_id"] = digest(event)
    return event


def collect_check_history(read, sha):
    """Keep exact-PR receipts even when another PR shares the same head.

    GitHub's latest filter can collapse check names across distinct PRs.
    Observe a bounded, stable history and fail closed on truncation.
    """
    rows = []
    seen = set()
    total = None
    page_size = 20
    for page in range(1, 21):
        result = read(f"/commits/{sha}/check-runs?filter=all&per_page={page_size}&page={page}")
        batch = result.get("check_runs") if isinstance(result, dict) else None
        count = result.get("total_count") if isinstance(result, dict) else None
        if (type(count) is not int or count < 0 or count > 400
                or not isinstance(batch, list) or len(batch) > page_size
                or (total is not None and count != total)):
            raise ValueError("incomplete_maintenance_checks")
        total = count
        for row in batch:
            ident = row.get("id") if isinstance(row, dict) else None
            if type(ident) is not int or ident in seen:
                raise ValueError("incomplete_maintenance_checks")
            seen.add(ident)
            rows.append(row)
        if len(rows) == total:
            return rows
        if len(rows) > total or len(batch) < page_size:
            raise ValueError("incomplete_maintenance_checks")
    raise ValueError("incomplete_maintenance_checks")


def collect_maintenance_operations(record, read=None):
    """Bounded updated-PR inventory; partial inventory is explicitly incomplete."""
    now = datetime.now(timezone.utc)
    observed = now.isoformat().replace("+00:00", "Z")
    beginning = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    record["schema_version"] = 2
    record["maintenance_events"] = []
    record["maintenance_collection"] = {"complete": False, "observed_at": observed,
        "cohort_start": beginning.isoformat().replace("+00:00", "Z"), "reason": "github_access_unavailable"}
    slug = record.get("repository_slug")
    if slug != f"Jonathan-Harris1975/{record['repository']}":
        return
    source = {"run_id": os.environ.get("GITHUB_RUN_ID"), "attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
              "event": os.environ.get("GITHUB_EVENT_NAME"), "actor": record.get("trigger_actor"),
              "evidence_url": f"https://github.com/{slug}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"}
    if read is None:
        credential = os.environ.get("GH_TOKEN", "")
        if not credential:
            return
        deadline = time.monotonic() + 90
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *_args):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        def read(path):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("maintenance_read_budget_exhausted")
            request = urllib.request.Request(f"https://api.github.com/repos/{slug}" + path,
                headers={"Authorization": f"Bearer {credential}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"})
            with opener.open(request, timeout=min(10, remaining)) as response:
                body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ValueError("maintenance_payload_limit")
            return json.loads(body)
    stage = "inventory"
    try:
        complete = False
        seen = set()
        for page in range(1, INVENTORY_MAX_PAGES + 1):
            # PR bodies and metadata can make 100-row responses exceed the
            # existing 2 MB transport bound before any PR is observed.
            stage = "inventory"
            rows = read(f"/pulls?state=all&sort=updated&direction=desc&per_page={INVENTORY_PAGE_SIZE}&page={page}")
            if not isinstance(rows, list):
                raise ValueError("maintenance_inventory_unavailable")
            for row in rows:
                updated = datetime.fromisoformat(str(row.get("updated_at") or "").replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    raise ValueError("undated_maintenance_inventory")
                if updated < beginning:
                    complete = True
                    break
                number = row.get("number")
                if type(number) is not int or number in seen:
                    raise ValueError("moving_maintenance_inventory")
                seen.add(number)
                stage = "pull_request"
                pr = read(f"/pulls/{number}")
                sha = pr.get("head", {}).get("sha")
                stage = "checks"
                check_rows = collect_check_history(read, sha)
                # The immutable observation is not a reservation and does not dispatch work.
                event = operation_event(pr, check_rows, record, observed_at=observed, source=source)
                # Attribution mutates the event before its digest is recalculated.
                # Keep the original, valid observation if a downstream read fails.
                stage = "attribution"
                attributed = copy.deepcopy(event)
                try:
                    collect_operation_attribution(pr, read, attributed)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    record["maintenance_events"].append(event)
                    raise
                record["maintenance_events"].append(attributed)
            if complete or len(rows) < INVENTORY_PAGE_SIZE:
                complete = True
                break
        record["maintenance_collection"].update(complete=complete,
            reason="complete_bounded_inventory" if complete else "maintenance_inventory_page_limit")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # Never persist exception bodies, URLs, credentials or PR content.
        safe_reasons = {"maintenance_read_budget_exhausted", "maintenance_payload_limit",
                        "incomplete_maintenance_checks", "moving_maintenance_inventory",
                        "operation_comment_inventory_incomplete", "operation_comment_inventory_unavailable"}
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) in safe_reasons else "maintenance_inventory_incomplete"
        if isinstance(exc, urllib.error.HTTPError) and type(exc.code) is int and 400 <= exc.code <= 599:
            # Report only a bounded stage and HTTP status, never provider error text or URLs.
            reason = f"maintenance_github_http_{exc.code}_{stage}"
        record["maintenance_collection"]["reason"] = reason

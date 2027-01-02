"""Prospective exact protected direct Renovate receipts; no inferred history."""
from __future__ import annotations
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import zipfile

SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"Jonathan-Harris1975/[A-Za-z0-9_.-]+")
WORKFLOW = ".github/workflows/trusted-automation.yml"
SOURCE_WORKFLOWS = {".github/workflows/ci.yml", ".github/workflows/codeql.yml",
                    ".github/workflows/security.yml", ".github/workflows/item6-hardening.yml",
                    ".github/workflows/production-readiness.yml", ".github/workflows/ebook-subsystem-ci.yml"}
FILENAME = "native-routine-merge.json"
FIELDS = {"schema_version", "repository_slug", "pr_number", "head_sha", "base_sha",
          "merge_sha", "producer_run_id", "producer_run_attempt", "producer_sha",
          "source_run_id", "source_run_attempt", "merge_method"}

def pos(value):
    return type(value) is int and value > 0

def sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None

def login(row, key):
    return (row.get(key) or {}).get("login")

def repo_matches(row, slug):
    return (row.get("head_repository") or {}).get("full_name") == slug

def exact_source(run, slug, number, head):
    prs = run.get("pull_requests")
    return (isinstance(prs, list) and len(prs) == 1 and prs[0].get("number") == number
            and (prs[0].get("head") or {}).get("sha") == head
            and repo_matches(run, slug) and run.get("head_sha") == head
            and run.get("event") == "pull_request" and run.get("run_attempt") == 1
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and login(run, "actor") == "renovate[bot]" and login(run, "triggering_actor") == "renovate[bot]"
            and str(run.get("path", "")).split("@", 1)[0] in SOURCE_WORKFLOWS
            and pos(run.get("id")))

def build_receipt(pr, result, method, slug, context, event, checkout):
    """Pure builder; produce only a terminal confirmed exact causal direct merge."""
    number = pr.get("number")
    head = (pr.get("head") or {}).get("sha")
    base = (pr.get("base") or {}).get("sha")
    merge = result.get("sha")
    run = event.get("workflow_run") or {}
    if (not isinstance(slug, str) or not SLUG.fullmatch(slug) or not pos(number)
            or not all(sha(v) for v in (head, base, merge, checkout))
            or result.get("merged") is not True or login(pr, "user") != "renovate[bot]"
            or (pr.get("base") or {}).get("ref") != "main"
            or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != slug
            or context.get("GITHUB_EVENT_NAME") != "workflow_run" or event.get("action") != "completed"
            or context.get("GITHUB_REF") != "refs/heads/main" or context.get("GITHUB_SHA") != checkout
            or context.get("GITHUB_RUN_ATTEMPT") != "1"
            or context.get("GITHUB_WORKFLOW_REF") != slug + "/" + WORKFLOW + "@refs/heads/main"
            or context.get("GITHUB_REPOSITORY") != slug
            or not exact_source(run, slug, number, head)
            or not str(context.get("GITHUB_RUN_ID", "")).isdigit()
            or int(context["GITHUB_RUN_ID"]) <= 0 or method.lower() not in {"squash", "merge", "rebase"}):
        return None
    return dict(schema_version=1,repository_slug=slug,pr_number=number,head_sha=head,base_sha=base,
                merge_sha=merge,producer_run_id=int(context["GITHUB_RUN_ID"]),producer_run_attempt=1,
                producer_sha=checkout,source_run_id=run["id"],source_run_attempt=1,merge_method=method.lower())

def receipt_name(number, head):
    return f"native-routine-merge-{number}-{head}"

def retain_direct_receipt(pr, result, method, slug):
    """Best-effort evidence only AFTER success; failure can never retry a merge."""
    try:
        if os.environ.get("GITHUB_EVENT_NAME") != "workflow_run":
            return
        event_path = Path(os.environ["GITHUB_EVENT_PATH"])
        if event_path.stat().st_size > 1_000_000:
            return
        event = json.loads(event_path.read_text())
        checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=5).strip()
        receipt = build_receipt(pr, result, method, slug, os.environ, event, checkout)
        if receipt is None:
            return
        with open(FILENAME, "x", encoding="utf-8") as output:
            json.dump(receipt, output, sort_keys=True, separators=(",", ":"))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("receipt_name=" + receipt_name(receipt["pr_number"], receipt["head_sha"]) + "\n")
    except Exception:
        print("Direct routine merge succeeded; native receipt unavailable; attribution remains unknown.")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None

def download_artifact(slug, ident, digest, token):
    """Fixed native REST endpoint; one bounded HTTPS storage hop, no token forwarding."""
    if not SLUG.fullmatch(slug) or not pos(ident) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest or "") or not token:
        raise ValueError("invalid artifact metadata")
    request = urllib.request.Request(f"https://api.github.com/repos/{slug}/actions/artifacts/{ident}/zip",
                                     headers={"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"})
    opener = urllib.request.build_opener(NoRedirect)
    try:
        response = opener.open(request, timeout=5)
    except urllib.error.HTTPError as exc:
        if exc.code != 302:
            raise ValueError("artifact unavailable") from None
        location = exc.headers.get("Location", "")
        parsed = urllib.parse.urlsplit(location)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com", ".githubusercontent.com"))):
            raise ValueError("artifact host denied") from None
        response = opener.open(urllib.request.Request(location), timeout=5)
    with response:
        raw = response.read(131073)
    if len(raw) > 131072 or "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if archive.namelist() != [FILENAME] or archive.getinfo(FILENAME).file_size > 8192:
            raise ValueError("artifact shape denied")
        return json.loads(archive.read(FILENAME))

def inventory(read, path, *, timeline=False):
    result, seen = [], set()
    for page in range(1, 5):
        rows = read(f"{path}?per_page=100&page={page}")
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("incomplete native inventory")
        for row in rows:
            ident = row.get("id") if isinstance(row, dict) else None
            if timeline and isinstance(row, dict) and row.get("event") == "committed" and sha(row.get("sha")):
                ident = row["sha"]
            if not (pos(ident) or (timeline and sha(ident))) or ident in seen:
                raise ValueError("incomplete native inventory")
            seen.add(ident)
            result.append(row)
        if len(rows) < 100:
            return result
    raise ValueError("incomplete native inventory")

def native_bot(user):
    return isinstance(user, dict) and user.get("type") == "Bot" and user.get("login") in {
        "renovate[bot]", "github-actions[bot]", "dependabot[bot]", "autonomous-repair-bot[bot]",
        "cloudflare-workers-and-pages[bot]", "kilo-code-bot[bot]"}

def complete_no_intervention(read, number, comments, head, merge_sha):
    # No actorless/unknown timeline entries count as unattended proof. Human
    # comments, reviews, commits or timeline actions keep the operation unknown.
    comment_ids = [row.get("id") for row in comments]
    if (any(not pos(ident) for ident in comment_ids) or len(set(comment_ids)) != len(comment_ids)
            or any(not native_bot(row.get("user")) for row in comments)):
        return False
    if any(not native_bot(row.get("user")) for row in inventory(read, f"/pulls/{number}/reviews")):
        return False
    commits = read(f"/pulls/{number}/commits?per_page=100&page=1")
    if not isinstance(commits, list) or not 0 < len(commits) < 100:
        return False
    commit_shas = set()
    for row in commits:
        commit_sha = row.get("sha")
        committer = row.get("committer") or {}
        verified_webflow = (committer.get("login") == "web-flow"
                            and (row.get("commit") or {}).get("verification", {}).get("verified") is True)
        if (not sha(commit_sha) or commit_sha in commit_shas or not native_bot(row.get("author"))
                or not (native_bot(committer) or verified_webflow)):
            return False
        commit_shas.add(commit_sha)
    timeline = inventory(read, f"/issues/{number}/timeline", timeline=True)
    timeline_commits = {row["sha"] for row in timeline if row.get("event") == "committed"}
    merged_rows = [row for row in timeline if row.get("event") == "merged"]
    return (head in commit_shas and timeline_commits == commit_shas
            and len(merged_rows) == 1 and merged_rows[0].get("commit_id") == merge_sha
            and login(merged_rows[0], "actor") == "github-actions[bot]"
            and all(row.get("event") == "committed" or native_bot(row.get("actor")) for row in timeline))

def verify_receipt(pr, event, read, comments, download=None):
    """Only after exact native admission and exact CI + deploy are verified.
    Every unavailable/ambiguous observation is UNKNOWN; no historical backfill.
    """
    try:
        classification = event["classification"]
        merge = event["merge"]
        slug, number, head = event["repository_slug"], pr["number"], event["head_sha"]
        base, merge_sha = event["base_sha"], merge["sha"]
        if (not SLUG.fullmatch(slug) or not pos(number) or not all(sha(x) for x in (head,base,merge_sha))
                or event["attribution"]["mode"] != "unknown" or event["interventions"] or event.get("origins")
                or classification.get("eligibility") != "eligible" or classification.get("admission_state") != "success"
                or classification.get("reason") != "verified_routine_dependency_or_action_update"
                or classification.get("base_sha") != base or classification.get("head_sha") != head
                or login(pr,"user") != "renovate[bot]" or login(pr,"merged_by") != "github-actions[bot]"
                or merge.get("verified") is not True or pr.get("merged") is not True
                or pr.get("merge_commit_sha") != merge_sha or event["checks"].get("verified") is not True
                or event["checks"].get("head_sha") != head or event["deployment"].get("runtime_verified") is not True
                or event["deployment"].get("revision") != merge_sha):
            return None
        name = receipt_name(number, head)
        payload = read("/actions/artifacts?" + urllib.parse.urlencode({"name": name, "per_page": 100}))
        rows = payload.get("artifacts") if isinstance(payload,dict) else None
        if not isinstance(rows,list) or payload.get("total_count") != 1 or len(rows) != 1:
            return None
        artifact=rows[0]; provenance=artifact.get("workflow_run") or {}
        if (artifact.get("name") != name or artifact.get("expired") is not False or not pos(artifact.get("id"))
                or not pos(provenance.get("id")) or not sha(provenance.get("head_sha"))
                or provenance.get("head_branch") != "main"):
            return None
        if download is None:
            download = lambda ident,digest: download_artifact(slug,ident,digest,os.environ.get("GH_TOKEN",""))
        receipt=download(artifact["id"],artifact.get("digest"))
        if (not isinstance(receipt,dict) or set(receipt) != FIELDS or receipt["schema_version"] != 1
                or (receipt["repository_slug"],receipt["pr_number"],receipt["head_sha"],receipt["base_sha"],receipt["merge_sha"])
                    != (slug,number,head,base,merge_sha)
                or receipt["producer_run_id"] != provenance["id"] or receipt["producer_sha"] != provenance["head_sha"]
                or receipt["producer_run_attempt"] != 1 or receipt["source_run_attempt"] != 1
                or not pos(receipt["source_run_id"]) or receipt["merge_method"] not in {"squash","merge","rebase"}):
            return None
        producer=read(f"/actions/runs/{receipt['producer_run_id']}/attempts/1")
        if (producer.get("id") != receipt["producer_run_id"] or producer.get("run_attempt") != 1
                or producer.get("head_sha") != receipt["producer_sha"] or not repo_matches(producer,slug)
                or producer.get("head_branch") != "main" or producer.get("event") != "workflow_run"
                or str(producer.get("path","")).split("@",1)[0] != WORKFLOW
                or producer.get("status") != "completed" or producer.get("conclusion") != "success"):
            return None
        source=read(f"/actions/runs/{receipt['source_run_id']}/attempts/1")
        if source.get("id") != receipt["source_run_id"] or not exact_source(source,slug,number,head):
            return None
        jobs=read(f"/actions/runs/{receipt['producer_run_id']}/attempts/1/jobs?per_page=100")
        job_rows=jobs.get("jobs")
        if not isinstance(job_rows,list) or jobs.get("total_count") != len(job_rows) or len(job_rows)>=100:
            return None
        native=[j for j in job_rows if j.get("name")=="native_merge" and j.get("conclusion")=="success"
                and j.get("run_id")==receipt["producer_run_id"] and j.get("run_attempt")==1]
        if len(native)!=1 or not any(s.get("name")=="Retain direct routine merge receipt" and s.get("conclusion")=="success"
                                      for s in native[0].get("steps",[])):
            return None
        if not complete_no_intervention(read,number,comments,head,merge_sha):
            return None
        return {"mode":"autonomous","verified":True,"origin":"unattended_automation",
                "evidence_url":f"https://github.com/{slug}/actions/runs/{receipt['producer_run_id']}",
                "receipt_artifact_id":artifact["id"],"source_run_id":receipt["source_run_id"]}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,zipfile.BadZipFile):
        return None

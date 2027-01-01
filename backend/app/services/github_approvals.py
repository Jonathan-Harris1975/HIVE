from __future__ import annotations

import asyncio
import re
import uuid
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import HTTPException

from app.core.config import Settings
from app.services import sage_github_read
from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES
from app.services.repository_refresh import github_sources
from app.storage.d1 import D1MetadataStore
from app.services.github_approval_evidence import collect_review_detail, decision_projection
from app.services.production_manager import _github_repo_evidence

GITHUB_API = "https://api.github.com"
_HIGH_RISK_LABELS = {
    "autonomy:risk-approval-required",
    "high-risk",
    "risk:high",
    "risk/high",
    "risk-high",
}
_SAFE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_SHA = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_SAFE_LOGIN = re.compile(r"^[A-Za-z0-9-]{1,39}$")
_GOVERNED_WRITE_REPOSITORIES = frozenset(slug.casefold() for slug in DEFAULT_GITHUB_SOURCES.values())
_AUDIT_LANE = "github_pr_risk_approvals"
_AUDIT_TYPE = "github_pr_risk_approval"


async def get_high_risk_review_detail(settings: Settings, *, repository: str, number: int) -> dict[str, Any]:
    if (not settings.github_risk_approvals_enabled or repository not in _allowed_repositories(settings).values()
            or repository.casefold() not in _GOVERNED_WRITE_REPOSITORIES or number < 1):
        raise HTTPException(404, detail="Review target is outside the enabled governed scope.")
    token = sage_github_read.token(settings)
    if not sage_github_read.configured(settings):
        raise HTTPException(503, detail="GitHub read access is unavailable.")
    async with asyncio.timeout(25), httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), **sage_github_read.options(settings)) as raw_client:
        client = sage_github_read.wrap_async(settings, raw_client)
        pr = await _get_json(client, f"{GITHUB_API}/repos/{repository}/pulls/{number}", token)
        if not isinstance(pr, dict):
            raise HTTPException(404, detail="Pull request is unavailable.")
        try:
            detail = await collect_review_detail(repository, number, pr, lambda path: _get_json(client, GITHUB_API + path, token))
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        # A read may race a push/base update: never display a mixed revision bundle.
        final = await _get_json(client, f"{GITHUB_API}/repos/{repository}/pulls/{number}", token)
        if (not isinstance(final, dict) or final.get("head", {}).get("sha") != detail["head_sha"]
                or final.get("base", {}).get("sha") != detail["base_sha"]):
            raise HTTPException(409, detail="The pull request head or base changed while gathering review details.")
    detail["snapshot_id"] = hashlib.sha256(json.dumps(detail, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    store = D1MetadataStore(settings)
    saved = store.insert_metadata_if_absent(item_id=f"github-pr-review-snapshot:{detail['snapshot_id']}",
        lane=_AUDIT_LANE, source_type="github_pr_review_snapshot", source_id=f"{repository}#{number}",
        title="Revision-bound review evidence", url=detail.get("url"), metadata=detail)
    if not saved.get("ok"):
        detail["eligible_for_decision"] = False
        detail["blocked_reasons"].append("Durable review snapshot could not be recorded.")
    return {"ok": True, "detail": detail}


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "HIVE-High-Risk-Approval",
    }


def _is_high_risk(pr: dict[str, Any]) -> bool:
    labels = pr.get("labels")
    if not isinstance(labels, list):
        return False
    return any(
        isinstance(label, dict)
        and isinstance(label.get("name"), str)
        and label["name"].strip().casefold() in _HIGH_RISK_LABELS
        for label in labels
    )


def _allowed_repositories(settings: Settings) -> dict[str, str]:
    sources = github_sources(settings)
    return {
        str(repo_id): slug.strip()
        for repo_id, slug in sources.items()
        if isinstance(slug, str) and _SAFE_REPO.fullmatch(slug.strip())
    }


def _pilot_target(settings: Settings) -> tuple[str, int, str] | None:
    raw = settings.github_risk_approvals_pilot_target.strip()
    if not raw:
        return None
    match = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})@([0-9a-fA-F]{40})", raw)
    if not match:
        raise HTTPException(503, detail="GitHub approval pilot target is invalid; no review is available.")
    repository, number, sha = match.groups()
    if (
        repository not in _allowed_repositories(settings).values()
        or repository.casefold() not in _GOVERNED_WRITE_REPOSITORIES
    ):
        raise HTTPException(503, detail="GitHub approval pilot target is outside the governed repositories.")
    return repository, int(number), sha.lower()


def _write_scope(settings: Settings) -> tuple[str, tuple[str, int, str] | None]:
    if sage_github_read.selected(settings) and not settings.hive_github_owner_sage_enabled:
        return "read_only", None
    pilot = _pilot_target(settings)
    if pilot and settings.github_risk_approvals_governed_writes_enabled:
        # Keep visibility if possible, but never broaden a configured pilot implicitly.
        return "read_only", None
    if pilot:
        return "pilot", pilot
    if settings.github_risk_approvals_governed_writes_enabled:
        return "governed", None
    return "read_only", None


def _review_in_hive(
    mode: str, pilot: tuple[str, int, str] | None, item: dict[str, Any],
) -> bool:
    if item["base_branch"] != "main" or item["repository"].casefold() not in _GOVERNED_WRITE_REPOSITORIES:
        return False
    exact = (item["repository"], item["number"], item["head_sha"].lower())
    return mode == "governed" or (mode == "pilot" and pilot == exact)


async def _get_json(client: httpx.AsyncClient, url: str, token: str) -> Any:
    try:
        response = await client.get(url, headers=_headers(token))
    except httpx.HTTPError as exc:
        raise HTTPException(502, detail="GitHub state could not be refreshed.") from exc
    if response.status_code == 404:
        return None
    if response.status_code in {401, 403}:
        raise HTTPException(502, detail="GitHub refused the configured repository read or owner authorisation.")
    try:
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, detail="GitHub state could not be refreshed.") from exc


async def _list_repo_prs(client: httpx.AsyncClient, token: str, slug: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, 11):
        url = f"{GITHUB_API}/repos/{slug}/pulls?state=open&per_page=100&page={page}"
        payload = await _get_json(client, url, token)
        if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
            raise ValueError("Incomplete GitHub pull request list.")
        items.extend(item for item in payload if _is_high_risk(item) and not item.get("draft"))
        if len(payload) < 100:
            return items
    raise ValueError("GitHub pull request page limit reached.")


def _summary(slug: str, pr: dict[str, Any]) -> dict[str, Any] | None:
    number = pr.get("number")
    head = pr.get("head")
    base = pr.get("base")
    user = pr.get("user")
    if not isinstance(number, int) or number < 1 or not isinstance(head, dict) or not isinstance(base, dict):
        return None
    sha = head.get("sha")
    branch = head.get("ref")
    base_branch = base.get("ref")
    if not isinstance(sha, str) or not _SAFE_SHA.fullmatch(sha):
        return None
    return {
        "repository": slug,
        "number": number,
        "title": str(pr.get("title") or "")[:300],
        "url": str(pr.get("html_url") or ""),
        "state": str(pr.get("state") or "unknown"),
        "head_sha": sha,
        "head_branch": str(branch or "")[:250],
        "base_branch": str(base_branch or "")[:250],
        "author": str(user.get("login") or "")[:100] if isinstance(user, dict) else "",
        "updated_at": pr.get("updated_at"),
        "labels": [
            str(item.get("name")) for item in (pr.get("labels") or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ],
        "risk": "high",
        "approval_requires_exact_head": True,
    }


async def list_high_risk_pull_requests(
    settings: Settings, *, include_read_only: bool = False,
) -> dict[str, Any]:
    if not settings.github_risk_approvals_enabled:
        return {"ok": False, "error_code": "github_risk_approvals_disabled", "message": "The owner-authenticated high-risk review feature is disabled pending production acceptance."}
    token = sage_github_read.token(settings)
    if not sage_github_read.configured(settings):
        return {"ok": False, "error_code": "github_read_not_configured", "message": "GitHub repository read access is not configured."}
    repositories = _allowed_repositories(settings)
    if not repositories:
        return {"ok": False, "error_code": "github_sources_not_configured", "message": "No governed GitHub repositories are configured."}
    write_scope, pilot = _write_scope(settings)
    timeout = httpx.Timeout(15.0, connect=5.0)
    if pilot and not include_read_only:
        slug, number, sha = pilot
        async with httpx.AsyncClient(timeout=timeout, **sage_github_read.options(settings)) as raw_client:
            client = sage_github_read.wrap_async(settings, raw_client)
            pr = await _get_json(client, f"{GITHUB_API}/repos/{slug}/pulls/{number}", token)
        item = _summary(slug, pr) if isinstance(pr, dict) and _is_high_risk(pr) and not pr.get("draft") else None
        if item:
            item["review_in_hive"] = _review_in_hive(write_scope, pilot, item)
        items = [item] if item and (item["number"], item["state"], item["head_sha"].lower()) == (number, "open", sha) else []
        return {
            "ok": True, "items": items, "count": len(items), "repositories_checked": 1,
            "checked_at": datetime.now(UTC).isoformat(), "source": "live_github_api",
            "write_scope": write_scope,
            "decision_policy": "Production pilot: only the configured repository, PR and exact head can be reviewed.",
        }
    try:
        async with asyncio.timeout(12), httpx.AsyncClient(timeout=timeout, **sage_github_read.options(settings)) as raw_client:
            client = sage_github_read.wrap_async(settings, raw_client)
            batches = await asyncio.gather(
                *(_list_repo_prs(client, token, slug) for slug in repositories.values()),
                return_exceptions=True,
            )
        indexed: dict[tuple[str, int], dict[str, Any]] = {}
        for slug, prs in zip(repositories.values(), batches, strict=True):
            if isinstance(prs, BaseException):
                raise ValueError("Could not list all governed repositories.") from prs
            for pr in prs:
                item = _summary(slug, pr)
                if not item or item["state"] != "open":
                    raise ValueError("Incomplete GitHub review target.")
                item["review_in_hive"] = _review_in_hive(write_scope, pilot, item)
                key = (slug, item["number"])
                if key in indexed and indexed[key]["head_sha"] != item["head_sha"]:
                    raise ValueError("GitHub review target moved while listing.")
                indexed[key] = item
    except (HTTPException, httpx.HTTPError, TimeoutError, ValueError):
        return {"ok": False, "error_code": "github_read_failed", "message": "High-risk PR state could not be refreshed from GitHub."}
    return {
        "ok": True,
        "items": sorted(indexed.values(), key=lambda item: (item["repository"].casefold(), item["number"])),
        "count": len(indexed),
        "repositories_checked": len(repositories),
        "checked_at": datetime.now(UTC).isoformat(),
        "source": "live_github_api",
        "write_scope": write_scope,
        "decision_policy": {
            "pilot": "Production pilot: only its exact target can be reviewed in HIVE.",
            "governed": "HIVE verifies owner identity, high-risk label and exact head before recording a review. Repository automation handles eligible merges.",
            "read_only": "HIVE review writes are not enabled. The queue is read-only.",
        }[write_scope],
    }


async def _get_owner(client: httpx.AsyncClient, token: str, expected_login: str) -> dict[str, Any]:
    try:
        response = await client.get(f"{GITHUB_API}/user", headers=_headers(token))
    except httpx.HTTPError as exc:
        raise HTTPException(502, detail="GitHub owner identity could not be verified.") from exc
    if response.status_code in {401, 403}:
        raise HTTPException(401, detail="The GitHub owner authorisation is invalid or lacks review permission.")
    try:
        response.raise_for_status()
        owner = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, detail="GitHub owner identity could not be verified.") from exc
    login = owner.get("login") if isinstance(owner, dict) else None
    if not isinstance(login, str) or login.casefold() != expected_login.casefold():
        raise HTTPException(403, detail="The connected GitHub account is not the configured repository owner.")
    return owner


async def _get_status(client: httpx.AsyncClient, token: str, slug: str, sha: str) -> tuple[bool, str]:
    combined = await _get_json(client, f"{GITHUB_API}/repos/{slug}/commits/{sha}/status", token)
    if not isinstance(combined, dict):
        return False, "Exact-head CI evidence is unavailable."
    status_count = combined.get("total_count")
    statuses = combined.get("statuses")
    if not isinstance(statuses, list) or not isinstance(status_count, int) or len(statuses) < status_count:
        return False, "Combined exact-head status evidence is incomplete."
    blocking_statuses = [
        status for status in statuses
        if not isinstance(status, dict)
        or status.get("state") != "success"
        and not (
            status.get("context") == "Trusted autonomy admission"
            and status.get("state") == "failure"
        )
    ]
    if blocking_statuses:
        return False, "Combined commit status is not successful."
    check_runs: list[dict[str, Any]] = []
    total_checks: int | None = None
    page = 1
    while page <= 100:
        checks = await _get_json(
            client,
            f"{GITHUB_API}/repos/{slug}/commits/{sha}/check-runs?per_page=100&page={page}",
            token,
        )
        if not isinstance(checks, dict) or not isinstance(checks.get("check_runs"), list):
            return False, "Exact-head check-run evidence is unavailable."
        page_runs = checks["check_runs"]
        page_total = checks.get("total_count")
        if not isinstance(page_total, int) or page_total < 0:
            return False, "Exact-head check-run count is unavailable."
        if total_checks is not None and total_checks != page_total:
            return False, "Exact-head check-run count changed during pagination."
        total_checks = page_total
        check_runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) == 0 or len(check_runs) >= total_checks:
            break
        page += 1
    else:
        return False, "Exact-head check-run pagination exceeded its safe limit."
    if total_checks is None or len(check_runs) != total_checks or not check_runs:
        return False, "Exact-head check-run evidence is incomplete."
    unsettled = [
        run for run in check_runs
        if run.get("status") != "completed"
        or run.get("conclusion") not in {"success", "neutral", "skipped"}
        and not (
            run.get("name") == "Trusted autonomy admission"
            and run.get("conclusion") == "failure"
        )
    ]
    if unsettled:
        return False, "One or more exact-head checks are incomplete or failing."
    return True, "All reported exact-head checks passed or were explicitly neutral/skipped."


async def decide_high_risk_pull_request(
    *,
    settings: Settings,
    owner_token: str,
    repository: str,
    number: int,
    expected_head_sha: str,
    decision: str,
    note: str,
    idempotency_key: str,
    request_id: str,
    review_snapshot_id: str,
    expected_base_sha: str,
    expected_policy_version: str,
    sage_owner_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Submit legacy owner review or create an exact non-executing SAGE preflight claim."""
    sage_selected = sage_github_read.selected(settings)
    preflight = sage_selected and settings.hive_github_owner_sage_enabled
    if sage_selected and not preflight:
        raise HTTPException(403, detail="Interactive GitHub owner writes require a separately accepted SAGE contract.")
    if settings.hive_github_owner_sage_enabled and not sage_selected:
        raise HTTPException(503, detail="SAGE owner preflight requires selected SAGE read transport.")
    if preflight and (owner_token or not sage_owner_context):
        raise HTTPException(403, detail="SAGE owner preflight requires private UI context and never accepts an owner token.")
    if not preflight and sage_owner_context is not None:
        raise HTTPException(403, detail="SAGE owner context is not accepted in legacy mode.")
    if not settings.github_risk_approvals_enabled:
        raise HTTPException(403, detail="Owner-authenticated GitHub reviews remain disabled until the non-production acceptance gates pass.")
    if decision not in {"approve", "request_changes"}:
        raise HTTPException(422, detail="Decision must be approve or request_changes.")
    if not _SAFE_SHA.fullmatch(expected_head_sha):
        raise HTTPException(422, detail="A full 40-character expected head SHA is required.")
    if (not _SAFE_SHA.fullmatch(expected_base_sha) or not re.fullmatch(r"[0-9a-f]{64}", review_snapshot_id)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_policy_version)):
        raise HTTPException(422, detail="A complete revision-bound review snapshot is required.")
    if not _SAFE_REPO.fullmatch(repository):
        raise HTTPException(422, detail="Repository must be an owner/name slug.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", idempotency_key):
        raise HTTPException(422, detail="A valid idempotency key is required.")
    if not note.strip() or len(note) > 1000:
        raise HTTPException(422, detail="A concise review note is required (maximum 1000 characters).")

    repos = set(_allowed_repositories(settings).values())
    if repository not in repos or repository.casefold() not in _GOVERNED_WRITE_REPOSITORIES:
        raise HTTPException(404, detail="Repository is outside the governed ecosystem.")
    write_scope, pilot = _write_scope(settings)
    if write_scope == "read_only":
        raise HTTPException(403, detail="HIVE review writes are not enabled for governed repositories.")
    if write_scope == "pilot" and pilot != (repository, number, expected_head_sha.lower()):
        raise HTTPException(403, detail="This PR or commit is outside the GitHub approval pilot.")
    expected_login = settings.github_owner_login.strip()
    if not _SAFE_LOGIN.fullmatch(expected_login):
        return {"ok": False, "error_code": "owner_login_not_configured", "message": "GITHUB_OWNER_LOGIN is not configured."}
    if repository.split("/", 1)[0].casefold() != expected_login.casefold():
        raise HTTPException(403, detail="Repository owner does not match the configured GitHub owner.")
    context = sage_owner_context or {}
    if preflight and (str(context.get("actor", "")).casefold() != expected_login.casefold()
            or set(context) != {"actor", "session_digest", "grant_digest", "grant_expires_at"}
            or not all(re.fullmatch(r"[0-9a-f]{64}", str(context.get(k, ""))) for k in ("session_digest", "grant_digest"))
            or type(context.get("grant_expires_at")) is not int
            or context["grant_expires_at"] <= int(datetime.now(UTC).timestamp() * 1000)):
        raise HTTPException(403, detail="Private UI context is incomplete or expired.")
    if not preflight and not owner_token.strip():
        raise HTTPException(401, detail="Connect the configured GitHub owner account before deciding.")
    if not sage_github_read.configured(settings):
        raise HTTPException(503, detail="The server-side GitHub read token is not configured.")

    store = D1MetadataStore(settings)
    if not store.enabled:
        return {"ok": False, "error_code": "audit_store_not_configured", "message": "Durable D1 audit storage is required before a review can be submitted."}
    audit_id = f"github-pr-review:{idempotency_key}"
    claim_token = uuid.uuid4().hex
    prior = store.get_metadata(item_id=audit_id)
    if not prior.get("ok"):
        raise HTTPException(503, detail="Durable audit history could not be read; no GitHub review was submitted.")
    timeout = httpx.Timeout(15.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout, **sage_github_read.options(settings)) as raw_client:
        client = sage_github_read.wrap_async(settings, raw_client)
        owner = {"login": expected_login} if preflight else await _get_owner(client, owner_token, expected_login)
        if prior.get("item"):
            item = prior["item"]
            metadata = item.get("metadata") if isinstance(item, dict) else None
            if isinstance(metadata, dict) and any((
                metadata.get("repository") != repository,
                metadata.get("pull_request") != number,
                metadata.get("head_sha") != expected_head_sha,
                metadata.get("decision") != decision,
                metadata.get("note") != note.strip(),
                str(metadata.get("authenticated_actor") or "").casefold() != expected_login.casefold(),
            )):
                raise HTTPException(409, detail="The idempotency key is already bound to a different review request.")
            if isinstance(metadata, dict) and metadata.get("state") == "submitted" and metadata.get("github_review_verified") is True:
                reconciled = await _reconcile_audit_entry(client, settings, store, audit_id, metadata)
                return {"ok": True, "replayed": True, "decision": metadata.get("decision"),
                    "review_url": metadata.get("review_url"), "review_id": metadata.get("review_id"),
                    "audit_id": audit_id, "outcome": reconciled["outcome"]}
            if isinstance(metadata, dict) and metadata.get("state") == "submitting":
                reconciled = await _reconcile_audit_entry(client, settings, store, audit_id, metadata)
                resolved = reconciled["metadata"]
                if resolved.get("state") == "submitted" and resolved.get("github_review_verified") is True:
                    return {"ok": True, "replayed": True, "decision": resolved.get("decision"),
                        "review_url": resolved.get("review_url"), "review_id": resolved.get("review_id"),
                        "audit_id": audit_id, "outcome": reconciled["outcome"]}
            raise HTTPException(409, detail="An earlier attempt with this idempotency key is unresolved; refresh GitHub before retrying.")
        snapshot_result = store.get_metadata(item_id=f"github-pr-review-snapshot:{review_snapshot_id}")
        snapshot_row = snapshot_result.get("item")
        snapshot = snapshot_row.get("metadata") if isinstance(snapshot_row, dict) else None
        if not isinstance(snapshot, dict) or not snapshot_result.get("ok"):
            raise HTTPException(409, detail="A persisted review snapshot is required. Refresh review details.")
        try:
            expiry = datetime.fromisoformat(str(snapshot.get("snapshot_expires_at") or "").replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(409, detail="Review snapshot expiry is unavailable. Refresh review details.") from exc
        if (expiry.tzinfo is None or expiry < datetime.now(UTC) or snapshot.get("repository") != repository
                or snapshot.get("number") != number or snapshot.get("head_sha") != expected_head_sha
                or snapshot.get("base_sha") != expected_base_sha or not snapshot.get("eligible_for_decision")
                or snapshot.get("risk", {}).get("policy_version") != expected_policy_version):
            raise HTTPException(409, detail="The review snapshot expired or its head, base or policy changed. Refresh review details.")
        fresh = await _get_json(client, f"{GITHUB_API}/repos/{repository}/pulls/{number}", sage_github_read.token(settings))
        if not isinstance(fresh, dict) or fresh.get("state") != "open":
            raise HTTPException(409, detail="The pull request is no longer open; refresh the queue.")
        if fresh.get("draft"):
            raise HTTPException(409, detail="Draft pull requests cannot receive a high-risk decision.")
        author = fresh.get("user")
        author_login = author.get("login") if isinstance(author, dict) else None
        if not isinstance(author_login, str) or not author_login:
            raise HTTPException(409, detail="The pull request author could not be verified.")
        owner_authored = author_login.casefold() == expected_login.casefold()
        if owner_authored and (decision != "approve" or write_scope != "governed"):
            raise HTTPException(409, detail="GitHub does not permit this review on your own pull request.")
        head_repo = fresh.get("head", {}).get("repo") if isinstance(fresh.get("head"), dict) else None
        if owner_authored and (not isinstance(head_repo, dict) or head_repo.get("full_name") != repository):
            raise HTTPException(409, detail="Owner approval commands require a branch in the same repository.")
        actual_head = fresh.get("head", {}).get("sha") if isinstance(fresh.get("head"), dict) else None
        if actual_head != expected_head_sha:
            raise HTTPException(409, detail="The pull request head changed. Refresh the queue and review the new SHA.")
        if not _is_high_risk(fresh):
            raise HTTPException(409, detail="The pull request is no longer labelled high-risk.")
        if not isinstance(fresh.get("base"), dict) or fresh["base"].get("ref") != "main":
            raise HTTPException(409, detail="Only pull requests targeting main are eligible for this queue.")
        try:
            detail = await collect_review_detail(repository, number, fresh,
                lambda path: _get_json(client, GITHUB_API + path, sage_github_read.token(settings)))
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        if (not detail["eligible_for_decision"] or detail["head_sha"] != expected_head_sha
                or detail["base_sha"] != expected_base_sha or detail["risk"].get("policy_version") != expected_policy_version):
            raise HTTPException(409, detail="The review head, base or policy evidence changed or is incomplete. Refresh review details.")
        if decision == "approve":
            green, status_message = await _get_status(client, sage_github_read.token(settings), repository, expected_head_sha)
        else:
            green, status_message = True, "Owner requested changes for the exact current head."
        if not green:
            raise HTTPException(409, detail=status_message)

        now = datetime.now(UTC).isoformat()
        audit_metadata = {
            "state": "submitting",
            "decision": decision,
            "repository": repository,
            "pull_request": number,
            "head_sha": expected_head_sha,
            "base_sha": expected_base_sha,
            "policy_version": expected_policy_version,
            "review_snapshot_id": review_snapshot_id,
            "owner_authored": owner_authored,
            "review_detail": detail,
            "authenticated_actor": str(owner.get("login")),
            "request_id": request_id,
            "claim_token": claim_token,
            "note": note.strip(),
            "status_evidence": status_message,
            "created_at": now,
        }
        if preflight:
            audit_metadata["sage_owner_context"] = context
            audit_metadata["sage_owner_preflight"] = True
            audit_metadata["sage_write_scope"] = write_scope
        saved = store.insert_metadata_if_absent(
            item_id=audit_id,
            lane=_AUDIT_LANE,
            source_type=_AUDIT_TYPE,
            source_id=f"{repository}#{number}",
            title=f"{decision.replace('_', ' ').title()}: {repository}#{number}",
            url=str(fresh.get("html_url") or ""),
            metadata=audit_metadata,
        )
        if not saved.get("ok"):
            raise HTTPException(503, detail="The durable audit record could not be written; no GitHub review was submitted.")
        claimed = store.get_metadata(item_id=audit_id)
        if not claimed.get("ok"):
            raise HTTPException(503, detail="The durable audit claim could not be verified; no GitHub review was submitted.")
        claimed_item = claimed.get("item")
        claimed_metadata = claimed_item.get("metadata") if isinstance(claimed_item, dict) else None
        if not isinstance(claimed_metadata, dict) or claimed_metadata.get("claim_token") != claim_token:
            raise HTTPException(409, detail="Another request already claimed this idempotency key; no duplicate review was submitted.")

        event = "APPROVE" if decision == "approve" else "REQUEST_CHANGES"
        payload = {
            "commit_id": expected_head_sha,
            "event": event,
            "body": (
                (f"<!-- hive-approved-merge:{expected_head_sha} -->\n" if decision == "approve" else "")
                + f"<!-- hive-decision:{audit_id} -->\n"
                + f"Trusted autonomy owner decision for exact head `{expected_head_sha}`.\n\n"
                f"{note.strip()}\n\n"
                f"HIVE checked exact-head CI immediately before submission: {status_message}"
            ),
        }
        decision_path = f"pulls/{number}/reviews"
        if owner_authored:
            # GitHub disallows self-review. Record the explicit owner action
            # using the exact-head command understood by repository admission.
            # Keep the review note in the durable audit, not in this comment.
            decision_path = f"issues/{number}/comments"
            payload = {"body": f"/risk-approve-and-merge {expected_head_sha}"}
        # Recheck immediately before the irreversible external submission.
        final_pr = await _get_json(client, f"{GITHUB_API}/repos/{repository}/pulls/{number}", sage_github_read.token(settings))
        if (not isinstance(final_pr, dict) or final_pr.get("state") != "open"
                or final_pr.get("head", {}).get("sha") != expected_head_sha
                or final_pr.get("base", {}).get("sha") != expected_base_sha):
            audit_metadata.update(state="superseded_before_submission", failure="The PR tips changed before GitHub submission.")
            store.upsert_metadata(item_id=audit_id, lane=_AUDIT_LANE, source_type=_AUDIT_TYPE,
                source_id=f"{repository}#{number}", title="Superseded review intent", url=str(fresh.get("html_url") or ""), metadata=audit_metadata)
            raise HTTPException(409, detail="The pull request head or base changed before submission; refresh review details.")
        if preflight:
            # Only the private SAGE owner executor may consume this exact D1 claim.
            # It independently verifies real GitHub owner identity and live policy.
            return {"ok": True, "state": "preflight", "provider_action": False,
                    "claim": {"repository": repository, "number": number,
                        "head_sha": expected_head_sha, "base_sha": expected_base_sha,
                        "policy_version": expected_policy_version, "snapshot_id": review_snapshot_id,
                        "decision": decision, "note_sha256": hashlib.sha256(note.strip().encode()).hexdigest(),
                        "idempotency_key": idempotency_key, "claim_token": claim_token}}
        try:
            response = await client.post(
                f"{GITHUB_API}/repos/{repository}/{decision_path}",
                headers=_headers(owner_token),
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(502, detail="GitHub review outcome is unknown. Reconcile GitHub and the audit record before retrying.") from exc
        if response.status_code in {401, 403}:
            audit_metadata["state"] = "rejected_by_github"
            audit_metadata["failure"] = "GitHub did not accept the owner review."
            store.upsert_metadata(item_id=audit_id, lane=_AUDIT_LANE, source_type=_AUDIT_TYPE,
                source_id=f"{repository}#{number}", title=f"{decision.title()}: {repository}#{number}",
                url=str(fresh.get("html_url") or ""), metadata=audit_metadata)
            raise HTTPException(403, detail="GitHub refused the review. Confirm the OAuth grant includes public repository review permission.")
        if response.is_error:
            audit_metadata["state"] = "submission_failed"
            audit_metadata["failure"] = f"GitHub returned HTTP {response.status_code}."
            store.upsert_metadata(item_id=audit_id, lane=_AUDIT_LANE, source_type=_AUDIT_TYPE,
                source_id=f"{repository}#{number}", title=f"{decision.title()}: {repository}#{number}",
                url=str(fresh.get("html_url") or ""), metadata=audit_metadata)
            raise HTTPException(502, detail="GitHub did not accept the review; the durable attempt was recorded.")
        try:
            review = response.json()
        except ValueError as exc:
            raise HTTPException(502, detail="GitHub review outcome is unknown. Reconcile GitHub and the audit record before retrying.") from exc
        review_id = review.get("id") if isinstance(review, dict) else None
        reviewer = review.get("user") if isinstance(review, dict) else None
        reviewer_login = reviewer.get("login") if isinstance(reviewer, dict) else None
        expected_state = "APPROVED" if decision == "approve" else "CHANGES_REQUESTED"
        if (
            response.status_code not in {200, 201}
            or not isinstance(review, dict)
            or type(review_id) is not int
            or review_id <= 0
            or (owner_authored and review.get("body") != payload["body"])
            or (not owner_authored and (
                review.get("commit_id") != expected_head_sha or review.get("state") != expected_state
            ))
            or not isinstance(reviewer_login, str)
            or reviewer_login.casefold() != expected_login.casefold()
        ):
            # Keep the existing durable claim unresolved. An ambiguous response
            # must never be reported as success or allow a duplicate review.
            raise HTTPException(
                502, detail="GitHub review could not be verified. Reconcile GitHub and the audit record before retrying."
            )
        receipt_anchor = "issuecomment" if owner_authored else "pullrequestreview"
        audit_metadata.update({
            "state": "submitted",
            "github_decision_kind": "owner_approval_comment" if owner_authored else "review",
            "github_review_verified": True,
            "submitted_at": datetime.now(UTC).isoformat(),
            "review_id": review_id,
            "review_url": f"https://github.com/{repository}/pull/{number}#{receipt_anchor}-{review_id}",
        })
        persisted = store.upsert_metadata(item_id=audit_id, lane=_AUDIT_LANE, source_type=_AUDIT_TYPE,
            source_id=f"{repository}#{number}", title=f"{decision.title()}: {repository}#{number}",
            url=str(fresh.get("html_url") or ""), metadata=audit_metadata)
        if not persisted.get("ok"):
            raise HTTPException(503, detail="GitHub accepted the review, but the final audit update failed. Do not retry; reconcile the review by ID.")
        return {"ok": True, "decision": decision, "repository": repository, "pull_request": number,
            "head_sha": expected_head_sha, "authenticated_actor": owner.get("login"),
            "review_id": audit_metadata["review_id"], "review_url": audit_metadata["review_url"],
            "audit_id": audit_id, "request_id": request_id, "status_evidence": status_message,
            "outcome": decision_projection(audit_metadata, final_pr, policy_version=expected_policy_version,
                latest_owner_decision={"id": review_id})}


async def _owner_decisions(client: httpx.AsyncClient, settings: Settings, repository: str,
                           number: int, sha: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for kind, path in (("review", f"pulls/{number}/reviews"), ("owner_approval_comment", f"issues/{number}/comments")):
        for page in range(1, 11):
            result = await _get_json(client, f"{GITHUB_API}/repos/{repository}/{path}?per_page=100&page={page}", sage_github_read.token(settings))
            if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
                raise HTTPException(502, detail="Authoritative owner decision history is incomplete.")
            for item in result:
                if str((item.get("user") or {}).get("login") or "").casefold() != settings.github_owner_login.casefold():
                    continue
                if kind == "review" and item.get("state") not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                    continue
                if kind == "owner_approval_comment" and " ".join(str(item.get("body") or "").split()) not in {
                    f"/risk-approve-and-merge {sha}", f"/risk-approve {sha}"}:
                    continue
                raw_time = item.get("submitted_at") if kind == "review" else item.get("created_at")
                try:
                    observed = datetime.fromisoformat(str(raw_time or "").replace("Z", "+00:00"))
                except ValueError as exc:
                    raise HTTPException(502, detail="Owner decision history has an unverifiable timestamp.") from exc
                if observed.tzinfo is None:
                    raise HTTPException(502, detail="Owner decision history has an unverifiable timestamp.")
                rows.append({**item, "decision_kind": kind, "decision_time": observed.astimezone(UTC).isoformat()})
            if len(result) < 100:
                break
        else:
            raise HTTPException(502, detail="Owner decision history exceeds the safe reconciliation bound.")
    return sorted(rows, key=lambda item: (item["decision_time"], int(item.get("id") or 0)))


async def _reconcile_audit_entry(client: httpx.AsyncClient, settings: Settings, store: D1MetadataStore,
                               audit_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    repository, number, sha = str(metadata.get("repository") or ""), metadata.get("pull_request"), str(metadata.get("head_sha") or "")
    if repository not in _allowed_repositories(settings).values() or type(number) is not int or not _SAFE_SHA.fullmatch(str(sha or "")):
        raise HTTPException(409, detail="Stored approval identity is outside the governed scope.")
    pr = await _get_json(client, f"{GITHUB_API}/repos/{repository}/pulls/{number}", sage_github_read.token(settings))
    pr = pr if isinstance(pr, dict) else None
    decisions = await _owner_decisions(client, settings, repository, number, sha)
    if metadata.get("state") == "submitting":
        created = datetime.fromisoformat(str(metadata.get("created_at") or "").replace("Z", "+00:00"))
        matches = []
        for row in decisions:
            when = datetime.fromisoformat(row["decision_time"])
            if created.tzinfo is None or not 0 <= (when - created).total_seconds() <= 900:
                continue
            if metadata.get("owner_authored") is True:
                valid = row["decision_kind"] == "owner_approval_comment" and row.get("body") == f"/risk-approve-and-merge {sha}"
            else:
                valid = (row["decision_kind"] == "review" and row.get("commit_id") == sha
                    and row.get("state") == ("APPROVED" if metadata.get("decision") == "approve" else "CHANGES_REQUESTED")
                    and f"<!-- hive-decision:{audit_id} -->" in str(row.get("body") or ""))
            if valid:
                matches.append(row)
        if len(matches) == 1:
            receipt = matches[0]
            anchor = "issuecomment" if receipt["decision_kind"] == "owner_approval_comment" else "pullrequestreview"
            metadata = {**metadata, "state": "submitted", "github_review_verified": True,
                "github_decision_kind": receipt["decision_kind"], "review_id": receipt["id"],
                "submitted_at": receipt["decision_time"], "reconciled_at": datetime.now(UTC).isoformat(),
                "review_url": f"https://github.com/{repository}/pull/{number}#{anchor}-{receipt['id']}"}
            saved = store.upsert_metadata(item_id=audit_id, lane=_AUDIT_LANE, source_type=_AUDIT_TYPE,
                source_id=f"{repository}#{number}", title="Reconciled owner decision", url=metadata["review_url"], metadata=metadata)
            if not saved.get("ok"):
                raise HTTPException(503, detail="The authoritative owner receipt could not be persisted.")
    policy_version = None
    policy_verified_at_merge = False
    if pr and pr.get("head", {}).get("sha") == sha:
        from app.services.github_approval_evidence import admission_detail
        checks = await _get_json(client, f"{GITHUB_API}/repos/{repository}/commits/{sha}/check-runs?filter=latest&per_page=100&page=1", sage_github_read.token(settings))
        if isinstance(checks, dict) and isinstance(checks.get("check_runs"), list) and checks.get("total_count") == len(checks["check_runs"]):
            policy_version = admission_detail(checks["check_runs"], repository, number, sha, pr.get("base", {}).get("sha"))["policy_version"]
            if pr.get("merged") is True and metadata.get("base_sha"):
                # Historical validity needs the same trusted policy receipt and a
                # successful admission observation before the actual merge. A later
                # policy or timestamp alone cannot retrospectively authorise it.
                merge_policy = admission_detail(checks["check_runs"], repository, number, sha, metadata["base_sha"])
                try:
                    completed = datetime.fromisoformat(str(merge_policy.get("check_completed_at") or "").replace("Z", "+00:00"))
                    merged = datetime.fromisoformat(str(pr.get("merged_at") or "").replace("Z", "+00:00"))
                    submitted = datetime.fromisoformat(str(metadata.get("submitted_at") or "").replace("Z", "+00:00"))
                    policy_verified_at_merge = bool(
                        completed.tzinfo and merged.tzinfo and submitted.tzinfo
                        and submitted <= completed <= merged
                        and merge_policy.get("policy_version") == metadata.get("policy_version")
                        and merge_policy.get("admission_state") == "success")
                except ValueError:
                    policy_verified_at_merge = False
    latest = decisions[-1] if decisions else None
    merge_time = datetime.fromisoformat(str(pr["merged_at"]).replace("Z", "+00:00")) if pr and pr.get("merged_at") else None
    at_merge = [row for row in decisions if merge_time and merge_time.tzinfo
                and datetime.fromisoformat(row["decision_time"]) <= merge_time]
    outcome = decision_projection(metadata, pr, policy_version=policy_version, latest_owner_decision=latest,
                                  owner_decision_at_merge=at_merge[-1] if at_merge else None,
                                  policy_verified_at_merge=policy_verified_at_merge)
    merge_sha = outcome["merge"].get("sha")
    if outcome["merge"]["state"] == "merged" and _SAFE_SHA.fullmatch(str(merge_sha or "")):
        repo_id = next((key for key, slug in DEFAULT_GITHUB_SOURCES.items() if slug == repository), None)
        if repo_id:
            # Reuse the Production Manager's governed workflow catalogue for this
            # actual merge revision, including squash merges; never latest main.
            async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), headers=_headers(sage_github_read.token(settings)), **sage_github_read.options(settings)) as release_client:
                release = await _github_repo_evidence(sage_github_read.wrap_async(settings, release_client), repo_id=repo_id, branch="main", revision=merge_sha)
            deployment = release.get("deployment") or {}
            run_id = deployment.get("run_id")
            state = "verified" if release.get("sha") == merge_sha and release.get("verification_status") == "VERIFIED" else (
                "failed" if deployment.get("status") in {"failure", "timed_out"} else
                "running" if deployment.get("status") == "pending" else "awaiting_evidence")
            outcome["deployment"] = {"state": state, "revision": merge_sha,
                "runtime_verified": state == "verified", "workflow": deployment.get("workflow"), "run_id": run_id,
                "url": f"https://github.com/{repository}/actions/runs/{run_id}" if run_id else None,
                "reason": release.get("reason"), "required_workflows": release.get("required_workflows")}
    observation = {"audit_id": audit_id, "repository": repository, "pull_request": number,
                   "head_sha": sha, "outcome": outcome}
    identifier = hashlib.sha256(json.dumps(observation, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    written = store.insert_metadata_if_absent(item_id=f"github-pr-review-observation:{identifier}",
        lane=_AUDIT_LANE, source_type="github_pr_risk_approval_observation", source_id=audit_id,
        title="Owner decision and release observation", url=metadata.get("review_url"), metadata=observation)
    if not written.get("ok"):
        outcome["evidence"] = {"state": "unavailable", "reason": "Durable outcome observation could not be written."}
    safe = {key: value for key, value in metadata.items() if key not in {"claim_token", "request_id", "sage_owner_context"}}
    return {"id": audit_id, "metadata": safe, "outcome": outcome, "url": metadata.get("review_url")}


async def list_high_risk_review_audit(settings: Settings, *, limit: int = 100) -> dict[str, Any]:
    store = D1MetadataStore(settings)
    result = store.list_metadata(lane=_AUDIT_LANE, source_type=_AUDIT_TYPE, limit=500)
    if not result.get("ok"):
        return {"ok": False, "error_code": "audit_store_unavailable", "message": "Approval audit history is unavailable."}
    items = result.get("items")
    safe_items = []
    candidates = [item for item in items if isinstance(item, dict) and item.get("source_type") == _AUDIT_TYPE
                  and isinstance(item.get("metadata"), dict)] if isinstance(items, list) else []
    deadline = asyncio.get_running_loop().time() + 25
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), **sage_github_read.options(settings)) as raw_client:
        client = sage_github_read.wrap_async(settings, raw_client)
        for item in candidates[:min(limit, 20)]:
            try:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError("Approval reconciliation deadline exhausted")
                async with asyncio.timeout(min(12, remaining)):
                    row = await _reconcile_audit_entry(client, settings, store, str(item["id"]), item["metadata"])
            except (HTTPException, httpx.HTTPError, ValueError, TimeoutError):
                safe = {key: value for key, value in item["metadata"].items() if key not in {"claim_token", "request_id", "sage_owner_context"}}
                row = {"id": item["id"], "metadata": safe, "outcome": decision_projection(safe, None),
                       "url": item.get("url"), "updated_at": item.get("updated_at")}
            safe_items.append(row)
    return {"ok": True, "items": safe_items, "count": len(safe_items),
        "history_complete": isinstance(items, list) and len(items) < 500 and len(candidates) <= min(limit, 20),
        "reason": "bounded_authoritative_reconciliation"}

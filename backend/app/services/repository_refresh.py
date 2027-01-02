from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any, Awaitable, Protocol, cast

import httpx

from app.core.config import Settings
from app.services import sage_github_read, sage_github_archive
from app.core.work_custody import exact_terminal_metadata, require_request_scope, spawn_custodied_task
from app.core.governed_repositories import GOVERNED_REPOSITORY_ID_SET, DEFAULT_GITHUB_SOURCES
from app.services.repository_manager import get_repository
from app.storage.d1 import D1MetadataStore

logger = logging.getLogger("uvicorn.error.hive.repository_refresh")

_REFRESH_LANE = "repository_refresh"
_REFRESH_SOURCE_TYPE = "repository_refresh_job"
_SOURCE_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_JOB_LOCK = threading.RLock()
_JOBS: dict[str, dict[str, Any]] = {}
_TASKS: dict[str, asyncio.Task[None]] = {}
_MAX_JOBS = 20
_REQUIRED_GOVERNED_REPOSITORIES = GOVERNED_REPOSITORY_ID_SET


class IngestCallback(Protocol):
    def __call__(self, content: bytes, filename: str, expected_id: str,
                 verified_source_sha: str | None = None) -> Awaitable[dict[str, Any]]: ...



def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def github_sources(settings: Settings) -> dict[str, str]:
    """Return the configured governed repository -> GitHub slug mapping."""
    try:
        parsed = json.loads(settings.repository_github_sources_json or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("REPOSITORY_GITHUB_SOURCES_JSON must be valid JSON") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("REPOSITORY_GITHUB_SOURCES_JSON must be a non-empty object")

    result: dict[str, str] = {}
    for raw_id, raw_slug in parsed.items():
        repository_id = str(raw_id or "").strip()
        slug = str(raw_slug or "").strip()
        if not repository_id or not _SOURCE_RE.fullmatch(slug):
            raise ValueError(
                "REPOSITORY_GITHUB_SOURCES_JSON entries must map non-empty repository ids "
                "to owner/repository GitHub slugs"
            )
        result[repository_id] = slug
    return result


def refresh_configuration(settings: Settings) -> dict[str, object]:
    try:
        sources = github_sources(settings)
        source_error = None
    except ValueError as exc:
        sources = {}
        source_error = str(exc)
    token_configured = sage_github_archive.configured(settings)
    enabled = bool(settings.repository_github_refresh_enabled)
    repository_ids = set(sources)
    missing_repository_ids = sorted(_REQUIRED_GOVERNED_REPOSITORIES - repository_ids)
    unexpected_repository_ids = sorted(repository_ids - _REQUIRED_GOVERNED_REPOSITORIES)
    complete_catalogue = not missing_repository_ids and not unexpected_repository_ids
    if sage_github_archive.selected(settings):
        complete_catalogue = complete_catalogue and sources == DEFAULT_GITHUB_SOURCES
    configured = bool(
        enabled
        and sources
        and complete_catalogue
        and token_configured
        and settings.repository_github_branch.strip()
    )
    return {
        "enabled": enabled,
        "configured": configured,
        "repository_count": len(sources),
        "expected_repository_count": len(_REQUIRED_GOVERNED_REPOSITORIES),
        "repository_ids": sorted(sources),
        "complete_catalogue": complete_catalogue,
        "missing_repository_ids": missing_repository_ids,
        "unexpected_repository_ids": unexpected_repository_ids,
        "branch": settings.repository_github_branch.strip() or "main",
        "github_token_configured": token_configured,
        "trigger": "MAST hive-repositories-monthly-refresh: second Saturday at 19:00 Europe/London",
        "bootstrap_trigger": "MAST hive-repository-snapshot-bootstrap: daily at 08:05 Europe/London (missing snapshots only)",
        "overdue_recovery": "Optional daily bootstrap catch-up after 24 hours: one durable claim per missed monthly period",
        "source_error": source_error,
    }


async def download_github_archive(settings: Settings, github_slug: str) -> bytes | sage_github_archive.VerifiedGitHubArchive:
    """Download one GitHub branch archive with bounded size and timeout."""
    if sage_github_archive.selected(settings):
        return await sage_github_archive.download_verified(settings, github_slug)
    if sage_github_read.selected(settings):
        raise RuntimeError("GitHub archive downloads require a separately accepted SAGE redirect contract.")
    if not _SOURCE_RE.fullmatch(github_slug):
        raise ValueError(f"Invalid GitHub repository slug: {github_slug}")
    branch = settings.repository_github_branch.strip() or "main"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "HIVE-Repository-Refresh/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = settings.github_token.strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"https://api.github.com/repos/{github_slug}/zipball/{branch}"
    limit = max(1, int(settings.max_upload_bytes))
    timeout = float(settings.repository_github_download_timeout_seconds)
    content = bytearray()
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > limit:
                    raise ValueError(
                        f"GitHub archive for {github_slug} exceeds MAX_UPLOAD_BYTES ({limit} bytes)"
                    )
    if not content:
        raise ValueError(f"GitHub returned an empty archive for {github_slug}")
    return bytes(content)


def _persist_job(settings: Settings, payload: dict[str, Any]) -> None:
    store = D1MetadataStore(settings)
    if not store.enabled:
        return
    try:
        result = store.upsert_metadata(
            item_id=f"repository-refresh:{payload['job_id']}",
            lane=_REFRESH_LANE,
            source_type=_REFRESH_SOURCE_TYPE,
            source_id=str(payload["job_id"]),
            title="Monthly governed repository refresh",
            url=None,
            metadata=payload,
        )
        if not result.get("ok"):
            logger.warning(
                "repository_refresh_persistence_failed job_id=%s error=%s",
                payload.get("job_id"),
                result.get("error") or "D1 metadata write returned ok=false",
                extra={
                    "event": "repository_refresh_persistence_failed",
                    "job_id": str(payload.get("job_id") or ""),
                },
            )
    except Exception as exc:  # noqa: BLE001 - refresh execution remains fail-open
        # The refresh job still runs if observability persistence has a transient
        # fault; the API's in-process state remains authoritative for this run.
        logger.warning(
            "repository_refresh_persistence_failed job_id=%s error_type=%s error=%s",
            payload.get("job_id"),
            type(exc).__name__,
            exc,
            extra={
                "event": "repository_refresh_persistence_failed",
                "job_id": str(payload.get("job_id") or ""),
                "error_type": type(exc).__name__,
            },
        )


def _set_job(settings: Settings, job_id: str, **changes: Any) -> dict[str, Any]:
    with _JOB_LOCK:
        job = dict(_JOBS.get(job_id) or {"job_id": job_id})
        job.update(changes)
        job["updated_at"] = _now_iso()
        _JOBS[job_id] = job
        # Keep memory bounded on long-running services.
        while len(_JOBS) > _MAX_JOBS:
            oldest = min(_JOBS.values(), key=lambda item: str(item.get("created_at") or ""))
            _JOBS.pop(str(oldest.get("job_id")), None)
        snapshot = dict(job)
    _persist_job(settings, snapshot)
    return snapshot


def _stored_job(settings: Settings, job_id: str) -> dict[str, Any] | None:
    store = D1MetadataStore(settings)
    if not store.enabled:
        return None
    try:
        result = store.list_metadata(lane=_REFRESH_LANE, limit=_MAX_JOBS)
    except Exception as exc:  # noqa: BLE001 - callers can fall back to in-process state
        logger.warning(
            "repository_refresh_persistence_read_failed job_id=%s error_type=%s error=%s",
            job_id,
            type(exc).__name__,
            exc,
            extra={
                "event": "repository_refresh_persistence_read_failed",
                "job_id": job_id,
                "error_type": type(exc).__name__,
            },
        )
        return None
    raw_items = result.get("items")
    if not result.get("ok") or not isinstance(raw_items, list):
        return None
    for raw_row in raw_items:
        if not isinstance(raw_row, dict) or str(raw_row.get("source_id") or "") != job_id:
            continue
        raw_metadata = raw_row.get("metadata")
        if isinstance(raw_metadata, dict):
            return cast(dict[str, Any], raw_metadata)
    return None


def get_refresh_job(settings: Settings, job_id: str) -> dict[str, Any] | None:
    with _JOB_LOCK:
        local = _JOBS.get(job_id)
        task = _TASKS.get(job_id)
        if local is not None:
            payload = dict(local)
            # A process can lose a background task only across a restart or an
            # unexpected task cancellation. Do not leave MAST polling "running"
            # forever if that happens.
            if payload.get("status") == "running" and task is not None and task.done():
                payload = _set_job(
                    settings,
                    job_id,
                    status="failed",
                    finished_at=_now_iso(),
                    error="Repository refresh worker stopped before terminal completion.",
                )
            return payload

    stored = _stored_job(settings, job_id)
    if stored is None:
        return None
    if stored.get("status") in {"accepted", "running"}:
        changes = dict(stored)
        changes.pop("job_id", None)
        changes.update(
            status="failed",
            finished_at=_now_iso(),
            error="HIVE restarted while this repository refresh job was active; rerun the refresh.",
        )
        stored = _set_job(settings, job_id, **changes)
    return stored


def active_refresh_job() -> str | None:
    with _JOB_LOCK:
        for job_id, payload in _JOBS.items():
            if payload.get("status") in {"accepted", "running"}:
                task = _TASKS.get(job_id)
                if task is None or not task.done():
                    return job_id
    return None


async def _run_refresh_job(
    settings: Settings,
    job_id: str,
    sources: dict[str, str],
    ingest: IngestCallback,
) -> None:
    _set_job(settings, job_id, status="running", started_at=_now_iso())
    results: list[dict[str, Any]] = []
    try:
        for repository_id, slug in sources.items():
            started = _now_iso()
            stage = "download"
            try:
                downloaded = await download_github_archive(settings, slug)
                stage = "ingestion"
                if sage_github_archive.selected(settings):
                    if (not isinstance(downloaded, sage_github_archive.VerifiedGitHubArchive)
                            or downloaded.repository != slug):
                        raise ValueError("Verified SAGE archive receipt unavailable")
                    payload = await ingest(downloaded.content, f"{repository_id}-main.zip", repository_id,
                                           downloaded.revision)
                else:
                    if not isinstance(downloaded, bytes):
                        raise ValueError("Unexpected unverified archive receipt")
                    payload = await ingest(downloaded, f"{repository_id}-main.zip", repository_id)
                raw_pipeline = payload.get("pipeline")
                pipeline: dict[str, Any] = (
                    cast(dict[str, Any], raw_pipeline) if isinstance(raw_pipeline, dict) else {}
                )
                raw_intelligence = pipeline.get("intelligence")
                intelligence: dict[str, Any] = (
                    cast(dict[str, Any], raw_intelligence)
                    if isinstance(raw_intelligence, dict)
                    else {}
                )
                raw_memory = pipeline.get("memory_seed")
                memory: dict[str, Any] = (
                    cast(dict[str, Any], raw_memory) if isinstance(raw_memory, dict) else {}
                )
                raw_qa = pipeline.get("qa")
                qa: dict[str, Any] = cast(dict[str, Any], raw_qa) if isinstance(raw_qa, dict) else {}
                raw_council = pipeline.get("council")
                council: dict[str, Any] = (
                    cast(dict[str, Any], raw_council) if isinstance(raw_council, dict) else {}
                )
                raw_ai_search = pipeline.get("ai_search")
                ai_search: dict[str, Any] = (
                    cast(dict[str, Any], raw_ai_search) if isinstance(raw_ai_search, dict) else {}
                )
                ok = bool(pipeline.get("required_stages_ready") is True)
                results.append(
                    {
                        "repository_id": repository_id,
                        "github_repository": slug,
                        "ok": ok,
                        "started_at": started,
                        "finished_at": _now_iso(),
                        "download_status": "success",
                        "ingestion_status": "success" if ok else "setup_incomplete",
                        "current_fingerprint": payload.get("fingerprint"),
                        "indexed_version": payload.get("indexed_version"),
                        "source_commit_sha": payload.get("source_commit_sha"),
                        "source_commit_verified": payload.get("source_commit_verified") is True,
                        "memory_status": "ready" if memory.get("ok") is True else "failed",
                        "qa_status": "ready" if qa.get("ok") is True else "failed",
                        "council_status": "ready" if council.get("ok") is True else "failed",
                        "intelligence_status": "current" if intelligence.get("ok") is True else "failed",
                        "ai_search_status": (
                            "ready"
                            if ai_search.get("ok") is True
                            else ("not_configured" if ai_search.get("skipped") else "failed")
                        ),
                        "pipeline_status": pipeline.get("status"),
                        "finding_count": intelligence.get("finding_count"),
                        "error": None if ok else "Repository Memory/Intelligence setup did not reach ready state.",
                        "retryable": not ok,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        "repository_id": repository_id,
                        "github_repository": slug,
                        "ok": False,
                        "started_at": started,
                        "finished_at": _now_iso(),
                        "download_status": "failed" if stage == "download" else "success",
                        "ingestion_status": "not_started" if stage == "download" else "failed",
                        "current_fingerprint": None,
                        "memory_status": "not_ready",
                        "qa_status": "not_ready",
                        "council_status": "not_ready",
                        "intelligence_status": "not_ready",
                        "ai_search_status": "not_ready",
                        "error": str(exc),
                        "retryable": True,
                    }
                )
            _set_job(settings, job_id, results=list(results), completed_count=len(results))

        failures = [item for item in results if not item.get("ok")]
        _set_job(
            settings,
            job_id,
            status="completed" if not failures else "completed-with-failures",
            finished_at=_now_iso(),
            results=results,
            completed_count=len(results),
            failed_count=len(failures),
            ok=not failures,
        )
    except Exception as exc:  # noqa: BLE001
        _set_job(
            settings,
            job_id,
            status="failed",
            finished_at=_now_iso(),
            results=results,
            completed_count=len(results),
            failed_count=max(1, len(sources) - len(results)),
            ok=False,
            error=str(exc),
        )
    finally:
        with _JOB_LOCK:
            _TASKS.pop(job_id, None)


def _latest_monthly_due(now: datetime) -> datetime:
    """Last scheduled second Saturday 19:00 in the scheduler's local zone."""
    local = now.astimezone(ZoneInfo("Europe/London"))
    first = local.replace(day=1, hour=19, minute=0, second=0, microsecond=0)
    due = first + timedelta(days=(5 - first.weekday()) % 7 + 7)
    if local < due:
        first = (first - timedelta(days=1)).replace(day=1)
        due = first + timedelta(days=(5 - first.weekday()) % 7 + 7)
    return due.astimezone(UTC)


def _overdue_sources(settings: Settings, sources: dict[str, str], now: datetime) -> tuple[dict[str, str], str]:
    """Read complete bounded durable receipts; never infer failure from missing data."""
    due = _latest_monthly_due(now)
    period = due.astimezone(ZoneInfo("Europe/London")).strftime("%Y-%m")
    if now < due + timedelta(hours=24):
        return {}, period
    store = D1MetadataStore(settings)
    result = store.query(
        """SELECT metadata_json FROM hive_ecosystem_metadata
           WHERE lane = ? AND source_type = ?
           AND (created_at >= ? OR json_extract(metadata_json, '$.status') IN ('accepted', 'running'))
           LIMIT 501""",
        [_REFRESH_LANE, _REFRESH_SOURCE_TYPE, due.isoformat()],
    )
    raw = result.get("result")
    items = raw[0].get("results") if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict) else None
    if result.get("ok") is not True or not isinstance(items, list) or len(items) > 500:
        raise RuntimeError("Monthly recovery requires a complete durable refresh receipt inventory")
    covered: set[str] = set()
    for row in items:
        try:
            metadata = json.loads(row["metadata_json"])
            if not isinstance(metadata, dict):
                raise ValueError("invalid receipt")
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Monthly recovery encountered a malformed durable refresh receipt") from error
        try:
            created = datetime.fromisoformat(metadata["created_at"])
            if created.tzinfo is None:
                raise ValueError("missing timezone")
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Monthly recovery encountered an invalid receipt timestamp") from error
        if metadata.get("status") in {"accepted", "running"}:
            raise RuntimeError("A durable governed repository refresh is already running or requires reconciliation")
        if created < due:
            continue
        results = metadata.get("results")
        if metadata.get("status") not in {"completed", "completed-with-failures"} or not isinstance(results, list):
            raise RuntimeError("Monthly recovery encountered an uncertain refresh outcome")
        for entry in results:
            if not isinstance(entry, dict):
                raise RuntimeError("Monthly recovery encountered a malformed repository result")
            if entry.get("ok") is True and entry.get("repository_id") in sources:
                covered.add(entry["repository_id"])
    return {repo: slug for repo, slug in sources.items() if repo not in covered}, period


def _claim_overdue_job(settings: Settings, job_id: str, payload: dict[str, Any]) -> None:
    """Claim an admission identity before execution; unknown means no replay."""
    store = D1MetadataStore(settings)
    result = store.insert_metadata_if_absent(
        item_id=f"repository-refresh:{job_id}", lane=_REFRESH_LANE,
        source_type=_REFRESH_SOURCE_TYPE, source_id=job_id,
        title="Governed repository refresh admission", url=None, metadata=payload,
    )
    raw = result.get("result")
    meta = raw[0].get("meta") if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict) else None
    if result.get("ok") is not True or not isinstance(meta, dict) or meta.get("changes") != 1:
        raise RuntimeError("Monthly recovery claim was not newly acquired; reconcile existing receipt before retry")


def start_refresh_job(settings: Settings, ingest: IngestCallback, *, missing_only: bool = False, recover_overdue: bool = False) -> dict[str, Any]:
    require_request_scope(settings)
    configuration = refresh_configuration(settings)
    if sage_github_read.selected(settings) and not sage_github_archive.selected(settings):
        raise RuntimeError("GitHub archive refresh is held pending separate SAGE ZIP acceptance.")
    if not settings.repository_github_refresh_enabled:
        raise RuntimeError("Monthly repository refresh is disabled")
    if not configuration.get("configured"):
        missing = configuration.get("missing_repository_ids") or []
        unexpected = configuration.get("unexpected_repository_ids") or []
        if missing or unexpected:
            raise RuntimeError(
                "Monthly repository refresh catalogue is incomplete: "
                f"missing={missing}, unexpected={unexpected}"
            )
        if not sage_github_archive.configured(settings):
            raise RuntimeError("GITHUB_TOKEN is required for governed repository refresh")
        raise RuntimeError("Monthly repository refresh configuration is incomplete")
    sources = github_sources(settings)
    if active_refresh_job() is not None:
        raise RuntimeError("A governed repository refresh is already running")
    # An independent daily bootstrap fills only missing durable registrations.
    # Registered repositories are never reprocessed merely because a probe ran;
    # the existing monthly refresh remains responsible for full Intelligence QA.
    if recover_overdue and not missing_only:
        raise ValueError("Overdue recovery requires bootstrap mode")
    period = None
    if missing_only:
        missing = {repo_id: slug for repo_id, slug in sources.items() if get_repository(repo_id) is None}
        if recover_overdue and not missing:
            sources, period = _overdue_sources(settings, sources, datetime.now(UTC))
        else:
            sources = missing

    job_id = f"overdue-{period}" if period and sources else uuid.uuid4().hex
    changes = dict(
        created_at=_now_iso(), status="accepted", repository_count=len(sources),
        completed_count=0, failed_count=0, results=[], ok=None,
        recovery_period=period if sources else None,
    )
    if sources and (period or D1MetadataStore(settings).enabled):
        _claim_overdue_job(settings, job_id, {"job_id": job_id, **changes})
    payload = _set_job(settings, job_id, **changes)
    if not sources:
        completed = _set_job(
            settings, job_id, status="completed", finished_at=_now_iso(),
            completed_count=0, failed_count=0, ok=True,
        )
        if settings.hive_work_custody_enabled and not exact_terminal_metadata(
            settings, f"repository-refresh:{job_id}", _REFRESH_LANE, _REFRESH_SOURCE_TYPE,
            job_id, frozenset({"completed"}),
        ):
            raise RuntimeError("Repository refresh terminal custody is unverified")
        return completed

    async def terminal_receipt() -> bool:
        return await asyncio.to_thread(
            exact_terminal_metadata, settings, f"repository-refresh:{job_id}", _REFRESH_LANE,
            _REFRESH_SOURCE_TYPE, job_id, frozenset({"completed", "completed-with-failures", "failed"}),
        )
    task = spawn_custodied_task(settings, _run_refresh_job(settings, job_id, sources, ingest), terminal_receipt)
    with _JOB_LOCK:
        _TASKS[job_id] = task
    return payload

from __future__ import annotations

import asyncio
import datetime as dt
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse

from app.core.config import Settings, get_settings
from app.core.security import require_admin
from app.core.version import BUILD_STAGE
from app.services.llm_spend import read_spend_report
from app.services import model_registry
from app.services.ops_events import delete_all_ops_events, delete_ops_event, list_ops_events
from app.services.providers.registry import discover_providers
from app.services.repo_health import build_repo_health_report
from app.services.restricted_workspace import read_restricted_workspace_status
from app.services.github_repository_status import read_github_repository_status
from app.services.production_manager import build_production_manager_report
from app.services.lifecycle_reports import generate_and_store_weekly_report, list_weekly_reports, read_latest_weekly_report, read_repository_html, read_weekly_html, verified_open_review_snapshot
from app.services.repo_hygiene import repo_hygiene_report
from app.storage.d1 import D1MetadataStore
from app.storage.r2 import R2Storage
from app.storage.sql_store import SqlStore

router = APIRouter(tags=["system"], dependencies=[Depends(require_admin)])


@router.get("/system/llm-spend")
def llm_spend(response: Response, date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
              settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """Read private account spend through the existing authenticated HIVE gateway."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return read_spend_report(R2Storage(settings), settings.r2_bucket_meta_system, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Choose a valid completed reporting date") from exc


@router.get("/system/repo-hygiene")
def repo_hygiene(
    include_hashes: bool = Query(True),
    max_files: int = Query(5000, ge=100, le=20000),
) -> dict[str, object]:
    """Return duplicate/orphan file candidates for review.

    This endpoint is intentionally read-only. It is useful for HIVE release
    hygiene checks and MAST reporting, but v1.13 never deletes repo files.
    """

    return repo_hygiene_report(include_hashes=include_hashes, max_files=max_files)


@router.get("/system/repo-health")
async def repo_health(
    force_refresh: bool = Query(False),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Return compact liveness/readiness status for the governed repo ecosystem."""

    return await build_repo_health_report(settings, force_refresh=force_refresh)


@router.get("/system/production-manager")
async def production_manager(
    force_refresh: bool = Query(False),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Return HIVE's authoritative ecosystem production decision."""

    return await build_production_manager_report(settings, force_refresh=force_refresh)


@router.get("/system/sage-repository-evidence")
def sage_repository_evidence(request: Request, response: Response,
                             settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """Read-only SAGE observer evidence, not a governed repair repository."""
    response.headers["Cache-Control"] = "private, no-store"
    if (request.scope.get("query_string") or request.headers.get("content-length") not in (None, "0")
            or "transfer-encoding" in request.headers):
        raise HTTPException(status_code=400, detail="Observer accepts no inputs",
                            headers={"Cache-Control": "private, no-store"})
    return D1MetadataStore(settings).read_sage_repository_observer()


@router.get("/system/github-repository-status")
async def github_repository_status(
    response: Response, settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Read recent GitHub PR outcomes without changing reviews or merge state."""
    response.headers["Cache-Control"] = "private, no-store"
    return await read_github_repository_status(settings)


@router.get("/system/restricted-workspace/capability")
async def restricted_workspace_capability(
    request: Request, response: Response, settings: Settings = Depends(get_settings),
) -> dict[str, str | bool]:
    """Read inactive policy status; the admin bearer is not operator identity."""
    response.headers["Cache-Control"] = "private, no-store"
    if (
        request.scope.get("query_string")
        or request.headers.get("content-length") not in (None, "0")
        or "transfer-encoding" in request.headers
    ):
        raise HTTPException(
            status_code=400, detail="Workspace status accepts no inputs",
            headers={"Cache-Control": "private, no-store"},
        )
    return await read_restricted_workspace_status(settings)


@router.get("/system/lifecycle-reports/current")
def current_lifecycle_report(settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """Read the current ISO-week report assembled from all eight repositories."""
    now = dt.datetime.now(dt.timezone.utc).isocalendar()
    key = f"reports/weekly/{now.year}-W{now.week:02d}.json"
    try:
        key, report = read_latest_weekly_report(R2Storage(settings), now.year, now.week)
        return {
            "ok": True, "available": True, "report": report, "r2_key": key,
            "scope": "historical_weekly_snapshot", "live_status_verified": False,
            "observed_at": report.get("generated_at"),
            "served_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        }
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        return {"ok": True, "available": False, "report": None, "r2_key": key, "reason": type(exc).__name__}


@router.get("/system/lifecycle-reports/html", response_class=HTMLResponse)
def weekly_lifecycle_report_html(
    year: int = Query(..., ge=2000, le=9999),
    week: int = Query(..., ge=1, le=53),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Serve the stored weekly HTML report for viewing from HIVE-UI."""
    try:
        content = read_weekly_html(R2Storage(settings), year, week)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Weekly report is not available") from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Weekly report could not be read") from exc
    return HTMLResponse(
        content=content,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/system/lifecycle-reports/repository-html", response_class=HTMLResponse)
def weekly_repository_lifecycle_report_html(
    year: int = Query(..., ge=2000, le=9999),
    week: int = Query(..., ge=1, le=53),
    repository: str = Query(..., min_length=1, max_length=64),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Serve one of the eight stored weekly repository overviews."""
    try:
        content = read_repository_html(R2Storage(settings), year, week, repository)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Repository report is not available") from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Repository report could not be read") from exc
    return HTMLResponse(
        content=content,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.post("/system/lifecycle-reports/weekly")
async def generate_weekly_lifecycle_report(settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """Assemble current-head evidence and persist an immutable observation snapshot."""
    now = dt.datetime.now(dt.timezone.utc).isocalendar()
    return await asyncio.to_thread(generate_and_store_weekly_report, R2Storage(settings), now.year, now.week)


@router.get("/system/lifecycle-reports/history")
def lifecycle_report_history(limit: int = Query(12, ge=1, le=52), settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """List compact summaries for durable weekly overview history."""
    try:
        items = list_weekly_reports(R2Storage(settings), limit)
        return {"ok": True, "count": len(items), "items": items}
    except RuntimeError as exc:
        return {"ok": False, "count": 0, "items": [], "error": type(exc).__name__}


@router.get("/system/lifecycle-reviews")
def lifecycle_reviews(response: Response, settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """List durable HIVE review records that require a decision."""
    response.headers["Cache-Control"] = "no-store, max-age=0"
    try:
        snapshot = verified_open_review_snapshot(R2Storage(settings))
        return snapshot
    except RuntimeError as exc:
        return {"ok": False, "count": 0, "items": [], "error": type(exc).__name__}



@router.get("/system/ops-events")
async def ops_events(
    limit: int = Query(50, ge=1, le=200),
    severity: str | None = Query(None),
    service: str | None = Query(None),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Return recent redacted operational events for the HIVE-UI Ops page."""

    result = await asyncio.to_thread(
        list_ops_events, settings, limit=limit, severity=severity, service=service
    )
    if not result.get("ok"):
        raise HTTPException(
            status_code=503,
            detail="Operational event storage is unavailable; incident inbox state is unknown.",
            headers={"Retry-After": "1"},
        )
    return result


@router.delete("/system/ops-events")
def delete_system_ops_events(
    event_id: str | None = Query(None, min_length=1, max_length=160),
    clear_all: bool = Query(False),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Delete one event or explicitly clear the operational-event inbox."""
    if bool(event_id) == clear_all:
        raise HTTPException(
            status_code=400,
            detail="Specify exactly one of event_id or clear_all=true.",
        )
    try:
        if event_id:
            return delete_ops_event(settings, event_id)
        return delete_all_ops_events(settings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/system/runtime-stats")
async def runtime_stats(settings: Settings = Depends(get_settings)) -> dict[str, object]:
    """Return live runtime statistics for the Operations dashboard.

    All values are derived from actual runtime state — never placeholders.
    This endpoint is intentionally limited to system runtime state. Repository
    estate status belongs to /system/repo-health and the Repositories overview,
    preventing Operations from duplicating repository ownership or freshness.
    """
    sql = SqlStore(settings)
    d1 = D1MetadataStore(settings)
    r2 = R2Storage(settings)

    # Model Registry: live category counts from in-process registry
    reg = model_registry.list_categories()
    total_registered_models = sum(len(models) for models in reg.values())
    categories_with_models = [cat for cat, models in reg.items() if models]
    coding_models = model_registry.get_ranked_models("coding")
    default_coding_model = next(
        (model.model_id for model in coding_models if model.score >= settings.model_registry_min_visible_score),
        None,
    )

    # Provider Framework: discover live configured providers
    providers = discover_providers(settings)
    provider_names = [p.name for p in providers]

    # Storage health summary (read-only, non-blocking)
    sql_probe = {"enabled": sql.enabled, "dialect": sql.dialect if sql.enabled else None}
    d1_probe = {"enabled": d1.enabled}
    r2_probe = {
        "enabled": r2.enabled,
        "write_enabled": r2.write_enabled,
        "bucket": settings.cf_r2_bucket or None,
    }

    return {
        "ok": True,
        "build": BUILD_STAGE,
        "sampled_at": time.time(),
        "model_registry": {
            "total_models": total_registered_models,
            "categories_populated": categories_with_models,
            "default_coding_model": default_coding_model,
        },
        "providers": {
            "count": len(providers),
            "names": provider_names,
        },
        "storage": {
            "sql": sql_probe,
            "d1": d1_probe,
            "r2": r2_probe,
        },
        "ops_events": {
            "ingest_enabled": settings.ops_event_ingest_enabled,
            "memory_limit": settings.ops_event_memory_limit,
        },
    }

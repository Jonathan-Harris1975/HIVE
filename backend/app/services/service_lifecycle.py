"""Transparent Koyeb wake-up orchestration for lifecycle-aware services.

HIVE polls each service's own readiness. Guarded RAMS wake requests go to
MAST through a bounded private R2 request; only the independent MAST scheduler
may mutate RAMS provider power. Existing AIMS/legacy RAMS paths are unchanged.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from uuid import uuid4
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from app.core.config import Settings
from app.services.koyeb_control import KoyebControlError, service_action
from app.services import sage_koyeb, sage_service_health
from app.storage.r2 import R2Storage

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]] | None

MANAGED_SERVICES = {
    "AIMS": "aims",
    "RAMS": "rams",
}


class ServiceLifecycleError(RuntimeError):
    """Base error for wake-up orchestration failures."""


class UnknownServiceError(ServiceLifecycleError):
    pass


class ServiceWakeTimeout(ServiceLifecycleError):
    def __init__(self, repo: str, elapsed_seconds: float, attempts: int):
        super().__init__(
            f"{repo} did not become healthy within {elapsed_seconds:.0f}s ({attempts} attempts)."
        )
        self.repo = repo
        self.elapsed_seconds = elapsed_seconds
        self.attempts = attempts


class ServiceResumeError(ServiceLifecycleError):
    pass


@dataclass
class WakeResult:
    repo: str
    ready: bool
    already_online: bool
    attempts: list[dict[str, Any]] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    mast_resume_response: dict[str, Any] | None = None  # backwards-compatible payload field


def _health_url_for(settings: Settings, repo: str) -> str:
    if repo.upper() == "AIMS":
        return (settings.aims_health_url or "").strip()
    if repo.upper() == "RAMS":
        return (settings.rams_health_url or "").strip()
    raise UnknownServiceError(f"Unknown service: {repo}")


def _service_id_for(settings: Settings, repo: str) -> str:
    if repo.upper() == "AIMS":
        return settings.koyeb_service_id_aims.strip()
    if repo.upper() == "RAMS":
        return settings.koyeb_service_id_rams.strip()
    raise UnknownServiceError(f"Unknown service: {repo}")


async def _probe_healthy(client: httpx.AsyncClient, url: str, *, follow_redirects: bool = True) -> tuple[bool, dict[str, Any]]:
    if not url:
        return False, {"ok": False, "reason": "health-url-not-configured"}
    started = time.perf_counter()
    try:
        response = await client.get(url, headers={"Accept": "application/json"}, follow_redirects=follow_redirects)
        latency_ms = round((time.perf_counter() - started) * 1000)
        ok = 200 <= response.status_code < (400 if follow_redirects else 300)
        return ok, {"ok": ok, "http_status": response.status_code, "latency_ms": latency_ms}
    except httpx.HTTPError as exc:
        latency_ms = round((time.perf_counter() - started) * 1000)
        return False, {"ok": False, "reason": exc.__class__.__name__, "latency_ms": latency_ms}


async def _probe_private_rams(client: httpx.AsyncClient, settings: Settings) -> tuple[bool, dict[str, Any]]:
    """Never label a drained RAMS boot ready from its unauthenticated liveness."""
    token = (settings.rams_readiness_bearer_token or settings.rams_health_bearer_token or settings.rams_api_key).strip()
    if not token:
        raise ServiceResumeError("RAMS private readiness credential is not configured.")
    try:
        response = await client.get(settings.rams_readiness_url, headers={"Authorization": f"Bearer {token}"},
                                    follow_redirects=False)
    except httpx.HTTPError as exc:
        return False, {"ok": False, "reason": exc.__class__.__name__}
    if response.status_code in {401, 403}:
        raise ServiceResumeError("RAMS readiness authentication was rejected.")
    try:
        payload = response.json()
    except (ValueError, TypeError):
        payload = {}
    ready = response.status_code == 200 and isinstance(payload, dict) and payload.get("status") == "ready"
    return ready, {"ok": ready, "http_status": response.status_code}


async def _request_guarded_rams_wake(settings: Settings) -> dict[str, Any]:
    """Publish a short-lived wake request; never give HIVE RAMS power custody."""
    bucket = settings.r2_bucket_meta_system.strip()
    prefix = settings.mast_state_object_key.strip().rstrip("/")
    if not bucket or not prefix or any(part in {"", ".", ".."} for part in prefix.split("/")):
        raise ServiceResumeError("RAMS guarded wake storage is not configured.")
    request = {"version": 1, "service": "rams", "requestId": uuid4().hex,
               "requestedAt": datetime.now(timezone.utc).isoformat()}
    try:
        storage = R2Storage(settings)
        receipt = await asyncio.to_thread(storage.client().put_object, Bucket=bucket,
                                Key=f"{prefix}/rams-wake-request-v1.json", Body=json.dumps(request).encode(),
                                ContentType="application/json", CacheControl="no-store")
        if not isinstance(receipt, dict) or not receipt.get("ETag"):
            raise RuntimeError("guarded wake write receipt missing")
    except Exception as exc:
        raise ServiceResumeError("RAMS guarded wake request was not confirmed; direct resume is disabled.") from exc
    return {"ok": True, "service": "rams", "transport": "mast-guarded-wake-request"}


async def request_service_resume(
    client: httpx.AsyncClient, settings: Settings, repo: str
) -> dict[str, Any]:
    """Request a guarded or legacy service wake; never bypass guarded RAMS."""
    if repo.upper() == "RAMS" and settings.rams_guarded_wake_enabled:
        return await _request_guarded_rams_wake(settings)
    service_key = MANAGED_SERVICES.get(repo.upper())
    if not service_key:
        raise UnknownServiceError(f"Unknown service: {repo}")
    if settings.hive_koyeb_egress_enabled:
        if repo.upper() != "AIMS":
            raise ServiceResumeError("SAGE selected mode requires the independent guarded RAMS wake.")
        try:
            result = await sage_koyeb.request(settings, wake=True)
        except httpx.HTTPError:
            raise ServiceResumeError("SAGE AIMS wake unconfirmed; no direct retry.") from None
        return {**result, "transport": "sage_koyeb"}
    service_id = _service_id_for(settings, repo)
    if not settings.koyeb_token.strip() or not service_id:
        raise ServiceResumeError(
            f"Koyeb wake control for {repo} is not configured. Set KOYEB_TOKEN and "
            f"KOYEB_SERVICE_ID_{repo.upper()} in HIVE."
        )
    try:
        result = await service_action(
            client, token=settings.koyeb_token, service_id=service_id, action="resume"
        )
    except KoyebControlError as exc:
        raise ServiceResumeError(str(exc)) from exc
    return {**result, "service": service_key, "transport": "koyeb_api"}


async def ensure_service_ready(
    settings: Settings,
    repo: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float | None = None,
    poll_interval_seconds: float | None = None,
    on_progress: ProgressCallback = None,
) -> WakeResult:
    """Wake `repo` (AIMS/RAMS) if needed and wait until its health endpoint is ready.

    Transparent to the caller: this is the single entry point other HIVE code should
    use before proxying a request to a lifecycle-aware service. Raises
    `ServiceWakeTimeout` or `ServiceResumeError` on failure; the caller decides how to
    surface that (e.g. HTTP 503 with a retry hint).
    """
    repo_upper = repo.upper()
    if repo_upper not in MANAGED_SERVICES:
        raise UnknownServiceError(f"Unknown service: {repo}")

    # A guarded RAMS wake may complete after the short mailbox admission
    # window: MAST independently reconciles its durable provider/fence intent.
    # Keep polling authenticated readiness; never publish another request.
    default_timeout = (settings.rams_guarded_wake_timeout_seconds
                       if repo_upper == "RAMS" and settings.rams_guarded_wake_enabled
                       else settings.service_wake_timeout_seconds)
    timeout = timeout_seconds if timeout_seconds is not None else default_timeout
    interval = poll_interval_seconds if poll_interval_seconds is not None else settings.service_wake_poll_interval_seconds
    health_url = _health_url_for(settings, repo_upper)

    owns_client = client is None
    active_client = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0), trust_env=not (repo_upper == "AIMS" and settings.aims_private_mesh))
    started = time.monotonic()
    attempts: list[dict[str, Any]] = []

    async def emit(event: dict[str, Any]) -> None:
        if on_progress is not None:
            await on_progress(event)

    async def probe_ready() -> tuple[bool, dict[str, Any]]:
        if sage_service_health.selected(settings):
            try:
                response = await sage_service_health.read(
                    settings, sage_service_health.operation(settings, repo_upper, readiness=True))
                if response.status_code in {401, 403}:
                    raise ServiceResumeError("SAGE service readiness authentication was rejected.")
                payload = response.json()
                ready = (response.status_code == 200 and isinstance(payload, dict)
                         and (payload.get("status") == "ready" or
                              (repo_upper == "AIMS" and payload.get("ready") is True)))
                return ready, {"ok": ready, "http_status": response.status_code}
            except (httpx.HTTPError, ValueError):
                return False, {"ok": False, "reason": "sage-readiness-unavailable"}
        if repo_upper == "RAMS" and settings.rams_private_mesh:
            return await _probe_private_rams(active_client, settings)
        return await _probe_healthy(active_client, health_url, follow_redirects=repo_upper != "RAMS" and not (repo_upper == "AIMS" and settings.aims_private_mesh))

    try:
        healthy, probe = await probe_ready()
        attempts.append({"attempt": 0, "phase": "initial-check", **probe})
        if healthy:
            await emit({"phase": "already-online", "repo": repo_upper})
            return WakeResult(repo=repo_upper, ready=True, already_online=True, attempts=attempts, elapsed_seconds=0.0)

        # An already responding private RAMS can still be drained. Wait for
        # the MAST-owned fence release; do not issue another Koyeb resume.
        already_running = False
        if (repo_upper == "RAMS" and settings.rams_private_mesh and not settings.rams_guarded_wake_enabled
                and not sage_service_health.selected(settings)):
            already_running, _ = await _probe_healthy(active_client, health_url, follow_redirects=False)
        if already_running:
            mast_response = {"ok": True, "transport": "private-readiness-observation"}
        else:
            await emit({"phase": "requesting-resume", "repo": repo_upper})
            try:
                mast_response = await request_service_resume(active_client, settings, repo_upper)
            except ServiceResumeError as exc:
                await emit({"phase": "resume-request-failed", "repo": repo_upper, "error": str(exc)})
                raise

        await emit({"phase": "starting", "repo": repo_upper, "mast_response": mast_response})

        attempt = 0
        while True:
            elapsed = time.monotonic() - started
            if elapsed >= timeout:
                await emit({"phase": "timeout", "repo": repo_upper, "elapsed_seconds": elapsed, "attempts": attempt})
                raise ServiceWakeTimeout(repo_upper, elapsed, attempt)

            await asyncio.sleep(interval)
            attempt += 1
            healthy, probe = await probe_ready()
            attempts.append({"attempt": attempt, "phase": "poll", **probe})
            await emit({
                "phase": "polling",
                "repo": repo_upper,
                "attempt": attempt,
                "elapsed_seconds": round(time.monotonic() - started, 1),
                "healthy": healthy,
            })
            if healthy:
                total_elapsed = time.monotonic() - started
                await emit({"phase": "ready", "repo": repo_upper, "elapsed_seconds": round(total_elapsed, 1)})
                return WakeResult(
                    repo=repo_upper,
                    ready=True,
                    already_online=False,
                    attempts=attempts,
                    elapsed_seconds=total_elapsed,
                    mast_resume_response=mast_response,
                )
    finally:
        if owns_client:
            await active_client.aclose()

"""Exact HIVE wake entrypoint regression for a slow guarded private RAMS boot."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api import service_actions
from app.core.config import Settings
from app.services import service_lifecycle


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,ready_at,expect_ready,expected_elapsed", [
    ("guarded", 177, True, 177),
    ("guarded", 999, False, 360),
    ("legacy", 177, False, 150),
    ("aims", 177, False, 150),
])
async def test_ticket_waits_for_slow_guarded_fence_release_without_reissuing_wake(
    monkeypatch, mode, ready_at, expect_ready, expected_elapsed,
):
    clock = [0.0]
    async def elapsed_sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(service_lifecycle, "time", SimpleNamespace(monotonic=lambda: clock[0], perf_counter=lambda: clock[0]))
    monkeypatch.setattr(service_lifecycle, "asyncio", SimpleNamespace(sleep=elapsed_sleep))
    settings = Settings(_env_file=None, app_env="test", rams_private_mesh=mode == "guarded",
                        rams_guarded_wake_enabled=mode == "guarded", rams_base_url="http://rams.example.internal:8000",
                        rams_health_bearer_token="fixture-token", aims_health_url="https://aims.example/health",
                        **({"rams_health_url": "https://rams.example/health"} if mode != "guarded" else {}))
    if mode == "guarded":
        # The ordinary legacy requests retain public liveness; guarded uses private readiness only.
        assert settings.rams_readiness_url.endswith("/readiness")
    repo = "AIMS" if mode == "aims" else "RAMS"
    wake = AsyncMock(return_value={"ok": True, "transport": "mast-guarded-wake-request"})
    monkeypatch.setattr(service_lifecycle, "request_service_resume", wake)
    monkeypatch.setattr(service_actions, "clear_repo_health_cache", lambda: None)
    calls = []
    async def handler(request):
        calls.append(request)
        if mode == "guarded":
            assert request.url.path == "/readiness"
            assert request.headers["authorization"] == "Bearer fixture-token"
        return httpx.Response(200 if clock[0] >= ready_at else 503,
                              json={"status": "ready" if clock[0] >= ready_at else "starting"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(service_lifecycle.httpx, "AsyncClient", lambda **kwargs: client)
    ticket_id = "cold-budget-fixture"
    service_actions._WAKE_TICKETS[ticket_id] = {"status": "running", "phase": "queued", "events": []}
    try:
        await service_actions._run_wake_ticket(ticket_id, repo, settings)
        ticket = service_actions._WAKE_TICKETS[ticket_id]
        assert ticket["status"] == ("ready" if expect_ready else "timeout")
        assert clock[0] == expected_elapsed
        wake.assert_awaited_once()
        assert len(calls) > 1
    finally:
        service_actions._WAKE_TICKETS.pop(ticket_id, None)


@pytest.mark.asyncio
async def test_explicit_short_timeout_preserved_for_guarded_rams(monkeypatch):
    clock = [0.0]
    async def elapsed_sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(service_lifecycle, "time", SimpleNamespace(monotonic=lambda: clock[0], perf_counter=lambda: clock[0]))
    monkeypatch.setattr(service_lifecycle, "asyncio", SimpleNamespace(sleep=elapsed_sleep))
    settings = Settings(_env_file=None, app_env="test", rams_guarded_wake_enabled=True, rams_private_mesh=True,
                        rams_base_url="http://rams.example.internal:8000", rams_health_bearer_token="fixture-token")
    wake = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(service_lifecycle, "request_service_resume", wake)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
        with pytest.raises(service_lifecycle.ServiceWakeTimeout):
            await service_lifecycle.ensure_service_ready(settings, "RAMS", client=client, timeout_seconds=15)
    assert clock[0] == 15
    wake.assert_awaited_once()

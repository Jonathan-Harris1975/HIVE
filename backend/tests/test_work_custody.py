from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core import work_custody as custody


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{
        "hive_work_custody_enabled": True,
        "hive_work_custody_token": "c" * 43,
        **overrides,
    })


def mocked_receiver(monkeypatch, *, fail_action: str | None = None, wrong_receipt: bool = False):
    requests = []
    original = httpx.AsyncClient

    async def send(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        action = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        assert request.url.host == "sage.jonathan-harris.online"
        assert request.headers["authorization"] == "Bearer " + "c" * 43
        if action == fail_action:
            return httpx.Response(503)
        if action == "finish":
            assert body.pop("terminal") is True
        return httpx.Response(200, json={"ok": True, **body,
            "state": "admitted" if action == "begin" else "finished",
            **({"workId": "different"} if wrong_receipt else {})})

    def factory(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(custody.httpx, "AsyncClient", factory)
    return requests


async def run_middleware(app, active: Settings, path="/v1/chat/stream"):
    seen = []

    async def send(message):
        seen.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await custody.WorkCustodyMiddleware(app, active)({"type": "http", "method": "GET", "path": path}, receive, send)
    return seen


@pytest.mark.asyncio
async def test_exact_admission_and_terminal_receipts_no_public_fallback(monkeypatch):
    requests = mocked_receiver(monkeypatch)
    lease = await custody.begin_work(settings(), "request")
    assert lease is not None
    await custody.finish_work(settings(), lease)
    assert [r.url.path.rsplit("/", 1)[-1] for r in requests] == ["begin", "finish"]
    assert json.loads(requests[0].content)["workId"] == json.loads(requests[1].content)["workId"]


@pytest.mark.asyncio
async def test_rejected_or_ambiguous_admission_does_not_execute(monkeypatch):
    requests = mocked_receiver(monkeypatch, wrong_receipt=True)
    called = False

    async def app(*args):
        nonlocal called
        called = True

    result = await run_middleware(app, settings())
    assert result[0]["status"] == 503 and not called
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_stream_holds_lease_through_final_frame_and_actual_app_return(monkeypatch):
    requests = mocked_receiver(monkeypatch)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        assert len(requests) == 1
        await send({"type": "http.response.body", "body": b"last"})
        await asyncio.sleep(0)
        assert len(requests) == 1

    await run_middleware(app, settings())
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_accepted_detached_operation_retains_parent_lease_until_exact_terminal(monkeypatch):
    requests = mocked_receiver(monkeypatch)
    ready = asyncio.Event()
    tasks = []
    active = settings()

    async def detached():
        await ready.wait()

    async def terminal():
        return True

    async def app(scope, receive, send):
        tasks.append(custody.spawn_custodied_task(active, detached(), terminal))
        await send({"type": "http.response.start", "status": 202})
        await send({"type": "http.response.body", "body": b"accepted"})

    assert (await run_middleware(app, active))[0]["status"] == 202
    assert len(requests) == 1
    ready.set()
    await tasks[0]
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_detached_unknown_or_cancelled_operation_never_releases(monkeypatch):
    requests = mocked_receiver(monkeypatch)
    active = settings()
    tasks = []

    async def detached():
        await asyncio.sleep(0)

    async def unverifiable():
        return False

    async def app(scope, receive, send):
        tasks.append(custody.spawn_custodied_task(active, detached(), unverifiable))
        await send({"type": "http.response.start", "status": 202})
        await send({"type": "http.response.body", "body": b"accepted"})

    await run_middleware(app, active)
    await tasks[0]
    assert len(requests) == 1

    async def blocked():
        await asyncio.Event().wait()

    async def app2(scope, receive, send):
        tasks.append(custody.spawn_custodied_task(active, blocked(), unverifiable))
        await send({"type": "http.response.start", "status": 202})
        await send({"type": "http.response.body", "body": b"accepted"})

    await run_middleware(app2, active)
    await asyncio.sleep(0)
    tasks[1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[1]
    assert len(requests) == 2  # only the two admissions, no terminal release


@pytest.mark.asyncio
async def test_unverified_response_frame_or_error_keeps_durable_custody(monkeypatch):
    requests = mocked_receiver(monkeypatch)

    async def incomplete(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})

    await run_middleware(incomplete, settings())
    assert len(requests) == 1

    async def failed(scope, receive, send):
        await send({"type": "http.response.start", "status": 503})
        await send({"type": "http.response.body", "body": b"failed"})

    await run_middleware(failed, settings())
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_health_probe_and_disabled_mode_preserve_existing_workflow(monkeypatch):
    requests = mocked_receiver(monkeypatch)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"ok"})

    assert (await run_middleware(app, settings(), "/readyz"))[0]["status"] == 200
    assert (await run_middleware(app, settings(hive_work_custody_enabled=False)))[0]["status"] == 200
    assert not requests


@pytest.mark.asyncio
async def test_detached_start_without_request_custody_denied_before_execution():
    async def detached():
        raise AssertionError("must not execute")

    async def terminal():
        return True

    with pytest.raises(custody.WorkCustodyUnavailable):
        custody.spawn_custodied_task(settings(), detached(), terminal)


@pytest.mark.asyncio
async def test_selected_backend_denies_uninstrumented_websocket():
    seen = []

    async def app(*args):
        raise AssertionError("must not execute uninstrumented WebSocket")

    async def send(message):
        seen.append(message)

    async def receive():
        return {"type": "websocket.connect"}

    await custody.WorkCustodyMiddleware(app, settings())({"type": "websocket"}, receive, send)
    assert seen == [{"type": "websocket.close", "code": 1013}]

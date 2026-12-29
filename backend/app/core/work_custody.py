"""Durable work admission via the always-online SAGE policy owner.

This module is opt-in and has no provider power authority. Unknown work
outcomes retain their durable lease; no idle timeout can release real work.
"""
from __future__ import annotations

import asyncio
import logging
import json
import os
import re
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings

logger = logging.getLogger(__name__)
_BASE = "https://sage.jonathan-harris.online/v1/egress/hive/work-custody"
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_BOOT = uuid.uuid4().hex
_KINDS = {"request", "ops-reconciliation"}
_HEALTH = {"/health", "/healthz", "/livez", "/readyz"}
BOOT_CUSTODY_PATH = "/v1/runtime/boot-custody"


class WorkCustodyUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkLease:
    work_id: str
    boot_id: str
    kind: str


def _credential(settings: Settings) -> str:
    token = settings.hive_work_custody_token
    if not _TOKEN.fullmatch(token) or token in {
        settings.admin_bearer_token.strip(), settings.ops_event_ingest_token.strip()
    }:
        raise WorkCustodyUnavailable("HIVE work custody is not configured")
    return token


def boot_custody_proof(settings: Settings) -> dict[str, object] | None:
    """Return only local custody capability evidence; never provider readiness or power authority."""
    if (
        not settings.hive_power_custody_enabled or not settings.hive_work_custody_enabled
        or os.environ.get("HIVE_PAID_AUTHORITY_ENABLED") == "true"
    ):
        return None
    try:
        _credential(settings)
    except WorkCustodyUnavailable:
        return None
    return {
        "ok": True, "version": 1, "bootId": _BOOT,
        "workCustodyEnabled": True, "paidAuthorityInactive": True,
    }


def _exact_boot_probe(scope: Scope) -> bool:
    # No HEAD/POST, query, alias or broader runtime-path admission exemption.
    return (
        scope.get("method") == "GET" and scope.get("path") == BOOT_CUSTODY_PATH
        and scope.get("raw_path", BOOT_CUSTODY_PATH.encode()) == BOOT_CUSTODY_PATH.encode()
        and not scope.get("query_string", b"")
    )


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Ambiguous custody receipt")
        result[key] = value
    return result


async def _exchange(settings: Settings, action: str, lease: WorkLease) -> None:
    token = _credential(settings)
    payload = {"version": 1, "workId": lease.work_id, "bootId": lease.boot_id, "kind": lease.kind}
    if action == "finish":
        payload["terminal"] = True
    try:
        async with asyncio.timeout(5), httpx.AsyncClient(
            timeout=5.0, follow_redirects=False, trust_env=False,
        ) as client, client.stream(
            "POST", f"{_BASE}/{action}", json=payload,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        ) as response:
            if response.status_code != 200 or response.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                raise WorkCustodyUnavailable("HIVE work custody was not acknowledged")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > 2048:
                    raise WorkCustodyUnavailable("HIVE work custody receipt exceeds its bound")
            receipt = json.loads(body, object_pairs_hook=_unique_keys)
        expected = {
            "ok": True, "version": 1, "workId": lease.work_id, "bootId": lease.boot_id,
            "kind": lease.kind, "state": "admitted" if action == "begin" else "finished",
        }
        if not isinstance(receipt, dict) or receipt.get("ok") is not True or type(receipt.get("version")) is not int or receipt != expected:
            raise WorkCustodyUnavailable("HIVE work custody receipt is unverified")
    except (TimeoutError, httpx.HTTPError, ValueError) as error:
        raise WorkCustodyUnavailable("HIVE work custody is unavailable") from error


async def begin_work(settings: Settings, kind: str) -> WorkLease | None:
    if not settings.hive_work_custody_enabled:
        return None
    if kind not in _KINDS:
        raise WorkCustodyUnavailable("Unknown HIVE work custody kind")
    lease = WorkLease(uuid.uuid4().hex, _BOOT, kind)
    # No retry of unknown admission: it could have committed a live lease.
    await _exchange(settings, "begin", lease)
    return lease


async def finish_work(settings: Settings, lease: WorkLease | None) -> None:
    if lease is None:
        return
    try:
        await _exchange(settings, "finish", lease)
    except WorkCustodyUnavailable:
        # A lease is never released locally. An uncertain remote write needs
        # readback by the durable control plane, not another blind operation.
        logger.warning("HIVE terminal work receipt was not acknowledged")


class RequestWorkScope:
    """One durable request lease includes every explicitly registered child.

    Register each detached task synchronously before scheduling it. The
    parent request may return its 202, but its lease remains held until the
    ASGI app and all children have exact terminal evidence. Process loss,
    cancellation, task failure or unknown durable receipt never expires it.
    """

    def __init__(self, settings: Settings, lease: WorkLease) -> None:
        self.settings = settings
        self.lease = lease
        self.pending = 0
        self.request_done = False
        self.uncertain = False
        self.finish_attempted = False

    def register_child(self) -> None:
        if self.request_done or self.finish_attempted:
            raise WorkCustodyUnavailable("Detached HIVE work cannot enter a sealed request")
        self.pending += 1

    async def child_complete(self, known_terminal: bool) -> None:
        self.pending -= 1
        if not known_terminal:
            self.uncertain = True
        await self._maybe_finish()

    async def request_complete(self, known_terminal: bool) -> None:
        self.request_done = True
        if not known_terminal:
            self.uncertain = True
        await self._maybe_finish()

    async def _maybe_finish(self) -> None:
        if self.request_done and self.pending == 0 and not self.uncertain and not self.finish_attempted:
            self.finish_attempted = True
            await finish_work(self.settings, self.lease)


_REQUEST_SCOPE: ContextVar[RequestWorkScope | None] = ContextVar("hive_work_scope", default=None)


def require_request_scope(settings: Settings) -> RequestWorkScope | None:
    scope = _REQUEST_SCOPE.get()
    if settings.hive_work_custody_enabled and (scope is None or scope.request_done):
        raise WorkCustodyUnavailable("Detached HIVE operation requires durable request admission")
    return scope


def spawn_custodied_task(
    settings: Settings, coroutine: Coroutine[Any, Any, None],
    terminal_receipt: Callable[[], Awaitable[bool]], *, name: str | None = None,
) -> asyncio.Task[None]:
    if not settings.hive_work_custody_enabled:
        return asyncio.create_task(coroutine) if name is None else asyncio.create_task(coroutine, name=name)
    try:
        scope = require_request_scope(settings)
        if scope is None:
            raise WorkCustodyUnavailable("Detached HIVE operation has no durable ownership")
        scope.register_child()
    except BaseException:
        coroutine.close()
        raise

    async def run() -> None:
        terminal = False
        try:
            await coroutine
            terminal = await terminal_receipt()
        finally:
            # Cancellation/exception cannot be converted into an idle proof.
            await scope.child_complete(terminal)

    return asyncio.create_task(run(), name=name)


def exact_terminal_metadata(
    settings: Settings, item_id: str, lane: str, source_type: str,
    expected_id: str, statuses: frozenset[str], *, identity_key: str = "job_id",
) -> bool:
    """Never use a process-local fallback to certify detached terminal work."""
    from app.storage.d1 import D1MetadataStore

    store = D1MetadataStore(settings)
    if not store.enabled:
        return False
    try:
        result = store.get_metadata(item_id=item_id)
    except Exception:
        return False
    item = result.get("item")
    if result.get("ok") is not True or not isinstance(item, dict):
        return False
    meta = item.get("metadata")
    return (
        item.get("id") == item_id and item.get("lane") == lane and item.get("source_type") == source_type
        and isinstance(meta, dict) and meta.get(identity_key) == expected_id
        and meta.get("status") in statuses and isinstance(meta.get("finished_at"), str)
        and bool(meta["finished_at"])
    )


class WorkCustodyMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.settings.hive_work_custody_enabled and scope["type"] == "websocket":
            # HIVE's browser WebSocket lives in its separate Cloudflare broker,
            # not this backend. Future WS work needs explicit durable custody.
            await send({"type": "websocket.close", "code": 1013})
            return
        if (not self.settings.hive_work_custody_enabled or scope["type"] != "http"
                or (scope.get("method") in {"GET", "HEAD"} and scope.get("path") in _HEALTH)
                or (self.settings.hive_power_custody_enabled and _exact_boot_probe(scope))):
            await self.app(scope, receive, send)
            return
        try:
            lease = await begin_work(self.settings, "request")
            if lease is None:
                raise WorkCustodyUnavailable("HIVE work admission was not recorded")
        except WorkCustodyUnavailable:
            # ProductionMiddleware still applies its existing response security.
            payload = b'{"code":"work_custody_unavailable","detail":"HIVE work admission is unavailable"}'
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": payload})
            return
        work = RequestWorkScope(self.settings, lease)
        context = _REQUEST_SCOPE.set(work)
        terminal_frame = False
        status = 500
        app_returned = False

        async def observe(message: Message) -> None:
            nonlocal status, terminal_frame
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                terminal_frame = True

        try:
            await self.app(scope, receive, observe)
            app_returned = True
        finally:
            _REQUEST_SCOPE.reset(context)
            await work.request_complete(app_returned and terminal_frame and status < 500)

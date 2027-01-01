"""Operator-only, redacted text relay. No production services use this API."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from app.core.config import Settings, get_settings
from app.core.security import require_admin
from app.services import secure_cloudflare
from app.services.chat_input_boundary import require_credential_free

router = APIRouter(
    prefix="/system/redacted-analysis", dependencies=[Depends(require_admin)], include_in_schema=False,
)
_SCHEMA = "redacted-analysis/v1"
_ORIGIN = "http://aims.zeroth-kara.internal:18768"
_READINESS = "/ops/redacted-analysis/readiness"
_ANALYSE = "/ops/redacted-analysis/analyse"
_PAID_ANALYSE = "/ops/redacted-analysis/paid/analyse"
_PAID_MODE = "paid_zdr"
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
_LENGTH = re.compile(r"[0-9]{1,9}")
_JSON_TYPE = re.compile(r"application/json(?:\s*;\s*charset\s*=\s*utf-8)?", re.IGNORECASE)
_UNSAFE_TEXT = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]|"
    r"[A-Za-z][A-Za-z0-9+.-]{1,20}://|\bwww\.|\bdata:[a-z/;,=]", re.IGNORECASE | re.ASCII,
)
_MAX_BODY = 8_192
_MAX_TEXT = 4_096
_READ_BODY_SECONDS = 3.0
_READINESS_SECONDS = 5.0
_ANALYSIS_SECONDS = 17.0
_ERROR_CODES = {
    "invalid": 400, "secret_detected": 400, "quota_exhausted": 429,
    "disabled": 503, "unverified": 503, "processor_unavailable": 503,
}


def _config(settings: Settings, *, paid: bool = False) -> tuple[str, str]:
    """Enable only after deployment separately verifies encrypted private ingress."""
    if paid and settings.secure_cf_enabled:
        return "disabled", ""
    if settings.app_env.lower() != "production" or not (
        settings.redacted_analysis_paid_enabled if paid else settings.redacted_analysis_enabled
    ):
        return "disabled", ""
    free_token = settings.redacted_analysis_service_token.get_secret_value()
    paid_token = settings.redacted_analysis_paid_service_token.get_secret_value()
    token = paid_token if paid else free_token
    mesh_verified = (
        settings.redacted_analysis_paid_mesh_verified if paid else settings.redacted_analysis_private_mesh_verified
    )
    if (
        not mesh_verified or not _TOKEN.fullmatch(token) or paid and token == free_token
        or len(settings.admin_bearer_token) < 32
        or token in (
            settings.admin_bearer_token, settings.aims_api_key, settings.rams_api_key,
            settings.rams_readiness_bearer_token, settings.rams_health_bearer_token,
            settings.rams_qa_ingest_token, settings.ops_event_ingest_token,
            settings.openrouter_api_key, settings.hive_openrouter_egress_token.get_secret_value(), settings.github_token,
        )
    ):
        return "unverified", ""
    return "ready", token


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _parse(body: bytes | bytearray) -> dict[str, object]:
    value = json.loads(body.decode("utf-8"), object_pairs_hook=_object)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _length(value: str | None, limit: int) -> int | None:
    if value is None:
        return None
    if not _LENGTH.fullmatch(value) or int(value) > limit:
        raise ValueError("Invalid body length")
    return int(value)


def _screen(value: object) -> Literal["invalid", "secret_detected"] | None:
    if (
        not isinstance(value, str) or len(value) > _MAX_TEXT or not value.strip()
        or _UNSAFE_TEXT.search(value) or len(value.encode("utf-8")) > _MAX_TEXT
    ):
        return "invalid"
    try:
        require_credential_free(value)
    except HTTPException:
        return "secret_detected"
    return None


async def _body(request: Request, limit: int) -> bytearray:
    declared = _length(request.headers.get("content-length"), limit)
    data = bytearray()
    async with asyncio.timeout(_READ_BODY_SECONDS):
        async for part in request.stream():
            if len(data) + len(part) > limit:
                raise ValueError("Body too large")
            data.extend(part)
    if declared is not None and len(data) != declared:
        raise ValueError("Wrong body length")
    return data


def _readiness(reason: str) -> dict[str, str | bool]:
    return {
        "schema": _SCHEMA, "enabled": reason == "ready",
        "mode": "redacted_only" if reason == "ready" else "off", "reason": reason,
    }


def _error(reason: str) -> JSONResponse:
    return JSONResponse(
        {"schema": _SCHEMA, "ok": False, "reason": reason},
        status_code=_ERROR_CODES[reason], headers=_HEADERS,
    )


async def _relay(token: str, body: bytes | None, *, paid: bool = False) -> tuple[int, dict[str, object]]:
    """Use only a fixed route and scoped token; never retry or forward caller headers."""
    method, path, timeout = (
        ("GET", _READINESS, _READINESS_SECONDS) if body is None
        else ("POST", _PAID_ANALYSE if paid else _ANALYSE, _ANALYSIS_SECONDS)
    )
    headers = {
        "Authorization": f"Bearer {token}", "Accept": "application/json",
        "Accept-Encoding": "identity", "Cache-Control": "no-store",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    async with asyncio.timeout(timeout), httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False,
    ) as client, client.stream(method, _ORIGIN + path, headers=headers, content=body) as response:
        if response.status_code != 200 and (body is None or response.status_code not in _ERROR_CODES.values()):
            raise ValueError("Unexpected processor status")
        if not _JSON_TYPE.fullmatch(response.headers.get("content-type", "")) or "content-encoding" in response.headers:
            raise ValueError("Unexpected processor response headers")
        declared = _length(response.headers.get("content-length"), _MAX_BODY)
        data = bytearray()
        async for part in response.aiter_raw():
            if len(data) + len(part) > _MAX_BODY:
                raise ValueError("Processor response too large")
            data.extend(part)
        if declared is not None and len(data) != declared:
            raise ValueError("Wrong processor response length")
        return response.status_code, _parse(data)


@router.get("/readiness")
async def readiness(request: Request, settings: Settings = Depends(get_settings)) -> JSONResponse:
    if request.scope["query_string"] or any(
        name in request.headers for name in ("transfer-encoding", "content-encoding")
    ):
        return _error("invalid")
    try:
        await _body(request, 0)
    except (ValueError, TimeoutError, ClientDisconnect):
        return _error("invalid")
    if settings.secure_cf_enabled:
        cf_reason = secure_cloudflare.configuration(settings)
        if cf_reason == "ready":
            cf_reason = "ready" if await secure_cloudflare.ready(settings) else "unverified"
        return JSONResponse(_readiness(cf_reason), headers=_HEADERS)
    reason, token = _config(settings)
    if token:
        reason = "unverified"
        try:
            _, observed = await _relay(token, None)
            for candidate in ("ready", "disabled", "unverified"):
                if type(observed.get("enabled")) is bool and observed == _readiness(candidate):
                    reason = candidate
                    break
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            pass
    return JSONResponse(_readiness(reason), headers=_HEADERS)


@router.post("/analyse")
async def analyse(request: Request, settings: Settings = Depends(get_settings)) -> JSONResponse:
    return await _analyse(request, settings, paid=False)


@router.post("/paid/analyse")
async def paid_analyse(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> JSONResponse:
    return await _analyse(request, settings, paid=True)


async def _analyse(request: Request, settings: Settings, *, paid: bool) -> JSONResponse:
    cloudflare = settings.secure_cf_enabled and not paid
    if cloudflare:
        cf_reason = secure_cloudflare.configuration(settings)
        if cf_reason != "ready":
            return _error(cf_reason)
        token = ""
    else:
        reason, token = _config(settings, paid=paid)
        if not token:
            return _error(reason)
    if (
        request.scope["query_string"] or len(request.headers.getlist("content-type")) != 1
        or not _JSON_TYPE.fullmatch(request.headers.get("content-type", ""))
        or "content-encoding" in request.headers or len(request.headers.getlist("content-length")) > 1
    ):
        return _error("invalid")
    try:
        payload = _parse(await _body(request, _MAX_BODY))
        fields = {"schema", "acknowledged", "text", "mode"} if paid else {"schema", "acknowledged", "text"}
        if (
            set(payload) != fields or payload["schema"] != _SCHEMA or payload["acknowledged"] is not True
            or paid and payload["mode"] != _PAID_MODE
        ):
            return _error("invalid")
        issue = _screen(payload["text"])
        if issue is not None:
            return _error(issue)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, RecursionError, TimeoutError, ClientDisconnect):
        return _error("invalid")
    if cloudflare:
        outcome, result = await secure_cloudflare.analyse(settings, str(payload["text"]))
        if outcome != "ready":
            return _error(outcome)
        if _screen(result) is not None:
            return _error("processor_unavailable")
        return JSONResponse({"schema": _SCHEMA, "ok": True, "result": result}, headers=_HEADERS)
    try:
        status, reply = await _relay(token, body, paid=paid)
        if reply.get("schema") != _SCHEMA:
            return _error("processor_unavailable")
        if status == 200 and set(reply) == {"schema", "ok", "result"} and reply["ok"] is True:
            if _screen(reply["result"]) is None:
                return JSONResponse({"schema": _SCHEMA, "ok": True, "result": reply["result"]}, headers=_HEADERS)
        if set(reply) == {"schema", "ok", "reason"} and reply["ok"] is False:
            upstream_reason = reply["reason"]
            if isinstance(upstream_reason, str) and _ERROR_CODES.get(upstream_reason) == status:
                return _error(upstream_reason)
    except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
        # Fixed outcomes only. Do not persist or reflect input or processor diagnostics.
        pass
    return _error("processor_unavailable")

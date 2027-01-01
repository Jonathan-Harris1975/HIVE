"""Separately invoked public-only HIVE Chat search; off without release."""

from __future__ import annotations

import asyncio
import re
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from app.core.config import Settings, get_settings
from app.core.security import require_admin
from app.services.public_web_search import (
    SearchCapReached,
    SearchUnavailable,
    is_public_query,
    parse_object,
)
from app.services.tavily_public_search import released_key, search_public_tavily

router = APIRouter(
    prefix="/chat/web-search", dependencies=[Depends(require_admin)], include_in_schema=False,
)
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_JSON = re.compile(r"application/json(?:\s*;\s*charset\s*=\s*utf-8)?", re.IGNORECASE)
_MAX_BODY = 1024
# Secondary per-process isolation only. Tavily credit enforcement is provider-side.
_IN_FLIGHT = asyncio.Lock()


def _invalid(code: str = "public_search_invalid") -> JSONResponse:
    return JSONResponse({"detail": {"code": code}}, status_code=400, headers=_HEADERS)


@router.get("/status")
async def public_search_status(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> JSONResponse:
    if request.url.query:
        return _invalid()
    return JSONResponse({"available": released_key(settings) is not None}, headers=_HEADERS)


@router.post("")
async def public_search(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> JSONResponse:
    length = request.headers.get("content-length")
    if (
        request.url.query or not _JSON.fullmatch(request.headers.get("content-type", ""))
        or request.headers.get("content-encoding", "identity").lower() != "identity"
        or (length is not None and (not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > _MAX_BODY))
    ):
        return _invalid()

    data = bytearray()
    try:
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if len(data) + len(chunk) > _MAX_BODY:
                    return _invalid()
                data.extend(chunk)
        if length is not None and len(data) != int(length):
            return _invalid()
        payload = parse_object(data)
    except (TypeError, ValueError, RecursionError, TimeoutError, ClientDisconnect):
        return _invalid()
    query = payload.get("query")
    if payload.keys() != {"query"} or not isinstance(query, str) or not is_public_query(query):
        return _invalid()

    if _IN_FLIGHT.locked():
        return _refusal(429, "public_search_busy")
    async with _IN_FLIGHT:
        key = released_key(settings)
        if key is None:
            return _refusal(503, "public_search_unavailable")
        try:
            if settings.hive_tavily_egress_enabled:
                results = await search_public_tavily(query, api_key=key, sage=True)
            else:
                results = await search_public_tavily(query, api_key=key)
        except SearchCapReached:
            return _refusal(429, "public_search_quota")
        except SearchUnavailable:
            return _refusal(502, "public_search_provider_unavailable")
    return JSONResponse({"provider": "Tavily", "results": results}, headers=_HEADERS)


def _refusal(status: int, code: str) -> JSONResponse:
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=_HEADERS)

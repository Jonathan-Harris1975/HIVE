"""Ordinary HIVE Chat public-search boundary; default and currently always off."""

from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from app.core.security import require_admin
from app.services.public_web_search import is_public_query, parse_object

router = APIRouter(
    prefix="/chat/web-search", dependencies=[Depends(require_admin)], include_in_schema=False,
)
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_JSON = re.compile(r"application/json(?:\s*;\s*charset\s*=\s*utf-8)?", re.IGNORECASE)
_MAX_BODY = 1024


def _invalid(code: str = "public_search_invalid") -> JSONResponse:
    return JSONResponse({"detail": {"code": code}}, status_code=400, headers=_HEADERS)


@router.get("/status")
async def public_search_status(request: Request) -> JSONResponse:
    if request.url.query:
        return _invalid()
    # No independent free-account allocation and shared atomic reservation are
    # proven. Deliberately no flag, key, provider calls or persisted state here.
    return JSONResponse({"available": False}, headers=_HEADERS)


@router.post("")
async def public_search(request: Request) -> JSONResponse:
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
    if payload.keys() != {"query"} or not is_public_query(payload["query"]):
        return _invalid()

    return JSONResponse(
        {"detail": {"code": "public_search_unavailable"}}, status_code=503, headers=_HEADERS,
    )

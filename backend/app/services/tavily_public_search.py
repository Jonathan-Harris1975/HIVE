"""Static ordinary-chat search request, not browsing or a model tool."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import HTTPException

from app.core.config import Settings
from app.services.chat_input_boundary import require_credential_free
from app.services.public_web_search import (
    Result,
    SearchCapReached,
    SearchUnavailable,
    _plain_text,
    _safe_result_link,
    is_public_query,
    parse_object,
)

_URL = "https://api.tavily.com/search"
_SAGE = "https://sage.jonathan-harris.online/v1/egress/hive/tavily/search"
_CALLER = re.compile(r"[A-Za-z0-9_-]{43,128}")
_KEY = re.compile(r"tvly-[A-Za-z0-9_-]{24,160}")
_FINGERPRINT = re.compile(r"[a-f0-9]{64}")
_EXPIRY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_JSON = re.compile(r"application/json(?:\s*;\s*charset\s*=\s*utf-8)?", re.IGNORECASE)
_MAX_BYTES = 65_536
_MAX_RESULTS = 5


def _release(settings: Settings, *, now: datetime | None = None) -> tuple[str, str | None]:
    """Classify the operator attestation, never return an expired caller key."""
    if (
        settings.app_env.lower() != "production"
        or settings.hive_chat_tavily_enabled != "true"
        or settings.hive_chat_tavily_free_no_overages_key_limit_verified != "true"
        or settings.admin_bearer_token == "change-me-local-only"
        or not settings.admin_bearer_token.strip()
    ):
        return "invalid", None
    key = settings.hive_chat_tavily_api_key.get_secret_value()
    expected = settings.hive_chat_tavily_verified_key_sha256.get_secret_value()
    expiry = settings.hive_chat_tavily_release_expires_at
    if not _EXPIRY.fullmatch(expiry):
        return "invalid", None
    if settings.hive_tavily_egress_enabled:
        caller = settings.hive_tavily_egress_caller_token.get_secret_value()
        if key or expected or not _CALLER.fullmatch(caller):
            return "invalid", None
    else:
        caller = key
        if not _KEY.fullmatch(key) or not _FINGERPRINT.fullmatch(expected):
            return "invalid", None
        if not secrets.compare_digest(hashlib.sha256(key.encode("ascii")).hexdigest(), expected):
            return "invalid", None
    if caller in {
        settings.admin_bearer_token, settings.aims_api_key, settings.rams_api_key,
        settings.openrouter_api_key, settings.hive_openrouter_egress_token.get_secret_value(), settings.github_token,
        settings.redacted_analysis_service_token.get_secret_value(),
        settings.redacted_analysis_paid_service_token.get_secret_value(),
        settings.hive_r2_egress_read_token.get_secret_value(), settings.hive_r2_egress_write_token.get_secret_value(),
        settings.hive_github_egress_caller_token.get_secret_value(), settings.secure_cf_api_token.get_secret_value(),
    }:
        return "invalid", None
    try:
        expires = datetime.fromisoformat(expiry)
    except ValueError:
        return "invalid", None
    current = now if now is not None else datetime.now(UTC)
    if expires <= current:
        return "expired", None
    if expires > current + timedelta(days=31):
        return "invalid", None
    return "active", caller


def typed_release_admissible(settings: Settings) -> bool:
    """An expired optional SAGE authorization denies search, not core startup."""
    return settings.hive_tavily_egress_enabled and _release(settings)[0] in {"active", "expired"}


def released_key(settings: Settings, *, now: datetime | None = None) -> str | None:
    """Validate operator attestation, not an independent read of provider billing."""
    return _release(settings, now=now)[1]


def _results(payload: dict[str, object], query: str) -> list[Result]:
    rows = payload.get("results")
    if (
        payload.get("query") != query or not isinstance(rows, list) or len(rows) > _MAX_RESULTS
        or any(payload.get(field) not in (None, []) for field in ("answer", "images", "raw_content"))
        or "error" in payload or "detail" in payload
    ):
        raise SearchUnavailable()
    seen: set[str] = set()
    results: list[Result] = []
    for row in rows:
        if not isinstance(row, dict):
            raise SearchUnavailable()
        if row.get("raw_content") is not None:
            raise SearchUnavailable()
        url = _safe_result_link(row.get("url"))
        title = _plain_text(row.get("title"), 140)
        if not url or not title or url in seen:
            continue
        snippet = _plain_text(row.get("content"), 280)
        try:
            require_credential_free(url, title, snippet)
        except HTTPException:
            continue
        seen.add(url)
        results.append({"title": title, "url": url, "snippet": snippet})
    return results


async def search_public_tavily(
    query: str, *, api_key: str, transport: httpx.AsyncBaseTransport | None = None,
    sage: bool = False,
) -> list[Result]:
    if not is_public_query(query) or not (_CALLER if sage else _KEY).fullmatch(api_key):
        raise SearchUnavailable()

    async def request(client: httpx.AsyncBaseTransport) -> list[Result]:
        outgoing = httpx.Request(
            "POST", _SAGE if sage else _URL,
            headers={
                "Authorization": f"Bearer {api_key}", "Accept": "application/json", "Accept-Encoding": "identity",
                "Cache-Control": "no-store",
            },
            json={"query": query} if sage else {
                "query": query, "search_depth": "basic", "max_results": _MAX_RESULTS,
                "include_answer": False, "include_raw_content": False, "include_images": False,
                "include_favicon": False, "auto_parameters": False, "topic": "general",
            },
        )
        # Raw transport has no redirects, proxies, or provider-client retries.
        response = await client.handle_async_request(outgoing)
        try:
            if sage and response.headers.get("x-sage-tavily-contract") != "hive-tavily-v1":
                raise SearchUnavailable()
            if response.status_code in {429, 432}:
                raise SearchCapReached()
            if (
                response.status_code != 200 or not _JSON.fullmatch(response.headers.get("content-type", ""))
                or response.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise SearchUnavailable()
            length = response.headers.get("content-length")
            if length is not None and (not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > _MAX_BYTES):
                raise SearchUnavailable()
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > _MAX_BYTES:
                    raise SearchUnavailable()
                data.extend(chunk)
            return _results(parse_object(data), query)
        finally:
            await response.aclose()

    try:
        async with asyncio.timeout(8):
            if transport is not None:
                return await request(transport)
            async with httpx.AsyncHTTPTransport(retries=0, trust_env=False) as client:
                return await request(client)
    except (SearchUnavailable, SearchCapReached):
        raise
    except Exception:  # noqa: BLE001 - provider response details may contain credentials and the query.
        raise SearchUnavailable() from None

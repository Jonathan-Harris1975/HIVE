"""Fixed SerpApi adapter for public queries. Not wired to a runtime credential.

Never send a search without a successful free-account read and a durable,
shared reservation. No such live authority is configured in HIVE today.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import TypedDict
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from app.services.chat_input_boundary import require_credential_free

_ACCOUNT_URL = "https://serpapi.com/account.json"
_SEARCH_URL = "https://serpapi.com/search.json"
_MAX_RESULTS = 5
_MAX_RESULT_BYTES = 262_144
_MAX_ACCOUNT_BYTES = 16_384
_KEY = re.compile(r"[A-Za-z0-9_-]{20,192}")
_JSON = re.compile(r"application/json(?:\s*;\s*charset\s*=\s*utf-8)?", re.IGNORECASE)
_DOMAIN_IN_QUERY = re.compile(r"\b(?:www\.|[\w-]+\.[\w-]+(?:\.[\w-]+)*\b)", re.IGNORECASE)
_TOKEN_IN_QUERY = re.compile(r"(?i:tvly-[A-Za-z0-9_-]{12,})|[A-Za-z0-9-]{32,}|\b[A-Z0-9]{20,}\b")
_PRIVATE_WORDS = re.compile(
    r"\b(?:passwords?|passcodes?|credentials?|bearer|private keys?|(?:api|access|auth) (?:keys?|tokens?)|"
    r"bank accounts?|sort codes?|passports?|national insurance|social security|credit cards?|"
    r"phone numbers?|e-?mail address(?:es)?|home address(?:es)?|postcodes?|"
    r"my|mine|our|ours|sensitive|confidential|internal|attached|attachment|uploads?|files?)\b",
    re.IGNORECASE,
)
_POSTCODE = re.compile(r"\b(?:[A-Z]{1,2}[0-9][A-Z0-9]?\s*[0-9][A-Z]{2}|[A-Z][0-9][A-Z]\s*[0-9][A-Z][0-9])\b", re.IGNORECASE)
_LONG_NUMBER = re.compile(r"(?:[0-9][ .()-]*){7,}")
_HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PRIVATE_TLDS = frozenset({"alt", "corp", "example", "home", "internal", "invalid", "lan", "local", "localhost", "onion", "test"})


class Result(TypedDict):
    title: str
    url: str
    snippet: str


class FreeAllowance(TypedDict):
    renewal: date
    remaining: int


class SearchUnavailable(Exception):
    """Opaque provider or network failure, never carrying a URL or API key."""


class SearchCapReached(Exception):
    """No authorised use of the remaining free allowance."""


# The future implementation must atomically reserve for this account and cycle
# against all lanes that can consume the protected floor. A false, malformed,
# exceptional, or ambiguous result must never send or retry a search.
Reserve = Callable[[FreeAllowance], Awaitable[bool]]


def parse_object(data: bytes | bytearray) -> dict[str, object]:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        item: dict[str, object] = {}
        for key, value in pairs:
            if key in item:
                raise ValueError("Duplicate JSON field")
            item[key] = value
        return item

    def invalid_constant(_: str) -> object:
        raise ValueError("Invalid JSON literal")

    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise TypeError("Expected object")
    return value


def is_public_query(value: object) -> bool:
    """Enforce public-topic shape. No automatic public/private classification."""
    if (
        not isinstance(value, str) or not 2 <= len(value) <= 160 or value != value.strip()
        or value != unicodedata.normalize("NFKC", value)
        or not any(char.isalpha() for char in value)
        or any(not (char.isalnum() or char in " -'’.,()?") for char in value)
        or _DOMAIN_IN_QUERY.search(value) or _TOKEN_IN_QUERY.search(value)
        or _PRIVATE_WORDS.search(value) or _POSTCODE.search(value) or _LONG_NUMBER.search(value)
    ):
        return False
    try:
        require_credential_free(value)
    except HTTPException:
        return False
    return True


def _safe_result_link(value: object) -> str | None:
    if (
        not isinstance(value, str) or not 12 <= len(value) <= 1024 or not value.startswith("https://")
        or any(not 33 <= ord(char) < 127 or char in '\\<>"`' for char in value)
    ):
        return None
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            not _HOST.fullmatch(host) or host.split(".")[-1] in _PRIVATE_TLDS
            or url.netloc.lower() != host
            or (host in {"google.com", "www.google.com", "google.co.uk", "www.google.co.uk"} and url.path == "/url")
        ):
            return None
        # No query or fragment trackers or signed URL parameters leave HIVE.
        return f"https://{host}{url.path}"
    except ValueError:
        return None


def _plain_text(value: object, limit: int) -> str:
    if not isinstance(value, str) or len(value) > 4096:
        return ""
    # Provider strings are untrusted UI text, never HTML or model instructions.
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())[:limit].strip()


def _results(payload: dict[str, object], query: str) -> list[Result]:
    metadata, params = payload.get("search_metadata"), payload.get("search_parameters")
    if (
        "error" in payload or not isinstance(metadata, dict) or metadata.get("status") != "Success"
        or not isinstance(params, dict) or params.get("engine") != "google" or params.get("q") != query
    ):
        raise SearchUnavailable()
    rows = payload.get("organic_results")
    information = payload.get("search_information")
    if (
        rows is None and isinstance(information, dict)
        and information.get("organic_results_state") == "Fully empty"
    ):
        return []
    if not isinstance(rows, list) or len(rows) > 40:
        raise SearchUnavailable()
    results: list[Result] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = _safe_result_link(row.get("link"))
        title = _plain_text(row.get("title"), 140)
        if not url or not title or url in seen:
            continue
        snippet = _plain_text(row.get("snippet"), 280)
        try:
            require_credential_free(url, title, snippet)
        except HTTPException:
            continue
        seen.add(url)
        results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) == _MAX_RESULTS:
            break
    return results


def _free_allowance(payload: dict[str, object], account_id: str, today: date) -> FreeAllowance:
    remaining = payload.get("plan_searches_left")
    renewal_value = payload.get("plan_renewal_date")
    price = payload.get("plan_monthly_price")
    if (
        "error" in payload or payload.get("account_id") != account_id or payload.get("account_status") != "Active"
        or payload.get("plan_name") != "Free Plan" or type(price) not in (int, float) or price != 0
        or type(payload.get("searches_per_month")) is not int or payload.get("searches_per_month") != 250
        or type(payload.get("extra_credits")) is not int or payload.get("extra_credits") != 0
        or type(remaining) is not int or not 0 <= remaining <= 250
        or type(payload.get("total_searches_left")) is not int or payload.get("total_searches_left") != remaining
        or not isinstance(renewal_value, str)
    ):
        raise SearchUnavailable()
    try:
        renewal = date.fromisoformat(renewal_value)
    except ValueError:
        raise SearchUnavailable() from None
    # Treat this as an opaque cycle marker, not an exact UTC billing instant.
    # The provider's date alone does not prove remaining allowance on that date.
    if renewal.isoformat() != renewal_value or not today < renewal <= today + timedelta(days=35):
        raise SearchUnavailable()
    return {"renewal": renewal, "remaining": remaining}


async def _get(
    transport: httpx.AsyncBaseTransport, url: str, params: dict[str, str], maximum: int
) -> dict[str, object]:
    # Talk directly to the transport: no AsyncClient redirects, environment
    # proxies, auth hooks, or INFO request logger (the URL contains the key).
    request = httpx.Request(
        "GET", url, params=params, headers={"Accept": "application/json", "Accept-Encoding": "identity"},
    )
    async with asyncio.timeout(5):
        response = await transport.handle_async_request(request)
        try:
            if (
                response.status_code != 200 or not _JSON.fullmatch(response.headers.get("content-type", ""))
                or response.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise SearchUnavailable()
            length = response.headers.get("content-length")
            if length is not None and (not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > maximum):
                raise SearchUnavailable()
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > maximum:
                    raise SearchUnavailable()
                data.extend(chunk)
            return parse_object(data)
        finally:
            await response.aclose()


async def search_public(
    query: str, *, api_key: str, account_id: str, today: date, minimum_remaining: int,
    reserve: Reserve, transport: httpx.AsyncBaseTransport | None = None,
) -> list[Result]:
    """Perform at most one provider search after a positive reserve acknowledgement."""
    if (
        not is_public_query(query) or not _KEY.fullmatch(api_key)
        or not re.fullmatch(r"[A-Za-z0-9_-]{12,80}", account_id)
        or type(minimum_remaining) is not int or not 1 <= minimum_remaining < 250
    ):
        raise SearchUnavailable()

    async def execute(client: httpx.AsyncBaseTransport) -> list[Result]:
        account = await _get(client, _ACCOUNT_URL, {"api_key": api_key}, _MAX_ACCOUNT_BYTES)
        balance = _free_allowance(account, account_id, today)
        if balance["remaining"] <= minimum_remaining:
            raise SearchCapReached()
        async with asyncio.timeout(3):
            permission = await reserve(balance)
        if permission is not True:
            raise SearchCapReached()
        # A consumed or uncertain reservation is intentionally NOT refunded.
        payload = await _get(client, _SEARCH_URL, {
            "api_key": api_key, "engine": "google", "q": query, "gl": "gb", "hl": "en", "safe": "active",
        }, _MAX_RESULT_BYTES)
        return _results(payload, query)

    try:
        if transport is not None:
            return await execute(transport)
        async with httpx.AsyncHTTPTransport(retries=0, trust_env=False) as client:
            return await execute(client)
    except (SearchUnavailable, SearchCapReached):
        raise
    except Exception:  # noqa: BLE001 - provider/reserve details may contain secrets.
        raise SearchUnavailable() from None

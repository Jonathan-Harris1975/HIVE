"""Read only the inactive restricted-workspace policy from AIMS."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

import httpx

from app.core.config import Settings
from app.services import sage_service_health

_PATH = "/ops/restricted-workspace/capability"
_SCHEMA = "restricted-workspace/v1"
_MAX_BYTES = 1_024
_DEADLINE_SECONDS = 2.0

_LOGGER = logging.getLogger("uvicorn.error.hive.restricted_workspace")
_Outcome = Literal[
    "config_missing",
    "origin_rejected",
    "upstream_timeout",
    "upstream_transport_error",
    "upstream_auth_denied",
    "upstream_rate_limited",
    "unexpected_status",
    "unexpected_headers",
    "unexpected_body",
    "verified",
]


def _record_outcome(outcome: _Outcome) -> dict[str, str | bool]:
    # Allowlisted class only: never log URLs, status bodies, exception strings,
    # identity, request metadata, or credentials.
    _LOGGER.info("restricted_workspace_policy outcome=%s", outcome)
    return _status("processor_unverified" if outcome == "verified" else "policy_unavailable")


def _status(reason: str) -> dict[str, str | bool]:
    return {"schema": _SCHEMA, "enabled": False, "mode": "off", "reason": reason}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate policy field")
        result[key] = value
    return result


async def read_restricted_workspace_status(settings: Settings) -> dict[str, str | bool]:
    """Accept exact inactive policy evidence; never derive authority from the response."""
    if settings.is_dev:
        # The development router may use its local auth bypass. Only log
        # outcomes in a runtime with the admin bearer boundary enforced.
        return _status("policy_unavailable")
    if sage_service_health.selected(settings):
        try:
            response = await sage_service_health.read(settings, "aims/restricted-policy")
            payload = response.json()
            if response.status_code == 200 and payload == _status("processor_unverified"):
                return _record_outcome("verified")
        except (httpx.HTTPError, ValueError):
            pass
        return _record_outcome("unexpected_body")
    if not settings.aims_api_key or not settings.aims_base_url:
        return _record_outcome("config_missing")

    try:
        origin = httpx.URL(settings.aims_base_url)
        if (
            origin.scheme != ("http" if settings.aims_private_mesh else "https")
            or not origin.host
            or origin.userinfo
            or origin.raw_path != b"/"
            or origin.query
            or "#" in settings.aims_base_url
        ):
            return _record_outcome("origin_rejected")
        url = origin.copy_with(path=_PATH)
    except (httpx.InvalidURL, ValueError):
        return _record_outcome("origin_rejected")

    return _record_outcome(await _read_inactive_policy(url, settings.aims_api_key))


async def _read_inactive_policy(url: httpx.URL, token: str) -> _Outcome:
    try:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
        }
        async with asyncio.timeout(_DEADLINE_SECONDS), httpx.AsyncClient(
            timeout=_DEADLINE_SECONDS, follow_redirects=False, trust_env=False
        ) as client, client.stream("GET", url, headers=headers) as response:
            media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            encoding = response.headers.get("content-encoding", "identity").strip().lower()
            if response.status_code in (401, 403):
                return "upstream_auth_denied"
            if response.status_code == 429:
                return "upstream_rate_limited"
            if response.status_code != 200:
                return "unexpected_status"
            if media != "application/json" or encoding != "identity":
                return "unexpected_headers"
            length = response.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdecimal() or int(length) > _MAX_BYTES):
                return "unexpected_headers"
            body = bytearray()
            async for chunk in response.aiter_raw(chunk_size=_MAX_BYTES + 1):
                if len(body) + len(chunk) > _MAX_BYTES:
                    return "unexpected_body"
                body.extend(chunk)
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    except (httpx.TimeoutException, TimeoutError):
        return "upstream_timeout"
    except (httpx.HTTPError, httpx.InvalidURL):
        return "upstream_transport_error"
    except (ValueError, RecursionError):
        return "unexpected_body"

    if isinstance(payload, dict) and payload.get("enabled") is False and payload == _status("processor_unverified"):
        return "verified"
    return "unexpected_body"

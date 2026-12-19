"""Read only the inactive restricted-workspace policy from AIMS."""

from __future__ import annotations

import asyncio
import json

import httpx

from app.core.config import Settings

_PATH = "/ops/restricted-workspace/capability"
_SCHEMA = "restricted-workspace/v1"
_MAX_BYTES = 1_024
_DEADLINE_SECONDS = 2.0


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
    unavailable = _status("policy_unavailable")
    if settings.is_dev or not settings.aims_api_key:
        return unavailable

    try:
        origin = httpx.URL(settings.aims_base_url)
        if (
            origin.scheme != "https"
            or not origin.host
            or origin.userinfo
            or origin.raw_path != b"/"
            or origin.query
            or "#" in settings.aims_base_url
        ):
            return unavailable
        url = origin.copy_with(path=_PATH)
        headers = {
            "Authorization": f"Bearer {settings.aims_api_key}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
        }
        async with asyncio.timeout(_DEADLINE_SECONDS), httpx.AsyncClient(
            timeout=_DEADLINE_SECONDS, follow_redirects=False, trust_env=False
        ) as client, client.stream("GET", url, headers=headers) as response:
            media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            encoding = response.headers.get("content-encoding", "identity").strip().lower()
            if response.status_code != 200 or media != "application/json" or encoding != "identity":
                return unavailable
            length = response.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdecimal() or int(length) > _MAX_BYTES):
                return unavailable
            body = bytearray()
            async for chunk in response.aiter_raw(chunk_size=_MAX_BYTES + 1):
                if len(body) + len(chunk) > _MAX_BYTES:
                    return unavailable
                body.extend(chunk)
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError, RecursionError):
        return unavailable

    expected = _status("processor_unverified")
    if isinstance(payload, dict) and payload.get("enabled") is False and payload == expected:
        return expected
    return unavailable

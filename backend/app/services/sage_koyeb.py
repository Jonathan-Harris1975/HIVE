"""Typed SAGE-only AIMS wake and MAST status; no RAMS power authority."""
from __future__ import annotations

import re
from typing import Any

import httpx

from app.core.config import Settings

BASE = "https://sage.jonathan-harris.online/v1/egress/hive/koyeb/"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
STATES = frozenset({"healthy", "running", "active", "resuming", "starting",
                    "paused", "pausing", "degraded", "unhealthy", "error",
                    "failed", "sleeping", "stopping", "allocating"})


def configured(settings: Settings, *, wake: bool) -> bool:
    current = (settings.hive_koyeb_wake_token if wake else settings.hive_koyeb_read_token).get_secret_value()
    other = (settings.hive_koyeb_read_token if wake else settings.hive_koyeb_wake_token).get_secret_value()
    return bool(settings.hive_koyeb_egress_enabled and not settings.koyeb_token.strip()
                and TOKEN.fullmatch(current) and current != other
                and current not in {settings.admin_bearer_token, settings.aims_api_key,
                                    settings.rams_api_key, settings.github_token,
                                    settings.hive_r2_egress_read_token.get_secret_value(),
                                    settings.hive_r2_egress_write_token.get_secret_value()})


async def request(settings: Settings, *, wake: bool, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    if not configured(settings, wake=wake):
        raise httpx.HTTPError("SAGE Koyeb role unavailable")
    token = (settings.hive_koyeb_wake_token if wake else settings.hive_koyeb_read_token).get_secret_value()
    path = "aims/resume" if wake else "mast/status"
    service = "aims" if wake else "mast"
    async with httpx.AsyncClient(timeout=13, follow_redirects=False, trust_env=False, transport=transport) as client:
        response = await client.request("POST" if wake else "GET", BASE+path,
                                        headers={"Authorization": "Bearer "+token})
        if (response.status_code != 200 or
                response.headers.get("X-SAGE-Koyeb-Contract") != "hive-koyeb-v1"):
            raise httpx.HTTPError("SAGE Koyeb result unconfirmed")
        try:
            value = response.json()
        except ValueError:
            raise httpx.HTTPError("SAGE Koyeb receipt invalid") from None
        if (not isinstance(value, dict) or value.get("ok") is not True
                or value.get("service") != service or not isinstance(value.get("status"), str)
                or value.get("status") not in STATES
                or set(value) != ({"ok", "service", "status", "action"} if wake else {"ok", "service", "status"})
                or (wake and value.get("action") != "resume")):
            raise httpx.HTTPError("SAGE Koyeb receipt invalid")
        return value


async def mast_status(settings: Settings) -> dict[str, Any]:
    if not configured(settings, wake=False):
        return {"configured": False, "status": "not_configured", "detail": "SAGE MAST status role unavailable."}
    try:
        result = await request(settings, wake=False)
    except httpx.HTTPError:
        return {"configured": True, "status": "down", "detail": "SAGE MAST status unconfirmed."}
    raw = result["status"]
    mapping = {"healthy": "healthy", "running": "healthy", "active": "healthy",
               "resuming": "starting", "starting": "starting", "allocating": "starting",
               "paused": "standby", "pausing": "standby", "sleeping": "standby",
               "degraded": "degraded", "stopping": "degraded",
               "unhealthy": "down", "error": "down", "failed": "down"}
    return {"configured": True, "status": mapping[raw], "provider_status": raw,
            "http_status": 200, "detail": f"Koyeb service state: {raw}."}

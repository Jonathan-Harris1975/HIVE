"""Named ecosystem health/policy reads via SAGE; never accepts a caller URL."""
from __future__ import annotations

import re
import httpx

from app.core.config import Settings

BASE = "https://sage.jonathan-harris.online/v1/egress/hive/service-health/"
OPERATIONS = frozenset({"hive-ui/live", "aims-ui/live", "aims-ui/ready", "irs/live",
                        "website/live", "aims/live", "aims/ready", "aims/ops-health",
                        "rams/live", "rams/ready", "aims/restricted-policy"})
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")


def selected(settings: Settings | None) -> bool:
    return bool(getattr(settings, "hive_service_health_sage_enabled", False))


def configured(settings: Settings, *, policy: bool = False) -> bool:
    value = (settings.hive_service_policy_sage_token if policy else settings.hive_service_health_sage_token).get_secret_value()
    other = (settings.hive_service_health_sage_token if policy else settings.hive_service_policy_sage_token).get_secret_value()
    return bool(selected(settings) and TOKEN.fullmatch(value) and value != other
                and value not in {settings.admin_bearer_token, settings.aims_api_key,
                                  settings.rams_api_key, settings.rams_readiness_bearer_token,
                                  settings.rams_health_bearer_token, settings.github_token,
                                  settings.d1_api_key, settings.openrouter_api_key})


def operation(settings: Settings, repo: str, *, readiness: bool = False) -> str:
    service = repo.lower()
    if service == "aims" and readiness and settings.aims_operational_health_url.endswith("/ops/health"):
        return "aims/ops-health"
    value = service+("/ready" if readiness else "/live")
    if value not in OPERATIONS:
        raise httpx.HTTPError("Service health operation is not approved")
    return value


async def read(settings: Settings, name: str, *, transport: httpx.AsyncBaseTransport | None = None) -> httpx.Response:
    policy = name == "aims/restricted-policy"
    if name not in OPERATIONS or not configured(settings, policy=policy):
        raise httpx.HTTPError("SAGE service health identity unavailable")
    token = (settings.hive_service_policy_sage_token if policy else settings.hive_service_health_sage_token).get_secret_value()
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False, transport=transport) as client:
        response = await client.get(BASE+name, headers={"Authorization": "Bearer "+token})
        if (response.headers.get("x-sage-service-health-contract") != "hive-service-health-v1"
                or response.status_code not in {200, 401, 403, 429, 503}
                or len(response.content) > 32768):
            raise httpx.HTTPError("SAGE service health receipt unavailable")
        return response

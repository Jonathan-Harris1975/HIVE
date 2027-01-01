"""Server-only typed SAGE OpenRouter transport."""
from __future__ import annotations

import re
from typing import TypedDict

import httpx
from fastapi import HTTPException

BASE = "https://sage.jonathan-harris.online/v1/egress/hive/openrouter"
_PATHS = frozenset({"models", "models/user", "generation", "chat/completions"})
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")


def configured(settings) -> bool:
    if not settings.hive_openrouter_egress_enabled:
        return bool(settings.openrouter_api_key)
    if any((settings.openrouter_api_key, settings.leanctx_api_key, settings.context_gateway_api_key)):
        return False
    token = settings.hive_openrouter_egress_token.get_secret_value()
    return bool(_TOKEN.fullmatch(token)) and token not in {
        settings.openrouter_api_key, settings.leanctx_api_key, settings.context_gateway_api_key,
        settings.admin_bearer_token, settings.aims_api_key, settings.rams_api_key,
        settings.github_token, settings.d1_api_key, settings.vectorize_api_token,
        settings.embeddings_api_token, settings.ai_search_api_token,
        settings.redacted_analysis_service_token.get_secret_value(),
        settings.redacted_analysis_paid_service_token.get_secret_value(),
        settings.secure_cf_api_token.get_secret_value(),
        settings.hive_chat_tavily_api_key.get_secret_value(),
        settings.hive_r2_egress_read_token.get_secret_value(),
        settings.hive_r2_egress_write_token.get_secret_value(),
        settings.hive_github_egress_caller_token.get_secret_value(),
    }


def target(settings, path: str) -> str:
    if path not in _PATHS:
        raise ValueError("Unapproved OpenRouter operation")
    base = BASE if settings.hive_openrouter_egress_enabled else settings.openrouter_base_url.rstrip("/")
    return f"{base}/{path}"


def headers(settings) -> dict[str, str]:
    if not configured(settings):
        raise HTTPException(status_code=503, detail="OpenRouter transport is not configured")
    token = (settings.hive_openrouter_egress_token.get_secret_value()
             if settings.hive_openrouter_egress_enabled else settings.openrouter_api_key)
    if settings.hive_openrouter_egress_enabled:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    return {"Authorization": f"Bearer {token}", "HTTP-Referer": settings.openrouter_site_url,
            "X-Title": settings.openrouter_app_title, "Content-Type": "application/json"}


class ClientOptions(TypedDict, total=False):
    trust_env: bool
    follow_redirects: bool


def options(settings) -> ClientOptions:
    return {"trust_env": False, "follow_redirects": False} if settings.hive_openrouter_egress_enabled else {}


def ensure_response(settings, response: httpx.Response) -> None:
    # Selected transport never accepts redirects or an unrelated successful
    # response (such as a login page). Never include the credential in errors.
    if settings.hive_openrouter_egress_enabled and (
        response.is_redirect or (response.is_success and response.headers.get("X-SAGE-OpenRouter-Contract") != "hive-openrouter-v1")
    ):
        raise httpx.HTTPError("SAGE OpenRouter response not verified")

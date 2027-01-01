from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx

from app.core.config import Settings
from app.services import sage_github_read
from app.services.connectors.base import ConnectorReport

logger = logging.getLogger("uvicorn.error.hive.github_connector")


_SAGE_STATUS_URL = "https://sage.jonathan-harris.online/v1/egress/hive/github/connector-status"
_SAGE_MAX_BYTES = 4096
_SAGE_SECRET = re.compile(r"[A-Za-z0-9_-]{43,128}")
_GOVERNED_REPO = re.compile(r"Jonathan-Harris1975/[A-Za-z0-9_.-]{1,100}")


def _sage_unhealthy(reason: str, *, configured: bool = True) -> ConnectorReport:
    return ConnectorReport(
        name="github",
        configured=configured,
        healthy=False,
        authenticated=False,
        capabilities=(),
        rate_limit=None,
        diagnostics={"transport": "sage"},
        error=reason,
    )


def _unique_json_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate SAGE receipt key")
        result[key] = value
    return result


def _validate_sage_status(payload: object, expected_repository: str) -> ConnectorReport:
    # Accept only the typed, redacted SAGE receipt, not an upstream response.
    if not isinstance(payload, dict) or set(payload) != {
        "ok", "service", "scope", "rate_limit", "repository"
    } or payload["ok"] is not True or payload["service"] != "HIVE" or payload["scope"] != "github_connector_status":
        raise ValueError("invalid SAGE receipt")

    rate_limit = payload["rate_limit"]
    if not isinstance(rate_limit, dict) or set(rate_limit) != {"limit", "remaining", "reset"} or any(
        type(value) is not int or not 0 <= value <= 9_007_199_254_740_991 for value in rate_limit.values()
    ) or rate_limit["remaining"] > rate_limit["limit"]:
        raise ValueError("invalid SAGE rate limit")

    repository = payload["repository"]
    diagnostics: dict[str, object] = {"transport": "sage"}
    if expected_repository:
        if not isinstance(repository, dict) or set(repository) != {"full_name", "default_branch", "private"}:
            raise ValueError("invalid SAGE repository")
        branch = repository["default_branch"]
        if (
            repository["full_name"] != expected_repository
            or type(repository["private"]) is not bool
            or not isinstance(branch, str)
            or not 1 <= len(branch) <= 255
            or not branch.isprintable()
        ):
            raise ValueError("unexpected SAGE repository")
        diagnostics.update(repository)
    elif repository is not None:
        raise ValueError("unexpected SAGE repository")

    return ConnectorReport(
        name="github",
        configured=True,
        healthy=True,
        authenticated=True,
        capabilities=("repo_metadata", "rate_limit"),
        rate_limit=rate_limit,
        diagnostics=diagnostics,
        error=None,
    )


async def _sage_report(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None,
) -> ConnectorReport:
    token = settings.hive_github_egress_caller_token.get_secret_value()
    if _SAGE_SECRET.fullmatch(token) is None:
        return _sage_unhealthy("sage_github_connector_unconfigured", configured=False)
    repository = settings.github_repository
    if repository and (
        _GOVERNED_REPO.fullmatch(repository) is None
        or repository.rsplit("/", 1)[-1] in {".", ".."}
    ):
        return _sage_unhealthy("sage_github_repository_invalid", configured=False)

    # No provider token leaves HIVE, no caller-selected host, no proxy from the
    # environment, and once selected no return to the direct GitHub path.
    try:
        async with asyncio.timeout(20):
            async with httpx.AsyncClient(
                timeout=18.0, transport=transport, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream(
                    "GET", _SAGE_STATUS_URL,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                ) as response:
                    if (
                        response.status_code != 200
                        or response.headers.get("content-type", "").partition(";")[0].strip() != "application/json"
                    ):
                        return _sage_unhealthy("sage_github_connector_unavailable")
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=_SAGE_MAX_BYTES + 1):
                        if len(body) + len(chunk) > _SAGE_MAX_BYTES:
                            return _sage_unhealthy("sage_github_receipt_invalid")
                        body.extend(chunk)
                    receipt = json.loads(body, object_pairs_hook=_unique_json_object)
                    return _validate_sage_status(receipt, repository)
    except (httpx.HTTPError, TimeoutError):
        return _sage_unhealthy("sage_github_connector_unavailable")
    except (ValueError, RecursionError):
        return _sage_unhealthy("sage_github_receipt_invalid")


async def report(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> ConnectorReport:
    if settings.hive_github_egress_enabled:
        return await _sage_report(settings, transport=transport)

    if not sage_github_read.configured(settings):
        return ConnectorReport(
            name="github",
            configured=False,
            healthy=False,
            authenticated=False,
            capabilities=(),
            rate_limit=None,
            diagnostics={"reason": "GITHUB_TOKEN not configured"},
            error=None,
        )

    headers = {
        "Authorization": f"Bearer {sage_github_read.token(settings)}",
        "Accept": "application/vnd.github+json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport, **sage_github_read.options(settings)) as raw_client:
            client = sage_github_read.wrap_async(settings, raw_client)
            rate_response = await client.get("https://api.github.com/rate_limit", headers=headers)
            rate_response.raise_for_status()
            rate_payload = rate_response.json()

            repo_diagnostics: dict[str, object] = {}
            if settings.github_repository:
                repo_response = await client.get(
                    f"https://api.github.com/repos/{settings.github_repository}", headers=headers
                )
                if repo_response.status_code == 200:
                    repo_data = repo_response.json()
                    repo_diagnostics = {
                        "full_name": repo_data.get("full_name"),
                        "default_branch": repo_data.get("default_branch"),
                        "private": repo_data.get("private"),
                    }

        core_limit = (rate_payload.get("resources") or {}).get("core") or {}
        return ConnectorReport(
            name="github",
            configured=True,
            healthy=True,
            authenticated=True,
            capabilities=("repo_metadata", "rate_limit"),
            rate_limit={
                "limit": core_limit.get("limit"),
                "remaining": core_limit.get("remaining"),
                "reset": core_limit.get("reset"),
            },
            diagnostics=repo_diagnostics,
            error=None,
        )
    except httpx.HTTPError as error:
        logger.warning("GitHub connector health check failed error=%s", error)
        return ConnectorReport(
            name="github",
            configured=True,
            healthy=False,
            authenticated=False,
            capabilities=(),
            rate_limit=None,
            diagnostics={},
            error=str(error),
        )

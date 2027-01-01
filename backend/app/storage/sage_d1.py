"""Typed HIVE-to-SAGE native D1 transport. No provider credentials/SQL forwarded."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.storage.sage_d1_registry import operation

URL = "https://sage.jonathan-harris.online/v1/egress/hive/d1/query"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
ROLES = frozenset({"metadata", "sql", "recovery_hive", "recovery_hive_ui", "recovery_aims",
                   "recovery_aims_ui", "recovery_rams", "recovery_mast",
                   "recovery_irs", "recovery_website", "recovery_sage"})
MAX_REQUEST = 4 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
MAX_BATCH = 1000


class SageD1Error(RuntimeError):
    """A selected named-operation D1 request was not confirmed."""


def configured(settings) -> bool:
    token = settings.hive_d1_egress_token.get_secret_value()
    return not settings.d1_api_key and bool(TOKEN.fullmatch(token)) and token not in {
        settings.d1_api_key, settings.admin_bearer_token, settings.github_token,
        settings.aims_api_key, settings.rams_api_key, settings.openrouter_api_key,
        settings.hive_openrouter_egress_token.get_secret_value(),
        settings.hive_r2_egress_read_token.get_secret_value(),
        settings.hive_r2_egress_write_token.get_secret_value(),
        settings.hive_github_egress_caller_token.get_secret_value(),
    }


def _scalar(value: Any) -> bool:
    if value is None or isinstance(value, str):
        return True
    if type(value) is int:
        return abs(value) <= 2**53 - 1
    if type(value) is float:
        import math
        return math.isfinite(value)
    return False


def prepare(role: str, payload: dict[str, Any]) -> dict[str, Any]:
    if role not in ROLES:
        raise SageD1Error("D1 database role not approved")
    scope = "recovery" if role.startswith("recovery_") else role
    statements = payload.get("batch") if set(payload) == {"batch"} else [payload]
    if not isinstance(statements, list) or not 1 <= len(statements) <= MAX_BATCH:
        raise SageD1Error("D1 batch bound exceeded")
    out = []
    for item in statements:
        if not isinstance(item, dict) or set(item) != {"sql", "params"}:
            raise SageD1Error("Invalid D1 query shape")
        sql, params = item["sql"], item["params"]
        if not isinstance(sql, str) or not isinstance(params, list) or len(params) > 100 or not all(map(_scalar, params)):
            raise SageD1Error("Invalid D1 bound parameters")
        name = operation(scope, sql, params)
        if not name:
            raise SageD1Error("D1 operation not in approved registry")
        out.append({"operation": name, "params": params})
    return {"database": role, "statements": out}


def request(role: str, token: str, payload: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    if not TOKEN.fullmatch(token):
        raise SageD1Error("SAGE D1 transport is not configured")
    prepared = prepare(role, payload)
    body = json.dumps(prepared, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(body) > MAX_REQUEST:
        raise SageD1Error("D1 batch request bound exceeded")
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            with client.stream("POST", URL, headers={"Authorization": "Bearer " + token,
                                                      "Content-Type": "application/json"}, content=body) as response:
                if response.status_code != 200 or response.headers.get("X-SAGE-D1-Contract") != "hive-d1-v1":
                    raise SageD1Error("SAGE D1 query unconfirmed")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_RESPONSE:
                        raise SageD1Error("D1 result bound exceeded")
                value = json.loads(data)
    except (httpx.HTTPError, ValueError, TypeError):
        raise SageD1Error("SAGE D1 query outcome unconfirmed") from None
    count = len(prepared["statements"])
    if not isinstance(value, dict) or value.get("success") is not True or set(value) != {"success", "result"}:
        raise SageD1Error("Invalid SAGE D1 receipt")
    result = value["result"]
    if not isinstance(result, list) or len(result) != count or any(
        not isinstance(item, dict) or item.get("success") is not True or
        not isinstance(item.get("results"), list) or not isinstance(item.get("meta"), dict)
        for item in result
    ):
        raise SageD1Error("D1 atomic batch receipt incomplete")
    return result

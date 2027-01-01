"""Typed SAGE semantic data-plane operations; provider credentials never leave SAGE."""
from __future__ import annotations

import json
import math
import re
from typing import Any

import httpx

from app.services.chat_input_boundary import require_credential_free

URL = "https://sage.jonathan-harris.online/v1/egress/hive/semantic/dispatch"
MODEL = "@cf/baai/bge-base-en-v1.5"
INDEX = "hive-chunks"
PRIMARY = "hive-repositories"
INSTANCES = frozenset({"jonathan_harris_online", "transcripts", "rss-feeds", "rss-feed-blog", "hive", "podcast-rss-feeds", "blog", "audits", "hive-repositories", "hive-search"})
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
MAX_RESPONSE = 8 * 1024 * 1024
ROLES = {
    "embed": ("embeddings", "hive_embeddings_egress_token"),
    "vector_info": ("vectorize", "hive_vectorize_read_egress_token"),
    "vector_query": ("vectorize", "hive_vectorize_read_egress_token"),
    "vector_upsert": ("vectorize", "hive_vectorize_write_egress_token"),
    "vector_delete": ("vectorize", "hive_vectorize_write_egress_token"),
    "search_list": ("ai_search", "hive_ai_search_read_egress_token"),
    "search_info": ("ai_search", "hive_ai_search_read_egress_token"),
    "search_stats": ("ai_search", "hive_ai_search_read_egress_token"),
    "search_query": ("ai_search", "hive_ai_search_read_egress_token"),
    "source_filter": ("ai_search", "hive_ai_search_edit_egress_token"),
}


def selected(settings, kind: str) -> bool:
    return bool(getattr(settings, f"hive_{kind}_egress_enabled", False))


def _secret(settings, name: str) -> str:
    raw = getattr(settings, name, "")
    if hasattr(raw, "get_secret_value"):
        raw = raw.get_secret_value()
    return str(raw or "")


def configured(settings, operation: str) -> bool:
    kind, name = ROLES[operation]
    if not selected(settings, kind):
        return False
    if _secret(settings, f"{kind}_api_token"):
        # No silent reuse of a retired broad provider credential.
        return False
    value = _secret(settings, name)
    if not TOKEN.fullmatch(value):
        return False
    if any(_secret(settings, key) == value for key in type(settings).model_fields
           if key != name and (key.endswith(("_token", "_api_key", "_secret")))):
        return False
    if kind == "embeddings":
        return settings.embeddings_provider.lower() == "cloudflare" and settings.embeddings_model == MODEL and settings.embeddings_dimensions == 768 and settings.embeddings_max_batch_size <= 32
    if kind == "vectorize":
        return settings.vectorize_index_name == INDEX and (
            operation not in {"vector_upsert", "vector_delete"} or settings.hive_vectorize_write_egress_enabled
        )
    return settings.ai_search_instance == PRIMARY and (
        operation != "source_filter" or settings.hive_ai_search_edit_egress_enabled
    ) and (not settings.ai_search_manage_source_filter or (
        settings.ai_search_r2_prefix == "manifests/" and settings.r2_bucket_repositories == PRIMARY
    ))


def _validate_result(operation: str, payload: dict[str, Any], result: Any) -> None:
    if operation == "search_list":
        if (not isinstance(result, list) or len(result) != len(INSTANCES) or
                {item.get("id") for item in result if isinstance(item, dict)} != INSTANCES):
            raise ValueError("invalid instance inventory")
        return
    if not isinstance(result, dict):
        raise ValueError("invalid semantic result")
    if operation == "embed":
        vectors = result.get("data")
        if (not isinstance(vectors, list) or len(vectors) != len(payload["texts"]) or
                any(not isinstance(v, list) or len(v) != 768 or any(type(x) not in {int, float} or not math.isfinite(x) for x in v) for v in vectors)):
            raise ValueError("invalid embedding receipt")
    elif operation == "vector_info":
        if result.get("dimensions") != 768 or result.get("metric") != "cosine":
            raise ValueError("wrong Vectorize index")
    elif operation in {"vector_upsert", "vector_delete"}:
        mutation = result.get("mutationId")
        if not isinstance(mutation, str) or not mutation or len(mutation) > 256:
            raise ValueError("mutation receipt missing")
    elif operation == "vector_query":
        rows = result.get("matches")
        if (not isinstance(rows, list) or len(rows) > int(payload["topK"]) or
                any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                    or type(row.get("score")) not in {int, float} or not math.isfinite(row["score"]) for row in rows)):
            raise ValueError("invalid query receipt")
    elif operation == "search_info":
        if result.get("id") != payload.get("instance"):
            raise ValueError("wrong search instance")
    elif operation == "search_stats":
        if any(type(result.get(k)) is not int or result[k] < 0 for k in ("queued","running","completed","error")):
            raise ValueError("invalid search stats")
    elif operation == "search_query":
        chunks = result.get("chunks")
        if not isinstance(chunks, list) or len(chunks) > 50 or not all(isinstance(c, dict) for c in chunks):
            raise ValueError("invalid search receipt")
        if payload.get("instance") == PRIMARY:
            for chunk in chunks:
                item = chunk.get("item")
                key = item.get("key") if isinstance(item, dict) else None
                key = key or chunk.get("filename") or chunk.get("source")
                if not isinstance(key, str) or not re.fullmatch(r"manifests/[^/]+\.json", key):
                    raise ValueError("search result outside manifests scope")
    elif operation == "source_filter":
        if result.get("verified") is not True or type(result.get("changed")) is not bool:
            raise ValueError("source preservation unconfirmed")


async def call(settings, operation: str, payload: dict[str, Any], timeout: float, *, transport=None) -> dict[str, Any]:
    """One request only. Ambiguous provider mutations are not retried."""
    if not configured(settings, operation):
        return {"ok": False, "enabled": False, "attempt": 0, "error": "SAGE semantic role unavailable or legacy credential remains configured."}
    try:
        if operation == "embed":
            require_credential_free(*payload["texts"])
        elif operation == "search_query":
            require_credential_free(payload["query"])
        async with httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST", URL, headers={
                "Authorization": "Bearer " + _secret(settings, ROLES[operation][1]), "Content-Type": "application/json",
            }, json={"operation": operation, **payload}) as response:
                if response.status_code != 200 or response.headers.get("X-SAGE-Semantic-Contract") != "hive-semantic-v1":
                    return {"ok": False, "enabled": True, "attempt": 1, "status_code": response.status_code,
                            "error": "SAGE semantic outcome not confirmed.", "raw": None}
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE:
                        raise ValueError("semantic response bound exceeded")
                receipt = json.loads(raw)
        if (not isinstance(receipt, dict) or receipt.get("ok") is not True or
                receipt.get("operation") != operation or "result" not in receipt):
            raise ValueError("semantic receipt invalid")
        result = receipt["result"]
        _validate_result(operation, payload, result)
        provider = {"success": True, "result": result}
        if operation == "search_list":
            if not isinstance(result, list):
                raise ValueError("invalid instance inventory")
            provider["result_info"] = {"total_count": len(result)}
        return {"ok": True, "enabled": True, "status_code": 200, "attempt": 1,
                "raw": provider, "result": result, "error": None}
    except Exception:
        return {"ok": False, "enabled": True, "attempt": 1, "error": "SAGE semantic outcome not confirmed.", "raw": None}

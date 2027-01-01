"""Recover confirmed OpenRouter usage for streams interrupted by a client."""
from __future__ import annotations

import logging
import math
import secrets
from typing import Any

import httpx

from app.core.config import Settings
from app.storage.sql_store import SqlStore
from app.services import sage_openrouter

logger = logging.getLogger("uvicorn.error.hive.chat_usage")


def reconcile_conversation_usage(
    settings: Settings, store: SqlStore, conversation_id: str, messages: list[dict[str, Any]],
) -> bool:
    """Try a bounded number of lookups; unavailable evidence stays unknown for the next read."""
    if not settings.openrouter_transport_configured:
        return False
    eligible = {str(message["id"]): message for message in messages if message.get("id")}
    eligible.update({str(message["id"]): message for message in store.unresolved_interrupted_usage(conversation_id) if message.get("id")})
    candidates = []
    for message in eligible.values():
        metadata = message.get("metadata")
        if (message.get("role") == "assistant" and message.get("cost_usd") is None
                and isinstance(metadata, dict) and metadata.get("stream_ended_early")
                and isinstance(metadata.get("generation_id"), str)
                and metadata["generation_id"].startswith("gen-") and message.get("id")):
            candidates.append((message, metadata["generation_id"]))
    changed = False
    start = secrets.randbelow(len(candidates)) if candidates else 0
    for message, generation_id in (candidates[start:] + candidates[:start])[:3]:
        try:
            url = sage_openrouter.target(settings, "generation")
            kwargs: dict[str, Any] = {"params": {"id": generation_id}, "headers": sage_openrouter.headers(settings), "timeout": 3.0}
            if settings.hive_openrouter_egress_enabled:
                with httpx.Client(**sage_openrouter.options(settings)) as client:
                    response = client.get(url, **kwargs)
                sage_openrouter.ensure_response(settings, response)
            else:
                response = httpx.get(url, **kwargs)
            response.raise_for_status()
            data = response.json().get("data")
            if not isinstance(data, dict) or data.get("id") != generation_id:
                continue
            if not data.get("cancelled") and not data.get("finish_reason"):
                continue
            cost = data.get("total_cost")
            prompt = data.get("tokens_prompt")
            completion = data.get("tokens_completion")
            if (isinstance(cost, bool) or not isinstance(cost, (int, float))
                    or not math.isfinite(cost) or cost < 0
                    or isinstance(prompt, bool) or not isinstance(prompt, int) or prompt < 0
                    or isinstance(completion, bool) or not isinstance(completion, int) or completion < 0):
                continue
            usage = {"prompt_tokens": prompt, "completion_tokens": completion,
                     "total_tokens": prompt + completion, "cost": cost,
                     "generation_id": generation_id, "source": "openrouter_generation"}
            result = store.reconcile_interrupted_usage(
                conversation_id=conversation_id, message_id=str(message["id"]), usage=usage,
                model=data.get("model"), provider=data.get("provider_name"),
            )
            changed = changed or bool(result.get("ok"))
            if not result.get("ok"):
                logger.warning("Failed to save recovered chat usage: %s", result.get("error"))
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            logger.info("OpenRouter generation usage is not available yet")
    return changed

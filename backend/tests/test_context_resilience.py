from __future__ import annotations

import pytest

from app.core.config import Settings
from app.services.context_resilience import (
    add_openrouter_context_compression,
    deterministic_compact_payload,
    provider_order,
)
from app.services.openrouter import OpenRouterClient


SYNTHETIC_OPENROUTER_TOKEN = "test-openrouter-token"


def test_provider_order_is_deduplicated_and_direct_is_break_glass() -> None:
    assert provider_order("context_gateway", "headroom,openrouter,direct") == (
        "context_gateway",
        "headroom",
        "openrouter",
        "direct",
    )
    assert provider_order("leanctx", "leanctx,context_gateway") == (
        "leanctx",
        "context_gateway",
        "direct",
    )


@pytest.mark.asyncio
async def test_general_and_coding_primary_routes_are_independently_configurable() -> None:
    settings = Settings(
        OPENROUTER_API_KEY=SYNTHETIC_OPENROUTER_TOKEN,
        HIVE_CONTEXT_GATEWAY_BASE_URL="http://context-gateway:8080/v1",
        HIVE_CONTEXT_GATEWAY_API_KEY="gateway-token",
        HIVE_LEANCTX_BASE_URL="http://leanctx:4444/v1",
        HIVE_LEANCTX_API_KEY="lean-token",
    )
    client = OpenRouterClient(settings)
    base = {"model": "test/model", "messages": [{"role": "user", "content": "hello"}]}

    general = [item async for item in client._context_attempts({**base, "_hive_context_profile": "general"})]
    coding = [item async for item in client._context_attempts({**base, "_hive_context_profile": "coding"})]

    assert general[0][0] == "context_gateway"
    assert general[0][1] == "http://context-gateway:8080/v1/chat/completions"
    assert general[0][2]["Authorization"] == "Bearer gateway-token"
    assert "_hive_context_profile" not in general[0][3]

    assert coding[0][0] == "leanctx"
    assert coding[0][1] == "http://leanctx:4444/v1/chat/completions"
    assert coding[0][2]["Authorization"] == "Bearer lean-token"
    assert "_hive_context_profile" not in coding[0][3]


@pytest.mark.asyncio
async def test_primary_can_be_changed_entirely_by_environment_setting() -> None:
    settings = Settings(
        OPENROUTER_API_KEY=SYNTHETIC_OPENROUTER_TOKEN,
        HIVE_CONTEXT_PRIMARY_PROVIDER="openrouter",
        HIVE_CONTEXT_FALLBACK_PROVIDERS="deterministic,direct",
    )
    client = OpenRouterClient(settings)
    payload = {"model": "test/model", "messages": [{"role": "user", "content": "hello"}]}
    routes = [item async for item in client._context_attempts(payload)]
    assert routes[0][0] == "openrouter"
    assert routes[0][2]["Authorization"] == f"Bearer {SYNTHETIC_OPENROUTER_TOKEN}"
    assert routes[0][3]["plugins"] == [{"id": "context-compression"}]


def test_local_compactor_preserves_system_and_latest_turn() -> None:
    payload = {
        "messages": [
            {"role": "system", "content": "rules"},
            {"role": "assistant", "content": "x" * 20_000},
            {"role": "user", "content": "latest"},
        ]
    }
    compacted = deterministic_compact_payload(payload, max_chars=9_000)
    assert compacted["messages"][0]["content"] == "rules"
    assert compacted["messages"][-1]["content"] == "latest"
    assert "locally compacted" in compacted["messages"][1]["content"]


def test_openrouter_context_plugin_is_idempotent() -> None:
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    assert add_openrouter_context_compression(
        add_openrouter_context_compression(payload)
    )["plugins"] == [{"id": "context-compression"}]


def test_empty_or_invalid_fallback_config_keeps_compression_recovery_chain() -> None:
    expected = ("leanctx", "context_gateway", "headroom", "openrouter", "deterministic", "direct")
    assert provider_order("leanctx", "") == expected
    assert provider_order("leanctx", "unknown,invalid") == expected
    # Explicit valid ordering is honoured, even when it only specifies direct.
    assert provider_order("leanctx", "direct") == ("leanctx", "direct")


def test_approved_model_migration_and_explicit_rollback() -> None:
    settings = Settings(
        balanced_model="anthropic/claude-sonnet-5.5",
        premium_model="anthropic/claude-opus-5.5",
        code_model="openai/gpt-5.6-sol",
        audit_model="anthropic/claude-sonnet-5.5",
        audit_model_test_override="anthropic/claude-sonnet-5.5",
        openrouter_model_migration_enabled=True,
    )
    assert settings.balanced_model == "openai/gpt-6.1-terra"
    assert settings.premium_model == "openai/gpt-6.1-sol"
    assert settings.code_model == "openai/gpt-5.6-luna"
    assert settings.audit_model == "anthropic/claude-sonnet-5.5"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", [400, 429])
async def test_scheduled_flex_falls_back_to_same_model_once(monkeypatch: pytest.MonkeyPatch, failure_status: int) -> None:
    client = OpenRouterClient(Settings(openrouter_scheduled_flex_enabled=True))
    calls: list[dict] = []

    async def fake_post(payload: dict) -> dict:
        calls.append(payload)
        if payload.get("service_tier") == "flex":
            return {"_retryable_model_error": True, "status_code": failure_status}
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(client, "_post_json_once", fake_post)
    base = {"model": "openai/gpt-6.1-terra", "messages": [], "provider": {"data_collection": "deny"}}
    result = await client._post_json({**base, "_hive_scheduled_flex": True})
    assert result["choices"][0]["message"]["content"] == "ok"
    assert calls == [{**base, "service_tier": "flex", "provider": {**base["provider"], "require_parameters": True}}, {**base, "service_tier": "default"}]
    calls.clear()
    await client._post_json(base)
    assert calls == [base]
    calls.clear()
    luna = {**base, "model": "openai/gpt-5.6-luna"}
    await client._post_json({**luna, "_hive_scheduled_flex": True})
    assert calls == [{**luna, "service_tier": "flex", "provider": {**luna["provider"], "require_parameters": True}}, {**luna, "service_tier": "default"}]
    calls.clear()
    unsupported = {**base, "model": "openrouter/free"}
    await client._post_json({**unsupported, "_hive_scheduled_flex": True})
    assert calls == [unsupported]


@pytest.mark.asyncio
async def test_rate_limit_cooldown_blocks_stream_and_json_across_clients(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(OpenRouterClient, "_cooldown_until", {})
    settings = Settings(OPENROUTER_API_KEY=SYNTHETIC_OPENROUTER_TOKEN)
    first = OpenRouterClient(settings)
    second = OpenRouterClient(settings)
    first._record_rate_limit(httpx.Response(429, headers={"Retry-After": "60"}))
    assert second._rate_limited()
    payload = {"model": "test/model", "messages": [{"role": "user", "content": "hello"}]}
    events = [
        event async for event in second._stream_route_attempt(
            payload, url="https://example.invalid", headers={}
        )
    ]
    assert events[0]["status_code"] == 429
    result = await second._post_json_once(payload)
    assert result["status_code"] == 429
    assert result["_retryable_model_error"] is True

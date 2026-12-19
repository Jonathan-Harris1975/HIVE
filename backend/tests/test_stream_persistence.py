from __future__ import annotations

from pathlib import Path

import pytest

from app.api import chat as chat_api
from app.api.chat import ChatRequest
from app.core.config import Settings
from app.storage.sql_store import SqlStore


class FakeStreamingClient:
    def __init__(self, settings: Settings) -> None:  # noqa: ARG002
        pass

    async def stream_chat_completion(self, payload, fallback_models=None):  # noqa: ANN001, ARG002
        yield {"event": "token", "content": "Hello "}
        yield {"event": "token", "content": "from HIVE"}
        yield {
            "event": "done",
            "ok": True,
            "model_used": "test/model",
            "provider": "test-provider",
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5, "cost": 0.002},
        }


@pytest.mark.asyncio
async def test_stream_chat_persists_completed_turn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_path = tmp_path / "hive.sqlite3"
    settings = Settings(
        APP_ENV="test",
        DATABASE_ENABLED=True,
        DATABASE_URL=f"sqlite:///{db_path}",
        OPENROUTER_API_KEY="test",
    )
    store = SqlStore(settings)
    assert store.init_schema()["ok"] is True
    monkeypatch.setattr(chat_api, "OpenRouterClient", FakeStreamingClient)

    request = ChatRequest(
        message="Start a persisted stream",
        mode="general",
        model="test/model",
        conversation_id="stream-conversation",
    )
    payload, fallbacks = chat_api.build_payload(request, settings)
    events = [
        event
        async for event in chat_api._stream_and_record_chat(  # noqa: SLF001
            request=request,
            payload=payload,
            fallback_models=fallbacks,
            settings=settings,
        )
    ]

    assert events[0] == {
        "event": "meta",
        "type": "conversation",
        "conversation_id": "stream-conversation",
    }
    assert events[-1]["event"] == "done"
    assert events[-1]["db_recorded"] is True
    assert events[-1]["conversation_id"] == "stream-conversation"

    saved = store.get_conversation("stream-conversation")
    assert saved["ok"] is True
    assert saved["conversation"]["title"] == "Start a persisted stream"
    assert [message["content"] for message in saved["messages"]] == [
        "Start a persisted stream",
        "Hello from HIVE",
    ]


class FakeTruncatedStreamingClient:
    def __init__(self, settings: Settings) -> None:  # noqa: ARG002
        pass

    async def stream_chat_completion(self, payload, fallback_models=None):  # noqa: ANN001, ARG002
        yield {"event": "token", "content": "Partial but useful"}
        yield {
            "event": "done",
            "ok": True,
            "model_used": "test/model",
            "provider": "test-provider",
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5, "cost": 0.002},
            "finish_reason": "length",
            "completion_truncated": True,
        }


@pytest.mark.asyncio
async def test_stream_chat_exposes_and_records_truncation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_path = tmp_path / "hive-truncated.sqlite3"
    settings = Settings(
        APP_ENV="test",
        DATABASE_ENABLED=True,
        DATABASE_URL=f"sqlite:///{db_path}",
        OPENROUTER_API_KEY="test",
    )
    store = SqlStore(settings)
    assert store.init_schema()["ok"] is True
    monkeypatch.setattr(chat_api, "OpenRouterClient", FakeTruncatedStreamingClient)

    request = ChatRequest(
        message="Give me a long answer",
        mode="general",
        model="test/model",
        conversation_id="truncated-stream-conv",
    )
    payload, fallbacks = chat_api.build_payload(request, settings)
    events = [
        event
        async for event in chat_api._stream_and_record_chat(  # noqa: SLF001
            request=request,
            payload=payload,
            fallback_models=fallbacks,
            settings=settings,
        )
    ]

    assert events[-1]["db_recorded"] is True
    assert events[-1]["finish_reason"] == "length"
    assert events[-1]["completion_truncated"] is True
    saved = store.get_conversation("truncated-stream-conv")
    metadata = saved["messages"][-1]["metadata"]
    assert metadata["completion_truncated"] is True


@pytest.mark.asyncio
async def test_interrupted_stream_retains_partial_text_and_known_fallback_cost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = Settings(APP_ENV="test", DATABASE_ENABLED=True, DATABASE_URL=f"sqlite:///{tmp_path / 'interrupted.sqlite'}", OPENROUTER_API_KEY="test")
    store = SqlStore(settings)
    assert store.init_schema()["ok"]

    class InterruptedClient:
        def __init__(self, settings):
            pass

        async def stream_chat_completion(self, payload, fallback_models=None):
            yield {"event": "meta", "type": "empty_reply_retry", "usage_attempt": {"model": "first", "provider": "p", "usage": {"cost": 0.01}}}
            yield {"event": "token", "content": "partial"}
            yield {"event": "token", "content": "not seen"}

    monkeypatch.setattr(chat_api, "OpenRouterClient", InterruptedClient)
    request = ChatRequest(message="Test interruption", mode="general", conversation_id="interrupted")
    stream = chat_api._stream_and_record_chat(request=request, payload={}, fallback_models=[], settings=settings)
    assert (await anext(stream))["type"] == "conversation"
    assert (await anext(stream))["type"] == "empty_reply_retry"
    assert (await anext(stream))["content"] == "partial"
    await stream.aclose()
    saved = store.get_conversation("interrupted")
    assert saved["messages"][-1]["content"] == "partial"
    assert saved["messages"][-1]["metadata"]["stream_ended_early"] is True
    assert store.list_conversations()["conversations"][0]["total_cost_usd"] is None
    costs = store.cost_summary()
    assert costs["ok"] is True
    assert costs["totals"]["cost_usd"] == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_cancelled_stream_before_first_provider_event_is_persisted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = Settings(
        APP_ENV="test",
        DATABASE_ENABLED=True,
        DATABASE_URL=f"sqlite:///{tmp_path / 'cancelled-before-event.sqlite'}",
        OPENROUTER_API_KEY="test",
    )
    store = SqlStore(settings)
    assert store.init_schema()["ok"]

    class CancelledBeforeEventClient:
        def __init__(self, settings):  # noqa: ANN001, ARG002
            pass

        async def stream_chat_completion(self, payload, fallback_models=None):  # noqa: ANN001, ARG002
            if False:
                yield {}

    monkeypatch.setattr(chat_api, "OpenRouterClient", CancelledBeforeEventClient)
    request = ChatRequest(message="Stop immediately", mode="general", conversation_id="cancelled-before-event")
    stream = chat_api._stream_and_record_chat(request=request, payload={}, fallback_models=[], settings=settings)

    assert (await anext(stream))["type"] == "conversation"
    await stream.aclose()

    saved = store.get_conversation("cancelled-before-event")
    assert saved["ok"] is True
    assert [message["role"] for message in saved["messages"]] == ["user", "assistant"]
    assert saved["messages"][-1]["content"] == ""
    assert saved["messages"][-1]["metadata"]["ok"] is False
    assert saved["messages"][-1]["metadata"]["client_disconnect_or_cancel"] is True
    assert saved["messages"][-1]["cost_usd"] is None
    listed = store.list_conversations()["conversations"][0]
    assert listed["total_tokens"] is None
    assert listed["total_cost_usd"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "mode", "selected"),
    [
        ("Write an imaginary museum profile", "auto", "test/general"),
        ("Help me navigate a city airport gate", "auto", "test/general"),
        ("Compare the aims of these museum guides", "auto", "test/general"),
        ("Check the AIMS release approval gate", "auto", "test/audit"),
        ("Inspect a Python traceback", "auto", "test/code"),
        ("Review the spreadsheet", "auto", "test/file"),
        ("Explain deployment audit in simple language", "general", "test/general"),
        ("Explain the HIVE audit code", "code", "test/code"),
        ("Review the HIVE audit attachment", "file_analysis", "test/file"),
        ("Summarise the article", "brand", "test/audit"),
    ],
)
async def test_browser_stream_routes_by_mode_and_full_words(
    monkeypatch: pytest.MonkeyPatch, prompt: str, mode: str, selected: str,
) -> None:
    settings = Settings(
        APP_ENV="test", DATABASE_ENABLED=False, DEFAULT_MODEL="test/general",
        CODE_MODEL="test/code", AUDIT_MODEL="test/audit", BALANCED_MODEL="test/file",
        OPENROUTER_API_KEY="test",
    )
    providers: list[str] = []

    class RoutingClient(FakeStreamingClient):
        async def stream_chat_completion(self, payload, fallback_models=None):
            providers.append(payload["model"])
            yield {"event": "token", "content": "test response"}
            yield {"event": "done", "ok": True, "model_used": payload["model"]}

    monkeypatch.setattr(chat_api, "OpenRouterClient", RoutingClient)
    request = ChatRequest(message=prompt, mode=mode)
    response = await chat_api.chat_stream(request, settings)
    async for _frame in response.body_iterator:
        pass
    assert providers == [selected]


def test_nonstream_model_client_keeps_existing_routing() -> None:
    settings = Settings(APP_ENV="test", DEFAULT_MODEL="test/general", BALANCED_MODEL="test/file")
    request = ChatRequest(message="Write an imaginary museum profile", mode="auto")
    old_payload, _ = chat_api.build_payload(request, settings)
    new_payload, _, _ = chat_api.build_payload_with_context(request, settings, interactive_chat=True)
    assert old_payload["model"] == "test/file"
    assert new_payload["model"] == "test/general"


@pytest.mark.asyncio
async def test_exhaustion_keeps_bounded_typed_evidence_without_more_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    db_path = tmp_path / "hive-failed.sqlite3"
    settings = Settings(
        APP_ENV="test", DATABASE_ENABLED=True, DATABASE_URL=f"sqlite:///{db_path}",
        OPENROUTER_API_KEY="test",
    )
    store = SqlStore(settings)
    assert store.init_schema()["ok"] is True
    calls = 0

    class ExhaustedClient(FakeStreamingClient):
        async def stream_chat_completion(self, payload, fallback_models=None):
            nonlocal calls
            calls += 1
            for model in ("test/first", "test/fallback"):
                yield {"event": "meta", "type": "model_attempt", "model_used": model}
                yield {"event": "meta", "type": "model_fallback", "failure_kind": "model_timeout"}
            yield {"event": "meta", "failure_kind": "unrecognised provider output and private payload"}
            yield {"event": "done", "ok": False, "finish_reason": "all_attempts_failed"}

    monkeypatch.setattr(chat_api, "OpenRouterClient", ExhaustedClient)
    request = ChatRequest(message="A harmless test", conversation_id="failed-conversation")
    events = [
        event async for event in chat_api._stream_and_record_chat(
            request=request, payload={}, fallback_models=[], settings=settings,
        )
    ]
    expected = {"attempt_count": 2, "failure_kinds": ["model_timeout"]}
    assert calls == 1
    assert events[-1]["ok"] is False
    assert events[-1]["attempt_summary"] == expected
    assert "timed out" in events[-1]["message"]
    saved = store.get_conversation("failed-conversation")["messages"][-1]
    assert saved["metadata"]["attempt_summary"] == expected

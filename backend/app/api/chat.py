from __future__ import annotations

import asyncio
import re
import time
import uuid
import unicodedata
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.api.redacted_analysis import _body, _parse, _screen, _JSON_TYPE, _MAX_BODY, _HEADERS
from app.services import secure_cloudflare
from app.core.security import require_admin
from app.core.sse import heartbeat_stream
from app.services.brand_modes import build_system_prompt
from app.services.context_manager import ContextWindow
from app.services.chat_input_boundary import (
    require_credential_free,
    require_ordinary_classification,
)
from app.services.model_governance import ModelUseJustification
from app.services.model_router import Mode, ModelRouter, TaskType
from app.services.openrouter import OpenRouterClient, private_chat_payload
from app.storage.sql_store import SqlStore, _default_conversation_title

router = APIRouter(tags=["chat"], dependencies=[Depends(require_admin)])


class ChatTurn(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str


class ChatRequest(BaseModel):
    message: str
    history: list[ChatTurn] = Field(default_factory=list)
    mode: Mode = Mode.AUTO
    model: str | None = None
    data_classification: Literal["public", "internal", "confidential", "restricted"] = "internal"
    model_justification: ModelUseJustification | None = None
    temperature: float = 0.4
    max_tokens: int = 2600
    conversation_id: str | None = None
    use_persisted_history: bool = True
    db_history_limit: int = Field(20, ge=0, le=100)
    test_run_id: str | None = Field(None, max_length=120)


class AutoTitleRequest(BaseModel):
    force: bool = False


class AutoTitleResponse(BaseModel):
    ok: bool
    conversation_id: str
    title: str | None = None
    auto_titled: bool = False
    skipped: bool = False
    error: str | None = None


class ConversationSummary(BaseModel):
    id: str
    mode: str | None = None
    model: str | None = None
    title: str | None = None
    auto_titled: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    message_count: int = 0
    total_tokens: int | None = None
    total_cost_usd: float | None = None
    cost_usd: float | None = None


class ConversationListResponse(BaseModel):
    ok: bool
    enabled: bool | None = None
    count: int | None = None
    conversations: list[ConversationSummary] = Field(default_factory=list)
    error: str | None = None


def build_payload(request: ChatRequest, settings: Settings) -> tuple[dict[str, object], list[str]]:
    payload, fallbacks, _request_context = build_payload_with_context(request, settings)
    return payload, fallbacks


def build_payload_with_context(
    request: ChatRequest,
    settings: Settings,
    *,
    interactive_chat: bool = False,
) -> tuple[dict[str, object], list[str], dict[str, object]]:
    router_service = ModelRouter(settings)
    classify = router_service.classify_interactive_task if interactive_chat else router_service.classify_task
    task = classify(request.message, request.mode)
    effective_mode = router_service.resolve_mode(task, request.mode)
    decision = router_service.select_model_decision(
        task,
        request.model,
        data_classification=request.data_classification,
        justification=request.model_justification,
    )
    selected_model = decision.selected_model
    fallback_models = router_service.fallback_models_for_task(
        task,
        selected_model,
        allow_free=decision.free_fallback_allowed,
        allow_premium=decision.justification_valid,
    )

    window = ContextWindow()
    window.add("system", build_system_prompt(effective_mode))
    request_context: dict[str, object] = {"model_governance": decision.public_payload()}

    if request.conversation_id and request.use_persisted_history and request.db_history_limit > 0:
        for persisted_turn in SqlStore(settings).recent_chat_turns(
            request.conversation_id,
            limit=request.db_history_limit,
        ):
            if interactive_chat:
                require_credential_free(persisted_turn["content"])
            window.add(persisted_turn["role"], persisted_turn["content"])

    for turn in request.history:
        if not interactive_chat or turn.role != "system":
            window.add(turn.role, turn.content)
    window.add("user", request.message)

    payload: dict[str, object] = {
        "model": selected_model,
        "messages": window.trimmed_messages(),
        "temperature": request.temperature,
        "max_tokens": max(request.max_tokens, settings.openrouter_min_response_tokens),
        # Ask OpenRouter to return real per-request cost accounting in `usage.cost`.
        # SqlStore.record_chat already reads usage["cost"] and persists it to
        # hive_messages.cost_usd; without this flag OpenRouter omits the field and
        # every conversation's cost_usd/total_cost_usd silently stays null.
        "usage": {"include": True},
        "_hive_context_profile": "coding" if task == TaskType.CODE else "general",
    }
    return private_chat_payload(payload) if interactive_chat else payload, fallback_models, request_context


@router.get("/chat/conversations", response_model=ConversationListResponse)
def list_chat_conversations(
    limit: int = Query(50, ge=1, le=200),
    settings: Settings = Depends(get_settings),
) -> ConversationListResponse:
    """Return persisted chat conversations with auto-title and usage metadata."""

    result = SqlStore(settings).list_conversations(limit=limit)
    if not result.get("ok"):
        return ConversationListResponse(
            ok=False,
            enabled=bool(result.get("enabled")),
            error=str(result.get("error") or "conversation_storage_unavailable"),
        )
    conversations = [
        ConversationSummary(**item)
        for item in result.get("conversations", [])
        if isinstance(item, dict)
    ]
    return ConversationListResponse(
        ok=True, enabled=True, count=len(conversations), conversations=conversations
    )


@router.post("/chat/conversations/{conversation_id}/auto-title", response_model=AutoTitleResponse)
async def auto_title_conversation(
    conversation_id: str,
    request: AutoTitleRequest | None = None,
    settings: Settings = Depends(get_settings),
) -> AutoTitleResponse:
    """Generate and persist a concise title from the first stored exchange."""

    store = SqlStore(settings)
    exchange = store.first_conversation_exchange(conversation_id)
    user_message = (exchange.get("user_message") or "").strip()
    assistant_reply = (exchange.get("assistant_reply") or "").strip()
    if not user_message or not assistant_reply:
        return AutoTitleResponse(ok=True, conversation_id=conversation_id, skipped=True)
    require_credential_free(user_message, assistant_reply)

    state = store.conversation_auto_title_state(conversation_id)
    if state.get("ok"):
        current_title = str(state.get("title") or "").strip()
        current_auto_titled = bool(state.get("auto_titled"))
        default_title = _default_conversation_title(user_message) or ""
        force = bool(request.force) if request else False
        if current_auto_titled and current_title and not force:
            return AutoTitleResponse(
                ok=True,
                conversation_id=conversation_id,
                title=current_title,
                auto_titled=True,
                skipped=True,
            )
        if (
            current_title
            and not current_auto_titled
            and current_title != default_title
            and not force
        ):
            return AutoTitleResponse(
                ok=True,
                conversation_id=conversation_id,
                title=current_title,
                auto_titled=False,
                skipped=True,
            )

    router_policy = ModelRouter(settings)
    title_model = router_policy.select_title_model()
    payload: dict[str, object] = {
        "model": title_model,
        "messages": [
            {
                "role": "system",
                "content": "Generate a concise 4–6 word title for this conversation. Return only the title, no punctuation.",
            },
            {
                "role": "user",
                "content": f"User: {user_message[:1200]}\nAssistant: {assistant_reply[:1200]}",
            },
        ],
        "temperature": 0.2,
        "max_tokens": 24,
        "usage": {"include": True},
    }
    completion = await OpenRouterClient(settings).chat_completion(
        private_chat_payload(payload),
        fallback_models=router_policy.fallback_models_for_task(
            TaskType.SUMMARY,
            title_model,
            allow_free=False,
        ),
    )
    usage = completion.get("usage")
    title_attempts = completion.get("hive_extra_usage") or []
    if not completion.get("_all_attempts_failed"):
        title_attempts = [*title_attempts, {"model": completion.get("model") or title_model,
                                          "provider": completion.get("provider"), "usage": usage}]
    for attempt in title_attempts:
        attempt_usage = attempt.get("usage")
        usage_record = await asyncio.to_thread(
            store.record_usage_event,
            conversation_id=conversation_id,
            model_used=str(attempt.get("model") or title_model),
            provider=(str(attempt.get("provider")) if attempt.get("provider") else None),
            usage=attempt_usage if isinstance(attempt_usage, dict) else {},
            metadata={"operation": "conversation_auto_title"},
        )
        if not usage_record.get("ok"):
            return AutoTitleResponse(ok=False, conversation_id=conversation_id,
                                     error=str(usage_record.get("error") or "title_usage_not_saved"))
    if completion.get("_all_attempts_failed"):
        return AutoTitleResponse(ok=False, conversation_id=conversation_id, skipped=True,
                                 error=str(completion.get("hive_error_code") or "title_generation_failed"))
    choice = (completion.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    title = _clean_auto_title(_reply_text(message.get("content")))
    if not title:
        return AutoTitleResponse(
            ok=True, conversation_id=conversation_id, skipped=True, error="empty_title"
        )

    result = store.set_auto_title(conversation_id, title)
    if not result.get("ok"):
        return AutoTitleResponse(
            ok=False,
            conversation_id=conversation_id,
            title=title,
            error=str(result.get("error") or "title_not_saved"),
        )
    return AutoTitleResponse(
        ok=True, conversation_id=conversation_id, title=title, auto_titled=True
    )


_REDACTED_CHAT_MODEL = "@cf/openai/gpt-oss-120b"
_REDACTED_CHAT_IN_FLIGHT = asyncio.Lock()
_REDACTED_CHAT_BUSY = False

def _screen_redacted_chat(value: object) -> str | None:
    """Mirror the new UI boundary without altering the reviewed analysis contract."""
    issue = _screen(value)
    if issue is not None or not isinstance(value, str):
        return issue or "invalid"
    normalized = unicodedata.normalize("NFKC", value)
    if re.search(r"\bmailto:|\bdata:[^,\s]{0,100},", normalized, re.IGNORECASE):
        return "invalid"
    for ch in value + normalized:
        code = ord(ch)
        if ((code < 32 and code not in {9, 10, 13}) or 127 <= code <= 159
                or 0x200B <= code <= 0x200F or 0x202A <= code <= 0x202E
                or 0x2060 <= code <= 0x206F or 0xD800 <= code <= 0xDFFF or code == 0xFEFF):
            return "invalid"
    return _screen(normalized)


def _redacted_chat_failure(reason: str) -> JSONResponse:
    status = {"invalid": 400, "secret_detected": 400, "busy": 429, "quota_exhausted": 429}.get(reason, 503)
    return JSONResponse({"ok": False, "reason": reason}, status_code=status, headers=_HEADERS)


@router.get("/chat/redacted-free/status", include_in_schema=False)
async def redacted_chat_status(request: Request, settings: Settings = Depends(get_settings)) -> JSONResponse:
    if request.scope["query_string"] or "content-encoding" in request.headers:
        return _redacted_chat_failure("invalid")
    try:
        await _body(request, 0)
    except (ValueError, TimeoutError, ClientDisconnect):
        return _redacted_chat_failure("invalid")
    return JSONResponse({"enabled": secure_cloudflare.chat_configured(settings)}, headers=_HEADERS)


@router.post("/chat/redacted-free", include_in_schema=False)
async def redacted_free_chat(request: Request, settings: Settings = Depends(get_settings)) -> JSONResponse:
    """Stateless reviewed text-only Chat; no history, persistence or model fallback."""
    if not secure_cloudflare.chat_configured(settings):
        return _redacted_chat_failure("disabled")
    if (request.scope["query_string"] or len(request.headers.getlist("content-type")) != 1
            or not _JSON_TYPE.fullmatch(request.headers.get("content-type", ""))
            or "content-encoding" in request.headers or len(request.headers.getlist("content-length")) > 1):
        return _redacted_chat_failure("invalid")
    try:
        payload = _parse(await _body(request, _MAX_BODY))
        if set(payload) != {"text", "acknowledged"} or payload["acknowledged"] is not True:
            return _redacted_chat_failure("invalid")
        issue = _screen_redacted_chat(payload["text"])
        if issue:
            return _redacted_chat_failure(issue)
    except (ValueError, RecursionError, TimeoutError, ClientDisconnect):
        return _redacted_chat_failure("invalid")
    global _REDACTED_CHAT_BUSY
    if _REDACTED_CHAT_BUSY:
        return _redacted_chat_failure("busy")
    _REDACTED_CHAT_BUSY = True
    try:
        async with _REDACTED_CHAT_IN_FLIGHT:
            reason, reply = await secure_cloudflare.chat(settings, str(payload["text"]))
    finally:
        _REDACTED_CHAT_BUSY = False
    if reason != "ready":
        return _redacted_chat_failure(reason)
    if _screen_redacted_chat(reply) is not None:
        return _redacted_chat_failure("processor_unavailable")
    return JSONResponse({"ok": True, "reply": reply, "model": _REDACTED_CHAT_MODEL}, headers=_HEADERS)


@router.post("/chat/stream")
async def chat_stream(
    request: ChatRequest,
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    """Stream a chat response and persist the completed turn.

    A conversation identifier is allocated before the first token and emitted as a
    ``meta`` SSE event. The final ``done`` event includes persistence status so the
    frontend can update its sidebar without issuing a second write request.
    """

    require_ordinary_classification(request.data_classification)
    require_credential_free(request.message, *(turn.content for turn in request.history))
    conversation_id = request.conversation_id or str(uuid.uuid4())
    request_with_id = request.model_copy(update={"conversation_id": conversation_id})
    build_started = time.perf_counter()
    payload, fallback_models, request_context = build_payload_with_context(
        request_with_id, settings, interactive_chat=True
    )
    request_timings = {"payload_build_seconds": round(time.perf_counter() - build_started, 3)}
    stream = _stream_and_record_chat(
        request=request_with_id,
        payload=payload,
        fallback_models=fallback_models,
        settings=settings,
        request_context=request_context,
        request_timings=request_timings,
    )
    return StreamingResponse(heartbeat_stream(stream), media_type="text/event-stream")


async def _stream_and_record_chat(
    *,
    request: ChatRequest,
    payload: dict[str, object],
    fallback_models: list[str],
    settings: Settings,
    request_context: dict[str, object] | None = None,
    request_timings: dict[str, float] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    conversation_id = request.conversation_id or str(uuid.uuid4())
    client = OpenRouterClient(settings)
    reply_parts: list[str] = []
    observed_attempts: list[dict[str, Any]] = []
    failure_kinds: set[str] = set()
    attempt_count = 0
    recorded = False
    generation: dict[str, Any] = {}
    stream_started = time.perf_counter()

    meta_event: dict[str, Any] = {
        "event": "meta",
        "type": "conversation",
        "conversation_id": conversation_id,
    }
    if request_timings is not None:
        meta_event["timings"] = request_timings
    if request_context is not None:
        meta_event["model_governance"] = request_context.get("model_governance")

    try:
        yield meta_event
        async for event in client.stream_chat_completion(payload, fallback_models=fallback_models):
            event_name = str(event.get("event") or "message")
            if event.get("type") in {"model_attempt", "context_attempt_failed"}:
                generation = {}
            if event.get("type") == "model_attempt":
                attempt_count += 1
            failure_kind = event.get("failure_kind")
            if isinstance(failure_kind, str) and failure_kind in {
                "model_timeout", "rate_limited", "provider_unavailable", "empty_reply", "upstream_error",
            }:
                failure_kinds.add(failure_kind)
            if event.get("type") == "generation":
                generation = {key: event.get(key) for key in ("generation_id", "model_used", "provider")}
            if isinstance(event.get("usage_attempt"), dict):
                observed_attempts.append(event["usage_attempt"])
            if event_name == "token":
                content = event.get("content")
                if isinstance(content, str):
                    reply_parts.append(content)
                yield event
                continue

            if event_name == "done":
                if event.get("finish_reason") == "all_attempts_failed":
                    summary = {"attempt_count": attempt_count, "failure_kinds": sorted(failure_kinds)}
                    event = {**event, "attempt_summary": summary}
                    if failure_kinds == {"model_timeout"}:
                        event["message"] = "The model routes timed out before returning a reply."
                    elif failure_kinds == {"rate_limited"}:
                        event["message"] = "The model routes are temporarily rate-limited."
                    elif failure_kinds == {"provider_unavailable"}:
                        event["message"] = "The model providers are temporarily unavailable."
                result = await asyncio.to_thread(
                    _record_streamed_turn,
                    request=request,
                    event={**generation, **event},
                    reply="".join(reply_parts),
                    conversation_id=conversation_id,
                    settings=settings,
                    stream_ended_early=bool(event.get("partial_response") or (reply_parts and not event.get("ok"))),
                    request_context=request_context,
                    timings={
                        **(request_timings or {}),
                        "stream_total_seconds": round(time.perf_counter() - stream_started, 3),
                    },
                )
                recorded = True
                yield {
                    **event,
                    "conversation_id": conversation_id,
                    "db_recorded": bool(result.get("ok")),
                    "db_error": result.get("error"),
                    "model_governance": _model_governance_context(request_context),
                    "timings": {
                        **(request_timings or {}),
                        "stream_total_seconds": round(time.perf_counter() - stream_started, 3),
                    },
                }
                return

            yield event
    finally:
        # A browser tab can close halfway through an SSE response. Preserve any text
        # already generated so the database and conversation list do not silently
        # diverge from what the user saw.
        if not recorded:
            # The browser can abort before OpenRouter has returned a token, model
            # identity or usage receipt. Persist the turn anyway so cancellation
            # cannot leave a phantom, UI-only conversation. Unknown usage remains
            # NULL and is reconciled later if the provider exposes a receipt.
            await asyncio.to_thread(
                _record_streamed_turn,
                request=request,
                event={
                    "ok": False,
                    "hive_extra_usage": observed_attempts,
                    "client_disconnect_or_cancel": True,
                    **generation,
                },
                reply="".join(reply_parts),
                conversation_id=conversation_id,
                settings=settings,
                stream_ended_early=True,
                request_context=request_context,
                timings={
                    **(request_timings or {}),
                    "stream_total_seconds": round(time.perf_counter() - stream_started, 3),
                },
            )


def _record_streamed_turn(
    *,
    request: ChatRequest,
    event: dict[str, Any],
    reply: str,
    conversation_id: str,
    settings: Settings,
    stream_ended_early: bool,
    request_context: dict[str, object] | None = None,
    timings: dict[str, float] | None = None,
) -> dict[str, object]:
    usage = event.get("usage")
    finish_ok = bool(event.get("ok")) and not stream_ended_early
    return SqlStore(settings).record_chat(
        conversation_id=conversation_id,
        mode=str(request.mode),
        user_message=request.message,
        assistant_reply=reply,
        model_used=str(event.get("model_used")) if event.get("model_used") else None,
        provider=str(event.get("provider")) if event.get("provider") else None,
        usage=usage if isinstance(usage, dict) else None,
        extra_usage=event.get("hive_extra_usage") or [],
        metadata={
            "endpoint": "/v1/chat/stream",
            "ok": finish_ok,
            "stream_ended_early": stream_ended_early,
            "test_run_id": request.test_run_id,
            "model_governance": _model_governance_context(request_context),
            "timings": timings or {},
            "finish_reason": event.get("finish_reason"),
            **({"attempt_summary": event["attempt_summary"]} if "attempt_summary" in event else {}),
            "completion_truncated": bool(event.get("completion_truncated")),
            "partial_response": bool(event.get("partial_response")),
            "client_disconnect_or_cancel": bool(event.get("client_disconnect_or_cancel")),
            "generation_id": event.get("generation_id"),
        },
    )


@router.post("/chat")
async def chat(
    request: ChatRequest,
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Non-streaming endpoint for Make.com and smoke tests."""

    payload, fallback_models, request_context = build_payload_with_context(request, settings)
    client = OpenRouterClient(settings)
    completion = await client.chat_completion(payload, fallback_models=fallback_models)
    choice = (completion.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    reply = _reply_text(message.get("content"))
    finish_reason = choice.get("finish_reason")
    empty_reply = not reply.strip()
    ok = not bool(completion.get("_all_attempts_failed")) and not empty_reply
    model_used = completion.get("model") or payload.get("model")
    provider = completion.get("provider")
    usage = completion.get("usage")
    db_record = await asyncio.to_thread(
        SqlStore(settings).record_chat,
        conversation_id=request.conversation_id,
        mode=str(request.mode),
        user_message=request.message,
        assistant_reply=reply,
        model_used=str(model_used) if model_used else None,
        provider=str(provider) if provider else None,
        usage=usage if isinstance(usage, dict) else None,
        extra_usage=completion.get("hive_extra_usage") or [],
        metadata={
            "endpoint": "/v1/chat",
            "ok": ok,
            "finish_reason": finish_reason,
            "empty_reply": empty_reply,
            "test_run_id": request.test_run_id,
            "model_governance": _model_governance_context(request_context),
        },
    )
    return {
        "ok": ok,
        "reply": reply,
        "model_used": model_used,
        "provider": provider,
        "usage": usage,
        "raw_finish_reason": finish_reason,
        "completion_truncated": finish_reason == "length",
        "empty_reply": empty_reply,
        "error_code": completion.get("hive_error_code"),
        "attempts": completion.get("hive_attempts"),
        "conversation_id": db_record.get("conversation_id") or request.conversation_id,
        "db_recorded": bool(db_record.get("ok")),
        "db_error": db_record.get("error"),
        "model_governance": _model_governance_context(request_context),
    }


def _clean_auto_title(value: object) -> str:
    title = " ".join(str(value or "").replace("\n", " ").split()).strip()
    title = title.strip(" \"'`.,:;!?-–—()[]{}")
    if not title:
        return ""
    words = title.split()[:8]
    return " ".join(words)[:80].strip()


def _model_governance_context(
    request_context: dict[str, object] | None,
) -> dict[str, object] | None:
    raw = (request_context or {}).get("model_governance")
    return raw if isinstance(raw, dict) else None


def _reply_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content)

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services import secure_cloudflare as cf

_ADMIN = "synthetic-redacted-chat-admin-for-tests"
_AUTH = {"Authorization": f"Bearer {_ADMIN}"}
_PREFIX = "/v1/chat/redacted-free"
_MODEL = "@cf/openai/gpt-oss-120b"
_TEXT = "How many chairs in a room with two pairs?"
_CLIENT = httpx.AsyncClient


def client(**overrides):
    config = dict(APP_ENV="production", ADMIN_BEARER_TOKEN=_ADMIN, ALLOWED_HOSTS="testserver",
                  RAMS_PRIVATE_MESH=True, RAMS_BASE_URL="http://rams.static-helaina.internal:8000",
                  HIVE_SECURE_CF_ENABLED=True, HIVE_SECURE_CF_FREE_VERIFIED=True,
                  HIVE_SECURE_CF_SAGE_ENABLED=True, HIVE_SECURE_CF_SAGE_CALLER_TOKEN="x"*64,
                  HIVE_SAGE_ONLY_REQUIRED=True, HIVE_SECURE_CF_CHAT_ENABLED=True)
    return TestClient(create_app(Settings(**(config | overrides))))


def install(monkeypatch, *, status=200, result="Four chairs.", bad_contract=False):
    calls = []
    class Stream(httpx.AsyncByteStream):
        def __init__(self, value):
            self.value = json.dumps(value).encode()

        async def __aiter__(self):
            yield self.value

    def respond(request):
        calls.append(request)
        value = {"success": True, "result": [{"name": _MODEL}]} if request.method == "GET" else {
            "model": _MODEL, "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": result}}]
        }
        return httpx.Response(200 if request.method == "GET" else status, stream=Stream(value),
                              headers={"content-type": "application/json",
                                       "x-sage-secure-cf-contract": "bad" if bad_contract else "hive-secure-cf-v1"})

    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return _CLIENT(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(cf.httpx, "AsyncClient", factory)
    return calls


def test_explicit_reviewed_single_turn_only_sage_not_persisted(monkeypatch):
    calls = install(monkeypatch)
    from app.storage.sql_store import SqlStore
    def forbidden(*args, **kwargs):
        pytest.fail("conversation storage touched")
    monkeypatch.setattr(SqlStore, "record_chat", forbidden)
    monkeypatch.setattr(SqlStore, "recent_chat_turns", forbidden)
    c = client()
    assert c.get(_PREFIX + "/status", headers=_AUTH).json() == {"enabled": True}
    assert c.post(_PREFIX, headers=_AUTH, json={"text": _TEXT, "acknowledged": True}).json() == {
        "ok": True, "reply": "Four chairs.", "model": _MODEL,
    }
    assert [r.url.path for r in calls] == ["/v1/egress/hive/secure-cf/readiness", "/v1/egress/hive/secure-cf/chat"]
    assert all(r.url.host == "sage.jonathan-harris.online" for r in calls)
    assert json.loads(calls[-1].content) == {"text": _TEXT, "acknowledged": True}


@pytest.mark.parametrize("payload", [
    {"text": _TEXT}, {"text": _TEXT, "acknowledged": False},
    {"text": _TEXT, "acknowledged": True, "history": []},
    {"text": _TEXT, "acknowledged": True, "files": []},
    {"text": _TEXT, "acknowledged": True, "data_classification": "confidential"},
    {"text": "password=" + "FixtureNeverSent12345", "acknowledged": True},
    {"text": "https://example.com", "acknowledged": True},
    {"text": "mailto:fixture@example.com", "acknowledged": True},
    {"text": "x" * 4097, "acknowledged": True},
    {"text": "hidden\u200ftext", "acknowledged": True},
    {"text": "hidden\u0085text", "acknowledged": True},
    {"text": "ｐａｓｓｗｏｒｄ＝" + "SyntheticFixtureNotSent123", "acknowledged": True},
])
def test_bad_payload_never_calls_provider(monkeypatch, payload):
    calls = install(monkeypatch)
    assert client().post(_PREFIX, headers=_AUTH, json=payload).status_code == 400
    assert not calls


@pytest.mark.parametrize("override", [
    {"HIVE_SECURE_CF_CHAT_ENABLED": False}, {"HIVE_SECURE_CF_SAGE_ENABLED": False},
    {"HIVE_SAGE_ONLY_REQUIRED": False}, {"HIVE_SECURE_CF_FREE_VERIFIED": False},
])
def test_disabled_never_calls_provider(monkeypatch, override):
    calls = install(monkeypatch)
    c = client(**override)
    assert c.get(_PREFIX + "/status", headers=_AUTH).json() == {"enabled": False}
    assert c.post(_PREFIX, headers=_AUTH, json={"text": _TEXT, "acknowledged": True}).status_code == 503
    assert not calls


def test_auth_quota_and_bad_output_no_fallback(monkeypatch):
    calls = install(monkeypatch, status=429)
    c = client()
    assert c.post(_PREFIX, json={"text": _TEXT, "acknowledged": True}).status_code == 401
    assert not calls
    assert c.post(_PREFIX, headers=_AUTH, json={"text": _TEXT, "acknowledged": True}).status_code == 429
    assert len(calls) == 2
    calls = install(monkeypatch, result="https://example.com")
    assert c.post(_PREFIX, headers=_AUTH, json={"text": _TEXT, "acknowledged": True}).status_code == 503
    assert len(calls) == 2


def test_new_chat_output_hidden_and_normalized_credentials_denied(monkeypatch):
    for disclosure in ("hidden\u2066text", "ｐａｓｓｗｏｒｄ＝" + "SyntheticFixtureNotSent123"):
        calls = install(monkeypatch, result=disclosure)
        result = client().post(_PREFIX, headers=_AUTH, json={"text": _TEXT, "acknowledged": True})
        assert result.status_code == 503
        assert disclosure not in result.text
        assert len(calls) == 2

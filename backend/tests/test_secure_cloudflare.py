from __future__ import annotations

import json

import httpx
import pytest
from app.core.config import Settings
from app.main import create_app
from app.services import secure_cloudflare as cf
from fastapi.testclient import TestClient

_ADMIN = "synthetic-fixture-admin-not-a-real-credential"
# Construct the fixture at runtime; no production secrets are present.
_TOKEN = "cfut_" + ("fixture-" * 6)
_ACCOUNT = "1" * 32
_MAIN = "2" * 32
_PREFIX = "/v1/system/redacted-analysis"
_AUTH = {"Authorization": f"Bearer {_ADMIN}"}
_TEXT = "A fictional room contains three chairs."
_PAYLOAD = {"schema": "redacted-analysis/v1", "acknowledged": True, "text": _TEXT}
_MODEL = "@cf/openai/gpt-oss-120b"
_BASE = f"https://api.cloudflare.com/client/v4/accounts/{_ACCOUNT}/ai"
_CLIENT = httpx.AsyncClient


def client(**overrides: object) -> TestClient:
    config = {
        "APP_ENV": "production", "RAMS_PRIVATE_MESH": True,
        "RAMS_BASE_URL": "http://rams.static-helaina.internal:8000", "ALLOWED_HOSTS": "testserver",
        "ADMIN_BEARER_TOKEN": _ADMIN,
        "HIVE_SECURE_CF_ENABLED": True,
        "HIVE_SECURE_CF_FREE_VERIFIED": True,
        "HIVE_SECURE_CF_ACCOUNT_ID": _ACCOUNT,
        "HIVE_SECURE_CF_API_TOKEN": _TOKEN,
        "AI_SEARCH_ACCOUNT_ID": _MAIN,
        "CF_WORKERS_AI_API": "a-shared-test-token",
    }
    return TestClient(create_app(Settings(**{**config, **overrides})))


def install(monkeypatch, *, model=True, status=200, output="There are three chairs."):
    calls = []

    class Stream(httpx.AsyncByteStream):
        def __init__(self, value):
            self.value = json.dumps(value).encode()

        async def __aiter__(self):
            yield self.value

    def response(code, value):
        return httpx.Response(code, stream=Stream(value), headers={"content-type": "application/json"})

    def respond(request):
        calls.append(request)
        if request.method == "GET":
            return response(200, {"success": True, "result": [{"name": _MODEL}] if model else []})
        return response(status, {
            "model": _MODEL, "choices": [{
                "finish_reason": "stop", "message": {"role": "assistant", "content": output},
            }],
        })

    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return _CLIENT(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(cf.httpx, "AsyncClient", factory)
    return calls


@pytest.mark.parametrize("override", [
    {"APP_ENV": "test"}, {"HIVE_SECURE_CF_FREE_VERIFIED": False},
    {"HIVE_SECURE_CF_ACCOUNT_ID": _MAIN}, {"HIVE_SECURE_CF_ACCOUNT_ID": "not-id"},
    {"HIVE_SECURE_CF_API_TOKEN": "a-shared-test-token"},
    {"CF_WORKERS_AI_API": _TOKEN},
])
def test_wrong_entitlement_or_shared_account_never_calls(monkeypatch, override):
    calls = install(monkeypatch)
    c = client(**override)
    assert c.get(_PREFIX + "/readiness", headers=_AUTH).json()["enabled"] is False
    assert c.post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD).status_code == 503
    assert not calls


def test_authenticated_exact_account_only(monkeypatch):
    calls = install(monkeypatch)
    c = client()
    assert c.get(_PREFIX + "/readiness").status_code == 401
    assert c.post(_PREFIX + "/analyse", json=_PAYLOAD).status_code == 401
    assert c.post(_PREFIX + "/analyse", headers=_AUTH, json={
        **_PAYLOAD, "text": "password=" + "FixtureNeverSent12345",
    }).status_code == 400
    assert c.post(_PREFIX + "/analyse", headers=_AUTH, json={
        **_PAYLOAD, "text": _TOKEN,
    }).status_code == 400
    assert not calls
    assert c.get(_PREFIX + "/readiness", headers=_AUTH).json()["enabled"] is True
    assert all(r.method == "GET" for r in calls)
    result = c.post(_PREFIX + "/analyse", headers={**_AUTH, "Cookie": "never-forwarded"}, json=_PAYLOAD)
    assert result.status_code == 200
    assert result.json()["result"] == "There are three chairs."
    assert [r.method for r in calls] == ["GET", "GET", "POST"]
    for r in calls:
        assert str(r.url).startswith(_BASE)
        assert r.headers["authorization"] == f"Bearer {_TOKEN}"
        assert "cookie" not in r.headers
    payload = json.loads(calls[-1].content)
    assert payload["messages"][-1] == {"role": "user", "content": _TEXT}
    assert payload["model"] == _MODEL and payload["stream"] is False
    assert "tools" not in payload and "gateway" not in payload
    assert result.headers["cache-control"] == "private, no-store"


def test_no_provider_or_quota_fallback(monkeypatch):
    calls = install(monkeypatch, status=429)
    c = client(HIVE_REDACTED_ANALYSIS_PAID_ENABLED=True,
               HIVE_REDACTED_ANALYSIS_PAID_MESH_VERIFIED=True,
               HIVE_REDACTED_ANALYSIS_PAID_SERVICE_TOKEN="synthetic-paid-fixture-only-scope")
    assert c.post(_PREFIX + "/paid/analyse", headers=_AUTH, json={**_PAYLOAD, "mode": "paid_zdr"}).status_code == 503
    assert not calls
    result = c.post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert result.status_code == 429 and result.json()["reason"] == "quota_exhausted"
    assert [r.method for r in calls] == ["GET", "POST"]


def test_missing_model_no_inference(monkeypatch):
    calls = install(monkeypatch, model=False)
    result = client().post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert result.status_code == 503 and result.json()["reason"] == "unverified"
    assert len(calls) == 1 and calls[0].method == "GET"


def test_secret_like_output_blocked(monkeypatch):
    calls = install(monkeypatch, output="password=" + "FixtureNeverReturned12345")
    result = client().post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert result.status_code == 503 and "FixtureNeverReturned" not in result.text
    assert len(calls) == 2


def test_selected_sage_only_and_retired_direct_key(monkeypatch):
    calls = install(monkeypatch)
    c = client(HIVE_SECURE_CF_SAGE_ENABLED=True, HIVE_SECURE_CF_SAGE_CALLER_TOKEN="r"*43)
    assert c.post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD).status_code == 503
    assert not calls

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield json.dumps({"success": True, "result": [{"name": _MODEL}]}).encode()

    def respond(request):
        calls.append(request)
        assert str(request.url) == cf._SAGE+"readiness"
        assert request.headers["authorization"] == "Bearer "+"r"*43
        return httpx.Response(200, stream=Stream(), headers={
            "content-type": "application/json", "x-sage-secure-cf-contract": "hive-secure-cf-v1"})

    monkeypatch.setattr(cf.httpx, "AsyncClient", lambda **kw: _CLIENT(transport=httpx.MockTransport(respond), **kw))
    c = client(HIVE_SECURE_CF_SAGE_ENABLED=True, HIVE_SECURE_CF_SAGE_CALLER_TOKEN="r"*43,
               HIVE_SECURE_CF_API_TOKEN="")
    assert c.get(_PREFIX + "/readiness", headers=_AUTH).json()["enabled"] is True
    assert len(calls) == 1

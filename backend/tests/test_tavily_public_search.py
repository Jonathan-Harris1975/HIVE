from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.api import public_web_search
from app.core.config import Settings, get_settings
from app.main import create_app
from app.services import tavily_public_search
from fastapi.testclient import TestClient

_ROUTE = "/v1/chat/web-search"
_QUERY = "Latest UK electricity production statistics"
_OWNER = "synthetic-test-bearer-never-deployed"
_KEY = "tvly-" + "SyntheticTestKeyNeverDeployed"
_DIGEST = hashlib.sha256(_KEY.encode()).hexdigest()
_NOW = datetime.now(UTC).replace(microsecond=0)
_END = (_NOW + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
_AUTH = {"Authorization": f"Bearer {_OWNER}"}


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


def _settings(**kwargs) -> Settings:
    values = {
        "app_env": "production", "rams_private_mesh": True,
        "rams_base_url": "http://rams.static-helaina.internal:8000",
        "admin_bearer_token": _OWNER,
        "hive_chat_tavily_enabled": "true",
        "hive_chat_tavily_api_key": _KEY,
        "hive_chat_tavily_free_no_overages_key_limit_verified": "true",
        "hive_chat_tavily_verified_key_sha256": _DIGEST,
        "hive_chat_tavily_release_expires_at": _END,
    }
    return Settings(**(values | kwargs))


def _app(settings=None):
    settings = settings or _settings()
    application = create_app(settings)
    application.dependency_overrides[get_settings] = lambda: settings
    return application


def _response(payload=None, *, status=200, headers=None, stream=None):
    return httpx.Response(
        status, headers=headers or {"Content-Type": "application/json"},
        stream=stream or _Chunks(json.dumps(payload or {}).encode()),
    )


@pytest.mark.parametrize("changes", [
    {"app_env": "test"},
    {"hive_chat_tavily_enabled": "false"},
    {"hive_chat_tavily_enabled": "1"},
    {"hive_chat_tavily_api_key": ""},
    {"hive_chat_tavily_free_no_overages_key_limit_verified": "false"},
    {"hive_chat_tavily_free_no_overages_key_limit_verified": "TRUE"},
    {"hive_chat_tavily_verified_key_sha256": "0" * 64},
    {"hive_chat_tavily_release_expires_at": ""},
    {"hive_chat_tavily_release_expires_at": "2026-12-70T00:00:00Z"},
    {"hive_chat_tavily_release_expires_at": "9999-12-31T00:00:00Z"},
    {"aims_api_key": _KEY},
])
def test_invalid_release_never_constructs_or_calls_provider(changes, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Provider constructed on unreleased route")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", forbidden)
    client = TestClient(_app(_settings(**changes)), headers=_AUTH)
    assert client.get(_ROUTE + "/status").json() == {"available": False}
    assert client.post(_ROUTE, json={"query": _QUERY}).status_code == 503


def test_release_expiry_and_no_generic_key_fallback(monkeypatch):
    assert tavily_public_search.released_key(_settings(), now=_NOW) == _KEY
    assert tavily_public_search.released_key(_settings(), now=_NOW + timedelta(days=1)) is None
    monkeypatch.setenv("TAVILY_API_KEY", _KEY)
    monkeypatch.setenv("AIMS_TAVILY_API_KEY", _KEY)
    assert tavily_public_search.released_key(_settings(hive_chat_tavily_api_key="")) is None


def test_live_shaped_api_shares_no_context_and_returns_bounded_public_results(monkeypatch, caplog):
    requests = []
    def provider(request):
        requests.append(request)
        assert request.url == "https://api.tavily.com/search" and request.method == "POST"
        assert request.headers["authorization"] == f"Bearer {_KEY}"
        assert json.loads(request.content) == {
            "query": _QUERY, "search_depth": "basic", "max_results": 5, "include_answer": False,
            "include_raw_content": False, "include_images": False, "include_favicon": False,
            "auto_parameters": False, "topic": "general",
        }
        assert "cookie" not in request.headers
        return _response({"query": _QUERY, "results": [
            {"title": "Public title", "url": "https://statistics.org/article?tracking=123", "content": "x" * 500},
            {"title": "Duplicate", "url": "https://statistics.org/article"},
            {"title": "Bad", "url": "https://0x7f000001/internal", "content": "Should not render"},
            {"title": "A local service", "url": "https://connector.internal/data"},
            {"title": "Not allowed", "url": "http://statistics.org/other"},
        ]})

    original = tavily_public_search.search_public_tavily
    async def search(query, *, api_key):
        return await original(query, api_key=api_key, transport=httpx.MockTransport(provider))

    monkeypatch.setattr(public_web_search, "search_public_tavily", search)
    client = TestClient(_app(), headers=_AUTH)
    assert client.get(_ROUTE + "/status").json() == {"available": True}
    assert not requests
    assert client.post(_ROUTE, json={"query": _QUERY}, headers={"Authorization": ""}).status_code == 401
    assert client.post(_ROUTE, json={"query": _QUERY, "history": ["no"]}).status_code == 400
    assert client.post(_ROUTE, json={"query": _KEY}).status_code == 400
    assert client.post(_ROUTE, json={"query": "find my home address"}).status_code == 400
    response = client.post(_ROUTE, json={"query": _QUERY}, headers={"Cookie": "dummy=this-can-not-leave-hive"})
    assert len(requests) == 1
    assert response.status_code == 200
    assert response.json() == {"provider": "Tavily", "results": [
        {"title": "Public title", "url": "https://statistics.org/article", "snippet": "x" * 280},
    ]}
    assert "no-store" in response.headers["cache-control"]
    assert _KEY not in caplog.text + response.text and _QUERY not in caplog.text + response.text


@pytest.mark.parametrize(("failure", "expected"), [
    ("redirect", 502), ("oversize", 502), ("http-error", 502), ("unexpected-body", 502),
    ("unsafe-raw", 502), ("wrong-query", 502), ("429", 429), ("432", 429),
])
def test_provider_refusal_and_ambiguity_never_retry(failure, expected, monkeypatch):
    requests = []
    oversized = _Chunks(b"x" * 40000, b"y" * 40000)
    def provider(request):
        requests.append(request)
        if failure == "redirect":
            return _response(status=307, headers={"Location": "https://wrong.org/"})
        if failure == "oversize":
            return _response(stream=oversized)
        if failure == "http-error":
            raise httpx.ReadError(f"synthetic error containing key {_KEY}")
        if failure == "unexpected-body":
            return _response({"query": _QUERY, "results": [], "answer": "An unwanted answer"})
        if failure == "unsafe-raw":
            return _response({"query": _QUERY, "results": [{"raw_content": "Unwanted page content"}]})
        if failure == "wrong-query":
            return _response({"query": "another query", "results": []})
        return _response({"detail": f"private provider error with {_KEY}"}, status=int(failure))

    original = tavily_public_search.search_public_tavily
    async def search(query, *, api_key):
        return await original(query, api_key=api_key, transport=httpx.MockTransport(provider))

    monkeypatch.setattr(public_web_search, "search_public_tavily", search)
    response = TestClient(_app(), headers=_AUTH).post(_ROUTE, json={"query": _QUERY})
    assert response.status_code == expected and len(requests) == 1
    assert _KEY not in response.text
    if failure == "oversize":
        assert oversized.closed


def test_worker_rejects_parallel_call_instead_of_queuing(monkeypatch):
    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()
        attempted = []
        async def search(query, *, api_key):
            attempted.append(query)
            entered.set()
            await release.wait()
            return []

        monkeypatch.setattr(public_web_search, "search_public_tavily", search)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app()), base_url="http://testserver", headers=_AUTH,
        ) as client:
            task = asyncio.create_task(client.post(_ROUTE, json={"query": _QUERY}))
            await entered.wait()
            try:
                response = await client.post(_ROUTE, json={"query": _QUERY})
                assert response.status_code == 429
                assert response.json()["detail"]["code"] == "public_search_busy"
            finally:
                release.set()
            assert (await task).status_code == 200
            assert attempted == [_QUERY]

    asyncio.run(exercise())


def test_selected_sage_tavily_retires_provider_key_and_uses_exact_route():
    caller = "z" * 43
    assert tavily_public_search.released_key(_settings(
        hive_tavily_egress_enabled=True, hive_tavily_egress_caller_token=caller
    ), now=_NOW) is None
    settings = _settings(hive_tavily_egress_enabled=True, hive_tavily_egress_caller_token=caller,
                         hive_chat_tavily_api_key="", hive_chat_tavily_verified_key_sha256="")
    assert tavily_public_search.released_key(settings, now=_NOW) == caller
    calls = []
    def provider(request):
        calls.append(request)
        assert str(request.url) == "https://sage.jonathan-harris.online/v1/egress/hive/tavily/search"
        assert request.headers["authorization"] == "Bearer " + caller
        assert json.loads(request.content) == {"query": _QUERY}
        return _response({"query": _QUERY, "results": []}, headers={
            "Content-Type": "application/json", "x-sage-tavily-contract": "hive-tavily-v1"
        })
    assert asyncio.run(tavily_public_search.search_public_tavily(
        _QUERY, api_key=caller, sage=True, transport=httpx.MockTransport(provider)
    )) == []
    assert len(calls) == 1

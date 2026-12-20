from __future__ import annotations

import asyncio
import json
import logging
from datetime import date

import httpx
import pytest
from app.core.config import Settings, get_settings
from app.main import create_app
from app.services.public_web_search import (
    SearchCapReached,
    SearchUnavailable,
    search_public,
)
from fastapi.testclient import TestClient

_ROUTE = "/v1/chat/web-search"
_ADMIN = "synthetic-admin-fixture-not-deployed"
_KEY = "SyntheticSerpApiKeyFixtureOnlyABC"
_ACCOUNT_ID = "synthetic-serpapi-account"
_QUERY = "Current UK renewable energy statistics"
_TODAY = date(2026, 12, 20)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes) -> None:
        self.parts = parts
        self.closed = False

    async def __aiter__(self):
        for part in self.parts:
            yield part

    async def aclose(self) -> None:
        self.closed = True


def _response(obj, *, status=200, headers=None):
    return httpx.Response(
        status, headers=headers or {"Content-Type": "application/json"},
        stream=Chunks(json.dumps(obj).encode()),
    )


def _account(**changes):
    return {
        "account_id": _ACCOUNT_ID, "account_status": "Active", "plan_name": "Free Plan",
        "plan_monthly_price": 0, "searches_per_month": 250, "extra_credits": 0,
        "plan_searches_left": 90, "total_searches_left": 90, "plan_renewal_date": "2026-12-28",
        "api_key": _KEY, "account_email": "test-fixture@example.test", **changes,
    }


def _search(**changes):
    rows = [
        {"title": "Private IP", "link": "https://127.0.0.1/view"},
        {"title": "Internal service", "link": "https://admin.koyeb.internal/view"},
        {"title": "Confusing link", "link": "https://publisher.org@another.org/report"},
        {"title": "Not an HTTPS page", "link": "javascript:alert(1)"},
        {"title": "Redirect", "link": "https://www.google.co.uk/url?q=something"},
        {"title": " A public title\n ", "link": "https://publisher.org/list?secret=private#anchor", "snippet": "S" * 999},
        {"title": "Duplicate", "link": "https://publisher.org/list"},
    ] + [
        {"title": f"Public source {i}", "link": f"https://standards.org/item/{i}", "other": "discard"}
        for i in range(8)
    ]
    return {
        "search_metadata": {"status": "Success"}, "search_parameters": {"engine": "google", "q": _QUERY},
        "organic_results": rows, "ads": [{"title": "advert"}], **changes,
    }


@pytest.fixture
def client(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Disabled or rejected route attempted provider construction")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", unexpected)
    settings = Settings(app_env="test", admin_bearer_token=_ADMIN)
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app, headers={"Authorization": f"Bearer {_ADMIN}"})


def test_status_and_post_require_configured_owner_bearer(client):
    auth = {"Authorization": ""}
    for method, endpoint in (("GET", _ROUTE + "/status"), ("POST", _ROUTE)):
        assert client.request(method, endpoint, headers=auth).status_code == 401
        assert client.request(method, endpoint, headers={"Authorization": "Bearer wrong"}).status_code == 403
    status = client.get(_ROUTE + "/status")
    assert status.json() == {"available": False}
    assert "no-store" in status.headers["cache-control"]
    response = client.post(_ROUTE, json={"query": _QUERY})
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "public_search_unavailable"}}
    assert "no-store" in response.headers["cache-control"]


@pytest.mark.parametrize("payload", [
    {},
    {"query": _QUERY, "mode": "restricted"},
    {"query": _QUERY, "file": "book"},
    {"query": _QUERY, "history": []},
    {"query": " see today's news"},
    {"query": "public statistics " + ("a" * 150)},
    {"query": "look for /etc/passwd"},
    {"query": "https://standards.org"},
    {"query": "standards.org"},
    {"query": "Get my private notes"},
    {"query": "find demo@example.test"},
    {"query": "01234 567890"},
    {"query": "Where is SW1A 1AA"},
    {"query": "Bearer " + _KEY},
    {"query": "lookup " + ("X" * 32)},
    {"query": "news\nanything"},
    {"query": "Ｐｕｂｌｉｃ topics"},
    {"query": "one\udfff"},
    {"query": 123},
    [],
])
def test_rejected_input_has_static_error(client, payload):
    response = client.post(_ROUTE, content=json.dumps(payload), headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json() == {"detail": {"code": "public_search_invalid"}}


def test_bounded_schema_and_no_query_string(client):
    assert client.get(_ROUTE + "/status?query=bad").status_code == 400
    assert client.post(_ROUTE + "?query=bad", json={"query": _QUERY}).status_code == 400
    assert client.post(_ROUTE, files={"query": ("file", "not public")}).status_code == 400
    headers = {"Content-Type": "application/json"}
    for body in (
        b'{"query":"duplicate","query":"valid"}',
        b'{"query":NaN}',
        b'{"query":"' + (b"a" * 1100) + b'"}',
        b"[" * 998,
        b'{"query":"\xff"}',
    ):
        assert client.post(_ROUTE, content=body, headers=headers).status_code == 400
    streamed = iter([b'{"query":"', b"a" * 1024, b'"}'])
    assert client.post(_ROUTE, content=streamed, headers=headers).status_code == 400


def _run(provider, reserve, *, query=_QUERY, minimum=25):
    return asyncio.run(search_public(
        query, api_key=_KEY, account_id=_ACCOUNT_ID, today=_TODAY, minimum_remaining=minimum,
        reserve=reserve, transport=httpx.MockTransport(provider),
    ))


def test_public_search_uses_only_two_fixed_urls_after_reserve(caplog):
    sequence = []
    caplog.set_level(logging.DEBUG)

    def provider(request):
        sequence.append(request.url.path)
        assert request.method == "GET"
        assert request.url.scheme == "https" and request.url.host == "serpapi.com"
        assert request.url.params["api_key"] == _KEY
        assert request.headers["Accept-Encoding"] == "identity"
        if request.url.path == "/account.json":
            assert "q" not in request.url.params
            return _response(_account())
        assert request.url.path == "/search.json"
        assert request.url.params.get("q") == _QUERY
        assert request.url.params.get("safe") == "active"
        return _response(_search())

    async def reserve(balance):
        sequence.append("reserve")
        assert balance == {"renewal": date(2026, 12, 28), "remaining": 90}
        return True

    results = _run(provider, reserve)
    assert sequence == ["/account.json", "reserve", "/search.json"]
    assert len(results) == 5
    assert results[0] == {"title": "A public title", "url": "https://publisher.org/list", "snippet": "S" * 280}
    assert all(set(row) == {"title", "url", "snippet"} for row in results)
    assert _KEY not in caplog.text and _QUERY not in caplog.text


@pytest.mark.parametrize("fields", [
    {"account_id": "different-account-id"},
    {"account_status": "Suspended"},
    {"plan_name": "Developer"},
    {"plan_monthly_price": 1},
    {"plan_monthly_price": False},
    {"searches_per_month": 251},
    {"extra_credits": False},
    {"extra_credits": 1},
    {"total_searches_left": 91},
    {"plan_renewal_date": _TODAY.isoformat()},
    {"plan_renewal_date": None},
])
def test_malformed_paid_or_unverified_account_cannot_reserve(fields):
    def provider(request):
        assert request.url.path == "/account.json"
        return _response(_account(**fields))

    async def reserve(_):
        pytest.fail("Unexpected reserve on unverified account")

    with pytest.raises(SearchUnavailable):
        _run(provider, reserve)


def test_floor_ambiguous_and_denied_reservations_never_search():
    def provider(request):
        assert request.url.path == "/account.json"
        return _response(_account())

    async def unexpected(_):
        pytest.fail("Unexpected reserve at the protected floor")

    with pytest.raises(SearchCapReached):
        _run(provider, unexpected, minimum=90)

    async def denied(_):
        return False

    async def ambiguous(_):
        raise ValueError("secret should not be returned")

    with pytest.raises(SearchCapReached):
        _run(provider, denied)
    with pytest.raises(SearchUnavailable) as err:
        _run(provider, ambiguous)
    assert str(err.value) == ""


@pytest.mark.parametrize("failure", ["redirect", "large", "compressed", "search-error", "unknown-result"])
def test_post_reservation_failure_never_retries_or_follows_redirect(failure):
    sequence = []
    oversized = Chunks(b" " * 1_000, b" " * 262_144)

    def provider(request):
        sequence.append(request.url.path)
        if request.url.path == "/account.json":
            return _response(_account())
        if failure == "redirect":
            return httpx.Response(301, headers={"Location": "https://another.org/"}, stream=Chunks(b""))
        if failure == "large":
            return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=oversized)
        if failure == "compressed":
            return _response({}, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
        if failure == "search-error":
            raise httpx.ConnectError(_KEY)
        return _response(_search(search_parameters={"engine": "google", "q": "different"}))

    async def reserve(_):
        sequence.append("reserve")
        return True

    with pytest.raises(SearchUnavailable) as err:
        _run(provider, reserve)
    assert sequence == ["/account.json", "reserve", "/search.json"]
    assert _KEY not in str(err.value)
    if failure == "large":
        assert oversized.closed

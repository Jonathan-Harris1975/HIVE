from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services import restricted_workspace

_PATH = "/v1/system/restricted-workspace/capability"
_AIMS_URL = "https://aims.example.test/ops/restricted-workspace/capability"
_AUTH = {"Authorization": "Bearer test-hive-admin"}
_OFF = {
    "schema": "restricted-workspace/v1",
    "enabled": False,
    "mode": "off",
    "reason": "processor_unverified",
}
_UNAVAILABLE = {**_OFF, "reason": "policy_unavailable"}
_ASYNC_CLIENT = httpx.AsyncClient


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, body: bytes):
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body


def _client(**overrides: object) -> TestClient:
    values: dict[str, object] = {
        "APP_ENV": "production",
        "ALLOWED_HOSTS": "testserver",
        "ADMIN_BEARER_TOKEN": "test-hive-admin",
        "AIMS_BASE_URL": "https://aims.example.test/",
        "AIMS_API_KEY": "test-aims-service",
    }
    values.update(overrides)
    return TestClient(create_app(Settings(**values)))


def _mock_upstream(
    monkeypatch: pytest.MonkeyPatch,
    *,
    body: bytes = json.dumps(_OFF).encode(),
    status: int = 200,
    headers: dict[str, str] | None = None,
    failure: str | None = None,
) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def send(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if failure == "connection":
            raise httpx.ConnectError("synthetic upstream detail", request=request)
        if failure == "timeout":
            await asyncio.sleep(1)
        return httpx.Response(
            status,
            headers={"Content-Type": "application/json", **(headers or {})},
            stream=_Bytes(body),
        )

    def factory(**options: object) -> httpx.AsyncClient:
        assert options["follow_redirects"] is False
        assert options["trust_env"] is False
        assert 0 < float(str(options["timeout"])) <= 2
        return _ASYNC_CLIENT(transport=httpx.MockTransport(send), **options)

    monkeypatch.setattr(restricted_workspace.httpx, "AsyncClient", factory)
    return calls


def test_gateway_get_reads_only_exact_inactive_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_upstream(monkeypatch)
    response = _client().get(_PATH, headers={
        **_AUTH,
        "Cookie": "client-synthetic=not-for-aims",
        "X-Request-ID": "status-client-id",
        "X-Cloudflare-Access-Jwt-Assertion": "synthetic-untrusted-identity",
    })
    assert response.status_code == 200
    assert response.json() == _OFF
    assert response.headers["Cache-Control"] == "private, no-store"
    assert len(calls) == 1
    outbound = calls[0]
    assert outbound.method == "GET"
    assert str(outbound.url) == _AIMS_URL
    assert outbound.content == b""
    assert outbound.headers["Authorization"] == "Bearer test-aims-service"
    assert outbound.headers["Accept-Encoding"] == "identity"
    assert all(h not in outbound.headers for h in ("Cookie", "X-Request-ID", "X-Cloudflare-Access-Jwt-Assertion"))
    assert "test-aims-service" not in response.text


def test_route_rejects_auth_failure_write_methods_and_request_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_upstream(monkeypatch)
    client = _client()
    assert client.get(_PATH).status_code == 401
    assert client.get(_PATH, headers={"Authorization": "Bearer test-untrusted"}).status_code == 403
    assert client.post(_PATH, headers=_AUTH).status_code == 405
    assert client.get(_PATH + "?enabled=false", headers=_AUTH).status_code == 400
    assert client.request("GET", _PATH, content=b"synthetic", headers=_AUTH).status_code == 400
    assert client.request("GET", _PATH, headers={**_AUTH, "Transfer-Encoding": "chunked"}).status_code == 400
    assert calls == []


@pytest.mark.parametrize(
    "policy",
    [
        {"status": 302, "headers": {"Location": "https://another.example.test/"}},
        {"status": 403},
        {"headers": {"Content-Type": "text/plain"}},
        {"headers": {"Content-Encoding": "gzip"}},
        {"headers": {"Content-Length": "1025"}},
        {"headers": {"Content-Length": "not-a-number"}},
        {"body": b" " * 1025},
        {"body": b"invalid JSON"},
        {"body": b"\xff"},
        {"body": b"[" * 1024},
        {"body": b'{"enabled":true,' + json.dumps(_OFF).encode()[1:]},
        {"body": json.dumps({**_OFF, "enabled": 0}).encode()},
        {"body": json.dumps({**_OFF, "enabled": True, "mode": "on"}).encode()},
        {"body": json.dumps({**_OFF, "schema": "restricted-workspace/v2"}).encode()},
        {"body": json.dumps({**_OFF, "detail": "synthetic private detail"}).encode()},
        {"failure": "connection"},
        {"failure": "timeout"},
    ],
)
def test_unrecognized_transport_never_activates_or_forwards_details(
    monkeypatch: pytest.MonkeyPatch,
    policy: dict[str, object],
) -> None:
    if policy.get("failure") == "timeout":
        monkeypatch.setattr(restricted_workspace, "_DEADLINE_SECONDS", 0.01)
    calls = _mock_upstream(monkeypatch, **policy)
    response = _client().get(_PATH, headers=_AUTH)
    assert response.json() == _UNAVAILABLE
    assert response.headers["Cache-Control"] == "private, no-store"
    assert len(calls) == 1
    assert str(calls[0].url) == _AIMS_URL


@pytest.mark.parametrize(
    "config",
    [
        {"AIMS_API_KEY": ""},
        {"AIMS_API_KEY": "{{ secret.AIMS_API_KEY }}"},
        {"AIMS_BASE_URL": "http://aims.example.test"},
        {"AIMS_BASE_URL": "https://name:pass@aims.example.test/"},
        {"AIMS_BASE_URL": "https://aims.example.test/alternate"},
        {"AIMS_BASE_URL": "https://aims.example.test/?"},
        {"AIMS_BASE_URL": "https://aims.example.test/#"},
        {"APP_ENV": "test"},
    ],
)
def test_unconfigured_or_local_status_does_not_contact_aims(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, object],
) -> None:
    calls = _mock_upstream(monkeypatch)
    response = _client(**config).get(_PATH, headers=_AUTH)
    assert response.json() == _UNAVAILABLE
    assert response.headers["Cache-Control"] == "private, no-store"
    assert calls == []

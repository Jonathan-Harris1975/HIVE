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
_POLICY_LOG = 'uvicorn.error.hive.restricted_workspace'


def _events(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _POLICY_LOG]


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, body: bytes):
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body


def _client(**overrides: object) -> TestClient:
    values: dict[str, object] = {
        "APP_ENV": "production", "RAMS_PRIVATE_MESH": True,
        "RAMS_BASE_URL": "http://rams.static-helaina.internal:8000",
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
        if failure == "http_timeout":
            raise httpx.ConnectTimeout("synthetic endpoint detail", request=request)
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


def test_gateway_get_reads_only_exact_inactive_policy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=_POLICY_LOG)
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
    assert _events(caplog) == ["restricted_workspace_policy outcome=verified"]


def test_route_rejects_auth_failure_write_methods_and_request_inputs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=_POLICY_LOG)
    calls = _mock_upstream(monkeypatch)
    client = _client()
    assert client.get(_PATH).status_code == 401
    assert client.get(_PATH, headers={"Authorization": "Bearer test-untrusted"}).status_code == 403
    assert client.post(_PATH, headers=_AUTH).status_code == 405
    assert client.get(_PATH + "?enabled=false", headers=_AUTH).status_code == 400
    assert client.request("GET", _PATH, content=b"synthetic", headers=_AUTH).status_code == 400
    assert client.request("GET", _PATH, headers={**_AUTH, "Transfer-Encoding": "chunked"}).status_code == 400
    assert calls == []
    assert _events(caplog) == []


@pytest.mark.parametrize(
    ("policy", "expected_class"),
    [
        ({"status": 302, "headers": {"Location": "https://another.example.test/"}}, "unexpected_status"),
        ({"status": 503}, "unexpected_status"),
        ({"status": 401, "body": b"synthetic denial reason"}, "upstream_auth_denied"),
        ({"status": 403}, "upstream_auth_denied"),
        ({"status": 429}, "upstream_rate_limited"),
        ({"headers": {"Content-Type": "text/plain"}}, "unexpected_headers"),
        ({"headers": {"Content-Encoding": "gzip"}}, "unexpected_headers"),
        ({"headers": {"Content-Length": "1025"}}, "unexpected_headers"),
        ({"headers": {"Content-Length": "not-a-number"}}, "unexpected_headers"),
        ({"body": b" " * 1025}, "unexpected_body"),
        ({"body": b"invalid JSON"}, "unexpected_body"),
        ({"body": b"\xff"}, "unexpected_body"),
        ({"body": b"[" * 1024}, "unexpected_body"),
        ({"body": b'{"enabled":true,' + json.dumps(_OFF).encode()[1:]}, "unexpected_body"),
        ({"body": json.dumps({**_OFF, "enabled": 0}).encode()}, "unexpected_body"),
        ({"body": json.dumps({**_OFF, "enabled": True, "mode": "on"}).encode()}, "unexpected_body"),
        ({"body": json.dumps({**_OFF, "schema": "restricted-workspace/v2"}).encode()}, "unexpected_body"),
        ({"body": json.dumps({**_OFF, "detail": "synthetic private detail"}).encode()}, "unexpected_body"),
        ({"failure": "connection"}, "upstream_transport_error"),
        ({"failure": "timeout"}, "upstream_timeout"),
        ({"failure": "http_timeout"}, "upstream_timeout"),
    ],
)
def test_unrecognized_transport_never_activates_or_forwards_details(
    monkeypatch: pytest.MonkeyPatch,
    policy: dict[str, object],
    expected_class: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=_POLICY_LOG)
    if policy.get("failure") == "timeout":
        monkeypatch.setattr(restricted_workspace, "_DEADLINE_SECONDS", 0.01)
    calls = _mock_upstream(monkeypatch, **policy)
    response = _client().get(_PATH, headers=_AUTH)
    assert response.json() == _UNAVAILABLE
    assert response.headers["Cache-Control"] == "private, no-store"
    assert len(calls) == 1
    assert str(calls[0].url) == _AIMS_URL
    assert _events(caplog) == [f"restricted_workspace_policy outcome={expected_class}"]


@pytest.mark.parametrize(
    ("config", "expected_class"),
    [
        ({"AIMS_API_KEY": ""}, "config_missing"),
        ({"AIMS_API_KEY": "{{ secret.AIMS_API_KEY }}"}, "config_missing"),
        ({"AIMS_BASE_URL": ""}, "config_missing"),
        ({"AIMS_BASE_URL": "http://aims.example.test"}, "origin_rejected"),
        ({"AIMS_BASE_URL": "https://name:pass@aims.example.test/"}, "origin_rejected"),
        ({"AIMS_BASE_URL": "https://aims.example.test/alternate"}, "origin_rejected"),
        ({"AIMS_BASE_URL": "https://aims.example.test/?"}, "origin_rejected"),
        ({"AIMS_BASE_URL": "https://aims.example.test/?trace=synthetic"}, "origin_rejected"),
        ({"AIMS_BASE_URL": "https://aims.example.test/#"}, "origin_rejected"),
        ({"AIMS_BASE_URL": "https://aims.example.test:invalid"}, "origin_rejected"),
        ({"APP_ENV": "test"}, None),
    ],
)
def test_unconfigured_or_local_status_does_not_contact_aims(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, object],
    expected_class: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=_POLICY_LOG)
    calls = _mock_upstream(monkeypatch)
    response = _client(**config).get(_PATH, headers=_AUTH)
    assert response.json() == _UNAVAILABLE
    assert response.headers["Cache-Control"] == "private, no-store"
    assert calls == []
    assert _events(caplog) == ([f"restricted_workspace_policy outcome={expected_class}"] if expected_class else [])

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import redacted_analysis as bridge
from app.core.config import Settings
from app.main import create_app

_PREFIX = "/v1/system/redacted-analysis"
_ORIGIN = "http://aims.zeroth-kara.internal:18768/ops/redacted-analysis"
_SCHEMA = "redacted-analysis/v1"
_ADMIN = "synthetic-gateway-for-fixture-tests-only"
_SCOPED = "synthetic-scope-for-fixture-tests-only"
_AUTH = {"Authorization": f"Bearer {_ADMIN}"}
_PAYLOAD = {"schema": _SCHEMA, "acknowledged": True, "text": "The redacted operations note."}
_READY = {"schema": _SCHEMA, "enabled": True, "mode": "redacted_only", "reason": "ready"}
_RESULT = {"schema": _SCHEMA, "ok": True, "result": "A short synthetic summary."}
_ASYNC_CLIENT = httpx.AsyncClient


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data[:4500]
        yield self.data[4500:]


def _client(**overrides: object) -> TestClient:
    settings: dict[str, object] = {
        "APP_ENV": "production", "RAMS_PRIVATE_MESH": True,
        "RAMS_BASE_URL": "http://rams.static-helaina.internal:8000",
        "ALLOWED_HOSTS": "testserver",
        "ADMIN_BEARER_TOKEN": _ADMIN,
        "HIVE_REDACTED_ANALYSIS_ENABLED": True,
        "HIVE_REDACTED_ANALYSIS_PRIVATE_MESH_VERIFIED": True,
        "HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN": _SCOPED,
        "AIMS_BASE_URL": "https://public-aims-not-used.example.test/",
        "AIMS_API_KEY": "fake-existing-aims-suite-token-for-tests",
    }
    return TestClient(create_app(Settings(**{**settings, **overrides})))


def _fixture(
    monkeypatch: pytest.MonkeyPatch, *, response: bytes | None = None,
    status: int = 200, headers: dict[str, str] | None = None, connection_failure: str | None = None,
) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def send(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if connection_failure == "connect":
            raise httpx.ConnectError("untrusted upstream diagnostic", request=request)
        if connection_failure == "slow":
            await asyncio.sleep(1)
        value = response if response is not None else json.dumps(_READY if request.method == "GET" else _RESULT).encode()
        return httpx.Response(
            status, stream=_Stream(value),
            headers={"Content-Type": "application/json; charset=utf-8", **(headers or {})},
        )

    def make_client(**kwargs: object) -> httpx.AsyncClient:
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return _ASYNC_CLIENT(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(bridge.httpx, "AsyncClient", make_client)
    return calls


@pytest.mark.parametrize(("settings", "reason"), [
    ({"HIVE_REDACTED_ANALYSIS_ENABLED": False}, "disabled"),
    ({"APP_ENV": "development"}, "disabled"),
    ({"APP_ENV": "test"}, "disabled"),
    ({"APP_ENV": "staging"}, "disabled"),
    ({"HIVE_REDACTED_ANALYSIS_PRIVATE_MESH_VERIFIED": False}, "unverified"),
    ({"HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN": ""}, "unverified"),
    ({"HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN": "{{ secret.some-value }}"}, "unverified"),
    ({"HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN": _ADMIN}, "unverified"),
    ({"HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN": "fake-existing-aims-suite-token-for-tests"}, "unverified"),
])
def test_gate_never_contacts_processor(
    monkeypatch: pytest.MonkeyPatch, settings: dict[str, object], reason: str,
) -> None:
    calls = _fixture(monkeypatch)
    client = _client(**settings)
    response = client.get(_PREFIX + "/readiness", headers=_AUTH)
    assert response.status_code == 200
    assert response.json() == {"schema": _SCHEMA, "enabled": False, "mode": "off", "reason": reason}
    assert response.headers["cache-control"] == "private, no-store"
    response = client.post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"schema": _SCHEMA, "ok": False, "reason": reason}
    assert calls == []


def test_no_auth_bypass_or_caller_supplied_route(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fixture(monkeypatch)
    client = _client()
    assert client.get(_PREFIX + "/readiness").status_code == 401
    assert client.post(
        _PREFIX + "/analyse", json=_PAYLOAD,
        headers={"Authorization": f"Bearer {_SCOPED}"},
    ).status_code == 403
    assert client.get(_PREFIX + "/readiness?host=other", headers=_AUTH).status_code == 400
    assert client.request(
        "GET", _PREFIX + "/readiness", headers=_AUTH, content=b"no",
    ).status_code == 400
    assert client.get(_PREFIX + "/analyse", headers=_AUTH).status_code == 405
    assert client.post(_PREFIX + "/readiness", headers=_AUTH).status_code == 405
    assert calls == []


def test_exact_private_relay_and_no_reflected_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    calls = _fixture(monkeypatch)
    caplog.set_level(logging.INFO)
    client = _client()
    headers = {
        **_AUTH, "Cookie": "hidden-fixture-cookie=true", "X-Request-ID": "sensitive-fixture-id",
        "X-Forwarded-Host": "different-input-origin.example.test",
        "X-Cloudflare-Access-Jwt-Assertion": "untrusted-fixture-identity",
    }
    ready = client.get(_PREFIX + "/readiness", headers=headers)
    assert ready.status_code == 200
    assert ready.json() == _READY
    response = client.post(_PREFIX + "/analyse", headers=headers, json=_PAYLOAD)
    assert response.status_code == 200
    assert response.json() == _RESULT
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-request-id"] != headers["X-Request-ID"]
    assert [(req.method, str(req.url)) for req in calls] == [
        ("GET", _ORIGIN + "/readiness"), ("POST", _ORIGIN + "/analyse"),
    ]
    assert calls[0].content == b""
    assert json.loads(calls[1].content) == _PAYLOAD
    for request in calls:
        assert request.headers["authorization"] == f"Bearer {_SCOPED}"
        assert request.headers["accept-encoding"] == "identity"
        assert not any(
            header in request.headers
            for header in ("cookie", "x-request-id", "x-forwarded-host", "x-cloudflare-access-jwt-assertion")
        )
    for value in (_ADMIN, _SCOPED, _PAYLOAD["text"], _RESULT["result"], "sensitive-fixture-id"):
        assert str(value) not in caplog.text


@pytest.mark.parametrize(("payload", "reason"), [
    ({**_PAYLOAD, "model": "any"}, "invalid"),
    ({**_PAYLOAD, "acknowledged": "true"}, "invalid"),
    ({**_PAYLOAD, "acknowledged": 1}, "invalid"),
    ({**_PAYLOAD, "schema": "arbitrary"}, "invalid"),
    ({**_PAYLOAD, "text": " "}, "invalid"),
    ({**_PAYLOAD, "text": "é" * 2049}, "invalid"),
    ({**_PAYLOAD, "text": "A\x00B"}, "invalid"),
    ({**_PAYLOAD, "text": "See https://fixture.invalid/"}, "invalid"),
    ({**_PAYLOAD, "text": "password = syntheticPasswordNeverSent"}, "secret_detected"),
    ({**_PAYLOAD, "text": "Bearer syntheticCredentialNeverSent"}, "secret_detected"),
])
def test_refuses_unacknowledged_upload_like_or_credential_data(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, object], reason: str,
) -> None:
    calls = _fixture(monkeypatch)
    response = _client().post(_PREFIX + "/analyse", headers=_AUTH, json=payload)
    assert response.status_code == 400
    assert response.json() == {"schema": _SCHEMA, "ok": False, "reason": reason}
    assert calls == []


@pytest.mark.parametrize(("body", "headers"), [
    (b'{"schema":"redacted-analysis/v1","acknowledged":true,"text":"ok","text":"again"}', {}),
    (b'{"schema":"redacted-analysis/v1","acknowledged":true,"text":"\\ud800"}', {}),
    (b"\xff", {}),
    (b" " * 8193, {}),
    (b'{}', {"Content-Type": "multipart/form-data"}),
    (b'{}', {"Content-Encoding": "gzip"}),
])
def test_malformed_frames_do_not_contact_processor(
    monkeypatch: pytest.MonkeyPatch, body: bytes, headers: dict[str, str],
) -> None:
    calls = _fixture(monkeypatch)
    response = _client().post(
        _PREFIX + "/analyse", content=body,
        headers={**_AUTH, "Content-Type": "application/json", **headers},
    )
    assert response.status_code == 400
    assert calls == []


@pytest.mark.parametrize(("status", "body", "headers"), [
    (302, b"", {"Location": "https://never-follow.example.test/"}),
    (404, b'{"schema":"redacted-analysis/v1","ok":false,"reason":"invalid"}', {}),
    (200, b'{"schema":"redacted-analysis/v1","ok":true,"result":"never reflect","extra":true}', {}),
    (200, b'{"schema":"redacted-analysis/v1","ok":true,"result":{"untrusted":"never reflect"}}', {}),
    (200, b'{"schema":"redacted-analysis/v1","ok":true,"result":"password=syntheticNeverReflect"}', {}),
    (200, b'{"schema":"redacted-analysis/v1","ok":true,"result":"See https://never-reflect.invalid"}', {}),
    (200, b'{"schema":"redacted-analysis/v1","ok":true,"result":"bad","result":"never reflect"}', {}),
    (200, b" " * 8193, {}),
    (200, b"{}", {"Content-Encoding": "gzip"}),
    (200, b"{}", {"Content-Length": "9999"}),
    (200, b"{}", {"Content-Length": "12"}),
    (503, b'{"schema":"redacted-analysis/v1","ok":false,"reason":"quota_exhausted"}', {}),
])
def test_rejects_untrusted_processors_without_retry(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, headers: dict[str, str],
) -> None:
    calls = _fixture(monkeypatch, response=body, status=status, headers=headers)
    response = _client().post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"schema": _SCHEMA, "ok": False, "reason": "processor_unavailable"}
    assert len(calls) == 1


@pytest.mark.parametrize(("failure", "timeout"), [("connect", 1.0), ("slow", 0.01)])
def test_timeout_or_connect_failure_never_retried(
    monkeypatch: pytest.MonkeyPatch, failure: str, timeout: float,
) -> None:
    calls = _fixture(monkeypatch, connection_failure=failure)
    monkeypatch.setattr(bridge, "_ANALYSIS_SECONDS", timeout)
    response = _client().post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"schema": _SCHEMA, "ok": False, "reason": "processor_unavailable"}
    assert len(calls) == 1


@pytest.mark.parametrize(("status", "reason"), [(429, "quota_exhausted"), (503, "disabled"), (400, "secret_detected")])
def test_preserves_only_known_status_envelope(
    monkeypatch: pytest.MonkeyPatch, status: int, reason: str,
) -> None:
    value = {"schema": _SCHEMA, "ok": False, "reason": reason}
    calls = _fixture(monkeypatch, status=status, response=json.dumps(value).encode())
    response = _client().post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD)
    assert response.status_code == status
    assert response.json() == value
    assert len(calls) == 1


@pytest.mark.parametrize("body", [
    {**_READY, "enabled": 1}, {**_READY, "extra": "untrusted"},
    {**_READY, "mode": "off"}, {**_READY, "reason": "unverified"},
])
def test_readiness_accepts_only_exact_semantics(monkeypatch: pytest.MonkeyPatch, body: dict[str, object]) -> None:
    calls = _fixture(monkeypatch, response=json.dumps(body).encode())
    response = _client().get(_PREFIX + "/readiness", headers=_AUTH)
    assert response.json() == {"schema": _SCHEMA, "enabled": False, "mode": "off", "reason": "unverified"}
    assert len(calls) == 1

_PAID_SCOPE = "synthetic-paid-scope-for-fixture-only"
_PAID = {**_PAYLOAD, "mode": "paid_zdr"}
_PAID_CONFIGURATION = {
    "HIVE_REDACTED_ANALYSIS_PAID_ENABLED": True,
    "HIVE_REDACTED_ANALYSIS_PAID_MESH_VERIFIED": True,
    "HIVE_REDACTED_ANALYSIS_PAID_SERVICE_TOKEN": _PAID_SCOPE,
}


def test_explicit_paid_mode_uses_only_its_private_route_and_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fixture(monkeypatch)
    client = _client(**_PAID_CONFIGURATION, HIVE_REDACTED_ANALYSIS_ENABLED=False)
    assert client.post(_PREFIX + "/paid/analyse", json=_PAID).status_code == 401
    response = client.post(_PREFIX + "/paid/analyse", headers=_AUTH, json=_PAID)
    assert response.status_code == 200
    assert response.json() == _RESULT
    assert response.headers["cache-control"] == "private, no-store"
    assert len(calls) == 1
    call = calls[0]
    assert str(call.url) == _ORIGIN + "/paid/analyse"
    assert call.headers["authorization"] == f"Bearer {_PAID_SCOPE}"
    assert call.content == json.dumps(_PAID, ensure_ascii=False, separators=(",", ":")).encode()
    assert client.post(_PREFIX + "/analyse", headers=_AUTH, json=_PAYLOAD).status_code == 503
    assert len(calls) == 1


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"HIVE_REDACTED_ANALYSIS_PAID_ENABLED": False}, "disabled"),
    ({"HIVE_REDACTED_ANALYSIS_PAID_MESH_VERIFIED": False}, "unverified"),
    ({"HIVE_REDACTED_ANALYSIS_PAID_SERVICE_TOKEN": _SCOPED}, "unverified"),
    ({"HIVE_REDACTED_ANALYSIS_PAID_SERVICE_TOKEN": _ADMIN}, "unverified"),
])
def test_paid_never_falls_back_to_ordinary_chat_or_free_relay(monkeypatch: pytest.MonkeyPatch, overrides, reason) -> None:
    calls = _fixture(monkeypatch)
    client = _client(**{**_PAID_CONFIGURATION, **overrides})
    response = client.post(_PREFIX + "/paid/analyse", headers=_AUTH, json=_PAID)
    assert response.status_code == 503
    assert response.json()["reason"] == reason
    assert calls == []


def test_missing_paid_choice_or_wrong_route_never_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fixture(monkeypatch)
    client = _client(**_PAID_CONFIGURATION)
    assert client.post(_PREFIX + "/paid/analyse", headers=_AUTH, json=_PAYLOAD).status_code == 400
    assert client.post(_PREFIX + "/paid/analyse", headers=_AUTH, json={**_PAID, "mode": "free"}).status_code == 400
    assert client.post(_PREFIX + "/analyse", headers=_AUTH, json=_PAID).status_code == 400
    assert calls == []

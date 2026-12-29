from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.core import work_custody as custody
from app.core.config import Settings
from app.main import create_app


_ADMIN = "synthetic-fixture-only-admin"
_TOKEN = "c" * 43
_PATH = "/v1/runtime/boot-custody"
_HEADERS = {"Authorization": f"Bearer {_ADMIN}"}


def _settings(**changes: object) -> Settings:
    return Settings(_env_file=None, **{
        "app_env": "test",
        "admin_bearer_token": _ADMIN,
        "hive_work_custody_enabled": True,
        "hive_work_custody_token": _TOKEN,
        "hive_power_custody_enabled": True,
        **changes,
    })


def test_exact_authenticated_boot_probe_remains_read_only_when_frozen(monkeypatch):
    monkeypatch.delenv("HIVE_PAID_AUTHORITY_ENABLED", raising=False)
    admitted: list[str] = []

    async def frozen(settings, kind):
        admitted.append(kind)
        raise custody.WorkCustodyUnavailable("fixture frozen")

    monkeypatch.setattr(custody, "begin_work", frozen)
    client = TestClient(create_app(_settings()))
    first = client.get(_PATH, headers=_HEADERS)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    assert first.json() == {
        "ok": True, "version": 1, "bootId": custody._BOOT,
        "workCustodyEnabled": True, "paidAuthorityInactive": True,
    }
    assert re.fullmatch(r"[a-f0-9]{32}", first.json()["bootId"])
    assert client.get(_PATH, headers=_HEADERS).json() == first.json()
    assert client.get(_PATH).status_code == 401
    assert client.get(_PATH, headers={"Authorization": "Bearer wrong-fixture"}).status_code == 403
    assert not admitted

    for method, path in [
        ("POST", _PATH), ("HEAD", _PATH), ("GET", _PATH + "/"),
        ("GET", _PATH + "?other=1"), ("GET", "/v1/runtime/%62oot-custody"),
        ("GET", "/v1/runtime/readiness"), ("GET", "/v1/models"),
    ]:
        assert client.request(method, path, headers=_HEADERS, follow_redirects=False).status_code == 503
    assert admitted == ["request"] * 7


def test_boot_probe_default_off_and_incomplete_or_conflicting_custody_fail_closed(monkeypatch):
    monkeypatch.delenv("HIVE_PAID_AUTHORITY_ENABLED", raising=False)

    async def admitted(settings, kind):
        return None

    monkeypatch.setattr(custody, "begin_work", admitted)
    for changes in (
        {"hive_power_custody_enabled": False, "hive_work_custody_enabled": False},
        {"hive_work_custody_enabled": False},
        {"hive_work_custody_token": ""},
        {"hive_work_custody_token": _TOKEN, "ops_event_ingest_token": _TOKEN},
    ):
        client = TestClient(create_app(_settings(**changes)))
        response = client.get(_PATH, headers=_HEADERS)
        assert response.status_code == 503
        assert response.json() == {"ok": False}
        assert response.headers["cache-control"] == "no-store"
    conflict = TestClient(create_app(_settings(admin_bearer_token=_TOKEN)))
    response = conflict.get(_PATH, headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status_code == 503 and response.json() == {"ok": False}
    assert Settings(_env_file=None).hive_power_custody_enabled is False

    disabled = TestClient(create_app(_settings(hive_power_custody_enabled=False)))
    response = disabled.get(_PATH, headers=_HEADERS)
    assert response.status_code == 503
    assert response.json()["code"] == "work_custody_unavailable"


def test_boot_probe_never_certifies_paid_lane_or_local_sentinel_even_in_test(monkeypatch):
    monkeypatch.setenv("HIVE_PAID_AUTHORITY_ENABLED", "true")
    client = TestClient(create_app(_settings()))
    assert client.get(_PATH, headers=_HEADERS).status_code == 503
    monkeypatch.delenv("HIVE_PAID_AUTHORITY_ENABLED")
    sentinel = TestClient(create_app(_settings(admin_bearer_token="change-me-local-only")))
    result = sentinel.get(_PATH)
    assert result.status_code == 401
    assert result.json() == {"ok": False}


def test_boot_proof_uses_new_process_boot_identity(monkeypatch):
    monkeypatch.delenv("HIVE_PAID_AUTHORITY_ENABLED", raising=False)
    client = TestClient(create_app(_settings()))
    boot_a = client.get(_PATH, headers=_HEADERS).json()["bootId"]
    boot_b = "e" * 32
    monkeypatch.setattr(custody, "_BOOT", boot_b)
    assert boot_a != boot_b
    assert client.get(_PATH, headers=_HEADERS).json()["bootId"] == boot_b

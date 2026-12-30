import asyncio

import httpx
import pytest
from app.core.config import Settings
from app.services.repo_health import _probe, _targets
from app.services.restricted_workspace import read_restricted_workspace_status
from pydantic import ValidationError

MESH = "http://aims.fixture-app.internal:3000"


def test_private_mode_derives_routes_and_requires_explicit_canonical_base():
    settings = Settings(_env_file=None, aims_private_mesh=True, aims_base_url=MESH)
    assert settings.aims_base_url == MESH
    assert settings.aims_health_url == MESH + "/livez"
    assert settings.aims_operational_health_url == MESH + "/readyz"


@pytest.mark.parametrize("base", [MESH + "/path", "https://old.example", "http://aims.fixture-app.internal:8000",
                                  "http://other.fixture-app.internal:3000", "http://aims.fixture-app.internal.evil:3000"])
def test_private_mode_denies_noncanonical_origin(base):
    with pytest.raises(ValidationError, match="AIMS_PRIVATE_MESH"):
        Settings(_env_file=None, aims_private_mesh=True, aims_base_url=base)


@pytest.mark.parametrize("field", ["aims_health_url", "aims_operational_health_url"])
def test_private_mode_rejects_old_public_override(field):
    with pytest.raises(ValidationError, match=field.upper()):
        Settings(_env_file=None, aims_private_mesh=True, aims_base_url=MESH, **{field: "https://old.example/livez"})


def test_private_operational_endpoint_is_exact_and_authenticated():
    settings = Settings(_env_file=None, aims_private_mesh=True, aims_base_url=MESH,
                        aims_operational_health_url=MESH + "/ops/health", aims_api_key="synthetic")
    target = next(target for target in _targets(settings) if target.repo == "AIMS")
    assert target.private_origin
    assert target.operational_url == MESH + "/ops/health"
    assert target.operational_token == "synthetic"


def test_private_health_redirect_is_denied_without_credential_forwarding():
    async def exercise():
        observed = []

        def handler(request):
            observed.append((request.url.host, request.headers.get("authorization")))
            return httpx.Response(302, headers={"location": "https://other.example/readyz"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            probe = await _probe(client, url=MESH + "/readyz", token="synthetic", follow_redirects=False)
        assert probe["status"] == "down"
        assert observed == [("aims.fixture-app.internal", "Bearer synthetic")]
    asyncio.run(exercise())


def test_private_policy_stays_off_without_a_bearer():
    settings = Settings(_env_file=None, APP_ENV="production", RAMS_PRIVATE_MESH=True,
        RAMS_BASE_URL="http://rams.static-helaina.internal:8000", aims_private_mesh=True, aims_base_url=MESH, aims_api_key="")
    result = asyncio.run(read_restricted_workspace_status(settings))
    assert result["enabled"] is False


def test_private_policy_exact_auth_and_path(monkeypatch):
    import json

    from app.services import restricted_workspace

    expected = {"schema": "restricted-workspace/v1", "enabled": False, "mode": "off", "reason": "processor_unverified"}
    observed = []
    original_client = httpx.AsyncClient

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield json.dumps(expected).encode()

    async def send(request):
        observed.append(request)
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Body())

    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return original_client(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(restricted_workspace.httpx, "AsyncClient", factory)
    settings = Settings(_env_file=None, APP_ENV="production", RAMS_PRIVATE_MESH=True,
        RAMS_BASE_URL="http://rams.static-helaina.internal:8000", aims_private_mesh=True,
                        aims_base_url=MESH, aims_api_key="synthetic")
    assert asyncio.run(read_restricted_workspace_status(settings)) == expected
    assert len(observed) == 1
    assert str(observed[0].url) == MESH + "/ops/restricted-workspace/capability"
    assert observed[0].headers["authorization"] == "Bearer synthetic"
    legacy = Settings(_env_file=None, APP_ENV="production", RAMS_PRIVATE_MESH=True,
        RAMS_BASE_URL="http://rams.static-helaina.internal:8000", aims_base_url=MESH, aims_api_key="synthetic")
    assert asyncio.run(read_restricted_workspace_status(legacy))["reason"] == "policy_unavailable"
    assert len(observed) == 1

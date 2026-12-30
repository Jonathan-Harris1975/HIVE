import asyncio

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.repo_health import _probe
from app.services.service_lifecycle import _probe_healthy

MESH = "http://rams.fixture-app.internal:8000"


def test_private_mode_derives_both_health_routes():
    settings = Settings(_env_file=None, rams_private_mesh=True, rams_base_url=MESH)
    assert settings.rams_base_url == MESH
    assert settings.rams_health_url == MESH + "/livez"
    assert settings.rams_readiness_url == MESH + "/readiness"


@pytest.mark.parametrize("base", [MESH + "/path", "https://public.example", "http://rams.fixture-app.internal:8001",
                                  "http://other.fixture-app.internal:8000", "http://rams.fixture-app.internal.evil:8000"])
def test_private_mode_rejects_non_canonical_origin(base):
    with pytest.raises(ValidationError, match="RAMS_PRIVATE_MESH"):
        Settings(_env_file=None, rams_private_mesh=True, rams_base_url=base)


def test_private_mode_refuses_conflicting_explicit_health_url():
    with pytest.raises(ValidationError, match="RAMS_HEALTH_URL"):
        Settings(_env_file=None, rams_private_mesh=True, rams_base_url=MESH,
                 rams_health_url="https://old.example/livez")


def test_rams_health_redirect_cannot_pass_or_forward_credentials():
    async def exercise():
        observed = []

        def handler(request):
            observed.append(request.url.host)
            return httpx.Response(302, headers={"location": "https://other.example/readyz"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            probe = await _probe(client, url=MESH + "/readiness", token="synthetic", follow_redirects=False)
            ok, _ = await _probe_healthy(client, MESH + "/livez", follow_redirects=False)
        assert probe["status"] == "down"
        assert not ok
        assert observed == ["rams.fixture-app.internal", "rams.fixture-app.internal"]

    asyncio.run(exercise())


@pytest.mark.parametrize("overrides", [
    {}, {"rams_base_url": "https://static-helaina-jonathanharris-6df5d241.koyeb.app"},
    {"rams_private_mesh": False},
    {"rams_private_mesh": False, "rams_base_url": "https://untrusted.example"},
    {"rams_private_mesh": True, "rams_base_url": MESH},
])
def test_production_rejects_missing_or_inexact_selection(overrides):
    with pytest.raises(ValidationError, match="Production RAMS"):
        Settings(_env_file=None, APP_ENV="production", **overrides)


def test_production_exact_private_or_explicit_exact_rollback():
    private = "http://rams.static-helaina.internal:8000"
    rollback = "https://static-helaina-jonathanharris-6df5d241.koyeb.app"
    for mesh, origin in ((True, private), (False, rollback)):
        settings = Settings(_env_file=None, APP_ENV="production", rams_private_mesh=mesh, rams_base_url=origin)
        assert settings.rams_health_url == origin + "/livez"
        assert settings.rams_readiness_url == origin + "/readiness"
    with pytest.raises(ValidationError, match="RAMS rollback conflicts"):
        Settings(_env_file=None, APP_ENV="production", rams_private_mesh=False, rams_base_url=rollback,
                 rams_health_url="https://untrusted.example/livez")

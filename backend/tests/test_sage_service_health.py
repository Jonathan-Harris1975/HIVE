import httpx
import pytest
from fastapi import HTTPException

from app.core.config import Settings
from app.services import sage_service_health
from app.api.service_actions import ensure_ready_and_proxy, ProxyRequest


def cfg(**kw):
    return Settings(hive_service_health_sage_enabled=True,
                    hive_service_health_sage_token="h"*43,
                    hive_service_policy_sage_token="p"*43, **kw)


@pytest.mark.asyncio
async def test_selected_fixed_route_and_policy_role():
    calls = []
    def handle(r):
        calls.append(r)
        return httpx.Response(200, json={"status": "ready"}, headers={
            "x-sage-service-health-contract": "hive-service-health-v1"})
    for name in ("rams/ready", "aims/restricted-policy"):
        response = await sage_service_health.read(cfg(), name, transport=httpx.MockTransport(handle))
        assert response.status_code == 200
    assert [str(c.url) for c in calls] == [sage_service_health.BASE+"rams/ready",
                                           sage_service_health.BASE+"aims/restricted-policy"]
    assert [c.headers["authorization"] for c in calls] == ["Bearer "+"h"*43, "Bearer "+"p"*43]


@pytest.mark.asyncio
async def test_arbitrary_proxy_denied_before_wake():
    body = ProxyRequest(method="POST", path="/unknown", json_body={"test": True})
    with pytest.raises(HTTPException) as error:
        await ensure_ready_and_proxy(body=body, repo="AIMS", settings=cfg())
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_route_and_contract_fail_closed():
    def no_request(_):
        pytest.fail("unexpected network request")
    with pytest.raises(httpx.HTTPError):
        await sage_service_health.read(cfg(), "https://invalid.test", transport=httpx.MockTransport(no_request))
    with pytest.raises(httpx.HTTPError):
        await sage_service_health.read(cfg(), "rams/ready", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"status": "ready"})))

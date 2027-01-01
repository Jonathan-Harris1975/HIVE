import httpx
import pytest

from app.core.config import Settings
from app.services import sage_koyeb
from app.services.service_lifecycle import request_service_resume, ServiceResumeError


def cfg(**kwargs):
    return Settings(hive_koyeb_egress_enabled=True,
                    hive_koyeb_read_token="r"*43, hive_koyeb_wake_token="w"*43,
                    **kwargs)


@pytest.mark.asyncio
async def test_scoped_status_and_wake():
    calls = []
    async def handle(request):
        calls.append(request)
        assert request.url.host == "sage.jonathan-harris.online"
        wake = request.method == "POST"
        assert request.headers["authorization"] == "Bearer " + ("w" if wake else "r")*43
        return httpx.Response(200, headers={"X-SAGE-Koyeb-Contract": "hive-koyeb-v1"},
                              json={"ok": True, "service": "aims" if wake else "mast",
                                    "status": "resuming" if wake else "healthy",
                                    **({"action": "resume"} if wake else {})})
    for wake in (False, True):
        result = await sage_koyeb.request(cfg(), wake=wake, transport=httpx.MockTransport(handle))
        assert result["ok"]
    assert [str(r.url) for r in calls] == [sage_koyeb.BASE+"mast/status", sage_koyeb.BASE+"aims/resume"]


@pytest.mark.asyncio
async def test_deny_legacy_and_rams_power():
    async def fail(_):
        pytest.fail("unexpected provider request")
    with pytest.raises(httpx.HTTPError):
        await sage_koyeb.request(cfg(koyeb_token="legacy-secret"), wake=True,
                                transport=httpx.MockTransport(fail))
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(ServiceResumeError, match="guarded RAMS"):
            await request_service_resume(client, cfg(), "RAMS")


@pytest.mark.asyncio
async def test_redirect_and_wrong_receipt():
    for response in (
        httpx.Response(302, headers={"location": "https://invalid.test"}),
        httpx.Response(200, json={"ok": True, "service": "mast", "status": "healthy"}),
        httpx.Response(200, headers={"X-SAGE-Koyeb-Contract": "hive-koyeb-v1"},
                       json={"ok": True, "service": "aims", "status": "healthy"}),
    ):
        with pytest.raises(httpx.HTTPError):
            await sage_koyeb.request(cfg(), wake=False, transport=httpx.MockTransport(lambda _: response))

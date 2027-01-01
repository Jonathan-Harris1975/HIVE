import asyncio
import httpx
import pytest

from app.core.config import Settings
from app.services import sage_openrouter
from app.services.openrouter import OpenRouterClient
from app.services.providers.registry import discover_providers


def cfg(**kw):
    return Settings(hive_openrouter_egress_enabled=True,
                    hive_openrouter_egress_token="c"*43,
                    openrouter_api_key="", leanctx_api_key="", context_gateway_api_key="",
                    **kw)


def test_selected_fixed_headers_and_routes():
    s = cfg(openrouter_base_url="https://bad.example",
            context_primary_provider="leanctx", leanctx_base_url="https://bad.example/lean",
            context_fallback_providers="context_gateway,deterministic,direct",
            context_gateway_base_url="https://bad.example/context")
    assert sage_openrouter.target(s,"models") == sage_openrouter.BASE+"/models"
    assert sage_openrouter.headers(s)["Authorization"]=="Bearer "+"c"*43
    async def candidates():
        return [i async for i in OpenRouterClient(s)._context_attempts({"model":"x/free:free","messages":[{"role":"user","content":"synthetic"}]})]
    routes=asyncio.run(candidates())
    assert [r[0] for r in routes]==["deterministic","direct"]
    assert all(r[1]==sage_openrouter.BASE+"/chat/completions" and r[2]["Authorization"]=="Bearer "+"c"*43 for r in routes)


def test_private_chat_uses_sage_only_no_external_proxy():
    async def candidates():
        return [i async for i in OpenRouterClient(cfg())._context_attempts({"model":"x/free:free","messages":[],"_hive_private_chat":True})]
    [route]=asyncio.run(candidates())
    assert route[1]==sage_openrouter.BASE+"/chat/completions"
    assert route[3]["provider"]["data_collection"]=="deny"
    assert "_hive_private_chat" not in route[3]


def test_missing_token_never_falls_back_to_provider_key():
    s=Settings(hive_openrouter_egress_enabled=True, openrouter_api_key="legacy-secret")
    assert not s.openrouter_transport_configured
    with pytest.raises(Exception):
        sage_openrouter.headers(s)
    retained = Settings(hive_openrouter_egress_enabled=True, hive_openrouter_egress_token="c"*43,
                        openrouter_api_key="previous-provider-key")
    assert not retained.openrouter_transport_configured
    with pytest.raises(Exception):
        sage_openrouter.headers(retained)
    with pytest.raises(httpx.HTTPError):
        sage_openrouter.ensure_response(cfg(),httpx.Response(200,json={"data":[]}))
    with pytest.raises(httpx.HTTPError):
        sage_openrouter.ensure_response(cfg(),httpx.Response(302,headers={"location":"https://bad.example"}))
    s=cfg(provider_framework_extra_providers_json='[{"name":"extra","base_url":"https://bad.example"}]')
    assert len(discover_providers(s))==1


def test_model_list_exact_sage_target(monkeypatch):
    async def transport(request):
        assert str(request.url)==sage_openrouter.BASE+"/models?output_modalities=all"
        assert request.headers["Authorization"]=="Bearer "+"c"*43
        return httpx.Response(200,json={"data":[{"id":"x/free:free"}]},headers={"X-SAGE-OpenRouter-Contract":"hive-openrouter-v1"})
    factory=httpx.AsyncClient
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kw:factory(transport=httpx.MockTransport(transport),**kw))
    result=asyncio.run(OpenRouterClient(cfg()).list_models(force_refresh=True))
    assert result==[{"id":"x/free:free"}]


def test_selected_chat_and_stream_actual_transport(monkeypatch):
    calls = []
    async def transport(request):
        assert str(request.url)==sage_openrouter.BASE+"/chat/completions"
        assert request.headers["Authorization"]=="Bearer "+"c"*43
        assert request.headers.get("HTTP-Referer") is None
        import json
        body=json.loads(request.content)
        calls.append(body)
        headers={"X-SAGE-OpenRouter-Contract":"hive-openrouter-v1"}
        if body["stream"]:
            return httpx.Response(200,content=b'data: {"model":"x/free:free","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',headers={**headers,"content-type":"text/event-stream"})
        return httpx.Response(200,json={"model":"x/free:free","choices":[{"message":{"content":"ok"}}],"usage":{"cost":0}},headers=headers)
    factory=httpx.AsyncClient
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kw:factory(transport=httpx.MockTransport(transport),**kw))
    client=OpenRouterClient(cfg(context_primary_provider="direct",openrouter_model_preflight_enabled=False))
    payload={"model":"x/free:free","messages":[{"role":"user","content":"synthetic"}],"max_tokens":24}
    result=asyncio.run(client.chat_completion(payload))
    assert result["usage"]["cost"]==0
    async def stream():
        return [e async for e in client.stream_chat_completion(payload)]
    events=asyncio.run(stream())
    assert any(e.get("event")=="token" and e.get("content")=="ok" for e in events)
    assert events[-1]["ok"] is True
    assert [v["stream"] for v in calls]==[False,True]


def test_cache_namespace_is_shared_only_with_same_settings_and_rotates():
    from pydantic import SecretStr

    s = cfg()
    first = OpenRouterClient(s)
    second = OpenRouterClient(s)
    previous = first._cache_key()
    assert second._cache_key() == previous
    assert "c" * 43 not in previous
    assert OpenRouterClient(cfg())._cache_key() != previous
    s.hive_openrouter_egress_token = SecretStr("d" * 43)
    rotated = first._cache_key()
    assert rotated != previous and second._cache_key() == rotated
    assert "d" * 43 not in rotated
    assert "_openrouter_cache_lease" not in s.model_dump()

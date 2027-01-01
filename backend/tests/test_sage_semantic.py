import asyncio
import json

import httpx

from app.core.config import Settings
from app.services import sage_semantic
from app.services.embeddings import CloudflareEmbeddingsClient
from app.storage.vectorize import VectorizeClient
from app.storage.ai_search import AiSearchClient


def cfg(**kw):
    return Settings(embeddings_enabled=True,vectorize_enabled=True,ai_search_enabled=True,
        hive_embeddings_egress_enabled=True,hive_embeddings_egress_token="a"*43,
        hive_vectorize_egress_enabled=True,hive_vectorize_read_egress_token="b"*43,
        hive_vectorize_write_egress_enabled=True,hive_vectorize_write_egress_token="c"*43,
        hive_ai_search_egress_enabled=True,hive_ai_search_read_egress_token="d"*43,
        hive_ai_search_edit_egress_enabled=True,hive_ai_search_edit_egress_token="e"*43,**kw)


def test_roles_require_legacy_credential_retirement_and_distinct_tokens():
    s=cfg()
    assert all(sage_semantic.configured(s,op) for op in sage_semantic.ROLES)
    old=s.model_copy(update={"embeddings_api_token":"legacy"})
    assert not CloudflareEmbeddingsClient(old).enabled
    collision=s.model_copy(update={"hive_vectorize_read_egress_token":s.hive_vectorize_write_egress_token})
    assert not VectorizeClient(collision).enabled
    wrong=s.model_copy(update={"ai_search_instance":"other"})
    assert not AiSearchClient(wrong).enabled


def test_selected_actual_embeddings_exact_model_receipt_no_provider_credential():
    calls=[]
    async def handler(request):
        calls.append(request)
        assert str(request.url)==sage_semantic.URL
        assert request.headers["authorization"]=="Bearer "+"a"*43
        assert json.loads(request.content)=={"operation":"embed","texts":["synthetic"]}
        return httpx.Response(200,json={"ok":True,"operation":"embed","result":{"data":[[.1]*768]}},headers={"X-SAGE-Semantic-Contract":"hive-semantic-v1"})
    result=asyncio.run(CloudflareEmbeddingsClient(cfg(),transport=httpx.MockTransport(handler)).embed_texts(["synthetic"]))
    assert result["ok"] and result["dimensions"]==768 and len(calls)==1


def test_vector_and_search_calls_preserve_shapes_and_roles(monkeypatch):
    calls=[]
    async def handler(request):
        calls.append(request)
        assert str(request.url)==sage_semantic.URL
        x=json.loads(request.content)
        op=x["operation"]
        if op=="vector_info":
            answer={"dimensions":768,"metric":"cosine","vectorCount":1}
        elif op=="vector_upsert":
            answer={"mutationId":"m1"}
        elif op=="vector_query":
            answer={"matches":[{"id":"chunk","score":.5,"metadata":{}}]}
        elif op=="search_list":
            answer=[{"id":i,"type":"r2","source":i,"paused":False} for i in sage_semantic.INSTANCES]
        elif op=="search_query":
            assert x["ai_search_options"]["retrieval"]["filters"]=={"folder":"manifests/"}
            answer={"chunks":[{"id":"one","item":{"key":"manifests/one.json"}}]}
        elif op=="search_info":
            answer={"id":"hive-repositories","type":"r2","source":"hive-repositories","source_params":{}}
        elif op=="source_filter":
            assert set(x)=={"operation"}
            answer={"verified":True,"changed":True}
        else:
            raise AssertionError(op)
        return httpx.Response(200,json={"ok":True,"operation":op,"result":answer},headers={"X-SAGE-Semantic-Contract":"hive-semantic-v1"})
    native=httpx.AsyncClient
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kw:native(**{**kw,"transport":httpx.MockTransport(handler)}))
    async def go():
        s=cfg(ai_search_manage_source_filter=True,r2_bucket_repositories="hive-repositories")
        vector=VectorizeClient(s)
        assert (await vector.diagnostics())["ok"]
        assert (await vector.upsert_vectors([{"id":"example","values":[.1]*768}]))["result"]["mutationId"]=="m1"
        assert (await vector.query([.1]*768))["matches"][0]["id"]=="chunk"
        search=AiSearchClient(s)
        assert (await search.list_instances())["count"]==10
        assert (await search.search("synthetic"))["count"]==1
        assert (await search.ensure_primary_source_filter())["changed"] is True
    asyncio.run(go())
    roles=[r.headers["authorization"] for r in calls]
    assert roles==["Bearer "+"b"*43,"Bearer "+"c"*43,"Bearer "+"b"*43,
                  "Bearer "+"d"*43,"Bearer "+"d"*43,"Bearer "+"d"*43,"Bearer "+"e"*43]


def test_selected_mutation_unknown_does_not_retry(monkeypatch):
    calls=[]
    async def handler(r):
        calls.append(r)
        return httpx.Response(503,headers={"X-SAGE-Semantic-Contract":"hive-semantic-v1"},json={"ok":False})
    native=httpx.AsyncClient
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kw:native(**{**kw,"transport":httpx.MockTransport(handler)}))
    result=asyncio.run(VectorizeClient(cfg(vectorize_max_attempts=5)).upsert_vectors([{"id":"x","values":[.1]*768}]))
    assert not result["ok"] and len(calls)==1 and result["attempt"]==1

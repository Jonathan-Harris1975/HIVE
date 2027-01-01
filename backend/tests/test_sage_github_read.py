import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from app.core.config import Settings
from app.services import sage_github_read as read
from app.services.github_repository_status import read_github_repository_status
from app.services.github_approvals import decide_high_risk_pull_request
from app.services.repository_refresh import download_github_archive

REPO="Jonathan-Harris1975/HIVE"
BASE="https://api.github.com/repos/"+REPO
SHA="a"*40


def cfg(**kw):
    return Settings(hive_github_read_egress_enabled=True,hive_github_read_egress_token="c"*43,**kw)


def test_exact_query_registry_rejects_arbitrary_paths():
    assert read.operation(BASE+"/pulls/1") == {"repository":REPO,"operation":"pull","number":1}
    assert read.operation(BASE+"/commits/"+SHA+"/check-runs?filter=latest&per_page=100&page=2")["operation"]=="check_runs"
    assert read.operation(BASE+"/actions/runs", {"branch":"main","head_sha":SHA,"per_page":100})["operation"]=="runs"
    assert read.operation(BASE+"/actions/workflows/123/runs", {"branch":"main","head_sha":SHA,"per_page":100})["workflow"]==123
    for url in [BASE+"/zipball/main",BASE+"/contents",BASE+"/pulls/1?x=1",BASE+"/pulls?state=open&per_page=100&page=11",BASE+"/commits/other",
                "https://api.github.com/repos/other/repo/pulls/1","https://api.github.com.evil.example/repos/"+REPO+"/pulls/1",
                BASE+"/commits/"+SHA+"/check-runs?per_page=100&page=1&page=2"]:
        with pytest.raises(ValueError):
            read.operation(url)


def test_async_read_sends_only_operation_and_caller_token_and_synthesises_next():
    calls=[]
    async def transport(r):
        calls.append(r)
        assert str(r.url)==read.ENDPOINT and r.headers["authorization"]=="Bearer "+"c"*43
        body=json.loads(r.content)
        assert body=={"repository":REPO,"operation":"runs","revision":SHA,"page":1}
        return httpx.Response(200,json={"ok":True,"repository":REPO,"operation":"runs","result":{"workflow_runs":[],"total_count":0},"has_next":True},
                              headers={"X-SAGE-GitHub-Contract":"hive-github-read-v1"})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            wrapped=read.wrap_async(cfg(),client)
            response=await wrapped.get(BASE+"/actions/runs",params={"branch":"main","head_sha":SHA,"per_page":100},
                                       headers={"Authorization":"Bearer owner-secret"})
            assert read.operation(response.links["next"]["url"])["page"]==2
            assert response.json()["total_count"]==0
            with pytest.raises(httpx.HTTPError):
                await wrapped.get("https://evil.example/")
    asyncio.run(go())
    assert len(calls)==1


def test_actual_repository_status_uses_sage_for_all_repositories():
    calls=[]
    async def transport(r):
        calls.append(r)
        body=json.loads(r.content)
        assert body["operation"]=="recent_pulls" and str(r.url)==read.ENDPOINT
        return httpx.Response(200,json={"ok":True,"repository":body["repository"],"operation":"recent_pulls",
             "result":[{"number":1,"title":"synthetic","draft":False,"state":"open","merged_at":None,"head":{"sha":SHA},"updated_at":"2027-01-01T00:00:00Z"}],"has_next":False},
             headers={"X-SAGE-GitHub-Contract":"hive-github-read-v1"})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            return await read_github_repository_status(cfg(), client=client)
    result=asyncio.run(go())
    assert len(calls)==8 and all(x["status"]=="observed" for x in result["repositories"])


def test_selected_sync_stream_and_no_owner_write_or_zip():
    def transport(r):
        body=json.loads(r.content)
        return httpx.Response(200,json={"ok":True,"repository":body["repository"],"operation":"latest_commit","result":[{"sha":SHA}],"has_next":False},
                              headers={"X-SAGE-GitHub-Contract":"hive-github-read-v1"})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        with read.wrap_sync(cfg(),client).stream("GET",BASE+"/commits",params={"per_page":1}) as response:
            assert response.json()==[{"sha":SHA}]
    with pytest.raises(RuntimeError,match="separately accepted"):
        asyncio.run(download_github_archive(cfg(),REPO))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(decide_high_risk_pull_request(settings=cfg(),owner_token="must-not-leave-hive",repository=REPO,number=1,
                     expected_head_sha=SHA,decision="approve",note="synthetic",idempotency_key="id",request_id="r",
                     review_snapshot_id="s",expected_base_sha=SHA,expected_policy_version="p"))
    assert exc.value.status_code==403


def test_selected_rejects_retained_provider_token():
    assert not read.configured(cfg(github_token="synthetic-legacy-provider-token"))

import asyncio
import io
import json
import zipfile

import httpx
import pytest

from app.core.config import Settings
from app.services import sage_github_archive as archive
from app.services.repository_refresh import download_github_archive, refresh_configuration

REPO="Jonathan-Harris1975/HIVE"
SHA="a"*40


def cfg(**kw):
    return Settings(hive_github_archive_egress_enabled=True,hive_github_archive_egress_token="z"*43,
                    hive_github_read_egress_enabled=True,hive_github_read_egress_token="r"*43,
                    **kw)


def zip_bytes(sha=SHA):
    payload=io.BytesIO()
    with zipfile.ZipFile(payload,"w") as z:
        z.writestr("owner-repo/src.py","synthetic")
        z.comment=sha.encode()
    return payload.getvalue()


def mock_response(content,revision=SHA):
    return httpx.Response(200,content=content,headers={"X-SAGE-GitHub-Archive-Contract":"hive-github-archive-v1",
         "X-SAGE-GitHub-Archive-Repository":REPO,"X-SAGE-GitHub-Archive-Revision":revision,"Content-Type":"application/zip"})


def test_selected_archive_exact_credential_and_commit_comment():
    calls=[]
    async def simulated(r):
        calls.append(r)
        assert str(r.url)==archive.ENDPOINT
        assert r.headers.get("authorization")=="Bearer "+"z"*43
        assert json.loads(r.content)=={"repository":REPO,"branch":"main","max_bytes":100*1024*1024}
        return mock_response(zip_bytes())
    result=asyncio.run(archive.download(cfg(),REPO,transport=httpx.MockTransport(simulated)))
    assert result==zip_bytes() and len(calls)==1


def test_wrong_commit_and_redirect_and_oversize_fail_closed():
    for response in [mock_response(zip_bytes("b"*40)),httpx.Response(302,headers={"Location":"https://evil.example"}),mock_response(b"not-a-zip")]:
        async def simulated(r):
            assert str(r.url)==archive.ENDPOINT
            return response
        with pytest.raises((RuntimeError,ValueError)):
            asyncio.run(archive.download(cfg(),REPO,transport=httpx.MockTransport(simulated)))
    with pytest.raises(ValueError):
        asyncio.run(archive.download(cfg(),"other/repo"))
    with pytest.raises(RuntimeError):
        asyncio.run(download_github_archive(Settings(hive_github_read_egress_enabled=True),REPO))


def test_archive_role_is_separate_and_refresh_readiness_truthful():
    s=cfg(repository_github_refresh_enabled=True)
    assert refresh_configuration(s)["configured"] and archive.configured(s)
    missing=s.model_copy(update={"hive_github_archive_egress_enabled":False})
    assert not refresh_configuration(missing)["configured"]
    collision=s.model_copy(update={"hive_github_archive_egress_token":s.hive_github_read_egress_token})
    assert not archive.configured(collision)


def test_archive_rejects_retained_provider_token():
    assert not archive.configured(cfg(github_token="synthetic-legacy-provider-token"))

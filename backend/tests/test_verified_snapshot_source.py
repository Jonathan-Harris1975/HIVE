"""Synthetic bounded SAGE acquisition -> ordinary private ingest provenance."""
import io
import zipfile

import httpx
import pytest

from app.api import repositories
from app.core.config import Settings
from app.services import repository_manager as rm, repository_refresh, sage_github_archive as sa

SHA = "a" * 40
SLUG = "Jonathan-Harris1975/HIVE"

def archive(*, comment=SHA, wrapper="Jonathan-Harris1975-HIVE-aaaaaaa", source="print('safe')"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{wrapper}/main.py", source)
        z.comment = comment.encode()
    return buf.getvalue()

@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, repository_temp_dir=str(tmp_path), d1_enabled=False,
                    hive_github_archive_egress_enabled=True,hive_github_archive_egress_token="z"*43,
                    hive_github_read_egress_enabled=True,hive_github_read_egress_token="r"*43)

@pytest.fixture(autouse=True)
def isolated():
    rm._REGISTRY.clear()
    yield
    for i in list(rm._REGISTRY):
        rm.cleanup_repository(i)

@pytest.mark.asyncio
async def test_existing_sage_request_retains_verified_full_revision_and_private_ingest(settings, monkeypatch):
    calls = []
    async def upstream(request):
        calls.append(str(request.url))
        return httpx.Response(200,content=archive(),headers={
            "X-SAGE-GitHub-Archive-Contract":"hive-github-archive-v1",
            "X-SAGE-GitHub-Archive-Repository":SLUG,"X-SAGE-GitHub-Archive-Revision":SHA,"Content-Type":"application/zip"})
    actual=await sa.download_verified(settings, SLUG, transport=httpx.MockTransport(upstream))
    assert actual.repository==SLUG and actual.revision==SHA and len(calls)==1
    async def downloaded(*_args):
        return actual
    monkeypatch.setattr(repository_refresh,"download_github_archive",downloaded)
    monkeypatch.setattr(repository_refresh,"_persist_job",lambda *_:None)
    original = rm.register_repository(archive(),settings=settings,source_filename="HIVE-main.zip")
    assert original.source_commit_sha=="aaaaaaa" and not original.source_commit_verified
    persisted={}
    monkeypatch.setattr(repositories,"_persist_snapshot_to_r2",lambda content,*_: persisted.update(zip=content) or True)
    monkeypatch.setattr(repositories,"_persist_manifest_to_r2",lambda payload,*_: persisted.update(manifest=dict(payload)) or True)
    async def pipeline(_settings,manifest,**_kw):
        persisted["identity"]=rm.repository_snapshot_identity(manifest)
        return {"required_stages_ready":True}
    monkeypatch.setattr(repositories,"run_repository_pipeline",pipeline)
    async def ingest(content, filename, expected_id, verified_source_sha=None):
        return await repositories._ingest_repository_content(content,filename,settings,
                    expected_repository_id=expected_id,verified_source_sha=verified_source_sha)
    repository_refresh._JOBS.clear()
    repository_refresh._JOBS["synthetic"]={"status":"accepted","results":[]}
    try:
        await repository_refresh._run_refresh_job(settings,"synthetic",{"HIVE":SLUG},ingest)
        row=repository_refresh._JOBS["synthetic"]["results"][0]
        assert row["source_commit_sha"]==SHA and row["source_commit_verified"] is True
    finally:
        repository_refresh._JOBS.clear()
    current=rm.get_repository("HIVE").manifest
    assert current.source_commit_verified and current.source_commit_sha==SHA
    assert current.fingerprint==original.fingerprint and current.indexed_version==original.indexed_version
    assert persisted["manifest"]["source_commit_verified"] is True
    assert persisted["identity"]["source_commit_sha"]==SHA and persisted["identity"]["source_commit_verified"] is True
    assert persisted["zip"]==actual.content

def test_manual_full_wrapper_never_verified_and_bad_exact_receipt_preserves_previous(settings, tmp_path):
    existing=rm.register_repository(archive(wrapper="Jonathan-Harris1975-HIVE-"+SHA),settings=settings,
                                    source_filename="HIVE-main.zip")
    assert existing.source_commit_sha==SHA and existing.source_commit_verified is False
    for content,revision,expected in [
        (archive(comment="b"*40),SHA,"HIVE"),
        (archive(wrapper="Jonathan-Harris1975-HIVE-bbbbbbb"),SHA,"HIVE"),
        (archive(),SHA,"AIMS"),
        (archive(),SHA[:7],"HIVE"),
    ]:
        with pytest.raises(rm.RepositoryManagerError):
            rm.register_repository(content,settings=settings,source_filename="HIVE-main.zip",
                                   verified_source_sha=revision,expected_repository_id=expected)
        assert rm.get_repository("HIVE").manifest==existing
        assert not list((tmp_path/"hive-repositories").glob(".upload-*.staging"))

def test_verified_restore_rechecks_comment_and_reindex_drops_changed_provenance(settings,tmp_path):
    content=archive()
    manifest=rm.register_repository(content,settings=settings,source_filename="HIVE-main.zip",
                                  verified_source_sha=SHA,expected_repository_id="HIVE")
    assert rm.reindex_repository("HIVE").source_commit_verified is True
    path=tmp_path/"snapshot.zip"
    path.write_bytes(archive(comment="b"*40))
    with pytest.raises(rm.RepositoryManagerError):
        rm.restore_repository_snapshot(path,settings=settings,manifest=manifest)
    path.write_bytes(content)
    restored=rm.restore_repository_snapshot(path,settings=settings,manifest=manifest)
    assert restored.manifest.source_commit_verified
    (rm.get_repository("HIVE").workdir/"main.py").write_text("different")
    changed=rm.reindex_repository("HIVE")
    assert changed.source_commit_verified is False and changed.fingerprint!=manifest.fingerprint

@pytest.mark.asyncio
async def test_selected_archive_bytes_without_verified_receipt_never_ingests(settings,monkeypatch):
    async def downloaded(*_args):
        return archive()
    async def unexpected(*_args):
        raise AssertionError("unverified ZIP must not be ingested")
    monkeypatch.setattr(repository_refresh,"download_github_archive",downloaded)
    monkeypatch.setattr(repository_refresh,"_persist_job",lambda *_:None)
    repository_refresh._JOBS.clear()
    repository_refresh._JOBS["synthetic"]={"status":"accepted","results":[]}
    try:
        await repository_refresh._run_refresh_job(settings,"synthetic",{"HIVE":SLUG},unexpected)
        assert repository_refresh._JOBS["synthetic"]["results"][0]["ok"] is False
        assert rm.get_repository("HIVE") is None
    finally:
        repository_refresh._JOBS.clear()


def test_readiness_requires_join_of_verified_manifest_and_exact_d1_identity(settings, monkeypatch):
    manifest = rm.register_repository(archive(), settings=settings, source_filename="HIVE-main.zip",
                                      verified_source_sha=SHA, expected_repository_id="HIVE")
    identity = rm.repository_snapshot_identity(manifest)

    class Store:
        enabled = True

        def __init__(self, _settings):
            pass

        def list_metadata(self, **_kwargs):
            return {"ok": True, "items": [{"source_id": "HIVE", "source_type": "project_manifest",
                    "metadata": {"value": {"snapshot_identity": identity}}}]}

    monkeypatch.setattr(repositories, "D1MetadataStore", Store)
    readiness = repositories._repository_memory_readiness(settings, ["HIVE"])["HIVE"]
    assert readiness["source_commit_sha"] == SHA and readiness["source_commit_verified"] is True
    for field, forged in (("source_commit_sha", "b" * 40), ("source_commit_verified", False),
                          ("source_commit_verified", "true"), ("fingerprint", "different")):
        original = identity[field]
        identity[field] = forged
        assert repositories._repository_memory_readiness(settings, ["HIVE"])["HIVE"]["source_commit_verified"] is False
        identity[field] = original

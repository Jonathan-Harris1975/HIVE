from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services import repository_refresh


def _settings(**overrides) -> Settings:
    values = {
        "d1_enabled": False,
        "repository_github_refresh_enabled": True,
        "github_token": "test-token",
        "repository_github_branch": "main",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_default_monthly_refresh_covers_all_governed_business_repositories() -> None:
    sources = repository_refresh.github_sources(_settings())
    assert sources == {
        "HIVE": "Jonathan-Harris1975/HIVE",
        "HIVE-UI": "Jonathan-Harris1975/HIVE-UI",
        "AIMS": "Jonathan-Harris1975/AIMS",
        "AIMS-UI": "Jonathan-Harris1975/AIMS-UI",
        "RAMS": "Jonathan-Harris1975/RAMS",
        "MAST": "Jonathan-Harris1975/MAST",
        "IRS": "Jonathan-Harris1975/IRS",
        "Website": "Jonathan-Harris1975/jonathan-harris-website",
    }


def test_refresh_configuration_fails_closed_without_token() -> None:
    config = repository_refresh.refresh_configuration(_settings(github_token=""))
    assert config["enabled"] is True
    assert config["configured"] is False
    assert config["github_token_configured"] is False


def test_refresh_configuration_requires_complete_governed_catalogue() -> None:
    settings = _settings(
        repository_github_sources_json='{"HIVE":"Jonathan-Harris1975/HIVE","HIVE-UI":"Jonathan-Harris1975/HIVE-UI"}'
    )
    config = repository_refresh.refresh_configuration(settings)
    assert config["configured"] is False
    assert config["complete_catalogue"] is False
    assert config["expected_repository_count"] == 8
    assert set(config["missing_repository_ids"]) == {"AIMS", "AIMS-UI", "RAMS", "MAST", "IRS", "Website"}
    with pytest.raises(RuntimeError, match="catalogue is incomplete"):
        repository_refresh.start_refresh_job(settings, lambda *_args: None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_refresh_job_replaces_each_snapshot_and_waits_for_intelligence(monkeypatch) -> None:
    settings = _settings()
    repository_refresh._JOBS.clear()
    repository_refresh._TASKS.clear()

    async def fake_download(_settings, slug: str) -> bytes:
        return f"archive:{slug}".encode()

    ingested: list[tuple[str, str, bytes]] = []

    async def fake_ingest(content: bytes, filename: str, expected_id: str):
        ingested.append((expected_id, filename, content))
        return {
            "repository_id": expected_id,
            "pipeline": {
                "status": "ready",
                "required_stages_ready": True,
                "intelligence": {"finding_count": 3},
            },
        }

    monkeypatch.setattr(repository_refresh, "download_github_archive", fake_download)
    accepted = repository_refresh.start_refresh_job(settings, fake_ingest)
    job_id = str(accepted["job_id"])

    for _ in range(100):
        current = repository_refresh.get_refresh_job(settings, job_id)
        if current and current.get("status") in {"completed", "completed-with-failures", "failed"}:
            break
        await asyncio.sleep(0)
    else:
        pytest.fail("repository refresh did not reach a terminal state")

    current = repository_refresh.get_refresh_job(settings, job_id)
    assert current is not None
    assert current["status"] == "completed"
    assert current["failed_count"] == 0
    assert [item[0] for item in ingested] == [
        "HIVE", "HIVE-UI", "AIMS", "AIMS-UI", "RAMS", "MAST", "IRS", "Website"
    ]
    assert [item[1] for item in ingested] == [
        "HIVE-main.zip", "HIVE-UI-main.zip", "AIMS-main.zip", "AIMS-UI-main.zip",
        "RAMS-main.zip", "MAST-main.zip", "IRS-main.zip", "Website-main.zip",
    ]
    assert all(result["pipeline_status"] == "ready" for result in current["results"])
    assert all(result["finding_count"] == 3 for result in current["results"])



@pytest.mark.asyncio
async def test_missing_only_refresh_ignores_registered_repositories(monkeypatch) -> None:
    settings = _settings()
    repository_refresh._JOBS.clear()
    repository_refresh._TASKS.clear()
    registered = {"HIVE", "HIVE-UI"}
    monkeypatch.setattr(
        repository_refresh, "get_repository",
        lambda repository_id: object() if repository_id in registered else None,
    )

    async def fake_download(_settings, slug: str) -> bytes:
        return slug.encode()

    downloaded: list[str] = []

    async def fake_ingest(content: bytes, filename: str, repository_id: str):
        downloaded.append(repository_id)
        return {
            "pipeline": {"status": "ready", "required_stages_ready": True},
        }

    monkeypatch.setattr(repository_refresh, "download_github_archive", fake_download)
    accepted = repository_refresh.start_refresh_job(settings, fake_ingest, missing_only=True)
    assert accepted["repository_count"] == 6
    for _ in range(100):
        result = repository_refresh.get_refresh_job(settings, str(accepted["job_id"]))
        if result and result.get("status") == "completed":
            break
        await asyncio.sleep(0)
    else:
        pytest.fail("missing-only refresh did not complete")

    assert set(downloaded) == {"AIMS", "AIMS-UI", "RAMS", "MAST", "IRS", "Website"}
    assert result["failed_count"] == 0
    assert result["completed_count"] == 6


def test_missing_only_refresh_noops_when_everything_is_registered(monkeypatch) -> None:
    settings = _settings()
    repository_refresh._JOBS.clear()
    repository_refresh._TASKS.clear()
    monkeypatch.setattr(repository_refresh, "get_repository", lambda _repository_id: object())

    async def should_not_ingest(*_args):
        raise AssertionError("No repository should be reprocessed")

    payload = repository_refresh.start_refresh_job(settings, should_not_ingest, missing_only=True)
    assert payload["status"] == "completed"
    assert payload["repository_count"] == 0
    assert payload["completed_count"] == 0
    assert payload["failed_count"] == 0
    assert payload["ok"] is True



def test_repository_refresh_routes_exist_and_do_not_fall_through_dynamic_repository_route() -> None:
    # FastAPI >= 0.137 keeps included routers as lazy _IncludedRouter objects,
    # which intentionally do not expose ``.path``.  Use public contracts rather
    # than depending on FastAPI's private route-container representation.
    application = create_app(_settings())
    route_paths = set(application.openapi().get("paths", {}))
    assert "/v1/repositories/refresh-config" in route_paths
    assert "/v1/repositories/refresh-all" in route_paths
    assert "/v1/repositories/refresh-jobs/{job_id}" in route_paths
    assert "/v1/repositories/{repository_id}/intelligence/run" in route_paths

    response = TestClient(application).get("/v1/repositories/refresh-config")
    assert response.status_code == 200
    config = response.json()
    assert config["enabled"] is True
    assert config["trigger"] == (
        "MAST hive-repositories-monthly-refresh: second Saturday at 19:00 Europe/London"
    )
    assert config["bootstrap_trigger"] == (
        "MAST hive-repository-snapshot-bootstrap: daily at 08:05 Europe/London (missing snapshots only)"
    )


def test_stored_inflight_refresh_is_failed_cleanly_after_restart(monkeypatch) -> None:
    settings = _settings()
    repository_refresh._JOBS.clear()
    repository_refresh._TASKS.clear()
    stored = {
        "job_id": "restart-job",
        "status": "running",
        "created_at": "2026-08-26T00:00:00+00:00",
        "results": [],
    }
    monkeypatch.setattr(repository_refresh, "_stored_job", lambda _settings, _job_id: dict(stored))
    monkeypatch.setattr(repository_refresh, "_persist_job", lambda _settings, _payload: None)

    current = repository_refresh.get_refresh_job(settings, "restart-job")

    assert current is not None
    assert current["job_id"] == "restart-job"
    assert current["status"] == "failed"
    assert "restarted" in str(current["error"]).lower()
    assert current.get("finished_at")


def test_refresh_job_persistence_failure_is_observable(monkeypatch, caplog) -> None:
    class FailingStore:
        enabled = True

        def upsert_metadata(self, **_kwargs):
            return {"ok": False, "error": "temporary metadata outage"}

    monkeypatch.setattr(repository_refresh, "D1MetadataStore", lambda _settings: FailingStore())

    with caplog.at_level("WARNING", logger="uvicorn.error.hive.repository_refresh"):
        repository_refresh._persist_job(_settings(), {"job_id": "observability-job"})

    assert any(
        "repository_refresh_persistence_failed" in record.message
        and "observability-job" in record.message
        for record in caplog.records
    )


def test_latest_monthly_due_uses_london_dst_and_previous_month():
    from datetime import datetime, UTC
    due = repository_refresh._latest_monthly_due
    assert due(datetime(2026, 12, 12, 18, 59, tzinfo=UTC)).isoformat() == "2026-11-14T19:00:00+00:00"
    assert due(datetime(2026, 12, 12, 19, tzinfo=UTC)).isoformat() == "2026-12-12T19:00:00+00:00"
    assert due(datetime(2026, 7, 12, 12, tzinfo=UTC)).isoformat() == "2026-07-11T18:00:00+00:00"


def test_overdue_recovery_selects_only_uncovered_repositories(monkeypatch):
    import json
    from datetime import datetime, UTC

    class Store:
        def query(self, sql, params):
            assert params[-1] == "2026-12-12T19:00:00+00:00"
            receipt = {"created_at": "2026-12-13T00:00:00+00:00", "status": "completed-with-failures",
                       "results": [{"repository_id": "AIMS", "ok": True}, {"repository_id": "HIVE", "ok": False}]}
            return {"ok": True, "result": [{"results": [{"metadata_json": json.dumps(receipt)}]}]}

    monkeypatch.setattr(repository_refresh, "D1MetadataStore", lambda _: Store())
    sources = {"AIMS": "owner/AIMS", "HIVE": "owner/HIVE", "RAMS": "owner/RAMS"}
    selected, period = repository_refresh._overdue_sources(_settings(), sources, datetime(2026, 12, 27, tzinfo=UTC))
    assert selected == {"HIVE": "owner/HIVE", "RAMS": "owner/RAMS"}
    assert period == "2026-12"


@pytest.mark.parametrize("receipt", [None, {"created_at": "2026-12-13T00:00:00+00:00", "status": "running", "results": []}])
def test_overdue_recovery_fails_closed_on_missing_or_inflight_evidence(monkeypatch, receipt):
    import json
    from datetime import datetime, UTC

    class Store:
        def query(self, sql, params):
            return {"ok": False} if receipt is None else {"ok": True, "result": [{"results": [{"metadata_json": json.dumps(receipt)}]}]}

    monkeypatch.setattr(repository_refresh, "D1MetadataStore", lambda _: Store())
    with pytest.raises(RuntimeError):
        repository_refresh._overdue_sources(_settings(), {"HIVE": "owner/HIVE"}, datetime(2026, 12, 27, tzinfo=UTC))


@pytest.mark.parametrize("changes", [0, None])
def test_overdue_claim_does_not_replay_duplicate_or_uncertain_write(monkeypatch, changes):
    class Store:
        def insert_metadata_if_absent(self, **kwargs):
            assert kwargs["item_id"] == "repository-refresh:overdue-2026-12"
            return {"ok": True, "result": [{"meta": {"changes": changes}}]}

    monkeypatch.setattr(repository_refresh, "D1MetadataStore", lambda _: Store())
    with pytest.raises(RuntimeError, match="not newly acquired"):
        repository_refresh._claim_overdue_job(_settings(), "overdue-2026-12", {"status": "accepted"})

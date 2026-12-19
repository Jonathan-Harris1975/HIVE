from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import system
from app.core.config import Settings, get_settings
from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES
from app.main import app
from app.services import github_repository_status as status


def _pr(number: int, **kwargs: object) -> dict:
    return {
        "number": number,
        "title": f"Pull request {number}",
        "head": {"sha": "a" * 40},
        "state": "open",
        "draft": False,
        "merge_commit_sha": "b" * 40,
        "updated_at": "2026-12-19T02:20:00Z",
        "merged_at": None,
        **kwargs,
    }


@pytest.mark.asyncio
async def test_only_reads_fixed_repositories_and_requires_real_merge_receipt() -> None:
    seen = set()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.github.com"
        assert request.headers["authorization"] == "Bearer unit-test-github-read"
        assert dict(request.url.params) == {
            "state": "all", "sort": "updated", "direction": "desc", "per_page": "12",
        }
        seen.add(request.url.path)
        rows = [
            _pr(573, html_url="https://untrusted.invalid", body="never returned"),
            _pr(574, draft=True),
            _pr(575, state="closed"),
            _pr(576, state="closed", merged_at="2026-12-19T02:20:00Z"),
        ] if request.url.path.endswith("/RAMS/pulls") else []
        return httpx.Response(200, json=rows)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await status.read_github_repository_status(
            Settings(app_env="test", github_token="unit-test-github-read"), client=client,
        )
    assert seen == {f"/repos/{slug}/pulls" for slug in DEFAULT_GITHUB_SOURCES.values()}
    assert result["scope"] == "recent_pull_requests"
    assert result["per_repository_limit"] == 12
    assert [row["repository_id"] for row in result["repositories"]] == list(DEFAULT_GITHUB_SOURCES)
    rams = next(row for row in result["repositories"] if row["repository_id"] == "RAMS")
    assert rams["observed_at"] and rams["status"] == "observed"
    rows = rams["pull_requests"]
    assert [row["state"] for row in rows] == ["open", "draft", "closed", "merged"]
    assert [row["merge_sha"] for row in rows] == [None, None, None, "b" * 40]
    assert rows[0]["head_sha"] == "a" * 40
    assert rows[3]["merged_at"] == "2026-12-19T02:20:00+00:00"
    assert "never returned" not in json.dumps(result)
    assert "untrusted.invalid" not in json.dumps(result)
    assert "unit-test-github-read" not in json.dumps(result)


@pytest.mark.asyncio
async def test_repository_failures_do_not_remove_a_healthy_sibling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "REQUEST_DEADLINE_SECONDS", 0.05)

    async def respond(request: httpx.Request) -> httpx.Response:
        repo = request.url.path.split("/")[-2]
        if repo == "HIVE":
            await asyncio.sleep(1)
        if repo == "IRS":
            return httpx.Response(429, json={"message": "rate limit"})
        if repo == "AIMS":
            return httpx.Response(302, headers={"Location": "https://untrusted.invalid"})
        if repo == "MAST":
            return httpx.Response(200, json=[_pr(1, head={"sha": "not-an-exact-head"})])
        if repo == "AIMS-UI":
            return httpx.Response(200, json=[_pr(1), _pr(1)])
        if repo == "HIVE-UI":
            return httpx.Response(200, json={"unexpected": []})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True,
    ) as client:
        result = await status.read_github_repository_status(
            Settings(app_env="test", github_token="unit-test-github-read"), client=client,
        )
    for row in result["repositories"]:
        if row["repository_id"] in ("RAMS", "Website"):
            assert row["status"] == "observed"
            assert row["observed_at"]
        else:
            assert row["status"] == "unavailable"
            assert row["observed_at"] is None
        assert row["pull_requests"] == []


@pytest.mark.asyncio
async def test_missing_token_does_not_make_unauthenticated_probes() -> None:
    def unexpected_request(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("No GitHub request expected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
        result = await status.read_github_repository_status(
            Settings(app_env="test", github_token=" "), client=client,
        )
    assert len(result["repositories"]) == 8
    assert {row["status"] for row in result["repositories"]} == {"unavailable"}


def test_mounted_route_requires_admin_and_disallows_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_status(_settings: Settings) -> dict:
        return {"ok": True, "repositories": []}

    app.dependency_overrides[get_settings] = lambda: Settings(
        app_env="test", admin_bearer_token="synthetic-admin-credential",
    )
    monkeypatch.setattr(system, "read_github_repository_status", fake_status)
    client = TestClient(app)
    endpoint = "/v1/system/github-repository-status"
    assert client.get(endpoint).status_code == 401
    response = client.get(endpoint, headers={"Authorization": "Bearer synthetic-admin-credential"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {"ok": True, "repositories": []}
    assert client.post(endpoint, headers={"Authorization": "Bearer synthetic-admin-credential"}).status_code == 405

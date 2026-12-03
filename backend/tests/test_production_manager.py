from __future__ import annotations

import httpx
import pytest

from app.core.config import Settings
from app.services import production_manager


def _green_health() -> dict:
    return {
        "ok": True,
        "overall_status": "healthy",
        "generated_at": "2026-10-08T00:00:00+00:00",
        "cached": False,
        "repos": [
            {
                "repo": repo_id,
                "status": "healthy",
                "detail": "ok",
                "readiness": {"status": "ready"},
            }
            for repo_id in production_manager.GOVERNED_REPOSITORY_IDS
        ],
    }


def _green_evidence() -> dict[str, dict]:
    return {
        repo_id: {
            "configured": True,
            "state": "GREEN",
            "reason": "green",
            "sha": "a" * 40,
            "required_workflows": {},
            "deployment": {
                "workflow": production_manager.DEPLOYMENT_WORKFLOWS[repo_id],
                "state": "GREEN",
                "status": "success",
            },
        }
        for repo_id in production_manager.GOVERNED_REPOSITORY_IDS
    }


@pytest.mark.asyncio
async def test_production_manager_is_green_only_when_all_eight_repositories_are_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_health(_settings, *, force_refresh=False):
        assert force_refresh is True
        return _green_health()

    async def fake_evidence(_settings, *, client=None):
        return _green_evidence()

    monkeypatch.setattr(production_manager, "build_repo_health_report", fake_health)
    monkeypatch.setattr(production_manager, "_collect_all_gate_evidence", fake_evidence)
    report = await production_manager.build_production_manager_report(
        Settings(app_env="test"), force_refresh=True
    )

    assert report["state"] == "GREEN"
    assert report["release_decision"] == "ALLOW"
    assert report["summary"] == {"total": 8, "green": 8, "degraded": 0, "blocked": 0}
    assert report["manager"] == "HIVE"
    assert report["human_action_required"] is False
    assert len(report["governance"]["repositories"]) == 8


@pytest.mark.asyncio
async def test_production_manager_blocks_on_any_down_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = _green_health()
    aims = next(item for item in health["repos"] if item["repo"] == "AIMS")
    aims["status"] = "down"
    aims["detail"] = "offline"
    aims["readiness"] = {"status": "not_ready"}

    async def fake_health(_settings, *, force_refresh=False):
        return health

    async def fake_evidence(_settings, *, client=None):
        return _green_evidence()

    monkeypatch.setattr(production_manager, "build_repo_health_report", fake_health)
    monkeypatch.setattr(production_manager, "_collect_all_gate_evidence", fake_evidence)
    report = await production_manager.build_production_manager_report(Settings(app_env="test"))

    assert report["state"] == "BLOCKED"
    assert report["release_decision"] == "BLOCK"
    assert report["summary"]["blocked"] == 1
    aims_report = next(item for item in report["repositories"] if item["repository_id"] == "AIMS")
    assert aims_report["state"] == "BLOCKED"
    assert aims_report["remediation_executor"] == "Kilo"
    assert aims_report["readiness_authority"] == "deterministic_ci_security_deployment_runtime_gates"


@pytest.mark.asyncio
async def test_production_manager_blocks_auth_blocked_readiness_even_when_liveness_is_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = _green_health()
    rams = next(item for item in health["repos"] if item["repo"] == "RAMS")
    rams["status"] = "degraded"
    rams["readiness"] = {"status": "blocked"}

    async def fake_health(_settings, *, force_refresh=False):
        return health

    async def fake_evidence(_settings, *, client=None):
        return _green_evidence()

    monkeypatch.setattr(production_manager, "build_repo_health_report", fake_health)
    monkeypatch.setattr(production_manager, "_collect_all_gate_evidence", fake_evidence)
    report = await production_manager.build_production_manager_report(Settings(app_env="test"))

    assert report["state"] == "BLOCKED"
    rams_report = next(item for item in report["repositories"] if item["repository_id"] == "RAMS")
    assert rams_report["runtime_state"] == "BLOCKED"
    assert rams_report["readiness_status"] == "blocked"


@pytest.mark.asyncio
async def test_production_manager_holds_when_required_gate_evidence_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _green_evidence()
    evidence["IRS"] = {
        "configured": True,
        "state": "DEGRADED",
        "reason": "missing gate",
        "sha": "b" * 40,
        "required_workflows": {"Production verification": {"state": "DEGRADED", "status": "missing"}},
        "deployment": {"workflow": "IRS Cloudflare Pages deployment watch", "state": "GREEN", "status": "success"},
    }

    async def fake_health(_settings, *, force_refresh=False):
        return _green_health()

    async def fake_evidence(_settings, *, client=None):
        return evidence

    monkeypatch.setattr(production_manager, "build_repo_health_report", fake_health)
    monkeypatch.setattr(production_manager, "_collect_all_gate_evidence", fake_evidence)
    report = await production_manager.build_production_manager_report(Settings(app_env="test"))

    assert report["state"] == "DEGRADED"
    assert report["release_decision"] == "HOLD"
    irs = next(item for item in report["repositories"] if item["repository_id"] == "IRS")
    assert irs["runtime_state"] == "GREEN"
    assert irs["state"] == "DEGRADED"


@pytest.mark.asyncio
async def test_production_manager_holds_when_governed_repository_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = _green_health()
    health["repos"] = [item for item in health["repos"] if item["repo"] != "IRS"]

    async def fake_health(_settings, *, force_refresh=False):
        return health

    async def fake_evidence(_settings, *, client=None):
        return _green_evidence()

    monkeypatch.setattr(production_manager, "build_repo_health_report", fake_health)
    monkeypatch.setattr(production_manager, "_collect_all_gate_evidence", fake_evidence)
    report = await production_manager.build_production_manager_report(Settings(app_env="test"))

    assert report["state"] == "DEGRADED"
    assert report["release_decision"] == "HOLD"
    irs = next(item for item in report["repositories"] if item["repository_id"] == "IRS")
    assert irs["health_status"] == "missing"


@pytest.mark.asyncio
async def test_production_manager_holds_when_health_monitoring_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_health(_settings, *, force_refresh=False):
        return {
            "ok": True,
            "overall_status": "disabled",
            "generated_at": "2026-10-08T00:00:00+00:00",
            "cached": False,
            "repos": [],
        }

    async def fake_evidence(_settings, *, client=None):
        return _green_evidence()

    monkeypatch.setattr(production_manager, "build_repo_health_report", fake_health)
    monkeypatch.setattr(production_manager, "_collect_all_gate_evidence", fake_evidence)
    report = await production_manager.build_production_manager_report(Settings(app_env="test"))

    assert report["state"] == "DEGRADED"
    assert report["release_decision"] == "HOLD"
    assert report["repositories"] == []


def test_production_governance_contract_separates_execution_from_certification() -> None:
    contract = production_manager.production_governance_contract()

    assert contract["manager"] == "HIVE"
    assert contract["separation_of_duties"] == {
        "readiness_authority": "deterministic_ci_security_deployment_runtime_gates",
        "remediation_executor": "Kilo",
        "technical_escalation": "CTO",
        "human_authority": "owner",
        "rule": "The remediation executor must not certify its own repair. Repository gates and live verification remain authoritative.",
    }
    assert "security_policy_exception" in contract["owner_only_triggers"]


@pytest.mark.asyncio
async def test_github_gate_evidence_requires_exact_main_sha_and_rejects_deployment_skip() -> None:
    sha = "c" * 40

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/actions/runs"):
            runs = [
                {
                    "id": index + 1,
                    "name": name,
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                }
                for index, name in enumerate(production_manager.REQUIRED_WORKFLOWS["HIVE"])
            ]
            runs.append(
                {
                    "id": 99,
                    "name": production_manager.DEPLOYMENT_WORKFLOWS["HIVE"],
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "skipped",
                }
            )
            return httpx.Response(200, json={"workflow_runs": runs})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evidence = await production_manager._github_repo_evidence(
            client, repo_id="HIVE", branch="main"
        )

    assert evidence["sha"] == sha
    assert evidence["state"] == "DEGRADED"
    assert evidence["deployment"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_github_gate_evidence_ignores_skipped_run_when_same_sha_has_success() -> None:
    sha = "f" * 40
    deployment_name = production_manager.DEPLOYMENT_WORKFLOWS["HIVE"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/actions/runs"):
            runs = [
                {
                    "id": index + 1,
                    "name": name,
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                }
                for index, name in enumerate(production_manager.REQUIRED_WORKFLOWS["HIVE"])
            ]
            runs.extend(
                [
                    {
                        "id": 101,
                        "name": deployment_name,
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "skipped",
                    },
                    {
                        "id": 100,
                        "name": deployment_name,
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                    },
                ]
            )
            return httpx.Response(200, json={"workflow_runs": runs})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evidence = await production_manager._github_repo_evidence(
            client, repo_id="HIVE", branch="main"
        )

    assert evidence["sha"] == sha
    assert evidence["state"] == "GREEN"
    assert evidence["deployment"]["state"] == "GREEN"
    assert evidence["deployment"]["status"] == "success"
    assert evidence["deployment"]["run_id"] == 100


@pytest.mark.asyncio
async def test_github_gate_evidence_keeps_skipped_required_workflow_fail_closed() -> None:
    sha = "b" * 40
    skipped_name = production_manager.REQUIRED_WORKFLOWS["HIVE"][0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/actions/runs"):
            runs = [
                {
                    "id": 99,
                    "name": skipped_name,
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "skipped",
                },
                *[
                    {
                        "id": index + 1,
                        "name": name,
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                    }
                    for index, name in enumerate(production_manager.REQUIRED_WORKFLOWS["HIVE"])
                ],
                {
                    "id": 100,
                    "name": production_manager.DEPLOYMENT_WORKFLOWS["HIVE"],
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                },
            ]
            return httpx.Response(200, json={"workflow_runs": runs})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evidence = await production_manager._github_repo_evidence(
            client, repo_id="HIVE", branch="main"
        )

    assert evidence["state"] == "DEGRADED"
    assert evidence["required_workflows"][skipped_name]["status"] == "skipped"
    assert evidence["deployment"]["status"] == "success"


@pytest.mark.asyncio
async def test_github_gate_evidence_pages_past_skipped_run_to_find_older_success() -> None:
    sha = "a" * 40
    deployment_name = production_manager.DEPLOYMENT_WORKFLOWS["HIVE"]
    calls = {"runs": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/actions/runs"):
            calls["runs"] += 1
            if calls["runs"] == 1:
                runs = [
                    {
                        "id": index + 1,
                        "name": name,
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                    }
                    for index, name in enumerate(production_manager.REQUIRED_WORKFLOWS["HIVE"])
                ]
                runs.append(
                    {
                        "id": 99,
                        "name": deployment_name,
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "skipped",
                    }
                )
                return httpx.Response(
                    200,
                    headers={
                        "Link": (
                            '<https://api.github.com/repos/Jonathan-Harris1975/HIVE/actions/runs'
                            '?branch=main&per_page=100&page=2>; rel="next"'
                        )
                    },
                    json={"workflow_runs": runs},
                )
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 98,
                            "name": deployment_name,
                            "head_sha": sha,
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evidence = await production_manager._github_repo_evidence(
            client, repo_id="HIVE", branch="main"
        )

    assert calls["runs"] == 2
    assert evidence["state"] == "GREEN"
    assert evidence["deployment"]["status"] == "success"
    assert evidence["deployment"]["run_id"] == 98


@pytest.mark.asyncio
async def test_github_gate_evidence_blocks_failed_required_workflow() -> None:
    sha = "d" * 40
    failed_name = production_manager.REQUIRED_WORKFLOWS["HIVE"][0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/actions/runs"):
            runs = []
            for index, name in enumerate(production_manager.REQUIRED_WORKFLOWS["HIVE"]):
                runs.append(
                    {
                        "id": index + 1,
                        "name": name,
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "failure" if name == failed_name else "success",
                    }
                )
            runs.append(
                {
                    "id": 99,
                    "name": production_manager.DEPLOYMENT_WORKFLOWS["HIVE"],
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                }
            )
            return httpx.Response(200, json={"workflow_runs": runs})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evidence = await production_manager._github_repo_evidence(
            client, repo_id="HIVE", branch="main"
        )

    assert evidence["state"] == "BLOCKED"
    assert evidence["required_workflows"][failed_name]["state"] == "BLOCKED"


@pytest.mark.asyncio
async def test_github_gate_evidence_paginates_for_exact_sha() -> None:
    sha = "e" * 40
    calls = {"runs": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if request.url.path.endswith("/actions/runs"):
            calls["runs"] += 1
            if calls["runs"] == 1:
                return httpx.Response(
                    200,
                    headers={
                        "Link": (
                            '<https://api.github.com/repos/Jonathan-Harris1975/HIVE/actions/runs'
                            '?branch=main&per_page=100&page=2>; rel="next"'
                        )
                    },
                    json={
                        "workflow_runs": [
                            {
                                "id": index + 1,
                                "name": "unrelated",
                                "head_sha": "f" * 40,
                                "status": "completed",
                                "conclusion": "success",
                            }
                            for index in range(production_manager.GITHUB_RUNS_PER_PAGE)
                        ]
                    },
                )
            runs = [
                {
                    "id": index + 101,
                    "name": name,
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                }
                for index, name in enumerate(production_manager.REQUIRED_WORKFLOWS["HIVE"])
            ]
            runs.append(
                {
                    "id": 199,
                    "name": production_manager.DEPLOYMENT_WORKFLOWS["HIVE"],
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                }
            )
            return httpx.Response(200, json={"workflow_runs": runs})
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evidence = await production_manager._github_repo_evidence(
            client, repo_id="HIVE", branch="main"
        )

    assert calls["runs"] == 2
    assert evidence["state"] == "GREEN"


@pytest.mark.asyncio
async def test_github_get_retries_transient_provider_failure() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, json={"message": "temporary"})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await production_manager._github_get(client, "https://api.github.com/test")

    assert response.status_code == 200
    assert attempts["count"] == 2


@pytest.mark.asyncio
async def test_additional_workflow_failure_is_visible_without_changing_required_gate_policy():
    sha = "a" * 40
    def handler(request):
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        names = [*production_manager.REQUIRED_WORKFLOWS["Website"], production_manager.DEPLOYMENT_WORKFLOWS["Website"]]
        runs = [{"id": i + 1, "name": name, "head_sha": sha, "status": "completed", "conclusion": "success"}
                for i, name in enumerate(names)]
        runs.extend([
            {"id": 99, "name": "Ebook subsystem CI", "head_sha": sha, "status": "completed", "conclusion": "failure"},
            {"id": 98, "name": "Ebook subsystem CI", "head_sha": sha, "status": "completed", "conclusion": "success"},
            {"id": 97, "name": "Unrelated old failure", "head_sha": "b" * 40, "status": "completed", "conclusion": "failure"},
        ])
        return httpx.Response(200, json={"workflow_runs": runs})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await production_manager._github_repo_evidence(client, repo_id="Website", branch="main")
    assert result["state"] == "GREEN"
    assert result["additional_workflow_failures"] == [{"workflow": "Ebook subsystem CI", "status": "failure", "run_id": 99}]


@pytest.mark.asyncio
async def test_additional_workflow_scan_explicitly_reports_unretrieved_pages():
    sha = "c" * 40
    def handler(request):
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        names = [*production_manager.REQUIRED_WORKFLOWS["Website"],
                 *production_manager.SMOKE_ONLY_WORKFLOWS["Website"], production_manager.DEPLOYMENT_WORKFLOWS["Website"]]
        runs = [{"id": i + 1, "name": name, "head_sha": sha, "status": "completed", "conclusion": "success"}
                for i, name in enumerate(names)]
        return httpx.Response(200, json={"workflow_runs": runs},
                              headers={"Link": '<https://api.github.com/repos/test/repo/actions/runs?page=2>; rel="next"'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await production_manager._github_repo_evidence(client, repo_id="Website", branch="main")
    assert result["state"] == "GREEN"
    assert result["additional_workflow_failures"] == []
    assert result["additional_workflows_complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("repo_id", production_manager.GOVERNED_REPOSITORY_IDS)
@pytest.mark.parametrize(
    ("run_status", "conclusion", "expected_status", "expected_state", "message"),
    [
        ("completed", "success", "VERIFIED", "GREEN", "evidence is green"),
        ("in_progress", None, "IN_PROGRESS", "DEGRADED", "Verification in progress"),
        (None, None, "AWAITING_EVIDENCE", "DEGRADED", "Awaiting exact-commit evidence"),
        ("completed", "failure", "FAILED", "BLOCKED", "Failed:"),
        ("completed", "cancelled", "UNVERIFIED", "DEGRADED", "Not verified:"),
        ("completed", "skipped", "UNVERIFIED", "DEGRADED", "Not verified:"),
    ],
)
async def test_release_evidence_distinguishes_status_for_every_repository(
    repo_id, run_status, conclusion, expected_status, expected_state, message
):
    sha = "a" * 40
    names = production_manager.REQUIRED_WORKFLOWS[repo_id]
    target = names[0]
    deployment = production_manager.DEPLOYMENT_WORKFLOWS[repo_id]

    def handler(request):
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        runs = [
            {"id": index + 1, "name": name, "head_sha": sha,
             "status": "completed", "conclusion": "success"}
            for index, name in enumerate((*names[1:], deployment))
        ]
        if run_status is not None:
            runs.append({"id": 100, "name": target, "head_sha": sha,
                         "status": run_status, "conclusion": conclusion})
        # A previous commit must never certify the current one.
        runs.append({"id": 101, "name": target, "head_sha": "b" * 40,
                     "status": "completed", "conclusion": "success"})
        return httpx.Response(200, json={"workflow_runs": runs})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await production_manager._github_repo_evidence(client, repo_id=repo_id, branch="main")
    assert result["verification_status"] == expected_status
    assert result["state"] == expected_state
    assert message in result["reason"]
    assert result["deployment"]["status"] == "success"
    if expected_state != "GREEN":
        assert target in result["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "state", "verification_status", "expected_deployment_status"),
    [
        ("success", "GREEN", "VERIFIED", "success"),
        ("failed", "BLOCKED", "FAILED", "success"),
        ("pending", "DEGRADED", "IN_PROGRESS", "success"),
        ("stale-deployment", "DEGRADED", "UNVERIFIED", "skipped"),
        ("ambiguous-workflow", "DEGRADED", "AWAITING_EVIDENCE", "success"),
    ],
)
async def test_crowded_exact_head_uses_bounded_workflow_specific_evidence(
    scenario, state, verification_status, expected_deployment_status,
):
    sha = "a" * 40
    deployment = production_manager.DEPLOYMENT_WORKFLOWS["RAMS"]
    workflow_ids = dict(enumerate((*production_manager.REQUIRED_WORKFLOWS["RAMS"], deployment), 1))
    calls = {"aggregate": 0, "targeted": 0}

    def run(workflow_id, run_id, *, branch="main", head=sha, status="completed", conclusion="success"):
        return {
            "id": run_id, "workflow_id": workflow_id, "name": workflow_ids[workflow_id],
            "head_sha": head, "head_branch": branch, "status": status, "conclusion": conclusion,
        }

    def handler(request):
        path = request.url.path
        if path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": sha})
        if path.endswith("/actions/runs"):
            calls["aggregate"] += 1
            return httpx.Response(
                200,
                headers={"Link": '<https://api.github.com/repositories/42/actions/runs?page=2>; rel="next"'},
                json={
                    "total_count": 2500,
                    "workflow_runs": [
                        {"id": 8001, "name": "Auxiliary diagnostics", "head_sha": sha,
                         "status": "completed", "conclusion": "failure"},
                        # A global sample cannot override the result from the exact workflow ID.
                        run(1, 9000),
                    ],
                },
            )
        if path.endswith("/actions/workflows"):
            definitions = [
                {"id": workflow_id, "name": name, "state": "active"}
                for workflow_id, name in workflow_ids.items()
            ]
            if scenario == "ambiguous-workflow":
                definitions += [{"id": 99, "name": workflow_ids[1], "state": "active"}]
            return httpx.Response(200, json={"workflows": definitions})
        calls["targeted"] += 1
        assert request.url.params["branch"] == "main"
        assert request.url.params["head_sha"] == sha
        workflow_id = int(path.rsplit("/", 2)[-2])
        if workflow_ids[workflow_id] == deployment:
            return httpx.Response(200, json={"workflow_runs": [
                run(workflow_id, 1100, conclusion="skipped"),
                run(workflow_id, 1099, head="b" * 40),
                run(workflow_id, 1098, branch="untrusted-topic"),
                *([] if scenario == "stale-deployment" else [run(workflow_id, 1097)]),
            ]})
        outcome = "failure" if scenario == "failed" and workflow_id == 1 else "success"
        rows = [
            run(workflow_id, 799, status="in_progress", conclusion=None)
        ] if scenario == "pending" and workflow_id == 1 else []
        return httpx.Response(200, json={"workflow_runs": [
            *rows, run(workflow_id, workflow_id + 700, conclusion=outcome),
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await production_manager._github_repo_evidence(
            client, repo_id="RAMS", branch="main",
        )

    assert calls == {"aggregate": 1, "targeted": 4 if scenario == "ambiguous-workflow" else 5}
    assert result["state"] == state
    assert result["verification_status"] == verification_status
    assert result["deployment"]["status"] == expected_deployment_status
    assert result["deployment"]["run_id"] == (1100 if scenario == "stale-deployment" else 1097)
    assert result["additional_workflows_complete"] is False
    assert result["additional_workflow_failures"] == [
        {"workflow": "Auxiliary diagnostics", "status": "failure", "run_id": 8001},
    ]

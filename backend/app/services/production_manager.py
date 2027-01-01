from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.services import sage_github_read
from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES, GOVERNED_REPOSITORY_IDS
from app.services.repo_health import build_repo_health_report

PRODUCTION_MANAGER = "HIVE"
READINESS_AUTHORITY = "deterministic_ci_security_deployment_runtime_gates"
REMEDIATION_EXECUTOR = "Kilo"
TECHNICAL_ESCALATION = "CTO"
HUMAN_AUTHORITY = "owner"

OWNER_ONLY_TRIGGERS: tuple[str, ...] = (
    "secrets_or_credentials",
    "irreversible_production_action",
    "security_policy_exception",
    "legal_or_commercial_decision",
    "destructive_data_operation",
)

REQUIRED_WORKFLOWS: dict[str, tuple[str, ...]] = {
    "HIVE": ("CI", "Security and repository quality", "CodeQL", "Item 6 hardening"),
    "HIVE-UI": ("HIVE-UI CI", "Security and repository quality", "CodeQL", "Item 6 hardening"),
    "AIMS": ("AIMS CI", "Security and repository quality", "CodeQL", "Item 6 hardening"),
    "AIMS-UI": ("Validate AIMS UI", "Security and repository quality", "CodeQL", "Item 6 hardening"),
    "RAMS": ("CI", "Security and repository quality", "CodeQL", "Item 6 hardening"),
    "MAST": ("MAST CI", "Security and repository quality", "CodeQL"),
    "IRS": ("Production verification", "Security and repository quality", "CodeQL", "Item 6 hardening"),
    "Website": ("Production readiness", "Security and repository quality", "CodeQL", "Item 6 hardening"),
}

SMOKE_ONLY_WORKFLOWS: dict[str, tuple[str, ...]] = {
    "HIVE": (),
    "HIVE-UI": (),
    "AIMS": (),
    "AIMS-UI": (),
    "RAMS": (),
    "MAST": (),
    "IRS": (),
    "Website": (),
}

GITHUB_API_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
GITHUB_CLIENT_LIMITS = httpx.Limits(max_connections=16, max_keepalive_connections=8)
GITHUB_RUNS_PER_PAGE = 100
GITHUB_RUNS_MAX_PAGES = 10
GITHUB_RETRY_ATTEMPTS = 3
GITHUB_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
GITHUB_EVIDENCE_BUDGET_SECONDS = 40.0

DEPLOYMENT_WORKFLOWS: dict[str, str] = {
    "HIVE": "Koyeb production deployment watch",
    "HIVE-UI": "HIVE-UI deployed integration",
    "AIMS": "Koyeb production deployment watch",
    "AIMS-UI": "AIMS-UI deployed integration",
    "RAMS": "Koyeb production deployment watch",
    "MAST": "Koyeb production deployment watch",
    "IRS": "IRS Cloudflare Pages deployment watch",
    "Website": "Website deployed integration",
}

if set(REQUIRED_WORKFLOWS) != set(GOVERNED_REPOSITORY_IDS):
    raise RuntimeError("Production workflow catalogue must cover every governed repository exactly once.")
if set(SMOKE_ONLY_WORKFLOWS) != set(GOVERNED_REPOSITORY_IDS):
    raise RuntimeError("Smoke-only workflow catalogue must cover every governed repository exactly once.")
if set(DEPLOYMENT_WORKFLOWS) != set(GOVERNED_REPOSITORY_IDS):
    raise RuntimeError("Deployment workflow catalogue must cover every governed repository exactly once.")

_GREEN_HEALTH = {"healthy", "ready", "standby", "maintenance"}
_DEGRADED_HEALTH = {"degraded", "starting", "not_configured", "partial", "missing", "unknown"}
_BLOCKED_HEALTH = {
    "down",
    "blocked",
    "unavailable",
    "failed",
    "failure",
    "error",
    "not_ready",
    "forbidden",
    "unauthorized",
}


def _production_state(status: object) -> str:
    value = str(status or "").strip().lower()
    if value in _GREEN_HEALTH:
        return "GREEN"
    if value in _BLOCKED_HEALTH:
        return "BLOCKED"
    if value in _DEGRADED_HEALTH:
        return "DEGRADED"
    return "DEGRADED"


def _combine_states(*states: str) -> str:
    if "BLOCKED" in states:
        return "BLOCKED"
    if "DEGRADED" in states:
        return "DEGRADED"
    return "GREEN"


def _repo_contract(repo_id: str) -> dict[str, Any]:
    return {
        "repository_id": repo_id,
        "github_repository": DEFAULT_GITHUB_SOURCES[repo_id],
        "ecosystem_manager": PRODUCTION_MANAGER,
        "readiness_authority": READINESS_AUTHORITY,
        "remediation_executor": REMEDIATION_EXECUTOR,
        "technical_escalation": TECHNICAL_ESCALATION,
        "human_authority": HUMAN_AUTHORITY,
        "required_workflows": list(REQUIRED_WORKFLOWS[repo_id]),
        "smoke_only_workflows": list(SMOKE_ONLY_WORKFLOWS[repo_id]),
        "deployment_workflow": DEPLOYMENT_WORKFLOWS[repo_id],
        "autonomous_actions": [
            "observe",
            "validate",
            "gate",
            "report",
            "bounded_repair_pr",
            "deployment_verification",
        ],
        "owner_only_triggers": list(OWNER_ONLY_TRIGGERS),
    }


def production_governance_contract() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "role": "ecosystem_production_manager",
        "manager": PRODUCTION_MANAGER,
        "separation_of_duties": {
            "readiness_authority": READINESS_AUTHORITY,
            "remediation_executor": REMEDIATION_EXECUTOR,
            "technical_escalation": TECHNICAL_ESCALATION,
            "human_authority": HUMAN_AUTHORITY,
            "rule": "The remediation executor must not certify its own repair. Repository gates and live verification remain authoritative.",
        },
        "owner_only_triggers": list(OWNER_ONLY_TRIGGERS),
        "repositories": [_repo_contract(repo_id) for repo_id in GOVERNED_REPOSITORY_IDS],
    }


def _run_state(run: dict[str, Any] | None) -> tuple[str, str]:
    if not run:
        return "DEGRADED", "missing"
    status = str(run.get("status") or "").lower()
    conclusion = str(run.get("conclusion") or "").lower()
    if status != "completed":
        return "DEGRADED", "pending"
    if conclusion == "success":
        return "GREEN", conclusion
    if conclusion in {"failure", "timed_out", "startup_failure", "action_required"}:
        return "BLOCKED", conclusion
    return "DEGRADED", conclusion or "unknown"


async def _github_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str | int] | None = None,
) -> httpx.Response:
    """Read GitHub with bounded retries for transient provider failures."""

    for attempt in range(1, GITHUB_RETRY_ATTEMPTS + 1):
        try:
            response = await client.get(url, params=params)
        except httpx.TransportError:
            if attempt >= GITHUB_RETRY_ATTEMPTS:
                raise
            await asyncio.sleep(0.5 * (2 ** (attempt - 1)))
            continue

        response_text = response.text.lower() if response.status_code == 403 else ""
        rate_limited = response.status_code == 403 and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or bool(response.headers.get("retry-after"))
            or "rate limit" in response_text
            or "abuse detection" in response_text
        )
        if response.status_code not in GITHUB_RETRYABLE_STATUSES and not rate_limited:
            return response
        if attempt >= GITHUB_RETRY_ATTEMPTS:
            return response

        delay = 0.5 * (2 ** (attempt - 1))
        retry_after = response.headers.get("retry-after", "").strip()
        if retry_after.isdigit():
            delay = min(max(float(retry_after), 0.5), 5.0)
        await asyncio.sleep(delay)

    raise RuntimeError("GitHub retry loop exited unexpectedly")


async def _github_targeted_release_runs(
    client: httpx.AsyncClient,
    *,
    encoded_repo: str,
    branch: str,
    sha: str,
    gate_names: tuple[str, ...],
    deployment_name: str,
) -> list[dict[str, Any]] | None:
    """Resolve the latest exact-head release gates without crawling auxiliary runs."""

    actions_url = f"https://api.github.com/repos/{encoded_repo}/actions"
    definitions = await _github_get(
        client, f"{actions_url}/workflows", params={"per_page": GITHUB_RUNS_PER_PAGE}
    )
    if definitions.status_code != 200 or definitions.links.get("next"):
        return None
    payload = definitions.json()
    workflows = payload.get("workflows") if isinstance(payload, dict) else None
    if not isinstance(workflows, list):
        return None

    async def fetch(name: str) -> list[dict[str, Any]] | None:
        matching = [
            workflow for workflow in workflows
            if isinstance(workflow, dict) and workflow.get("name") == name
        ]
        if len(matching) != 1 or matching[0].get("state") != "active":
            return []
        workflow_id = matching[0].get("id")
        if type(workflow_id) is not int or workflow_id <= 0:
            return None
        next_url = f"{actions_url}/workflows/{workflow_id}/runs"
        params: dict[str, str | int] | None = {
            "branch": branch,
            "head_sha": sha,
            "per_page": GITHUB_RUNS_PER_PAGE,
        }
        skipped_run: dict[str, Any] | None = None
        for _page in range(GITHUB_RUNS_MAX_PAGES):
            response = await _github_get(client, next_url, params=params)
            if response.status_code != 200:
                return None
            payload = response.json()
            runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
            if not isinstance(runs, list):
                return None
            for run in runs:
                if not isinstance(run, dict) or (
                    run.get("name") != name
                    or run.get("workflow_id") != workflow_id
                    or run.get("head_sha") != sha
                    or run.get("head_branch") != branch
                ):
                    continue
                if name == deployment_name and (
                    str(run.get("status") or "").lower() == "completed"
                    and str(run.get("conclusion") or "").lower() == "skipped"
                ):
                    if skipped_run is None:
                        skipped_run = run
                    continue
                return [run]
            next_link = response.links.get("next", {}).get("url")
            if not next_link:
                break
            # Preserve the exact filter and bound ourselves rather than following arbitrary URLs.
            params = {
                "branch": branch,
                "head_sha": sha,
                "per_page": GITHUB_RUNS_PER_PAGE,
                "page": _page + 2,
            }
        return [skipped_run] if skipped_run else []

    retrieved = await asyncio.gather(*(fetch(name) for name in gate_names))
    if any(results is None for results in retrieved):
        return None
    return [run for results in retrieved if results is not None for run in results]


async def _github_repo_evidence(
    client: httpx.AsyncClient,
    *,
    repo_id: str,
    branch: str,
    revision: str | None = None,
) -> dict[str, Any]:
    source = DEFAULT_GITHUB_SOURCES[repo_id]
    encoded_repo = quote(source, safe="/")
    commit_response = await _github_get(
        client,
        f"https://api.github.com/repos/{encoded_repo}/commits/{quote(revision or branch, safe='')}",
    )
    if commit_response.status_code != 200:
        return {
            "configured": True,
            "state": "DEGRADED",
            "reason": f"GitHub main-branch lookup returned HTTP {commit_response.status_code}.",
            "sha": None,
            "required_workflows": {},
            "verification_status": "UNAVAILABLE",
            "deployment": {"workflow": DEPLOYMENT_WORKFLOWS[repo_id], "status": "unavailable"},
        }
    raw_commit = commit_response.json()
    sha = str(raw_commit.get("sha") or "").strip()
    if len(sha) != 40 or (revision is not None and sha != revision):
        return {
            "configured": True,
            "state": "DEGRADED",
            "reason": "GitHub main-branch lookup did not return a full commit SHA.",
            "sha": None,
            "required_workflows": {},
            "verification_status": "UNAVAILABLE",
            "deployment": {"workflow": DEPLOYMENT_WORKFLOWS[repo_id], "status": "unavailable"},
        }

    deployment_name = DEPLOYMENT_WORKFLOWS[repo_id]
    gate_names = (*REQUIRED_WORKFLOWS[repo_id], deployment_name)
    runs: list[dict[str, Any]] = []
    exhausted = False
    release_evidence_found = False
    additional_workflows_complete = False
    next_url = f"https://api.github.com/repos/{encoded_repo}/actions/runs"
    next_params: dict[str, str | int] | None = {
        "branch": branch,
        "head_sha": sha,
        "per_page": GITHUB_RUNS_PER_PAGE,
    }
    for _page in range(1, GITHUB_RUNS_MAX_PAGES + 1):
        runs_response = await _github_get(client, next_url, params=next_params)
        if runs_response.status_code != 200:
            return {
                "configured": True,
                "state": "DEGRADED",
                "reason": f"GitHub workflow evidence returned HTTP {runs_response.status_code}.",
                "sha": sha,
                "required_workflows": {},
                "verification_status": "UNAVAILABLE",
                "deployment": {"workflow": DEPLOYMENT_WORKFLOWS[repo_id], "status": "unavailable"},
            }

        raw_runs = runs_response.json()
        chunk = raw_runs.get("workflow_runs") if isinstance(raw_runs, dict) else None
        if not isinstance(chunk, list):
            chunk = []
        runs.extend(run for run in chunk if isinstance(run, dict))

        matched_names = {
            str(run.get("name") or "")
            for run in runs
            if str(run.get("head_sha") or "") == sha
        }
        deployment_has_non_skipped_run = any(
            str(run.get("name") or "") == DEPLOYMENT_WORKFLOWS[repo_id]
            and str(run.get("head_sha") or "") == sha
            and not (
                str(run.get("status") or "").lower() == "completed"
                and str(run.get("conclusion") or "").lower() == "skipped"
            )
            for run in runs
        )
        release_evidence_found = (
            set(REQUIRED_WORKFLOWS[repo_id]).issubset(matched_names)
            and deployment_has_non_skipped_run
        )
        if release_evidence_found and set(SMOKE_ONLY_WORKFLOWS[repo_id]).issubset(matched_names):
            additional_workflows_complete = not bool(runs_response.links.get("next", {}).get("url"))
            exhausted = True
            break
        next_link = runs_response.links.get("next", {}).get("url")
        if not next_link:
            additional_workflows_complete = True
            exhausted = True
            break
        total_count = raw_runs.get("total_count") if isinstance(raw_runs, dict) else None
        if type(total_count) is int and total_count > GITHUB_RUNS_PER_PAGE * GITHUB_RUNS_MAX_PAGES:
            break
        next_url = str(next_link)
        next_params = None

    # Do not let unrelated repair/diagnostic runs bury required exact-head gates.
    # Missing smoke-only evidence still cannot degrade a complete release gate.
    if not exhausted and not release_evidence_found:
        targeted_runs = await _github_targeted_release_runs(
            client,
            encoded_repo=encoded_repo,
            branch=branch,
            sha=sha,
            gate_names=gate_names,
            deployment_name=deployment_name,
        )
        if targeted_runs is None:
            return {
                "configured": True,
                "state": "DEGRADED",
                "reason": "GitHub workflow evidence exceeded the safe pagination window; targeted evidence was unavailable.",
                "sha": sha,
                "required_workflows": {},
                "verification_status": "UNAVAILABLE",
                "deployment": {"workflow": deployment_name, "status": "unavailable"},
            }
        runs = targeted_runs + [run for run in runs if run.get("name") not in gate_names]

    def latest(name: str, *, allow_skipped_fallback: bool = False) -> dict[str, Any] | None:
        matching = [
            run
            for run in runs
            if str(run.get("name") or "") == name
            and str(run.get("head_sha") or "") == sha
        ]
        if allow_skipped_fallback:
            return next(
                (
                    run
                    for run in matching
                    if not (
                        str(run.get("status") or "").lower() == "completed"
                        and str(run.get("conclusion") or "").lower() == "skipped"
                    )
                ),
                matching[0] if matching else None,
            )
        return matching[0] if matching else None

    workflow_evidence: dict[str, Any] = {}
    gate_states: list[str] = []
    for name in REQUIRED_WORKFLOWS[repo_id]:
        run = latest(name)
        state, status = _run_state(run)
        gate_states.append(state)
        workflow_evidence[name] = {
            "state": state,
            "status": status,
            "run_id": run.get("id") if run else None,
        }

    deployment_run = latest(deployment_name, allow_skipped_fallback=True)
    deployment_state, deployment_status = _run_state(deployment_run)
    gate_states.append(deployment_state)

    state = _combine_states(*gate_states) if gate_states else "DEGRADED"
    smoke_only_evidence: dict[str, Any] = {}
    for name in SMOKE_ONLY_WORKFLOWS[repo_id]:
        run = latest(name)
        if run is None:
            status = "unknown"
        elif str(run.get("status") or "").lower() == "completed":
            status = str(run.get("conclusion") or "unknown").lower()
        else:
            status = str(run.get("status") or "unknown").lower()
        smoke_only_evidence[name] = {
            "status": status,
            "run_id": run.get("id") if run else None,
        }

    classified = set(REQUIRED_WORKFLOWS[repo_id]) | set(SMOKE_ONLY_WORKFLOWS[repo_id]) | {deployment_name}
    other_names = dict.fromkeys(
        str(run.get("name") or "") for run in runs
        if str(run.get("head_sha") or "") == sha and run.get("name")
    )
    additional_failures = []
    for name in other_names:
        if name in classified:
            continue
        run = latest(name)
        if _run_state(run)[0] == "BLOCKED" and run:
            additional_failures.append({
                "workflow": name,
                "status": run.get("conclusion"),
                "run_id": run.get("id"),
            })

    # Presentation is independent of the fail-closed release state. Report the
    # actual observed result for each gate, rather than implying that missing
    # or running checks are failures (especially during weekend maintenance).
    all_gates = {
        **workflow_evidence,
        deployment_name: {"state": deployment_state, "status": deployment_status},
    }
    failed = [f"{name} ({gate['status']})" for name, gate in all_gates.items() if gate["state"] == "BLOCKED"]
    pending = [name for name, gate in all_gates.items() if gate["status"] == "pending"]
    missing = [name for name, gate in all_gates.items() if gate["status"] == "missing"]
    other = [
        f"{name} ({gate['status']})"
        for name, gate in all_gates.items()
        if gate["state"] == "DEGRADED" and gate["status"] not in {"pending", "missing"}
    ]
    if failed:
        verification_status = "FAILED"
    elif pending:
        verification_status = "IN_PROGRESS"
    elif missing:
        verification_status = "AWAITING_EVIDENCE"
    elif other:
        verification_status = "UNVERIFIED"
    else:
        verification_status = "VERIFIED"
    reasons = []
    if failed:
        reasons.append("Failed: " + ", ".join(failed))
    if pending:
        reasons.append("Verification in progress: " + ", ".join(pending))
    if missing:
        reasons.append("Awaiting exact-commit evidence: " + ", ".join(missing))
    if other:
        reasons.append("Not verified: " + ", ".join(other))

    return {
        "configured": True,
        "state": state,
        "verification_status": verification_status,
        "reason": "; ".join(reasons) + "." if reasons else "Required exact-SHA GitHub and deployment evidence is green.",
        "sha": sha,
        "required_workflows": workflow_evidence,
        "smoke_only_workflows": smoke_only_evidence,
        "additional_workflow_failures": additional_failures,
        "additional_workflows_complete": additional_workflows_complete,
        "deployment": {
            "workflow": deployment_name,
            "state": deployment_state,
            "status": deployment_status,
            "run_id": deployment_run.get("id") if deployment_run else None,
        },
    }

async def _collect_all_gate_evidence(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, dict[str, Any]]:
    token = sage_github_read.token(settings)
    if not sage_github_read.configured(settings):
        return {
            repo_id: {
                "configured": False,
                "state": "DEGRADED",
                "reason": "GITHUB_TOKEN is not configured; HIVE cannot certify repository gate evidence.",
                "sha": None,
                "required_workflows": {},
                "verification_status": "UNAVAILABLE",
                "deployment": {"workflow": DEPLOYMENT_WORKFLOWS[repo_id], "status": "unavailable"},
            }
            for repo_id in GOVERNED_REPOSITORY_IDS
        }

    owns_client = client is None
    active_client = client or httpx.AsyncClient(
        timeout=GITHUB_API_TIMEOUT,
        limits=GITHUB_CLIENT_LIMITS,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"HIVE/{settings.app_version} production-manager",
        },
        **sage_github_read.options(settings),
    )
    branch = settings.repository_github_branch.strip() or "main"
    try:
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    *[
                        _github_repo_evidence(sage_github_read.wrap_async(settings, active_client), repo_id=repo_id, branch=branch)
                        for repo_id in GOVERNED_REPOSITORY_IDS
                    ],
                    return_exceptions=True,
                ),
                timeout=GITHUB_EVIDENCE_BUDGET_SECONDS,
            )
        except TimeoutError:
            return {
                repo_id: {
                    "configured": True,
                    "state": "DEGRADED",
                    "reason": "GitHub evidence collection exceeded the bounded production-manager deadline.",
                    "sha": None,
                    "required_workflows": {},
                    "verification_status": "UNAVAILABLE",
                    "deployment": {"workflow": DEPLOYMENT_WORKFLOWS[repo_id], "status": "unavailable"},
                }
                for repo_id in GOVERNED_REPOSITORY_IDS
            }
    finally:
        if owns_client:
            await active_client.aclose()

    evidence: dict[str, dict[str, Any]] = {}
    for repo_id, result in zip(GOVERNED_REPOSITORY_IDS, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            evidence[repo_id] = {
                "configured": True,
                "state": "DEGRADED",
                "reason": f"GitHub evidence probe failed: {result.__class__.__name__}.",
                "sha": None,
                "required_workflows": {},
                "verification_status": "UNAVAILABLE",
                "deployment": {"workflow": DEPLOYMENT_WORKFLOWS[repo_id], "status": "unavailable"},
            }
        else:
            evidence[repo_id] = result
    return evidence


async def build_production_manager_report(
    settings: Settings,
    *,
    force_refresh: bool = False,
    github_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    health, gate_evidence = await asyncio.gather(
        build_repo_health_report(settings, force_refresh=force_refresh),
        _collect_all_gate_evidence(settings, client=github_client),
    )
    generated_at = datetime.now(UTC).isoformat()

    if health.get("overall_status") == "disabled":
        return {
            "ok": True,
            "role": "ecosystem_production_manager",
            "manager": PRODUCTION_MANAGER,
            "generated_at": generated_at,
            "state": "DEGRADED",
            "release_decision": "HOLD",
            "human_action_required": False,
            "reason": "Repository health monitoring is disabled, so HIVE cannot certify ecosystem production state.",
            "governance": production_governance_contract(),
            "repositories": [],
            "health": health,
        }

    health_by_repo = {
        str(item.get("repo")): item
        for item in health.get("repos", [])
        if isinstance(item, dict) and item.get("repo")
    }

    repositories: list[dict[str, Any]] = []
    for repo_id in GOVERNED_REPOSITORY_IDS:
        item = health_by_repo.get(repo_id)
        if item is None:
            health_status = "missing"
            runtime_state = "DEGRADED"
            detail = "Repository is governed but missing from the current health snapshot."
            readiness_status = "missing"
        else:
            health_status = str(item.get("status") or "unknown")
            raw_readiness = item.get("readiness")
            readiness: dict[str, Any] = raw_readiness if isinstance(raw_readiness, dict) else {}
            readiness_status = str(readiness.get("status") or "").strip().lower()
            runtime_state = _combine_states(
                _production_state(health_status),
                _production_state(readiness_status) if readiness_status else "GREEN",
            )
            detail = str(item.get("detail") or "")

        evidence = gate_evidence[repo_id]
        state = _combine_states(runtime_state, evidence.get("state") or "DEGRADED")
        repositories.append(
            {
                **_repo_contract(repo_id),
                "state": state,
                "runtime_state": runtime_state,
                "health_status": health_status,
                "readiness_status": readiness_status,
                "detail": detail,
                "gate_evidence": evidence,
                "readiness": (item or {}).get("readiness"),
            }
        )

    if any(item["state"] == "BLOCKED" for item in repositories):
        state = "BLOCKED"
        release_decision = "BLOCK"
    elif any(item["state"] == "DEGRADED" for item in repositories):
        state = "DEGRADED"
        release_decision = "HOLD"
    else:
        state = "GREEN"
        release_decision = "ALLOW"

    return {
        "ok": True,
        "role": "ecosystem_production_manager",
        "manager": PRODUCTION_MANAGER,
        "generated_at": generated_at,
        "state": state,
        "release_decision": release_decision,
        "human_action_required": False,
        "reason": (
            "All governed repositories satisfy current runtime, CI/security and exact-SHA deployment checks."
            if state == "GREEN"
            else "One or more governed repositories require remediation or verification before an ecosystem release."
        ),
        "summary": {
            "total": len(repositories),
            "green": sum(1 for item in repositories if item["state"] == "GREEN"),
            "degraded": sum(1 for item in repositories if item["state"] == "DEGRADED"),
            "blocked": sum(1 for item in repositories if item["state"] == "BLOCKED"),
        },
        "governance": production_governance_contract(),
        "repositories": repositories,
        "health": {
            "generated_at": health.get("generated_at"),
            "cached": health.get("cached"),
            "overall_status": health.get("overall_status"),
        },
    }

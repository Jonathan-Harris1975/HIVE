from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.core.security import require_admin
from app.services.github_approvals import (
    decide_high_risk_pull_request,
    list_high_risk_pull_requests,
    list_high_risk_review_audit,
    get_high_risk_review_detail,
)

router = APIRouter(tags=["github-risk-approvals"], dependencies=[Depends(require_admin)])


class GitHubRiskDecisionRequest(BaseModel):
    repository: str = Field(..., min_length=3, max_length=200)
    number: int = Field(..., ge=1)
    expected_head_sha: str = Field(..., min_length=40, max_length=40)
    decision: str = Field(..., pattern=r"^(approve|request_changes)$")
    note: str = Field(..., min_length=1, max_length=1000)
    idempotency_key: str = Field(..., min_length=16, max_length=80)
    review_snapshot_id: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    expected_base_sha: str = Field(..., pattern=r"^[0-9a-f]{40}$")
    expected_policy_version: str = Field(..., pattern=r"^[0-9a-f]{64}$")


@router.get("/github-approvals/detail")
async def github_approval_detail(repository: str = Query(..., min_length=3, max_length=200),
                                 number: int = Query(..., ge=1), settings: Settings = Depends(get_settings)) -> dict[str, object]:
    return await get_high_risk_review_detail(settings, repository=repository, number=number)


@router.get("/github-approvals")
async def github_approval_queue(
    include_read_only: bool = Query(False),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Return a freshly fetched queue of explicitly labelled high-risk PRs."""
    return await list_high_risk_pull_requests(settings, include_read_only=include_read_only)


@router.get("/github-approvals/audit")
async def github_approval_audit(
    limit: int = Query(100, ge=1, le=500),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    return await list_high_risk_review_audit(settings, limit=limit)


@router.post("/github-approvals/decision")
async def github_approval_decision(
    request: Request,
    payload: GitHubRiskDecisionRequest,
    x_hive_github_owner_token: str = Header("", alias="X-Hive-GitHub-Owner-Token", max_length=4096),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Revalidate the exact PR head and submit a GitHub owner review."""
    return await decide_high_risk_pull_request(
        settings=settings,
        owner_token=x_hive_github_owner_token,
        repository=payload.repository,
        number=payload.number,
        expected_head_sha=payload.expected_head_sha,
        decision=payload.decision,
        note=payload.note,
        idempotency_key=payload.idempotency_key,
        request_id=str(getattr(request.state, "request_id", "unavailable")),
        review_snapshot_id=payload.review_snapshot_id,
        expected_base_sha=payload.expected_base_sha,
        expected_policy_version=payload.expected_policy_version,
    )

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException

from app.services import github_approvals as approvals
from app.services.github_approval_evidence import decision_projection
from test_github_risk_approvals import BASE, HEAD, POLICY, _decision_args, _mock_approval_dependencies


@pytest.mark.asyncio
async def test_detail_persists_expiring_snapshot_and_decision_rechecks_policy(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    detail = (await approvals.get_high_risk_review_detail(args["settings"], repository=args["repository"], number=42))["detail"]
    assert detail["risk"]["status"] == "current"
    assert detail["changed_paths"][0]["path"] == "backend/app/example.py"
    assert store.items["github-pr-review-snapshot:" + detail["snapshot_id"]]["metadata"] == detail
    args["review_snapshot_id"] = detail["snapshot_id"]
    client.pr["base"]["sha"] = "d" * 40
    with pytest.raises(HTTPException) as caught:
        await approvals.decide_high_risk_pull_request(**args)
    assert caught.value.status_code == 409
    assert not client.posted


@pytest.mark.asyncio
async def test_expired_or_forged_snapshot_fails_before_github_submission(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    detail = (await approvals.get_high_risk_review_detail(args["settings"], repository=args["repository"], number=42))["detail"]
    args["review_snapshot_id"] = detail["snapshot_id"]
    store.items["github-pr-review-snapshot:" + detail["snapshot_id"]]["metadata"]["snapshot_expires_at"] = "2020-01-01T00:00:00Z"
    with pytest.raises(HTTPException) as caught:
        await approvals.decide_high_risk_pull_request(**args)
    assert caught.value.status_code == 409
    assert not client.posted
    args["review_snapshot_id"] = "f" * 64
    with pytest.raises(HTTPException):
        await approvals.decide_high_risk_pull_request(**args)
    assert not client.posted


@pytest.mark.asyncio
async def test_github_acceptance_then_lost_response_reconciles_without_resubmitting(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    original = client.post
    async def lose_response(url, **kwargs):
        await original(url, **kwargs)
        raise httpx.ReadTimeout("response lost")
    client.post = lose_response
    with pytest.raises(HTTPException) as caught:
        await approvals.decide_high_risk_pull_request(**args)
    assert caught.value.status_code == 502
    result = await approvals.decide_high_risk_pull_request(**args)
    assert result["replayed"] is True
    assert result["review_id"] == 987
    assert len(client.posted) == 1
    assert store.items[result["audit_id"]]["metadata"]["state"] == "submitted"


@pytest.mark.asyncio
async def test_accepted_review_with_failed_durable_receipt_write_recovers_after_restart(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    insert = store.insert_metadata_if_absent
    upsert = store.upsert_metadata
    fail_receipt = True
    # Storage serialises values. A reference-sharing fake would mutate the
    # persisted claim before the deliberately failed final write.
    store.insert_metadata_if_absent = lambda **payload: insert(**copy.deepcopy(payload))
    def write(**payload):
        nonlocal fail_receipt
        if fail_receipt and payload["source_type"] == "github_pr_risk_approval" and payload["metadata"]["state"] == "submitted":
            fail_receipt = False
            return {"ok": False}
        return upsert(**copy.deepcopy(payload))
    store.upsert_metadata = write
    with pytest.raises(HTTPException) as caught:
        await approvals.decide_high_risk_pull_request(**args)
    assert caught.value.status_code == 503
    audit_id = "github-pr-review:" + args["idempotency_key"]
    assert store.items[audit_id]["metadata"]["state"] == "submitting"
    assert "review_id" not in store.items[audit_id]["metadata"]
    durable_items = copy.deepcopy(store.items)
    store.items.clear()
    store.items.update(durable_items)
    result = await approvals.decide_high_risk_pull_request(**args)
    assert result["replayed"] is True
    assert result["review_id"] == 987
    assert len(client.posted) == 1
    assert store.items[audit_id]["metadata"]["state"] == "submitted"


@pytest.mark.asyncio
async def test_conflicting_authoritative_receipts_leave_uncertain_claim_fenced(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    original = client.post
    async def lose_response(url, **kwargs):
        await original(url, **kwargs)
        raise httpx.ReadTimeout("response lost")
    client.post = lose_response
    with pytest.raises(HTTPException):
        await approvals.decide_high_risk_pull_request(**args)
    client.receipts.append({**client.receipts[0], "id": 988})
    with pytest.raises(HTTPException) as caught:
        await approvals.decide_high_risk_pull_request(**args)
    assert caught.value.status_code == 409
    assert len(client.posted) == 1
    assert store.items["github-pr-review:" + args["idempotency_key"]]["metadata"]["state"] == "submitting"


@pytest.mark.asyncio
async def test_replay_returns_historical_receipt_but_not_current_approval_after_head_moves(monkeypatch):
    _, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    first = await approvals.decide_high_risk_pull_request(**args)
    client.pr["head"]["sha"] = "e" * 40
    replay = await approvals.decide_high_risk_pull_request(**args)
    assert replay["review_id"] == first["review_id"]
    assert replay["outcome"]["decision"]["state"] == "superseded"
    assert replay["outcome"]["decision"]["currently_valid"] is False
    assert len(client.posted) == 1


def test_projection_keeps_decision_merge_and_deployment_separate():
    now = datetime(2026, 12, 13, tzinfo=UTC)
    metadata = {"state": "submitted", "github_review_verified": True, "decision": "approve", "review_id": 99,
        "head_sha": HEAD, "base_sha": BASE, "policy_version": POLICY,
        "submitted_at": (now - timedelta(days=1)).isoformat()}
    pr = {"head": {"sha": HEAD}, "state": "closed", "merged": True,
          "merge_commit_sha": "e" * 40, "merged_at": now.isoformat()}
    receipt = {"id": 99, "decision_kind": "review", "state": "APPROVED"}
    result = decision_projection(metadata, pr, now=now, policy_version=POLICY, latest_owner_decision=receipt,
                                 owner_decision_at_merge=receipt, policy_verified_at_merge=True)
    assert result["decision"]["state"] == "approved"
    assert result["decision"]["verified_at_merge"] is True
    assert result["merge"]["sha"] == "e" * 40
    assert result["deployment"]["state"] == "awaiting_evidence"
    assert decision_projection(metadata, pr, now=now, policy_version=POLICY, latest_owner_decision=receipt,
        owner_decision_at_merge=receipt)["decision"]["verified_at_merge"] is False
    expired = decision_projection(metadata, pr, now=now + timedelta(days=8), policy_version=POLICY,
        latest_owner_decision=receipt, owner_decision_at_merge=receipt, policy_verified_at_merge=True)
    assert expired["decision"]["state"] == "expired"
    assert expired["decision"]["verified_at_merge"] is True
    dismissed = {**receipt, "state": "DISMISSED"}
    assert decision_projection(metadata, pr, now=now, policy_version=POLICY, latest_owner_decision=dismissed)["decision"]["currently_valid"] is False
    assert decision_projection(metadata, pr, now=now + timedelta(days=8), policy_version=POLICY, latest_owner_decision=receipt)["decision"]["state"] == "expired"
    closed = copy.deepcopy(pr)
    closed["merged"] = False
    assert decision_projection(metadata, closed, now=now)["merge"]["state"] == "closed_without_merge"


@pytest.mark.asyncio
async def test_receipt_collects_squash_merge_revision_and_preserves_failed_deployment(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    first = await approvals.decide_high_risk_pull_request(**args)
    client.pr.update(merged=True, state="closed", merge_commit_sha="e" * 40, merged_at=datetime.now(UTC).isoformat())
    revisions = []
    async def release(_client, *, repo_id, branch, revision):
        revisions.append(revision)
        return {"sha": revision, "verification_status": "FAILED", "reason": "Failed deployment",
                "deployment": {"status": "failure", "run_id": 123, "workflow": "Koyeb production deployment watch"}}
    monkeypatch.setattr(approvals, "_github_repo_evidence", release)
    result = await approvals.decide_high_risk_pull_request(**args)
    assert revisions == ["e" * 40]
    assert result["outcome"]["merge"]["state"] == "merged"
    assert result["outcome"]["deployment"]["state"] == "failed"
    assert store.items[first["audit_id"]]["metadata"]["head_sha"] == HEAD
    assert any(key.startswith("github-pr-review-observation:") for key in store.items)


@pytest.mark.asyncio
async def test_merge_validity_requires_successful_exact_policy_before_merge(monkeypatch):
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    first = await approvals.decide_high_risk_pull_request(**args)
    now = datetime.now(UTC)
    submitted = (now - timedelta(minutes=3)).isoformat()
    store.items[first["audit_id"]]["metadata"]["submitted_at"] = submitted
    client.receipts[0]["submitted_at"] = submitted
    client.pr.update(merged=True, state="closed", merge_commit_sha="e" * 40,
        merged_at=(now - timedelta(minutes=1)).isoformat())
    original = client.get
    conclusion = "failure"
    completed = (now - timedelta(minutes=2)).isoformat()
    async def read(url, **kwargs):
        response = await original(url, **kwargs)
        if "/check-runs?" in url:
            check = response.json()["check_runs"][-1]
            check.update(conclusion=conclusion, completed_at=completed)
        return response
    async def release(*_args, **_kwargs):
        return {"verification_status": "UNKNOWN", "deployment": {}}
    client.get = read
    monkeypatch.setattr(approvals, "_github_repo_evidence", release)
    result = await approvals.decide_high_risk_pull_request(**args)
    assert result["outcome"]["decision"]["verified_at_merge"] is False
    conclusion = "success"
    result = await approvals.decide_high_risk_pull_request(**args)
    assert result["outcome"]["decision"]["verified_at_merge"] is True
    completed = now.isoformat()
    result = await approvals.decide_high_risk_pull_request(**args)
    assert result["outcome"]["decision"]["verified_at_merge"] is False

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, UTC
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from app.core.config import Settings
from app.services import github_approvals as approvals
from app.services.github_approval_evidence import snapshot_id

HEAD = "a" * 40
BASE = "b" * 40
POLICY = "c" * 64

def _snapshot_args(repository="Jonathan-Harris1975/HIVE"):
    return {"review_snapshot_id": snapshot_id(repository, 42, HEAD, BASE, POLICY), "expected_base_sha": BASE, "expected_policy_version": POLICY}



def _pr(*, head: str = HEAD, labels: list[str] | None = None) -> dict[str, Any]:
    return {
        "number": 42,
        "title": "Security-sensitive change",
        "html_url": "https://github.com/Jonathan-Harris1975/HIVE/pull/42",
        "state": "open",
        "updated_at": "2026-12-02T10:00:00Z",
        "user": {"login": "contributor"},
        "labels": [{"name": label} for label in (labels or ["high-risk"])],
        "head": {"sha": head, "ref": "security-change"},
        "base": {"ref": "main", "sha": BASE},
    }


def test_high_risk_queue_requires_explicit_label_and_full_current_head() -> None:
    assert approvals._is_high_risk(_pr())
    assert approvals._is_high_risk(_pr(labels=["autonomy:risk-approval-required"]))
    assert approvals._is_high_risk(_pr(labels=["risk:high"]))
    assert not approvals._is_high_risk(_pr(labels=["high priority"]))
    assert approvals._summary("Jonathan-Harris1975/HIVE", _pr()) == {
        "repository": "Jonathan-Harris1975/HIVE",
        "number": 42,
        "title": "Security-sensitive change",
        "url": "https://github.com/Jonathan-Harris1975/HIVE/pull/42",
        "state": "open",
        "head_sha": HEAD,
        "head_branch": "security-change",
        "base_branch": "main",
        "author": "contributor",
        "updated_at": "2026-12-02T10:00:00Z",
        "labels": ["high-risk"],
        "risk": "high",
        "approval_requires_exact_head": True,
    }


@pytest.mark.asyncio
async def test_high_risk_queue_is_disabled_until_acceptance_flag_is_set() -> None:
    result = await approvals.list_high_risk_pull_requests(Settings(github_token="read-token"))
    assert result["ok"] is False
    assert result["error_code"] == "github_risk_approvals_disabled"


class _AuditStore:
    enabled = True

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def get_metadata(self, *, item_id: str) -> dict[str, Any]:
        if item_id.startswith("github-pr-review-snapshot:") and item_id not in self.items:
            for repository in approvals.DEFAULT_GITHUB_SOURCES.values():
                if item_id == "github-pr-review-snapshot:" + _snapshot_args(repository)["review_snapshot_id"]:
                    return {"ok": True, "item": {"metadata": {"repository": repository, "number": 42,
                        "head_sha": HEAD, "base_sha": BASE, "risk": {"policy_version": POLICY},
                        "eligible_for_decision": True, "snapshot_expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat()}}}
        return {"ok": True, "item": self.items.get(item_id)}

    def upsert_metadata(self, **payload: Any) -> dict[str, Any]:
        self.items[payload["item_id"]] = {"metadata": payload["metadata"]}
        return {"ok": True}

    def insert_metadata_if_absent(self, **payload: Any) -> dict[str, Any]:
        self.items.setdefault(payload["item_id"], {"metadata": payload["metadata"]})
        return {"ok": True}


class _Response:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.is_error = status_code >= 400

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.is_error:
            raise httpx.HTTPStatusError("HTTP error", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(self.status_code))


class _FakeGitHub:
    def __init__(self, *, pr: dict[str, Any] | None = None) -> None:
        self.pr = pr or _pr()
        self.login = "Jonathan-Harris1975"
        self.review_response: _Response | None = None
        self.posted: list[dict[str, Any]] = []
        self.receipts: list[dict[str, Any]] = []

    async def get(self, url: str, **_: Any) -> _Response:
        await asyncio.sleep(0)
        if url.endswith("/user"):
            return _Response({"login": self.login})
        if "/pulls/42/files?" in url:
            return _Response([{"filename": "backend/app/example.py", "status": "modified", "additions": 1, "deletions": 1}])
        if "/pulls/42/reviews?" in url:
            return _Response(self.receipts)
        if "/issues/42/comments?" in url:
            return _Response([])
        if "/pulls/42" in url:
            return _Response(self.pr)
        if url.endswith(f"/commits/{HEAD}/status"):
            return _Response({"state": "success", "total_count": 1, "statuses": [{"state": "success", "context": "ci-gate"}]})
        if "/check-runs?" in url:
            slug = url.split("/repos/", 1)[1].split("/commits/", 1)[0]
            evidence = {"repository_slug": slug, "pr_number": 42, "head_sha": HEAD, "base_sha": BASE,
                        "policy_version": POLICY, "eligibility": "required_owner", "risk": "high", "reason": "sensitive_path"}
            marker = base64.b64encode(json.dumps(evidence).encode()).decode()
            return _Response({"total_count": 2, "check_runs": [
                {"name": "ci-gate", "head_sha": HEAD, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}},
                {"name": "Trusted autonomy admission", "id": 10, "head_sha": HEAD, "status": "completed", "conclusion": "failure",
                 "app": {"slug": "github-actions"}, "external_id": f"trusted-autonomy-admission:42:{HEAD}",
                 "output": {"summary": f"<!-- maintenance-classification-v1:{marker} -->"}}]})
        raise AssertionError(f"Unexpected GitHub GET: {url}")

    async def post(self, url: str, **kwargs: Any) -> _Response:
        self.posted.append({"url": url, **kwargs})
        if self.review_response is not None:
            return self.review_response
        submitted = kwargs["json"]
        receipt = {
            "id": 987,
            "commit_id": submitted["commit_id"],
            "state": "APPROVED" if submitted["event"] == "APPROVE" else "CHANGES_REQUESTED",
            "user": {"login": self.login},
            "body": submitted["body"], "submitted_at": datetime.now(UTC).isoformat(),
        }
        self.receipts.append(receipt)
        return _Response(receipt)


class _FakeClientContext:
    def __init__(self, client: _FakeGitHub) -> None:
        self.client = client

    async def __aenter__(self) -> _FakeGitHub:
        return self.client

    async def __aexit__(self, *_: object) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("repository", list(approvals.DEFAULT_GITHUB_SOURCES.values()))
async def test_owner_review_is_recorded_only_for_current_high_risk_head(
    monkeypatch: pytest.MonkeyPatch, repository: str,
) -> None:
    settings = Settings(
        github_token="repository-read-token",
        github_owner_login="Jonathan-Harris1975",
        github_risk_approvals_enabled=True,
        github_risk_approvals_governed_writes_enabled=True,
    )
    store = _AuditStore()
    client = _FakeGitHub()
    monkeypatch.setattr(approvals, "D1MetadataStore", lambda _: store)
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(client))

    result = await approvals.decide_high_risk_pull_request(
        settings=settings,
        owner_token="owner-oauth-token",
        repository=repository,
        number=42,
        expected_head_sha=HEAD,
        **_snapshot_args(repository),
        decision="approve",
        note="Reviewed the exact security diff.",
        idempotency_key="i" * 20,
        request_id="test-request-1234",
    )

    assert result["ok"] is True
    assert result["head_sha"] == HEAD
    assert result["authenticated_actor"] == "Jonathan-Harris1975"
    assert len(client.posted) == 1
    assert client.posted[0]["url"] == f"{approvals.GITHUB_API}/repos/{repository}/pulls/42/reviews"
    assert client.posted[0]["json"]["commit_id"] == HEAD
    assert client.posted[0]["json"]["event"] == "APPROVE"
    assert client.posted[0]["json"]["body"].splitlines()[0] == f"<!-- hive-approved-merge:{HEAD} -->"
    assert store.items[f"github-pr-review:{'i' * 20}"]["metadata"]["state"] == "submitted"


@pytest.mark.asyncio
async def test_duplicate_concurrent_idempotency_claim_submits_only_one_review(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        github_token="repository-read-token",
        github_owner_login="Jonathan-Harris1975",
        github_risk_approvals_enabled=True,
        github_risk_approvals_governed_writes_enabled=True,
    )
    store = _AuditStore()
    client = _FakeGitHub()
    monkeypatch.setattr(approvals, "D1MetadataStore", lambda _: store)
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(client))

    async def decide(request_id: str) -> dict[str, Any] | HTTPException:
        try:
            return await approvals.decide_high_risk_pull_request(
                settings=settings,
                owner_token="owner-oauth-token",
                repository="Jonathan-Harris1975/HIVE",
                number=42,
                expected_head_sha=HEAD,
        **_snapshot_args(),
                decision="approve",
                note="Reviewed the exact security diff.",
                idempotency_key="r" * 20,
                request_id=request_id,
            )
        except HTTPException as exc:
            return exc

    results = await asyncio.gather(decide("request-one"), decide("request-two"))
    assert sum(isinstance(result, dict) and result.get("ok") for result in results) == 1
    assert sum(isinstance(result, HTTPException) and result.status_code == 409 for result in results) == 1
    assert len(client.posted) == 1


@pytest.mark.asyncio
async def test_status_gate_paginates_check_runs_and_allows_expected_admission_failure() -> None:
    class PaginatedGitHub:
        async def get(self, url: str, **_: Any) -> _Response:
            if url.endswith(f"/commits/{HEAD}/status"):
                return _Response({
                    "state": "failure",
                    "total_count": 2,
                    "statuses": [
                        {"state": "success", "context": "ci-gate"},
                        {"state": "failure", "context": "Trusted autonomy admission"},
                    ],
                })
            if "&page=1" in url:
                return _Response({"total_count": 101, "check_runs": [
                    {"name": f"check-{number}", "status": "completed", "conclusion": "success"}
                    for number in range(100)
                ]})
            if "&page=2" in url:
                return _Response({"total_count": 101, "check_runs": [
                    {"name": "Trusted autonomy admission", "status": "completed", "conclusion": "failure"}
                ]})
            raise AssertionError(f"Unexpected GitHub GET: {url}")

    ok, message = await approvals._get_status(  # type: ignore[arg-type]
        PaginatedGitHub(), "token", "Jonathan-Harris1975/HIVE", HEAD
    )
    assert ok is True
    assert "all reported exact-head checks" in message.casefold()


@pytest.mark.asyncio
async def test_stale_head_is_rejected_before_a_review_or_audit_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        github_token="repository-read-token",
        github_owner_login="Jonathan-Harris1975",
        github_risk_approvals_enabled=True,
        github_risk_approvals_governed_writes_enabled=True,
    )
    store = _AuditStore()
    client = _FakeGitHub(pr=_pr(head="b" * 40))
    monkeypatch.setattr(approvals, "D1MetadataStore", lambda _: store)
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(client))

    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(
            settings=settings,
            owner_token="owner-oauth-token",
            repository="Jonathan-Harris1975/HIVE",
            number=42,
            expected_head_sha=HEAD,
        **_snapshot_args(),
            decision="approve",
            note="Reviewed the exact security diff.",
            idempotency_key="j" * 20,
            request_id="test-request-5678",
        )
    assert exc.value.status_code == 409
    assert not client.posted
    assert not store.items


def _decision_args() -> dict[str, Any]:
    return {
        "settings": Settings(
            github_token="repository-read-token",
            github_owner_login="Jonathan-Harris1975",
            github_risk_approvals_enabled=True,
            github_risk_approvals_governed_writes_enabled=True,
        ),
        "owner_token": "test-owner-token",
        "repository": "Jonathan-Harris1975/HIVE",
        "number": 42,
        "expected_head_sha": HEAD,
        **_snapshot_args(),
        "decision": "approve",
        "note": "Reviewed exact change.",
        "idempotency_key": "s" * 20,
        "request_id": "test-request-replay",
    }


def _mock_approval_dependencies(monkeypatch: pytest.MonkeyPatch) -> tuple[_AuditStore, _FakeGitHub]:
    store = _AuditStore()
    client = _FakeGitHub()
    monkeypatch.setattr(approvals, "D1MetadataStore", lambda _: store)
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(client))
    return store, client


@pytest.mark.asyncio
async def test_verified_replay_reauthenticates_owner_and_binds_note(monkeypatch: pytest.MonkeyPatch) -> None:
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    first = await approvals.decide_high_risk_pull_request(**args)
    assert store.items[first["audit_id"]]["metadata"]["github_review_verified"] is True

    client.login = "another-user"
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**args)
    assert exc.value.status_code == 403
    client.login = "Jonathan-Harris1975"
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**{**args, "note": "Different review note."})
    assert exc.value.status_code == 409
    replay = await approvals.decide_high_risk_pull_request(**args)
    assert replay["replayed"] is True
    assert replay["review_url"] == first["review_url"]
    assert len(client.posted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"id": None},
    {"commit_id": "b" * 40},
    {"state": "PENDING"},
    {"user": {"login": "another-user"}},
])
async def test_unverified_github_review_stays_unresolved_without_duplicate(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    store, client = _mock_approval_dependencies(monkeypatch)
    client.review_response = _Response({
        "id": 987,
        "commit_id": HEAD,
        "state": "APPROVED",
        "user": {"login": "Jonathan-Harris1975"},
        **overrides,
    })
    args = _decision_args()
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**args)
    assert exc.value.status_code == 502
    item = store.items[f"github-pr-review:{args['idempotency_key']}"]["metadata"]
    assert item["state"] == "submitting"
    assert "github_review_verified" not in item
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**args)
    assert exc.value.status_code == 409
    assert len(client.posted) == 1


@pytest.mark.asyncio
async def test_rejection_requires_verified_changes_requested_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    reviewed = await approvals.decide_high_risk_pull_request(**{**args, "decision": "request_changes"})
    assert reviewed["decision"] == "request_changes"
    assert client.posted[0]["json"]["event"] == "REQUEST_CHANGES"

@pytest.mark.asyncio
async def test_pilot_queue_is_exact_head_and_does_not_scan_other_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGitHub()
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(fake))
    settings = Settings(
        github_token="read-token",
        github_risk_approvals_enabled=True,
        github_risk_approvals_pilot_target=f"Jonathan-Harris1975/HIVE#42@{HEAD}",
    )
    result = await approvals.list_high_risk_pull_requests(settings)
    assert result["count"] == 1
    assert result["repositories_checked"] == 1
    fake.pr = _pr(head="b" * 40)
    assert (await approvals.list_high_risk_pull_requests(settings))["count"] == 0


@pytest.mark.asyncio
async def test_estate_visibility_does_not_extend_pilot_review_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    slugs = ["Jonathan-Harris1975/HIVE", "Jonathan-Harris1975/MAST"]
    monkeypatch.setattr(approvals, "github_sources", lambda _: dict(zip(["hive", "mast"], slugs, strict=True)))
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(None))

    async def page(_client: Any, url: str, _token: str) -> list[dict[str, Any]]:
        assert "state=open" in url
        if "/HIVE/" in url:
            return [_pr()]
        return [{**_pr(head="b" * 40), "number": 43, "html_url": f"https://github.com/{slugs[1]}/pull/43"}]

    monkeypatch.setattr(approvals, "_get_json", page)
    settings = Settings(
        github_token="read-token",
        github_risk_approvals_enabled=True,
        github_risk_approvals_pilot_target=f"{slugs[0]}#42@{HEAD}",
    )
    result = await approvals.list_high_risk_pull_requests(settings, include_read_only=True)
    assert result["repositories_checked"] == 2
    assert [(item["number"], item["review_in_hive"]) for item in result["items"]] == [(42, True), (43, False)]

    async def incomplete(_client: Any, url: str, _token: str) -> Any:
        return [_pr()] if "/HIVE/" in url else None

    monkeypatch.setattr(approvals, "_get_json", incomplete)
    result = await approvals.list_high_risk_pull_requests(settings, include_read_only=True)
    assert result["error_code"] == "github_read_failed"
    assert "count" not in result


@pytest.mark.asyncio
async def test_repo_queue_finds_high_risk_review_beyond_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[str] = []

    async def page(_client: Any, url: str, _token: str) -> list[dict[str, Any]]:
        requested.append(url)
        if url.endswith("&page=1"):
            return [{**_pr(labels=["routine"]), "number": number} for number in range(1, 101)]
        return [{**_pr(), "number": 101}]

    monkeypatch.setattr(approvals, "_get_json", page)
    rows = await approvals._list_repo_prs(None, "read-token", "Jonathan-Harris1975/HIVE")
    assert [item["number"] for item in rows] == [101]
    assert len(requested) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "status"), [
    ("Jonathan-Harris1975/HIVE#43@" + HEAD, 403),
    ("Jonathan-Harris1975/HIVE#42@" + "b" * 40, 403),
    ("invalid", 503),
    ("outside/repo#42@" + HEAD, 503),
])
async def test_pilot_refuses_out_of_scope_before_any_external_work(target: str, status: int) -> None:
    settings = Settings(
        github_risk_approvals_enabled=True,
        github_risk_approvals_pilot_target=target,
    )
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(
            settings=settings, owner_token="", repository="Jonathan-Harris1975/HIVE",
            number=42, expected_head_sha=HEAD,
        **_snapshot_args(), decision="approve",
            note="Pilot review", idempotency_key="pilot-test-key-0001", request_id="test",
        )
    assert exc.value.status_code == status

@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"draft": True},
    {"user": {"login": "jonathan-harris1975"}},  # missing same-repo source proof
    {"user": None},
])
async def test_ineligible_owner_review_target_is_rejected_before_audit_claim(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    store, client = _mock_approval_dependencies(monkeypatch)
    client.pr = {**_pr(), **overrides}
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**_decision_args())
    assert exc.value.status_code == 409
    assert not client.posted
    assert not store.items


@pytest.mark.asyncio
async def test_full_governed_queue_can_expose_all_eight_repositories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        github_token="read-token",
        github_risk_approvals_enabled=True,
        github_risk_approvals_governed_writes_enabled=True,
    )
    expected = {
        "AIMS", "AIMS-UI", "MAST", "HIVE", "HIVE-UI", "RAMS", "IRS",
        "jonathan-harris-website",
    }
    sources = approvals._allowed_repositories(settings)
    assert {slug.split("/", 1)[1] for slug in sources.values()} == expected
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(None))

    async def page(_client: Any, url: str, _token: str) -> list[dict[str, Any]]:
        slug = url.split("/repos/", 1)[1].split("/pulls?", 1)[0]
        return [{**_pr(), "html_url": f"https://github.com/{slug}/pull/42"}]

    monkeypatch.setattr(approvals, "_get_json", page)
    result = await approvals.list_high_risk_pull_requests(settings, include_read_only=True)
    assert result["ok"] is True
    assert result["repositories_checked"] == result["count"] == 8
    assert all(item["review_in_hive"] for item in result["items"])



@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_pilot", [False, True])
async def test_missing_or_conflicting_write_scope_preserves_visibility_without_writes(
    monkeypatch: pytest.MonkeyPatch, conflicting_pilot: bool,
) -> None:
    async def page(_client: Any, _url: str, _token: str) -> list[dict[str, Any]]:
        return [_pr()]

    monkeypatch.setattr(approvals, "_get_json", page)
    monkeypatch.setattr(approvals.httpx, "AsyncClient", lambda **_: _FakeClientContext(None))
    settings = Settings(
        github_token="read-token",
        github_risk_approvals_enabled=True,
        github_risk_approvals_governed_writes_enabled=conflicting_pilot,
        github_risk_approvals_pilot_target=f"Jonathan-Harris1975/HIVE#42@{HEAD}" if conflicting_pilot else "",
    )
    result = await approvals.list_high_risk_pull_requests(settings, include_read_only=True)
    assert result["write_scope"] == "read_only"
    assert result["count"] == 8
    assert not any(item["review_in_hive"] for item in result["items"])
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**{**_decision_args(), "settings": settings})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_alternate_source_cannot_widen_governed_review_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    alternate = "Jonathan-Harris1975/not-a-governed-repository"
    monkeypatch.setattr(approvals, "github_sources", lambda _: {"HIVE": alternate})
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**{**_decision_args(), "repository": alternate})
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_self_authored_approval_posts_exact_comment_under_owner_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    store, client = _mock_approval_dependencies(monkeypatch)
    args = _decision_args()
    repository = args["repository"]
    client.pr = {**_pr(), "user": {"login": client.login}, "head": {"sha": HEAD, "repo": {"full_name": repository}}}
    client.review_response = _Response({
        "id": 42, "user": {"login": client.login}, "body": f"/risk-approve-and-merge {HEAD}",
    }, status_code=201)
    result = await approvals.decide_high_risk_pull_request(**args)
    assert len(client.posted) == 1
    assert client.posted[0]["url"].endswith("/issues/42/comments")
    assert client.posted[0]["json"] == {"body": f"/risk-approve-and-merge {HEAD}"}
    assert result["review_url"].endswith("#issuecomment-42")
    meta = store.items[result["audit_id"]]["metadata"]
    assert meta["github_decision_kind"] == "owner_approval_comment"
    assert meta["head_sha"] == HEAD


@pytest.mark.asyncio
async def test_sage_owner_preflight_never_posts_or_transfers_owner_token(monkeypatch):
    settings=Settings(hive_github_read_egress_enabled=True, hive_github_read_egress_token="a"*43,
        hive_github_owner_sage_enabled=True, github_owner_login="Jonathan-Harris1975",
        github_risk_approvals_enabled=True, github_risk_approvals_governed_writes_enabled=True)
    store = _AuditStore()
    client = _FakeGitHub()
    monkeypatch.setattr(approvals,"D1MetadataStore",lambda _:store)
    monkeypatch.setattr(approvals.httpx,"AsyncClient",lambda **_: _FakeClientContext(client))
    monkeypatch.setattr(approvals.sage_github_read,"wrap_async",lambda _,c:c)
    async def no_owner(*args, **kwargs):
        raise AssertionError("No owner token or provider identity call at HIVE")
    monkeypatch.setattr(approvals,"_get_owner",no_owner)
    context={"actor":"Jonathan-Harris1975","session_digest":"a"*64,"grant_digest":"b"*64,
        "grant_expires_at":int((datetime.now(UTC)+timedelta(minutes=5)).timestamp()*1000)}
    args=dict(settings=settings,owner_token="",repository="Jonathan-Harris1975/HIVE",number=42,
        expected_head_sha=HEAD,decision="approve",note="Exact note",idempotency_key="unique-preflight-key-1234",
        request_id="req",sage_owner_context=context,**_snapshot_args())
    result=await approvals.decide_high_risk_pull_request(**args)
    assert result["state"]=="preflight" and result["provider_action"] is False
    audit=store.items["github-pr-review:unique-preflight-key-1234"]["metadata"]
    assert audit["sage_owner_context"]==context and audit["state"]=="submitting"
    assert result["claim"]["claim_token"]==audit["claim_token"] and not client.posted
    with pytest.raises(HTTPException) as exc:
        await approvals.decide_high_risk_pull_request(**{**args,"owner_token":"must-never-forward"})
    assert exc.value.status_code == 403
    assert exc.value.detail == "SAGE owner preflight requires private UI context and never accepts an owner token."
    assert not client.posted

from __future__ import annotations

import copy

from app.services.maintenance_ledger import REPOSITORIES, approval_intervention_events, event_digest, measure_operations

START, END, OBSERVED = "2026-12-07T00:00:00Z", "2026-12-14T00:00:00Z", "2026-12-13T12:00:00Z"


def event(number=1, **overrides):
    item = {
        "schema_version": 1, "repository": "HIVE", "repository_slug": "Jonathan-Harris1975/HIVE",
        "operation_id": f"github:Jonathan-Harris1975/HIVE:pr:{number}", "pr_number": number,
        "operation_type": "dependency_update", "created_at": "2026-12-08T12:00:00Z",
        "observed_at": "2026-12-12T12:00:00Z", "head_sha": "a" * 40, "stage": "verified",
        "classification": {"eligibility": "eligible", "head_sha": "a" * 40, "policy_version": "v1", "evidence_url": "https://github.com/example/check"},
        "attribution": {"mode": "autonomous", "verified": True, "origin": "unattended_automation", "evidence_url": "https://github.com/example/origin"},
        "interventions": [], "checks": {"verified": True, "head_sha": "a" * 40},
        "merge": {"verified": True, "sha": "b" * 40, "reviewed_head_sha": "a" * 40,
                  "merged_at": "2026-12-10T12:00:00Z", "evidence_url": "https://github.com/example/merge"},
        "deployment": {"status": "verified", "revision": "b" * 40, "runtime_verified": True,
                       "verified_at": "2026-12-10T13:00:00Z", "evidence_url": "https://github.com/example/deployment"},
    }
    item.update(overrides)
    item["event_id"] = event_digest(item)
    return item


def measure(events, **kwargs):
    return measure_operations(events, start=START, end=END, observed_at=OBSERVED, covered_repositories=REPOSITORIES, **kwargs)


def test_fixed_cohort_formula_includes_assisted_pending_and_duplicates():
    success = [event(i) for i in range(1, 20)]
    assisted = event(20, interventions=[{"kind": "operator_retry", "actor": "owner"}])
    result = measure(success + [assisted, success[0], assisted])
    assert result["autonomy_percent"] == 95
    assert result["eligible_operations"] == 20
    assert result["human_assisted_operations"] == 1
    assert result["excluded_duplicate_events"] == 2
    assert result["target_met"] is True
    pending = event(19, stage="pending", merge={}, deployment={})
    result = measure(success[:-1] + [pending, assisted])
    assert result["autonomy_percent"] == 90
    assert result["pending_operations"] == 1
    assert result["failed_operations"] == 0
    assert result["target_met"] is False


def test_restarts_classification_changes_and_prior_intervention_cannot_disappear():
    first = event(interventions=[{"kind": "operator_repair", "actor": "operator-session"}], stage="pending", merge={}, deployment={})
    later = event(observed_at="2026-12-13T11:00:00Z")
    result = measure([first, later, first])
    assert result["eligible_operations"] == 1
    assert result["human_assisted_operations"] == 1
    assert len(result["operations"][0]["classification_history"]) == 2
    assert result["operations"][0]["event_count"] == 2


def test_owner_decisions_unknown_attribution_and_unclassified_stay_visible():
    owner = event(1, classification={"eligibility": "required_owner", "head_sha": "a" * 40,
        "policy_version": "v1", "reason": "sensitive_paths", "evidence_url": "https://github.com/policy"},
        interventions=[{"kind": "required_owner_decision", "actor": "owner"}])
    unknown = event(2, attribution={"mode": "unknown"})
    unclassified = event(3, classification={"eligibility": "unknown"})
    result = measure([owner, unknown, unclassified])
    assert result["all_operations"] == 3
    assert result["required_owner_operations"] == 1
    assert result["eligible_operations"] == 1
    assert result["unknown_operations"] == 1
    assert result["unclassified_operations"] == 1
    assert result["status"] == "unverified"


def test_missing_merge_deployment_or_runtime_proof_never_counts_success():
    examples = [event(1, merge={}), event(2, deployment={}),
        event(3, deployment={"status": "verified", "revision": "c" * 40, "runtime_verified": True}),
        event(4, deployment={"status": "not_applicable", "reason": "docs"}),
        event(5, checks={"verified": True, "head_sha": "c" * 40})]
    result = measure(examples)
    assert result["autonomous_operations"] == 0
    assert result["unknown_operations"] == 5
    assert result["eligible_operations"] == 5


def test_zero_denominator_legacy_invalid_and_collection_gaps_never_pass():
    assert measure([])["autonomy_percent"] is None
    invalid = copy.deepcopy(event())
    invalid["head_sha"] = "c" * 40
    result = measure([invalid, {"merged": True}])
    assert result["invalid_events"] == 2
    assert result["target_met"] is False
    result = measure_operations([event()], start=START, end=END, observed_at=OBSERVED, covered_repositories=["HIVE"])
    assert result["autonomy_percent"] == 100
    assert result["status"] == "unverified"
    assert result["target_met"] is False


def test_cancelled_superseded_failed_and_carryover_are_not_excluded_to_improve_rate():
    result = measure([event(1, stage="failed", merge={}, deployment={}),
        event(2, stage="cancelled", merge={}, deployment={}), event(3, stage="superseded", merge={}, deployment={}),
        event(4, created_at="2026-12-01T00:00:00Z")])
    assert result["eligible_operations"] == 3
    assert result["failed_operations"] == result["cancelled_operations"] == result["superseded_operations"] == 1
    assert result["carried_operations"] == 1
    assert result["autonomy_percent"] == 0


def test_later_main_snapshot_retains_only_same_head_and_merge_release_receipt():
    released = event()
    later = event(observed_at="2026-12-13T11:00:00Z", stage="merged", deployment={"status": "awaiting_evidence"},
                  attribution={"mode": "unknown"}, classification={"eligibility": "unknown"})
    result = measure([released, later])
    assert result["autonomous_operations"] == 1
    assert result["operations"][0]["retained_release_event_id"] == released["event_id"]
    different = event(observed_at="2026-12-13T11:00:00Z", head_sha="f" * 40,
        stage="merged", deployment={"status": "awaiting_evidence"})
    result = measure([released, different])
    assert result["autonomous_operations"] == 0
    assert result["operations"][0]["retained_release_event_id"] is None


def test_durable_owner_receipt_joins_existing_operation_and_survives_refresh():
    source = event()
    approval = {"id": "approval-1", "metadata": {"state": "submitted", "github_review_verified": True,
        "repository": "Jonathan-Harris1975/HIVE", "pull_request": 1, "head_sha": "a" * 40,
        "authenticated_actor": source["repository_slug"].split("/", 1)[0], "decision": "approve", "review_id": 55,
        "submitted_at": "2026-12-09T12:00:00Z", "review_url": "https://github.com/example/review"}}
    older_with_offset = event(observed_at="2026-12-12T13:00:00+02:00", stage="pending", merge={}, deployment={})
    joined = approval_intervention_events([source, older_with_offset], [approval])
    assert joined[0]["stage"] == "verified"
    result = measure([source, *joined, *joined])
    assert result["all_operations"] == 1
    assert result["human_assisted_operations"] == 1
    assert len(result["operations"][0]["interventions"]) == 1
    assert approval_intervention_events([], [approval]) == []


def test_provider_capture_survives_refresh_without_counting_as_completion():
    request_id = "09bac91c-9b3e-4be2-809d-23ba63716e87"
    origin = {"verified": True, "operation_id": "github:Jonathan-Harris1975/HIVE:pr:1",
              "repository_slug": "Jonathan-Harris1975/HIVE", "pr_number": 1,
              "source_head_sha": "a" * 40, "run_id": 123, "run_attempt": 1,
              "provider_capture_request_id": request_id, "private_payload": "secret-sentinel"}
    first = event(operation_type="repair", attribution={"mode": "unknown"}, origins=[origin, origin,
        {**origin, "verified": False, "run_id": 456},
        {**origin, "operation_id": "wrong", "run_id": 789},
        {**origin, "provider_capture_request_id": "invalid"}])
    later = event(operation_type="repair", attribution={"mode": "unknown"},
                  observed_at="2026-12-13T11:00:00Z")
    result = measure([first, later])
    assert result["autonomous_operations"] == 0
    assert result["unknown_operations"] == 1
    assert result["operations"][0]["provider_captures"] == [
        {"request_id": request_id, "source_head_sha": "a" * 40, "run_id": 123,
         "run_attempt": 1, "status": "accepted_only"}]
    assert "secret-sentinel" not in str(result)

import base64
import copy
import json
import unittest
import urllib.error
from datetime import datetime, timezone

from maintenance_operation_evidence import (
    collect_maintenance_operations, collect_operation_attribution, operation_event,
    digest, collect_check_history, capture_provider_request_id, provider_capture_marker,
)


class MaintenanceEvidenceTests(unittest.TestCase):
    def fixture(self):
        now = datetime.now(timezone.utc).isoformat()
        slug = "Jonathan-Harris1975/HIVE"
        pr = {"number": 42, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40, "repo": {"full_name": slug}},
              "created_at": now, "updated_at": now, "merged": True, "state": "closed",
              "merge_commit_sha": "c" * 40, "merged_at": now, "merged_by": {"login": "github-actions[bot]"}}
        policy = {"repository_slug": slug, "pr_number": 42, "head_sha": "a" * 40, "base_sha": "b" * 40,
                  "eligibility": "eligible", "policy_version": "v1", "operation_type": "dependency_update"}
        marker = base64.b64encode(json.dumps(policy).encode()).decode()
        checks = [{"id": 1, "name": "Trusted autonomy admission", "head_sha": "a" * 40,
            "external_id": "trusted-autonomy-admission:42:" + "a" * 40, "app": {"slug": "github-actions"},
            "conclusion": "success", "output": {"summary": f"<!-- maintenance-classification-v1:{marker} -->"},
            "html_url": "https://github.com/Jonathan-Harris1975/HIVE/pull/42"},
            {"id": 2, "name": "ci-gate", "head_sha": "a" * 40, "app": {"slug": "github-actions"},
             "conclusion": "success", "status": "completed"}]
        record = {"repository": "HIVE", "repository_slug": slug, "head_sha": "c" * 40,
                  "deployed_sha": "c" * 40, "deployment_status": "pass", "deployment_verified": True, "completed_at": now}
        return now, pr, checks, record

    def test_provider_capture_acknowledgement_is_bounded_and_not_terminal(self):
        from io import BytesIO

        request_id = "09bac91c-9b3e-4be2-809d-23ba63716e87"
        payload = {"success": True, "data": {"requestId": request_id, "message": "secret-sentinel"}}
        observed = capture_provider_request_id(BytesIO(json.dumps(payload).encode()))
        self.assertEqual(observed, request_id)
        marker = provider_capture_marker(observed)
        self.assertIn(request_id, marker)
        self.assertNotIn("secret-sentinel", marker)
        for bad in (b"x" * 16385, b"not-json", b'{"success":true,"data":{"skipped":true}}',
                    b'{"success":false,"data":{"requestId":"09bac91c-9b3e-4be2-809d-23ba63716e87"}}',
                    b'{"success":true,"data":{"requestId":"not-a-uuid"}}'):
            self.assertIsNone(capture_provider_request_id(BytesIO(bad)))
        self.assertEqual(provider_capture_marker("invalid"), "")
        class BrokenResponse:
            def read(self, _limit):
                raise OSError("secret-sentinel")
        self.assertIsNone(capture_provider_request_id(BrokenResponse()))

    def test_bot_and_dispatch_do_not_invent_autonomy(self):
        now, pr, checks, record = self.fixture()
        value = operation_event(pr, checks, record, observed_at=now, source={"event": "workflow_dispatch", "actor": "github-actions[bot]"})
        self.assertEqual(value["attribution"]["mode"], "unknown")
        self.assertEqual(value["classification"]["eligibility"], "eligible")
        self.assertEqual(value["merge"]["sha"], "c" * 40)
        self.assertEqual(value["head_sha"], "a" * 40)
        self.assertTrue(value["checks"]["verified"])

    def test_wrong_app_identity_head_and_base_are_not_classification(self):
        now, pr, checks, record = self.fixture()
        for field, replacement in (("app", {"slug": "attacker"}), ("head_sha", "f" * 40), ("external_id", "forged")):
            changed = copy.deepcopy(checks)
            changed[0][field] = replacement
            value = operation_event(pr, changed, record, observed_at=now, source={})
            self.assertEqual(value["classification"]["eligibility"], "unknown")
        pr["base"]["sha"] = "e" * 40
        self.assertEqual(operation_event(pr, checks, record, observed_at=now, source={})["classification"]["eligibility"], "unknown")

    def test_inventory_uses_bounded_pages_and_preserves_partial_diagnostics(self):
        _, _, _, record = self.fixture()
        requests = []
        def read(path):
            requests.append(path)
            if "per_page=100" in path:
                raise ValueError("maintenance_payload_limit")
            return []
        collect_maintenance_operations(record, read=read)
        self.assertTrue(record["maintenance_collection"]["complete"])
        self.assertIn("per_page=20&page=1", requests[0])

        def oversized(_path):
            raise ValueError("maintenance_payload_limit")
        collect_maintenance_operations(record, read=oversized)
        self.assertFalse(record["maintenance_collection"]["complete"])
        self.assertEqual(record["maintenance_collection"]["reason"], "maintenance_payload_limit")

    def test_empty_sweep_emits_no_operation_and_complete_inventory(self):
        _, _, _, record = self.fixture()
        collect_maintenance_operations(record, read=lambda _: [])
        self.assertTrue(record["maintenance_collection"]["complete"])
        self.assertEqual(record["maintenance_events"], [])

    def test_partial_inventory_is_explicit_and_original_identity_survives_reobserve(self):
        _, pr, checks, record = self.fixture()
        def read(path):
            if "/comments?" in path:
                return []
            if path.startswith("/pulls?"):
                return [pr]
            if path == "/pulls/42":
                return pr
            return {"total_count": len(checks), "check_runs": checks}
        collect_maintenance_operations(record, read=read)
        self.assertTrue(record["maintenance_collection"]["complete"])
        first = record["maintenance_events"][0]
        pr["head"]["sha"] = "d" * 40
        collect_maintenance_operations(record, read=read)
        self.assertEqual(record["maintenance_events"][0]["operation_id"], first["operation_id"])
        collect_maintenance_operations(record, read=lambda _: {})
        self.assertFalse(record["maintenance_collection"]["complete"])

    def test_origin_requires_matching_real_run_and_manual_repair_is_attributed(self):
        now, pr, checks, record = self.fixture()
        pr["head"]["ref"] = "repair/current"
        value = operation_event(pr, checks, record, observed_at=now, source={})
        origin = {"operation_id": value["operation_id"], "repository_slug": record["repository_slug"],
            "pr_number": 42, "source_head_sha": "a" * 40, "target_branch": "repair/current",
            "run_id": 12, "run_attempt": 1, "event": "issue_comment", "triggering_actor": "Jonathan-Harris1975",
            "interactive_actor": "Jonathan-Harris1975", "recorded_at": now}
        marker = base64.b64encode(json.dumps(origin).encode()).decode()
        comment = {"user": {"login": "github-actions[bot]"}, "body": f"<!-- maintenance-origin-v1:{marker} -->",
                   "html_url": "https://github.com/Jonathan-Harris1975/HIVE/pull/42#issuecomment-1"}
        run = {"id": 12, "run_attempt": 1, "event": "issue_comment", "path": ".github/workflows/pr-issue-repair.yml",
               "head_repository": {"full_name": record["repository_slug"]}, "triggering_actor": {"login": "Jonathan-Harris1975"}}
        collect_operation_attribution(pr, lambda path: [comment] if "/comments?" in path else run, value)
        self.assertEqual(value["attribution"]["mode"], "operator_assisted")
        self.assertEqual(value["interventions"][0]["kind"], "operator_repair_request")
        for field, replacement in (("head_repository", {"full_name": "attacker/HIVE"}), ("id", 13),
                ("run_attempt", 2), ("path", ".github/workflows/untrusted.yml"),
                ("event", "workflow_dispatch"), ("triggering_actor", {"login": "different-owner"})):
            wrong = {**run, field: replacement}
            value = operation_event(pr, checks, record, observed_at=now, source={})
            collect_operation_attribution(pr, lambda path: [comment] if "/comments?" in path else wrong, value)
            self.assertEqual(value["attribution"]["mode"], "unknown")
            self.assertEqual(value["origins"], [])
        scheduled_origin = {**origin, "event": "schedule", "interactive_actor": None}
        scheduled_marker = base64.b64encode(json.dumps(scheduled_origin).encode()).decode()
        scheduled_comment = {**comment, "body": f"dispatch-state: accepted\n<!-- maintenance-origin-v1:{scheduled_marker} -->"
            + provider_capture_marker("09bac91c-9b3e-4be2-809d-23ba63716e87")}
        scheduled_run = {**run, "event": "schedule"}
        value = operation_event(pr, checks, record, observed_at=now, source={})
        collect_operation_attribution(pr, lambda path: [scheduled_comment] if "/comments?" in path else scheduled_run, value)
        self.assertEqual(value["attribution"]["origin"], "unattended_automation")
        self.assertTrue(value["attribution"]["origin_verified"])
        self.assertEqual(value["attribution"]["mode"], "unknown")
        self.assertEqual(value["origins"][0]["provider_capture_request_id"], "09bac91c-9b3e-4be2-809d-23ba63716e87")


    def test_attribution_http_failure_keeps_valid_unattributed_observation(self):
        now, pr, checks, record = self.fixture()
        pr["head"]["ref"] = "repair/current"
        origin = {"operation_id": f"github:{record['repository_slug']}:pr:42", "repository_slug": record["repository_slug"],
                  "pr_number": 42, "source_head_sha": "a" * 40, "target_branch": "repair/current",
                  "run_id": 12, "run_attempt": 1, "event": "schedule", "triggering_actor": "owner"}
        marker = base64.b64encode(json.dumps(origin).encode()).decode()
        comments = [{"user": {"login": "Jonathan-Harris1975"}, "body": "/risk-approve " + "a" * 40,
                     "created_at": now, "id": 1},
                    {"user": {"login": "github-actions[bot]"}, "body": f"<!-- maintenance-origin-v1:{marker} -->"}]
        def read(path):
            if path.startswith("/pulls?"):
                return [pr]
            if path == "/pulls/42":
                return pr
            if "/check-runs?" in path:
                return {"total_count": len(checks), "check_runs": checks}
            if "/comments?" in path:
                return comments
            raise urllib.error.HTTPError("https://example.invalid/private", 403, "secret-sentinel", {}, None)
        collect_maintenance_operations(record, read=read)
        self.assertFalse(record["maintenance_collection"]["complete"])
        self.assertEqual(record["maintenance_collection"]["reason"], "maintenance_github_http_403_attribution")
        self.assertEqual(len(record["maintenance_events"]), 1)
        event = record["maintenance_events"][0]
        self.assertEqual(event["event_id"], digest({k: v for k, v in event.items() if k != "event_id"}))
        self.assertEqual(event["attribution"]["mode"], "unknown")
        self.assertEqual(event["interventions"], [])
        self.assertNotIn("secret-sentinel", json.dumps(record))

    def test_inventory_http_error_is_bounded_and_not_marked_complete(self):
        _, _, _, record = self.fixture()
        def read(_):
            raise urllib.error.HTTPError("https://example.invalid/private", 429, "private-body", {}, None)
        collect_maintenance_operations(record, read=read)
        self.assertFalse(record["maintenance_collection"]["complete"])
        self.assertEqual(record["maintenance_collection"]["reason"], "maintenance_github_http_429_inventory")
        self.assertNotIn("private-body", json.dumps(record))

    def test_check_history_preserves_exact_pr_receipt(self):
        _, pr, checks, record = self.fixture()
        other = {**checks[0], "id": 30, "external_id": "trusted-autonomy-admission:99:" + "a" * 40}
        first_page = [other] + [{"id": n} for n in range(10, 29)]
        calls = []
        def read(path):
            calls.append(path)
            self.assertIn("filter=all", path)
            if path.endswith("page=1"):
                return {"total_count": 22, "check_runs": first_page}
            return {"total_count": 22, "check_runs": checks}
        history = collect_check_history(read, "a" * 40)
        self.assertEqual(len(calls), 2)
        value = operation_event(pr, history, record, observed_at=pr["created_at"], source={})
        self.assertEqual(value["classification"]["eligibility"], "eligible")
        self.assertTrue(value["checks"]["verified"])

    def test_check_history_fails_closed_on_moving_or_truncated_pages(self):
        first = [{"id": n} for n in range(1, 21)]
        for second in ({"total_count": 22, "check_runs": [{"id": 21}]},
                       {"total_count": 21, "check_runs": [{"id": 21}]},
                       {"total_count": 22, "check_runs": [{"id": 20}, {"id": 21}]}):
            replies = iter([{"total_count": 22, "check_runs": first}, second])
            with self.assertRaisesRegex(ValueError, "incomplete_maintenance_checks"):
                collect_check_history(lambda _: next(replies), "a" * 40)
        with self.assertRaisesRegex(ValueError, "incomplete_maintenance_checks"):
            collect_check_history(lambda _: {"total_count": 401, "check_runs": first}, "a" * 40)


if __name__ == "__main__":
    unittest.main()

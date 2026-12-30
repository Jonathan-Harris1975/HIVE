from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "inspect-monthly-governance-job.yml"
SPEC = spec_from_file_location("read_governance_receipt", ROOT / "scripts" / "read_governance_receipt.py")
receipt = module_from_spec(SPEC)
SPEC.loader.exec_module(receipt)


class TestMonthlyGovernanceInspection(TestCase):
    def test_monthly_job_inspection_runs_after_worker_window(self):
        source = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('cron: "0 12 2 * *"', source)
        self.assertIn("required: false", source)
        self.assertIn("PERIOD: ${{ inputs.period }}", source)

    def test_scheduled_inspection_defaults_to_previous_completed_utc_month(self):
        now = datetime(2026, 12, 30, tzinfo=timezone.utc)
        self.assertEqual(receipt.reporting_period("", now), "2026-11")
        self.assertEqual(receipt.reporting_period("2026-10", now), "2026-10")
        for invalid in ("2026-12", "2027-01", "2026-13", "../health"):
            with self.assertRaises(receipt.ReceiptError):
                receipt.reporting_period(invalid, now)

    def test_workflows_use_narrow_federated_identity_and_no_public_origin(self):
        for name in ("inspect-monthly-governance-job.yml", "preflight-live-monthly-governance.yml",
                     "verify-live-monthly-governance.yml"):
            source = (WORKFLOW.parent / name).read_text(encoding="utf-8")
            for required in ("id-token: write", "environment: production", "github.ref == 'refs/heads/main'",
                             "persist-credentials: false", "read_governance_receipt.py"):
                self.assertIn(required, source)
            self.assertNotIn("HIVE_BASE_URL", source)
            self.assertNotIn("HIVE_ADMIN_TOKEN", source)
        script = (ROOT / "scripts" / "read_governance_receipt.py").read_text()
        self.assertIn('urllib.request.Request(endpoint, method="GET"', script)
        self.assertNotIn('method="POST"', script)
        self.assertIn("/v1/receipts/hive/monthly-governance/", script)
        self.assertIn("NoRedirect()", script)

    def test_issuer_url_is_exact_https_github_and_audience_only(self):
        target = receipt.issuer_endpoint("https://pipelines.actions.githubusercontent.com/token?api-version=2.0")
        self.assertTrue(target.startswith("https://pipelines.actions.githubusercontent.com/token?"))
        self.assertIn("audience=https%3A%2F%2Fsage.jonathan-harris.online%2Fhive-monthly-governance-read", target)
        for invalid in ("http://pipelines.actions.githubusercontent.com/token",
                        "https://actions.githubusercontent.com.evil.invalid/token",
                        "https://user@pipelines.actions.githubusercontent.com/token",
                        "https://pipelines.actions.githubusercontent.com/token?audience=wrong"):
            with self.assertRaises(receipt.ReceiptError):
                receipt.issuer_endpoint(invalid)

    def test_receipt_lookup_is_read_only_and_failure_is_not_a_replay(self):
        token_response = (200, {"value": "header.payload.signature"})
        result = (200, {"ok": True, "found": True, "period": "2026-11", "state": {
            "status": "completed", "claimed_at": "2026-12-01T07:00:00Z",
            "finished_at": "2026-12-01T07:00:01Z",
        }})
        env = {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://pipelines.actions.githubusercontent.com/token",
               "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "fixture-only"}
        with mock.patch.object(receipt, "read_json", side_effect=[token_response, result]) as get:
            self.assertEqual(receipt.get_receipt("2026-11", environment=env)["status"], "completed")
            self.assertEqual(get.call_count, 2)
            self.assertTrue(get.call_args_list[0].args[0].startswith("https://pipelines.actions.githubusercontent.com/"))
            self.assertEqual(get.call_args_list[1].args,
                             (receipt.RECEIPT_PREFIX + "2026-11", "header.payload.signature"))
        with mock.patch.object(receipt, "read_json", side_effect=[token_response, (404, None)]):
            with self.assertRaises(receipt.ReceiptError):
                receipt.get_receipt("2026-11", environment=env)
        with mock.patch.object(receipt, "read_json", side_effect=[
                token_response, (404, {"ok": True, "found": False, "period": "2026-11"})]):
            self.assertIsNone(receipt.get_receipt("2026-11", environment=env))
        with mock.patch.dict("os.environ", {"EXECUTE": "true"}), mock.patch("sys.argv", ["script", "--mode", "verify"]):
            with self.assertRaisesRegex(receipt.ReceiptError, "No job started"):
                receipt.main()

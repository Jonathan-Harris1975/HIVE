import unittest
from unittest.mock import patch

import recover_main_ci as recovery


class RecoverMainCITests(unittest.TestCase):
    def test_every_missing_required_gate_is_dispatched_for_current_main(self):
        sha = "a" * 40
        with (patch.object(recovery, "REPO", "owner/repo"),
              patch.object(recovery, "TOKEN", "token"),
              patch.object(recovery, "api", side_effect=[
                  {"object": {"sha": sha}},
                  {"total_count": 0, "workflow_runs": []},
                  {"total_count": 0, "workflow_runs": []},
                  None, None, None, None,
              ]) as api):
            self.assertTrue(recovery.recover())
            dispatched = [call.args[1] for call in api.call_args_list if call.args[0] == "POST"]
            self.assertEqual(dispatched, [
                "/repos/owner/repo/actions/workflows/ci.yml/dispatches",
                "/repos/owner/repo/actions/workflows/codeql.yml/dispatches",
                "/repos/owner/repo/actions/workflows/security.yml/dispatches",
                "/repos/owner/repo/actions/workflows/item6-hardening.yml/dispatches",
            ])

    def test_recorded_failed_workflow_is_not_retried(self):
        with (patch.object(recovery, "REPO", "owner/repo"),
              patch.object(recovery, "TOKEN", "token"),
              patch.object(recovery, "api", side_effect=[
                  {"object": {"sha": "b" * 40}},
                  {"total_count": 1, "workflow_runs": [{"name": "CI", "conclusion": "failure"}]},
                  {"total_count": 0, "workflow_runs": []},
                  None, None, None,
              ]) as api):
            self.assertTrue(recovery.recover())
            dispatched = [call.args[1] for call in api.call_args_list if call.args[0] == "POST"]
            self.assertNotIn("/repos/owner/repo/actions/workflows/ci.yml/dispatches", dispatched)
            self.assertEqual(len(dispatched), 3)

    def test_partial_listing_never_dispatches(self):
        with (patch.object(recovery, "REPO", "owner/repo"),
              patch.object(recovery, "TOKEN", "token"),
              patch.object(recovery, "api", side_effect=[
                  {"object": {"sha": "c" * 40}},
                  {"total_count": 101, "workflow_runs": []},
              ]) as api):
            self.assertFalse(recovery.recover())
            self.assertEqual(api.call_count, 2)

    def test_all_required_exact_commit_workflows_are_left_alone(self):
        names = [name for name, _ in recovery.REQUIRED_WORKFLOWS]
        runs = [{"name": name} for name in names]
        with (patch.object(recovery, "REPO", "owner/repo"),
              patch.object(recovery, "TOKEN", "token"),
              patch.object(recovery, "api", side_effect=[
                  {"object": {"sha": "d" * 40}},
                  {"total_count": 2, "workflow_runs": runs[:2]},
                  {"total_count": 2, "workflow_runs": runs[2:]},
              ]) as api):
            self.assertFalse(recovery.recover())
            self.assertEqual(api.call_count, 3)


if __name__ == "__main__":
    unittest.main()

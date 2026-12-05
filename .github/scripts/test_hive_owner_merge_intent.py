import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("GH_TOKEN", "unit-test")
os.environ.setdefault("REPO", "owner/repo")
import trusted_automation as trusted


class HiveOwnerMergeIntentTests(unittest.TestCase):
    sha = "a" * 40

    def check(self, reviews, comments=()):
        with (patch.object(trusted, "REPO", "owner/repo"),
              patch.object(trusted, "get", side_effect=[reviews, list(comments)]) as get):
            result = trusted.has_operator_risk_approval(12, self.sha, hive_merge_only=True)
        self.assertEqual(get.call_args_list[0].args, ("/repos/owner/repo/pulls/12/reviews?per_page=100&page=1",))
        return result

    def test_only_current_latest_owner_approval_can_queue_merge(self):
        now = datetime.now(timezone.utc)
        marked = {
            "user": {"login": "owner"}, "state": "APPROVED", "commit_id": self.sha,
            "submitted_at": (now - timedelta(minutes=2)).isoformat(),
            "body": f"<!-- hive-approved-merge:{self.sha} -->\nOwner note",
        }
        self.assertTrue(self.check([marked]))
        for update in (
            {"user": {"login": "outside"}},
            {"state": "DISMISSED"},
            {"commit_id": "b" * 40},
            {"submitted_at": (now - timedelta(days=8)).isoformat()},
            {"body": "Standard approval, no merge opt-in"},
        ):
            self.assertFalse(self.check([{**marked, **update}]))
        self.assertFalse(self.check([marked, {
            **marked, "state": "CHANGES_REQUESTED", "submitted_at": (now - timedelta(minutes=1)).isoformat(),
        }]))

    def test_manual_admission_queues_only_an_explicit_hive_approval(self):
        pr = {
            "number": 12, "head": {"sha": self.sha, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main"}, "labels": [], "state": "open",
        }
        with (patch.object(trusted, "REPO", "owner/repo"),
              patch.object(trusted, "pr_files", return_value=["src/settings.js"]),
              patch.object(trusted, "require_operator_risk_approval", return_value=False),
              patch.object(trusted, "all_required_checks_green", return_value=(True, "green")),
              patch.object(trusted, "current_head_unchanged", return_value=pr),
              patch.object(trusted, "set_admission_check") as status,
              patch.object(trusted, "has_operator_risk_approval", side_effect=[False, True]) as owner,
              patch.object(trusted, "add_labels") as label):
            trusted.admit_manual_pr(pr)
            status.assert_called_once()
            label.assert_not_called()
            trusted.admit_manual_pr(pr)
            label.assert_called_once_with(12, ["autonomy:admitted"])
            self.assertEqual(owner.call_args.kwargs, {"hive_merge_only": True})

    def test_exact_owner_comment_is_an_explicit_merge_intent(self):
        now = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        command = {"user": {"login": "owner"}, "created_at": now, "body": f"/risk-approve-and-merge {self.sha}"}
        self.assertTrue(self.check([], [command]))
        self.assertFalse(self.check([], [{**command, "body": f"/risk-approve {self.sha}"}]))
        self.assertFalse(self.check([], [{**command, "user": {"login": "outside"}}]))

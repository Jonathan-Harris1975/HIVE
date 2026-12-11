"""Behavioural safety tests for PR-only branch automation; no network access required."""
import copy
import importlib.util
import inspect
import io
import os
import urllib.error
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("GH_TOKEN", "test-token")
os.environ.setdefault("GITHUB_REPOSITORY", "owner/repo")

spec = importlib.util.spec_from_file_location(
    "branch_controller", Path(__file__).with_name("branch_pr_automation.py")
)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


class BranchSafety(unittest.TestCase):
    def setUp(self):
        self.config = patch.multiple(
            m,
            REPO="owner/repo",
            DEFAULT_BRANCH="main",
            REPAIR_APP_LOGIN="repair[bot]",
        )
        self.config.start()
        self.addCleanup(self.config.stop)
        self.pr = {
            "number": 7,
            "state": "open",
            "draft": False,
            "user": {"login": "repair[bot]"},
            "head": {
                "ref": "fix/example",
                "sha": "a" * 40,
                "repo": {"full_name": "owner/repo"},
            },
            "base": {"ref": "main"},
            "labels": [{"name": m.MANAGED_LABEL}],
        }

    def test_branch_namespaces(self):
        for name in ["fix/x", "feat/x", "chore/x", "ci/x", "work/x", "codex/x/y"]:
            self.assertTrue(m.allowed_branch(name), name)
        for name in [
            "main",
            "autonomy/repair-1",
            "renovate/x",
            "dependabot/x",
            "merge-queue/retired/x",
            "tmp/x",
            "internal/x",
            "fix/",
            "fix/a..b",
            "fix/a//b",
            "fix/x;echo",
        ]:
            self.assertFalse(m.allowed_branch(name), name)

    def test_duplicate_matching_requires_same_repo_and_target(self):
        fork = copy.deepcopy(self.pr)
        fork["head"]["repo"]["full_name"] = "fork/repo"
        other = copy.deepcopy(self.pr)
        other["base"]["ref"] = "release"
        self.assertIsNone(m.exact_open_pr([fork, other], "fix/example"))
        self.assertEqual(m.exact_open_pr([fork, other, self.pr], "fix/example")["number"], 7)
        with self.assertRaises(RuntimeError):
            m.exact_open_pr([self.pr, copy.deepcopy(self.pr)], "fix/example")

    def test_existing_human_pr_is_reused_without_adoption(self):
        existing = copy.deepcopy(self.pr)
        existing["user"]["login"] = "owner"
        with (
            patch.object(m, "branch_signal_candidate", return_value=("fix/example", "a" * 40)),
            patch.object(m, "list_open_prs", return_value=[existing]),
            patch.object(m, "add_label") as label,
            patch.object(m, "post") as post,
        ):
            m.create_or_reuse_pr()
        label.assert_not_called()
        post.assert_not_called()

    def test_existing_repair_app_pr_recovers_managed_label(self):
        existing = copy.deepcopy(self.pr)
        existing["labels"] = []
        with (
            patch.object(m, "branch_signal_candidate", return_value=("fix/example", "a" * 40)),
            patch.object(m, "list_open_prs", return_value=[existing]),
            patch.object(m, "add_label") as label,
            patch.object(m, "post") as post,
        ):
            m.create_or_reuse_pr()
        label.assert_called_once_with(7)
        post.assert_not_called()

    def test_created_pr_is_labelled_but_never_merged(self):
        created = copy.deepcopy(self.pr)
        with (
            patch.object(m, "branch_signal_candidate", return_value=("codex/change", "a" * 40)),
            patch.object(m, "list_open_prs", return_value=[]),
            patch.object(m, "nonempty_pr_base", return_value="b" * 40),
            patch.object(m, "pr_refs_still_current", return_value=True),
            patch.object(m, "pr_metadata", return_value=("title", "body")),
            patch.object(m, "post", return_value=created) as post,
            patch.object(m, "add_label") as label,
        ):
            m.create_or_reuse_pr()
        self.assertIn("/pulls", post.call_args.args[0])
        label.assert_called_once_with(7)

    def test_recovery_does_not_run_on_push(self):
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "push"}), patch.object(m, "get") as get:
            m.recover_branch_signals()
        get.assert_not_called()

    def test_scheduled_recovery_recreates_missing_ahead_branch_pr(self):
        branch_sha = "b" * 40

        def fake_get(path):
            if "/branches?" in path:
                return [{"name": "fix/lost-signal", "commit": {"sha": branch_sha}}]
            if "/pulls?state=open" in path:
                return []
            if "/pulls?" in path and "state=closed" in path:
                return []
            if "/compare/" in path:
                return {"ahead_by": 1}
            raise AssertionError(path)

        with (
            patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}),
            patch.object(m, "get", side_effect=fake_get),
            patch.object(m, "create_or_reuse_pr") as create,
        ):
            m.recover_branch_signals()
        create.assert_called_once_with(("fix/lost-signal", branch_sha))

    def test_transient_github_compare_get_retries(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                return b'{"ahead_by": 1}'
        error = urllib.error.HTTPError("https://api.github.com/test", 500, "Server Error", {}, io.BytesIO(b"diff temporarily unavailable"))
        with patch.object(m.urllib.request, "urlopen", side_effect=[error, Response()]) as opened, patch.object(m.time, "sleep") as sleep:
            self.assertEqual(m.get("/repos/owner/repo/compare/main...fix/example")["ahead_by"], 1)
        self.assertEqual(opened.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_primary_rate_limit_does_not_spin(self):
        err = urllib.error.HTTPError("https://api.github.com/test", 429, "Too Many Requests", {"X-RateLimit-Remaining":"0"}, io.BytesIO(b"rate limited"))
        with patch.object(m.urllib.request, "urlopen", side_effect=err) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError) as caught:
                m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_exhausted_transport_errors_use_api_error_contract(self):
        errors = [urllib.error.URLError("temporary connection failure") for _ in range(4)]
        with patch.object(m.urllib.request, "urlopen", side_effect=errors) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError) as caught:
                m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(caught.exception.status, 0)
        self.assertEqual(opened.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])

    def test_permanent_get_failure_is_not_retried(self):
        error = urllib.error.HTTPError("https://api.github.com/test", 404, "Not Found", {}, io.BytesIO(b"missing"))
        with patch.object(m.urllib.request, "urlopen", side_effect=error) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError):
                m.get("/repos/owner/repo/branches/missing")
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_mutating_post_failure_is_not_retried(self):
        error = urllib.error.HTTPError("https://api.github.com/test", 500, "Server Error", {}, io.BytesIO(b"failed"))
        with patch.object(m.urllib.request, "urlopen", side_effect=error) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError):
                m.post("/repos/owner/repo/pulls", {"title":"test"})
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_repeated_transient_error_is_bounded(self):
        def error():
            return urllib.error.HTTPError("https://api.github.com/test", 503, "Unavailable", {}, io.BytesIO(b"temporary"))
        with patch.object(m.urllib.request, "urlopen", side_effect=[error() for _ in range(4)]) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError):
                m.get("/repos/owner/repo/compare/main...fix/example")
        self.assertEqual(opened.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1,2,4])

    def test_controller_contains_no_merge_authority(self):
        source = inspect.getsource(m)
        for forbidden in (
            "enablePullRequestAutoMerge",
            "disablePullRequestAutoMerge",
            "gh\", \"pr\", \"merge",
            "enable_native_auto_merge",
            "reconcile_managed_prs",
            "native_merge_policy",
        ):
            self.assertNotIn(forbidden, source)


BASE = "a" * 40
HEAD = "b" * 40
BASE_TREE = "c" * 40
HEAD_TREE = "d" * 40
SAME_TREE = (BASE_TREE, BASE_TREE)
CHANGE = {"files": [{"filename": "src/example.py", "status": "modified"}]}


class NoopPrTests(unittest.TestCase):
    def run_controller(self, trees=(BASE_TREE, HEAD_TREE), diff=CHANGE, current_head=HEAD, current_base=BASE):
        with (
            patch.object(m, "branch_signal_candidate", return_value=("fix/example", HEAD)),
            patch.object(m, "list_open_prs", return_value=[]),
            patch.object(m, "ref_commit", side_effect=[(BASE, trees[0]), (HEAD, trees[1]),
                                                       (current_head, trees[1]), (current_base, trees[0])]),
            patch.object(m, "get", return_value=diff) as get,
            patch.object(m, "pr_metadata", return_value=("title", "body")),
            patch.object(m, "post", return_value={"number": 7}) as post,
            patch.object(m, "add_label"),
        ):
            m.create_or_reuse_pr()
        return get, post

    def test_diverged_branch_with_identical_tree_never_opens_a_pr(self):
        get, post = self.run_controller(trees=SAME_TREE, diff={"ahead_by": 18, "behind_by": 2, "files": []})
        get.assert_not_called()
        post.assert_not_called()

    def test_behind_only_or_missing_comparison_is_not_positive_evidence(self):
        for diff in ({"files": []}, {"ahead_by": 18}, None):
            with self.subTest(diff=diff):
                _, post = self.run_controller(diff=diff)
                post.assert_not_called()

    def test_nonempty_immutable_diff_opens_one_pr(self):
        get, post = self.run_controller()
        self.assertTrue(get.call_args.args[0].endswith(f"/compare/{BASE}...{HEAD}"))
        post.assert_called_once()

    def test_head_or_base_moving_after_comparison_blocks_creation(self):
        for kwargs in ({"current_head": "1" * 40}, {"current_base": "2" * 40}):
            with self.subTest(**kwargs):
                _, post = self.run_controller(**kwargs)
                post.assert_not_called()

    def test_incomplete_commit_identity_fails_closed(self):
        with patch.object(m, "get", return_value={"sha": BASE, "commit": {}}):
            self.assertIsNone(m.ref_commit("main"))


if __name__ == "__main__":
    unittest.main()

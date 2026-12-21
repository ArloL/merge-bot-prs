import unittest
from unittest import mock

import merge_bot_prs
from merge_bot_prs import GhError

HEAD = "a" * 40
RUNNING = {"name": "main", "status": "IN_PROGRESS", "conclusion": ""}
PASSED = {"name": "main", "status": "COMPLETED", "conclusion": "SUCCESS"}
FAILED = {"name": "main", "status": "COMPLETED", "conclusion": "FAILURE"}


def make_pr(**overrides):
    return {
        "id": "PR_1",
        "number": 1,
        "repository": "ArloL/x",
        "label": "[ArloL/x#1]",
        "author": {"login": "app/renovate"},
        "autoMergeRequest": None,
        "baseRefName": "main",
        "body": "",
        "headRefOid": HEAD,
        "mergeStateStatus": "BLOCKED",
        "state": "OPEN",
        "statusCheckRollup": [RUNNING],
        **overrides,
    }


class TestCase(unittest.TestCase):
    def setUp(self):
        self.patch("log")

    def patch(self, name, **kwargs):
        patcher = mock.patch.object(merge_bot_prs, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()


class CanAutoMergeTest(TestCase):
    def check(self, expected, **overrides):
        self.assertIs(merge_bot_prs.can_auto_merge(make_pr(**overrides)), expected)

    def test_blocked_with_running_check(self):
        self.check(True)

    def test_blocked_on_code_scanning_only(self):
        self.check(True, statusCheckRollup=[PASSED])

    def test_other_states(self):
        for state in ("CLEAN", "UNSTABLE", "UNKNOWN", "DIRTY", "DRAFT"):
            with self.subTest(state):
                self.check(False, mergeStateStatus=state)

    def test_failed_check(self):
        self.check(False, statusCheckRollup=[RUNNING, FAILED])

    def test_pending_commit_status(self):
        status = {"context": "renovate/stability-days", "state": "PENDING"}
        self.check(False, statusCheckRollup=[RUNNING, status])

    def test_bot_is_rebasing(self):
        self.check(False, body="- [x] <!-- rebase-check -->")


class EnableAutoMergeTest(TestCase):
    ENABLED = {"enabledAt": "2026-12-21T00:00:00Z"}

    def setUp(self):
        super().setUp()
        self.verify = self.patch("verify_pr", return_value=None)
        self.run_gh = self.patch("run_gh", return_value="")

    def test_enables_pinned_to_head(self):
        self.assertTrue(merge_bot_prs.enable_auto_merge(make_pr()))
        self.run_gh.assert_called_once()
        args = self.run_gh.call_args.args[0]
        self.assertEqual(args[:2], ["api", "graphql"])
        self.assertIn(f"head={HEAD}", args)
        self.assertIn("id=PR_1", args)
        query = next(arg for arg in args if arg.startswith("query="))
        self.assertIn("enablePullRequestAutoMerge", query)
        self.assertIn("mergeMethod: REBASE", query)
        self.assertIn("expectedHeadOid: $head", query)

    def test_ineligible_pr_is_not_enabled(self):
        for overrides in ({"mergeStateStatus": "CLEAN"}, {"state": "MERGED"}):
            with self.subTest(overrides):
                self.assertFalse(merge_bot_prs.enable_auto_merge(make_pr(**overrides)))
        self.run_gh.assert_not_called()

    def test_refused_pr_is_not_enabled(self):
        self.verify.return_value = "workflow-edited"
        self.assertFalse(merge_bot_prs.enable_auto_merge(make_pr()))
        self.run_gh.assert_not_called()

    def test_already_enabled(self):
        pr = make_pr(autoMergeRequest=self.ENABLED)
        self.assertTrue(merge_bot_prs.enable_auto_merge(pr))
        self.run_gh.assert_not_called()

    def test_pushed_to_after_enabling(self):
        for refusal in ("foreign-commit", "unsigned-commit"):
            with self.subTest(refusal):
                self.run_gh.reset_mock()
                self.verify.return_value = refusal
                pr = make_pr(autoMergeRequest=self.ENABLED)
                self.assertFalse(merge_bot_prs.enable_auto_merge(pr))
                self.run_gh.assert_called_once_with(
                    ["pr", "merge", "1", "--repo", "ArloL/x", "--disable-auto"],
                    label="[ArloL/x#1]")

    def test_hand_enabled_stays_on(self):
        self.verify.return_value = "workflow-edited"
        merge_bot_prs.enable_auto_merge(make_pr(autoMergeRequest=self.ENABLED))
        self.run_gh.assert_not_called()

    def test_gh_error_is_not_fatal(self):
        for failing in (self.run_gh, self.verify):
            with self.subTest(failing):
                failing.side_effect = GhError("nope")
                self.assertFalse(merge_bot_prs.enable_auto_merge(make_pr()))
                failing.side_effect = None


class GetPrTest(TestCase):
    def test_requests_auto_merge_fields(self):
        run_gh = self.patch("run_gh", return_value="{}")
        merge_bot_prs.get_pr(make_pr())
        args = run_gh.call_args.args[0]
        fields = args[args.index("--json") + 1].split(",")
        self.assertLessEqual({"id", "autoMergeRequest"}, set(fields))


if __name__ == "__main__":
    unittest.main()

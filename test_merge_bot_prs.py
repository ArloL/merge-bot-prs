import contextlib
import json
import unittest
from unittest import mock

import merge_bot_prs
from merge_bot_prs import GhError

HEAD = "a" * 40
RUNNING = {"name": "main", "status": "IN_PROGRESS", "conclusion": ""}
PASSED = {"name": "main", "status": "COMPLETED", "conclusion": "SUCCESS"}
FAILED = {"name": "main", "status": "COMPLETED", "conclusion": "FAILURE"}
ENABLED = {"enabledAt": "2026-12-21T00:00:00Z"}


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
        self.armed = self.patch("_armed", new=set())
        self.builds = self.patch("_builds", new={})
        self.track_base_build = self.patch("track_base_build")
        self.watch_base_build = self.patch("watch_base_build", return_value=None)
        self.pushes_tags = self.patch("pushes_tags", return_value=True)
        self.clear_notification = self.patch("clear_notification")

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
        pr = make_pr(autoMergeRequest=ENABLED)
        self.assertTrue(merge_bot_prs.enable_auto_merge(pr))
        self.run_gh.assert_not_called()

    def test_pushed_to_after_enabling(self):
        for refusal in ("foreign-commit", "unsigned-commit", "changes-requested"):
            with self.subTest(refusal):
                self.run_gh.reset_mock()
                self.verify.return_value = refusal
                pr = make_pr(autoMergeRequest=ENABLED)
                self.assertFalse(merge_bot_prs.enable_auto_merge(pr))
                self.run_gh.assert_called_once_with(
                    ["pr", "merge", "1", "--repo", "ArloL/x", "--disable-auto"],
                    label="[ArloL/x#1]")

    def test_hand_enabled_stays_on(self):
        self.verify.return_value = "workflow-edited"
        merge_bot_prs.enable_auto_merge(make_pr(autoMergeRequest=ENABLED))
        self.run_gh.assert_not_called()

    def test_gh_error_is_not_fatal(self):
        for failing in (self.run_gh, self.verify):
            with self.subTest(failing):
                failing.side_effect = GhError("nope")
                self.assertFalse(merge_bot_prs.enable_auto_merge(make_pr()))
                failing.side_effect = None


class WaitForCiTest(TestCase):
    def setUp(self):
        super().setUp()
        self.patch("time")
        self.get_pr = self.patch("get_pr")
        self.enable = self.patch("enable_auto_merge")

    def test_enables_once_after_first_poll(self):
        polls = [make_pr(poll=n) for n in range(3)]
        done = make_pr(statusCheckRollup=[PASSED])
        self.get_pr.side_effect = [*polls, done]
        self.assertIs(merge_bot_prs.wait_for_ci(make_pr()), done)
        self.enable.assert_called_once_with(polls[1])

    def test_waits_until_eligible(self):
        polls = [make_pr(), make_pr(mergeStateStatus="UNKNOWN"), make_pr(poll=3)]
        self.get_pr.side_effect = [*polls, make_pr(statusCheckRollup=[PASSED])]
        merge_bot_prs.wait_for_ci(make_pr())
        self.enable.assert_called_once_with(polls[2])

    def test_checks_pr_that_already_has_auto_merge(self):
        polls = [make_pr(mergeStateStatus="UNKNOWN", autoMergeRequest=ENABLED)
                 for _ in range(2)]
        self.get_pr.side_effect = [*polls, make_pr(statusCheckRollup=[PASSED])]
        merge_bot_prs.wait_for_ci(make_pr())
        self.enable.assert_called_once_with(polls[1])

    def wait_with_pending_status(self):
        run_gh = self.patch("run_gh", return_value="")
        status = {"context": "renovate/stability-days", "state": "PENDING"}
        pending = make_pr(statusCheckRollup=[RUNNING, status],
                          autoMergeRequest=ENABLED)
        self.get_pr.side_effect = [pending, make_pr(statusCheckRollup=[PASSED])]
        merge_bot_prs.wait_for_ci(make_pr())
        return run_gh

    def test_late_pending_status_disarms(self):
        self.armed.add(("ArloL/x", 1))
        run_gh = self.wait_with_pending_status()
        run_gh.assert_called_once()
        self.assertIn("--disable-auto", run_gh.call_args.args[0])
        self.assertEqual(self.armed, set())

    def test_late_pending_status_leaves_hand_enabled_on(self):
        self.wait_with_pending_status().assert_not_called()

    def test_real_failure_ends_the_wait_for_a_mac(self):
        mac = {**RUNNING, "name": "macos"}
        red = make_pr(statusCheckRollup=[mac, {**FAILED, "name": "linux"}])
        self.get_pr.side_effect = [red]
        self.assertIs(merge_bot_prs.wait_for_ci(make_pr()), red)

    def test_lost_job_does_not_end_the_wait(self):
        lost = {**FAILED, "name": "macos", "conclusion": "CANCELLED"}
        collateral = {**FAILED, "name": "main.required-status-check"}
        done = make_pr(statusCheckRollup=[PASSED])
        self.get_pr.side_effect = [
            make_pr(statusCheckRollup=[RUNNING, lost, collateral]), done]
        self.assertIs(merge_bot_prs.wait_for_ci(make_pr()), done)

    def test_merged_by_github_while_waiting(self):
        merged = make_pr(state="MERGED")
        self.get_pr.side_effect = [make_pr(), merged]
        self.assertIs(merge_bot_prs.wait_for_ci(make_pr()), merged)


class MergePrTest(TestCase):
    def test_merge_already_in_progress_is_retried(self):
        self.patch("time")
        run = self.patch("subprocess").run
        run.side_effect = [
            mock.Mock(returncode=1, stderr="GraphQL: Merge already in progress "
                                           "(mergePullRequest)"),
            mock.Mock(returncode=0, stderr=""),
        ]
        self.assertEqual(merge_bot_prs.merge_pr(make_pr()), "merged")

    def test_base_branch_modified_is_retried(self):
        self.patch("time")
        self.patch("subprocess").run.side_effect = [
            mock.Mock(returncode=1, stderr="Base branch was modified. Review and "
                                           "try the merge again."),
            mock.Mock(returncode=0, stderr=""),
        ]
        self.assertEqual(merge_bot_prs.merge_pr(make_pr()), "merged")

    def fail_merge(self, merged):
        self.patch("subprocess").run.return_value = mock.Mock(
            returncode=1, stderr="Pull Request is not mergeable")
        self.patch("run_gh", return_value=f"{merged}\n")
        return merge_bot_prs.merge_pr(make_pr())

    def test_error_on_a_merged_pr_is_merged(self):
        self.assertEqual(self.fail_merge("true"), "merged")

    def test_error_on_an_unmerged_pr_is_raised(self):
        with self.assertRaises(GhError):
            self.fail_merge("false")


class ProcessPrTest(TestCase):
    def test_already_merged_pr_is_left_alone(self):
        files = self.patch("changed_workflow_files")
        self.assertEqual(merge_bot_prs.process_pr(make_pr(state="MERGED")), "merged")
        files.assert_not_called()

    def test_tampered_pr_loses_auto_merge(self):
        pr = make_pr(mergeStateStatus="CLEAN", statusCheckRollup=[PASSED],
                     autoMergeRequest=ENABLED)
        self.patch("get_pr", return_value=pr)
        self.patch("changed_workflow_files", return_value=[])
        self.patch("verify_pr", return_value="foreign-commit")
        run_gh = self.patch("run_gh", return_value="")
        self.assertEqual(merge_bot_prs.process_pr(pr), "unsafe-foreign-commit")
        self.assertIn("--disable-auto", run_gh.call_args.args[0])


class RebaseRequestedTest(TestCase):
    TICKED = "- [x] <!-- rebase-check -->"

    def setUp(self):
        super().setUp()
        self.slept = 0
        self.patch("changed_workflow_files", return_value=[])
        self.patch("compare_counts", return_value=(1, 1))
        patcher = mock.patch.object(merge_bot_prs.time, "sleep", side_effect=self.sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sleep(self, seconds):
        self.slept += seconds
        if self.slept > 24 * 60 * 60:
            self.fail("waits forever")

    def process(self, **overrides):
        pr = make_pr(**overrides)
        self.patch("get_pr", return_value=pr)
        return merge_bot_prs.process_pr(pr)

    def test_conflicted_renovate_pr_is_not_waited_for(self):
        self.assertEqual(
            self.process(body=self.TICKED, mergeStateStatus="DIRTY"), "dirty")
        self.assertEqual(self.slept, 0)

    def test_conflict_hidden_by_unknown_is_not_waited_for(self):
        dirty = make_pr(body=self.TICKED, mergeStateStatus="DIRTY")
        self.patch("get_pr", return_value=dirty)
        self.assertEqual(
            merge_bot_prs.process_pr({**dirty, "mergeStateStatus": "UNKNOWN"}), "dirty")
        self.assertLess(self.slept, 60)

    def test_wait_is_bounded(self):
        dependabot = {"author": {"login": "app/dependabot"},
                      "body": "Dependabot is rebasing this PR", "mergeStateStatus": "DIRTY"}
        for overrides in ({"body": self.TICKED, "mergeStateStatus": "BEHIND"},
                          {"body": "", "mergeStateStatus": "BEHIND"}, dependabot):
            with self.subTest(overrides):
                self.slept = 0
                self.patch("get_pr", return_value=make_pr(**overrides))
                self.assertIsNone(merge_bot_prs.wait_for_rebase(make_pr(**overrides)))
                self.assertEqual(self.slept, 30 * 60)

    def test_giving_up_is_an_outcome(self):
        self.assertEqual(
            self.process(body=self.TICKED, mergeStateStatus="BEHIND"), "rebase-stalled")


class ClearNotificationTest(unittest.TestCase):
    MERGED = "2026-12-24T09:40:00Z"
    BEFORE = "2026-12-24T08:00:00Z"
    AFTER = "2026-12-24T09:40:01Z"

    def setUp(self):
        for name in ("log", "run_gh", "paginated", "mark_done"):
            patcher = mock.patch.object(merge_bot_prs, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(merge_bot_prs.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        self.run_gh.return_value = self.MERGED + "\n"

    def thread(self, number, updated_at=AFTER):
        return {"id": str(number), "updated_at": updated_at, "subject": {
            "url": f"https://api.github.com/repos/ArloL/x/pulls/{number}"}}

    def cleared(self):
        merge_bot_prs.clear_notification(make_pr())
        return [call.args[0]["id"] for call in self.mark_done.call_args_list]

    def test_only_the_pr_itself(self):
        no_url = {"id": "9", "updated_at": self.AFTER, "subject": {"url": None}}
        self.paginated.return_value = [no_url, self.thread(11), self.thread(1)]
        self.assertEqual(self.cleared(), ["1"])
        self.sleep.assert_not_called()

    def test_waits_for_the_merge_to_reach_it(self):
        self.paginated.side_effect = [[], [self.thread(1, self.BEFORE)], [self.thread(1)]]
        self.assertEqual(self.cleared(), ["1"])
        self.assertEqual(self.sleep.call_count, 2)

    def test_clears_an_old_one_after_waiting(self):
        self.paginated.return_value = [self.thread(1, self.BEFORE)]
        self.assertEqual(self.cleared(), ["1"])

    def test_no_notification(self):
        self.paginated.return_value = []
        self.assertEqual(self.cleared(), [])

    def test_error_does_not_escape(self):
        for error in (GhError("nope"), ValueError("bad json")):
            with self.subTest(error):
                self.paginated.side_effect = error
                self.assertEqual(self.cleared(), [])


class ClearAfterMergeTest(TestCase):
    def test_only_merged_prs(self):
        self.patch("get_pr", return_value=make_pr())
        process = self.patch("process_pr")
        for outcome, calls in (("merged", 1), ("closed", 0), ("ci-failed", 0)):
            with self.subTest(outcome):
                self.clear_notification.reset_mock()
                process.return_value = outcome
                merge_bot_prs.process_and_log(found(1))
                self.assertEqual(self.clear_notification.call_count, calls)


class PushesTagsTest(unittest.TestCase):
    def setUp(self):
        merge_bot_prs.pushes_tags.cache_clear()
        self.addCleanup(merge_bot_prs.pushes_tags.cache_clear)
        patcher = mock.patch.object(merge_bot_prs, "run_gh")
        self.run_gh = patcher.start()
        self.addCleanup(patcher.stop)

    def test_count_decides(self):
        for output, expected in (("1\n", True), ("0\n", False)):
            with self.subTest(output):
                merge_bot_prs.pushes_tags.cache_clear()
                self.run_gh.return_value = output
                self.assertIs(merge_bot_prs.pushes_tags("ArloL/x"), expected)

    def test_asks_once_per_repository(self):
        self.run_gh.return_value = "0\n"
        for repository in ("ArloL/x", "ArloL/x", "ArloL/y"):
            merge_bot_prs.pushes_tags(repository)
        self.assertEqual(self.run_gh.call_count, 2)

    def test_error_is_asked_again(self):
        self.run_gh.side_effect = [GhError("nope"), "1\n"]
        with self.assertRaises(GhError):
            merge_bot_prs.pushes_tags("ArloL/x")
        self.assertIs(merge_bot_prs.pushes_tags("ArloL/x"), True)


class UpFrontRebaseTest(TestCase):
    def setUp(self):
        super().setUp()
        self.patch("changed_workflow_files", return_value=["w"])
        self.rebase = self.patch("rebase_when_behind", return_value=None)
        self.pr = make_pr(mergeStateStatus="CLEAN", statusCheckRollup=[PASSED])
        self.patch("wait_for_clean", return_value={**self.pr, "state": "MERGED"})

    def test_repo_with_tags_is_rebased(self):
        self.assertEqual(merge_bot_prs.process_pr(self.pr), "rebase-stalled")

    def test_repo_without_tags_is_not(self):
        self.pushes_tags.return_value = False
        self.assertEqual(merge_bot_prs.process_pr(self.pr), "merged")
        self.rebase.assert_not_called()

    def test_failed_lookup_does_not_merge(self):
        self.pushes_tags.side_effect = GhError("nope")
        with self.assertRaises(GhError):
            merge_bot_prs.process_pr(self.pr)


def found(number):
    """A PR as get_all_prs returns it."""
    return {"number": number, "repository": "ArloL/x", "label": f"[ArloL/x#{number}]"}


class OrderTest(TestCase):
    def setUp(self):
        super().setUp()
        self.workflow = {1}
        self.patch("changed_workflow_files",
                   side_effect=lambda pr: ["w"] if pr["number"] in self.workflow else [])
        self.get_pr = self.patch(
            "get_pr", side_effect=lambda pr: make_pr(number=pr["number"]))
        self.calls = []
        self.patch("enable_auto_merge",
                   side_effect=lambda pr: self.calls.append(("enable", pr["number"])))
        self.patch("process_pr", side_effect=self.process)

    def process(self, pr, debug=False):
        self.calls.append(("process", pr["number"]))
        return "merged"

    def test_split_keeps_order(self):
        self.workflow = {1, 3}
        first, last = merge_bot_prs.split_by_coordination([found(n) for n in (1, 2, 3, 4)])
        self.assertEqual([pr["number"] for pr in first], [2, 4])
        self.assertEqual([pr["number"] for pr in last], [1, 3])

    def test_nothing_is_coordinated_without_tags(self):
        self.workflow = {1, 3}
        self.pushes_tags.return_value = False
        first, last = merge_bot_prs.split_by_coordination([found(n) for n in (1, 2, 3)])
        self.assertEqual([pr["number"] for pr in first], [1, 2, 3])
        self.assertEqual(last, [])

    def test_failed_tag_lookup_goes_last(self):
        self.pushes_tags.side_effect = GhError("nope")
        first, last = merge_bot_prs.split_by_coordination([found(1), found(2)])
        self.assertEqual([pr["number"] for pr in first], [2])
        self.assertEqual([pr["number"] for pr in last], [1])

    def test_lookup_error_goes_last(self):
        def lookup(pr):
            if pr["number"] == 1:
                raise GhError("nope")
            return []
        self.patch("changed_workflow_files", side_effect=lookup)
        first, last = merge_bot_prs.split_by_coordination([found(1), found(2)])
        self.assertEqual([pr["number"] for pr in first], [2])
        self.assertEqual([pr["number"] for pr in last], [1])

    def test_enables_whole_first_group_before_processing(self):
        merge_bot_prs.process_repository([found(1), found(2), found(3)])
        self.assertEqual(self.calls, [("enable", 2), ("enable", 3), ("process", 2),
                                      ("process", 3), ("process", 1)])

    def test_error_while_enabling_keeps_the_tally(self):
        def get_pr(pr):
            if pr["number"] == 2:
                raise GhError("nope")
            return make_pr(number=pr["number"])
        self.get_pr.side_effect = get_pr
        results = merge_bot_prs.process_repository([found(1), found(2), found(3)])
        self.assertEqual([(label, outcome) for label, outcome, _ in results],
                         [("[ArloL/x#2]", "error-gh"), ("[ArloL/x#3]", "merged"),
                          ("[ArloL/x#1]", "merged")])


class WorkflowPrTest(TestCase):
    """Only one workflow PR per repo may have auto-merge at a time."""

    def setUp(self):
        super().setUp()
        self.patch("changed_workflow_files", return_value=["w"])
        self.get_pr = self.patch(
            "get_pr", side_effect=lambda pr: make_pr(number=pr["number"]))
        self.process = self.patch("process_pr")
        self.run_gh = self.patch("run_gh", return_value="")

    def test_unmerged_pr_is_disarmed_before_the_next(self):
        def process(pr, debug=False):
            if pr["number"] == 2:
                self.assertIn("--disable-auto", self.run_gh.call_args.args[0])
                return "merged"
            self.armed.add(("ArloL/x", 1))
            raise merge_bot_prs.CiTimeout("slow")
        self.process.side_effect = process
        results = merge_bot_prs.process_repository([found(1), found(2)])
        self.assertEqual([outcome for _, outcome, _ in results], ["ci-timeout", "merged"])
        self.run_gh.assert_called_once()

    def test_pr_armed_by_an_earlier_run_goes_first(self):
        self.get_pr.side_effect = lambda pr: make_pr(
            number=pr["number"],
            autoMergeRequest=ENABLED if pr["number"] == 2 else None)
        self.process.return_value = "merged"
        results = merge_bot_prs.process_repository([found(1), found(2)])
        self.assertEqual([label for label, _, _ in results], ["[ArloL/x#2]", "[ArloL/x#1]"])


class PlanningTest(TestCase):
    """Which PR goes when, and which of them wait for a Mac slot."""

    def setUp(self):
        super().setUp()
        self.views = {}
        self.behind = set()
        self.workflow = {1, 2, 3}
        self.patch("get_pr", side_effect=lambda pr: self.views[pr["number"]])
        self.patch("changed_workflow_files",
                   side_effect=lambda pr: ["w"] if pr["number"] in self.workflow else [])
        self.patch("is_behind", side_effect=lambda pr: pr["number"] in self.behind)
        self.patch("enable_auto_merge")
        self.slots = self.patch("_mac_slots")
        self.held = False
        self.slots.acquire.side_effect = lambda **_: self.hold(True)
        self.slots.release.side_effect = lambda: self.hold(False)
        self.calls = []
        self.patch("process_pr", side_effect=self.process)

    def hold(self, held):
        self.held = held
        return True

    def process(self, pr, debug=False):
        self.calls.append((pr["number"], self.held))
        return "merged"

    def view(self, number, *checks, **overrides):
        self.views[number] = make_pr(
            number=number, statusCheckRollup=list(checks), **overrides)

    def run_all(self):
        merge_bot_prs.process_repository([found(n) for n in sorted(self.views)])
        return self.calls

    def test_ready_pr_goes_first_and_needs_no_slot(self):
        lost = {"name": "macos", "status": "COMPLETED", "conclusion": "CANCELLED"}
        self.view(1, lost)
        self.view(2, PASSED)
        self.view(3, PASSED)
        self.behind = {2}
        self.assertEqual(self.run_all(), [(3, False), (1, True), (2, True)])
        self.assertFalse(self.held)

    def test_ready_pr_does_not_overtake_an_armed_one(self):
        self.view(1, PASSED)
        self.view(2, RUNNING, autoMergeRequest=ENABLED)
        self.assertEqual([number for number, _ in self.run_all()], [2, 1])

    def test_repo_without_macs_takes_no_slot(self):
        self.view(1, RUNNING)
        self.assertEqual(self.run_all(), [(1, False)])

    def test_green_pr_without_workflow_change_needs_no_slot(self):
        self.workflow = set()
        self.view(1, {**PASSED, "name": "macos"})
        self.view(2, {**RUNNING, "name": "macos"})
        self.assertEqual(self.run_all(), [(1, False), (2, True)])

    def test_superseded_series_goes_last_even_if_ready(self):
        self.view(1, PASSED, headRefName="renovate/a-2611.x")
        self.view(2, RUNNING, headRefName="renovate/a-2612.x")
        self.view(3, RUNNING, headRefName="renovate/b-2.x")
        self.assertEqual([number for number, _ in self.run_all()], [2, 3, 1])

    def test_slot_is_released_after_an_error(self):
        self.patch("process_pr", side_effect=ValueError("boom"))
        self.view(1, {**RUNNING, "name": "macos"})
        self.run_all()
        self.slots.release.assert_called_once()

    def test_series_compare_as_numbers(self):
        views = {n: {"headRefName": f"renovate/a-{v}.x"}
                 for n, v in enumerate(("3.9", "3.10", "3.10"))}
        self.assertEqual(merge_bot_prs.superseded_numbers(views), {0})


class BuildSlotTest(TestCase):
    def setUp(self):
        super().setUp()
        self.patch("_builds_checked", new=float("-inf"))
        self.time = self.patch("time")
        self.now = 10000
        self.time.monotonic.side_effect = lambda: self.now
        self.time.sleep.side_effect = self.sleep
        self.open = {"a", "b", "c"}
        self.has_open_jobs = self.patch(
            "has_open_jobs", side_effect=lambda build: build[1] in self.open)

    def sleep(self, seconds):
        self.now += seconds
        if self.now >= 10300:
            self.open.discard("b")

    def fill(self, age=120):
        for sha in ("a", "b", "c"):
            self.builds["ArloL/x", sha] = self.now - age

    def test_free_slot_is_taken_at_once(self):
        with merge_bot_prs.build_slot(make_pr()) as waited:
            self.assertFalse(waited)
            self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.builds, {})

    def test_waits_until_a_build_finishes(self):
        self.fill()
        with merge_bot_prs.build_slot(make_pr()) as waited:
            self.assertTrue(waited)
            self.assertGreaterEqual(self.now, 10300)
            self.assertNotIn(("ArloL/x", "b"), self.builds)

    def test_build_without_jobs_yet_counts(self):
        self.open = set()
        self.fill(age=0)
        with merge_bot_prs.build_slot(make_pr()):
            self.assertGreaterEqual(self.now, 10000 + merge_bot_prs.BUILD_MIN_AGE)

    def test_stuck_build_is_dropped(self):
        self.fill(age=merge_bot_prs.BUILD_MAX_AGE)
        with merge_bot_prs.build_slot(make_pr()) as waited:
            self.assertFalse(waited)

    def test_unreadable_build_still_counts(self):
        self.fill()
        self.has_open_jobs.side_effect = GhError("nope")
        merge_bot_prs.drop_finished_builds()
        self.assertEqual(len(self.builds), 3)

    def test_slot_is_freed_after_an_error(self):
        with self.assertRaises(ValueError), merge_bot_prs.build_slot(make_pr()):
            raise ValueError("boom")
        self.assertEqual(self.builds, {})


class OpenJobsTest(TestCase):
    def check(self, expected, *checks):
        self.patch("paginated", return_value=[
            {"name": name, "status": status} for name, status in checks])
        self.assertIs(merge_bot_prs.has_open_jobs(("ArloL/x", "a")), expected)

    def test_macs_do_not_count(self):
        self.check(False, ("linux", "completed"), ("macos", "queued"),
                   ("test-bot (macos-26)", "queued"), ("desktop", "in_progress"))

    def test_queued_linux_job_counts(self):
        self.check(True, ("linux", "queued"), ("macos", "completed"))


class MergeInSlotTest(TestCase):
    def setUp(self):
        super().setUp()
        self.pr = make_pr(mergeStateStatus="CLEAN", statusCheckRollup=[PASSED])
        self.patch("changed_workflow_files", return_value=[])
        self.patch("wait_for_clean", return_value=self.pr)
        self.verify = self.patch("verify_pr", return_value=None)
        self.merge = self.patch("merge_pr", side_effect=self.merge_pr)
        self.waited = False
        self.patch("build_slot", side_effect=lambda pr: contextlib.nullcontext(self.waited))

    def merge_pr(self, pr, debug=False):
        return "merged"

    def test_merge_is_tracked(self):
        self.assertEqual(merge_bot_prs.process_pr(self.pr), "merged")
        self.track_base_build.assert_called_once_with(self.pr)

    def test_new_head_after_waiting_is_not_merged(self):
        self.waited = True
        self.patch("get_pr", return_value={**self.pr, "headRefOid": "b" * 40})
        self.assertEqual(merge_bot_prs.process_pr(self.pr), "head-changed")
        self.merge.assert_not_called()

    def test_merged_by_github_while_waiting_for_a_slot(self):
        self.waited = True
        self.patch("get_pr", return_value={**self.pr, "state": "MERGED"})
        self.assertEqual(merge_bot_prs.process_pr(self.pr), "merged")
        self.merge.assert_not_called()


class RebaseInSlotTest(TestCase):
    def test_new_head_is_tracked_before_waiting_for_ci(self):
        fresh = make_pr(headRefOid="b" * 40)
        self.patch("compare_counts", return_value=(1, 2))
        self.patch("bring_up_to_date", return_value=fresh)
        self.patch("get_pr", return_value=fresh)

        def wait_for_ci(pr):
            self.assertEqual(list(self.builds), [("ArloL/x", "b" * 40)])
            return pr
        self.patch("wait_for_ci", side_effect=wait_for_ci)
        self.assertIs(merge_bot_prs.rebase_when_behind(make_pr()), fresh)

    def test_new_head_without_check_runs_is_not_passed_ci(self):
        self.patch("time")
        status = {"context": "renovate/stability-days", "state": "SUCCESS"}
        early = [make_pr(statusCheckRollup=[]), make_pr(statusCheckRollup=[status])]
        registered = make_pr(statusCheckRollup=[status, RUNNING])
        self.patch("compare_counts", return_value=(1, 2))
        self.patch("bring_up_to_date", return_value=early[0])
        self.patch("get_pr", side_effect=[*early, registered])
        wait_for_ci = self.patch("wait_for_ci")
        merge_bot_prs.rebase_when_behind(make_pr())
        wait_for_ci.assert_called_once_with(registered)

    def test_check_runs_that_never_appear_stall_the_rebase(self):
        self.patch("time")
        self.patch("compare_counts", return_value=(1, 2))
        self.patch("bring_up_to_date", return_value=make_pr(statusCheckRollup=[]))
        self.patch("get_pr", return_value=make_pr(statusCheckRollup=[]))
        wait_for_ci = self.patch("wait_for_ci")
        self.assertIsNone(merge_bot_prs.rebase_when_behind(make_pr()))
        wait_for_ci.assert_not_called()

    def test_stalled_rebase_stays_none(self):
        self.patch("compare_counts", return_value=(1, 2))
        self.patch("bring_up_to_date", return_value=None)
        self.assertIsNone(merge_bot_prs.rebase_when_behind(make_pr()))
        self.assertEqual(self.builds, {})


WATCH_BASE_BUILD = merge_bot_prs.watch_base_build
MAC_LOST = {"name": "macos", "conclusion": "cancelled", "runner_name": "", "steps": []}
AGGREGATOR = {"name": "main.required-status-check", "conclusion": "failure",
              "runner_name": "r", "steps": [{}]}


class BaseBuildTest(TestCase):
    def setUp(self):
        super().setUp()
        self.now = 0
        time = self.patch("time")
        time.monotonic.side_effect = lambda: self.now
        time.sleep.side_effect = self.sleep
        self.heads = ["a"]
        self.runs = {}        # sha -> run states, one per poll, the last one stays
        self.jobs = [MAC_LOST, AGGREGATOR]
        self.patch("paginated", side_effect=self.paginated)
        self.run_gh = self.patch("run_gh", side_effect=self.gh)
        self.reruns = 0

    def sleep(self, seconds):
        self.now += seconds
        for queue in (self.heads, *self.runs.values()):
            if len(queue) > 1:
                queue.pop(0)

    def gh(self, args, **_):
        if args[:2] == ["run", "rerun"]:
            self.reruns += 1
        return self.heads[0]

    def paginated(self, endpoint, label="", jq=".[]"):
        if "/jobs" in endpoint:
            return self.jobs
        sha = endpoint.split("head_sha=")[1][0]
        return self.runs[sha][0]

    def run_state(self, conclusion=None, attempt=1):
        return [{"id": 1, "name": "Main", "run_attempt": attempt, "conclusion": conclusion,
                 "status": "completed" if conclusion else "queued"}]

    def watch(self):
        return WATCH_BASE_BUILD("ArloL/x", "main")

    def test_green_build(self):
        self.runs["a"] = [self.run_state(), self.run_state("success")]
        self.assertIsNone(self.watch())
        self.assertEqual(self.reruns, 0)

    def test_lost_job_is_rerun(self):
        self.runs["a"] = [self.run_state("failure"), self.run_state(attempt=2),
                          self.run_state("success", 2)]
        self.assertIsNone(self.watch())
        self.assertEqual(self.reruns, 1)

    def test_gives_up_after_the_last_rerun(self):
        self.runs["a"] = [self.run_state("failure", 3)]
        self.assertEqual(self.watch(), "base-lost-jobs")
        self.assertEqual(self.reruns, 0)

    def test_real_failure_is_not_rerun(self):
        self.jobs = [MAC_LOST, {**AGGREGATOR, "name": "deploy"}]
        self.runs["a"] = [self.run_state("failure")]
        self.assertEqual(self.watch(), "base-failed")
        self.assertEqual(self.reruns, 0)

    def test_run_cancelled_by_a_person_is_left_alone(self):
        self.runs["a"] = [self.run_state("cancelled")]
        self.assertIsNone(self.watch())
        self.assertEqual(self.reruns, 0)

    def test_superseded_build_is_not_rerun(self):
        self.heads = ["a", "b"]
        self.runs = {"a": [self.run_state(), self.run_state("failure")],
                     "b": [self.run_state("success")]}
        self.assertIsNone(self.watch())
        self.assertEqual(self.reruns, 0)

    def test_stuck_build_times_out(self):
        self.runs["a"] = [self.run_state()]
        self.assertEqual(self.watch(), "base-timeout")

    def test_outcome_joins_the_tally_and_errors_do_not_escape(self):
        views = {1: make_pr()}
        for effect, expected in ((["base-failed"], "base-failed"),
                                 (GhError("nope"), "base-unknown")):
            with self.subTest(expected):
                self.watch_base_build.side_effect = effect
                [(label, outcome, _)] = merge_bot_prs.check_base_build("ArloL/x", views)
                self.assertEqual((label, outcome), ("[ArloL/x@main]", expected))


class StartableTest(unittest.TestCase):
    def repos(self, names, active=()):
        prs = [{"number": 1, "repository": f"ArloL/{name}", "title": "bump x"}
               for name in names]
        active = {f"ArloL/{name}" for name in active}
        return {r.split("/")[1] for r in merge_bot_prs.startable(prs, active)}

    def tap_numbers(self, others=(), active=()):
        """The tap PRs that start: 1 bumps rss-to-mail, 2 drifty, 3 an action."""
        titles = ["chore(deps): update homebrew formula arlol/rss-to-mail to v2612.0.124",
                  "chore(deps): update dependency arlol/drifty to v2612",
                  "chore(deps): update github/codeql-action action to v4.39.7"]
        prs = [{"number": number, "repository": "ArloL/homebrew-tap", "title": title}
               for number, title in enumerate(titles, 1)]
        prs += [{"number": 9, "repository": f"ArloL/{name}", "title": "bump x"}
                for name in others]
        started = merge_bot_prs.startable(prs, {f"ArloL/{name}" for name in active})
        return [pr["number"] for pr in started.get("ArloL/homebrew-tap", [])]

    def test_active_repo_is_not_topped_up(self):
        self.assertEqual(self.repos(["a", "b"], active=["a"]), {"b"})
        self.assertEqual(self.tap_numbers(active=["homebrew-tap"]), [])

    def test_tap_pr_waits_only_for_its_own_formulas_repo(self):
        self.assertEqual(self.tap_numbers(active=["drifty"]), [1, 3])
        self.assertEqual(self.tap_numbers(others=["drifty"]), [1, 3])
        self.assertEqual(self.tap_numbers(active=["music-stuff"]), [1, 2, 3])
        self.assertEqual(self.tap_numbers(), [1, 2, 3])

    def test_tap_does_not_start_when_all_its_prs_wait(self):
        prs = [{"number": 2, "repository": "ArloL/homebrew-tap",
                "title": "chore(deps): update dependency arlol/drifty to v2612"}]
        self.assertEqual(merge_bot_prs.startable(prs, {"ArloL/drifty"}), {})


class GetAllPrsTest(TestCase):
    def test_carries_the_title(self):
        run_gh = self.patch("run_gh", return_value=json.dumps([{
            "number": 1, "title": "bump x", "repository": {"nameWithOwner": "ArloL/a"}}]))
        self.assertEqual(merge_bot_prs.get_all_prs(quiet=True)[0]["title"], "bump x")
        args = run_gh.call_args.args[0]
        self.assertIn("title", args[args.index("--json") + 1].split(","))


class UnexpectedErrorTest(TestCase):
    def test_pre_pass_keeps_the_tally(self):
        self.patch("process_pr", return_value="merged")
        for failing in ("changed_workflow_files", "enable_auto_merge"):
            with self.subTest(failing):
                self.patch("changed_workflow_files", return_value=[])
                self.patch("enable_auto_merge")
                self.patch("get_pr", side_effect=lambda pr: make_pr(number=pr["number"]))
                self.patch(failing, side_effect=ValueError("bad json"))
                self.assertEqual(len(merge_bot_prs.process_repository([found(1)])), 1)


class GetPrTest(TestCase):
    def test_requests_auto_merge_fields(self):
        run_gh = self.patch("run_gh", return_value="{}")
        merge_bot_prs.get_pr(make_pr())
        args = run_gh.call_args.args[0]
        fields = args[args.index("--json") + 1].split(",")
        self.assertLessEqual({"id", "autoMergeRequest"}, set(fields))


if __name__ == "__main__":
    unittest.main()

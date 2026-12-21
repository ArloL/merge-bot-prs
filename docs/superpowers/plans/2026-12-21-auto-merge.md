# Auto-merge and Uncoordinated-First Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Merge PRs that need no rebase first, and let GitHub finish merges when the script is not running.

**Architecture:** `process_repository` splits a repo's PRs by whether they change workflow files, enables auto-merge across the first group, then processes all PRs serially as before. `wait_for_ci` also enables auto-merge on the PR it is waiting for. That covers workflow PRs, because they only reach it once rebased.

**Tech Stack:** Python 3.13 standard library, `gh` CLI, `unittest`

**Spec:** `docs/superpowers/specs/2026-12-21-auto-merge-design.md`

## Global Constraints

- No new dependencies. Tests use `unittest` and mock `run_gh`/`subprocess.run`; none touch the network.
- Enable auto-merge through `enablePullRequestAutoMerge` with `expectedHeadOid` and `mergeMethod: REBASE`, never `gh pr merge --auto`.
- Never enable it on a PR that is not `BLOCKED`, has a failing check, or has a pending commit status.
- Never enable it on a workflow PR other than the one being processed.
- Failing to enable auto-merge never changes a PR's outcome.
- Comments only for what the code cannot say.

## Review Focus

1. GitHub merges the PR just as the script tries to: outcome `merged`, not `error-gh` (Task 2).
2. Enabling is refused (setting off, or PR turned clean): logged, processing continues (Task 1).
3. `renovate/stability-days` is pending: auto-merge stays off (Task 1).
4. Someone pushed to a PR that already has auto-merge: it is switched off (Task 1).
5. The file lookup fails for one PR: the repo's other PRs still run and the tally prints (Task 3).

---

### Task 1: Enable and disable auto-merge

**Files:**
- Modify: `merge_bot_prs.py` (`get_pr`; new functions after `check_ci_status`)
- Create: `test_merge_bot_prs.py`

**Interfaces:**
- Produces:
  - `get_pr` results also carry `id` and `autoMergeRequest` (`None` when off)
  - `can_auto_merge(pr) -> bool`
  - `verify_and_disarm(pr) -> str | None`: `verify_pr`'s result, after switching auto-merge off if the branch was tampered with
  - `enable_auto_merge(pr) -> bool`: whether auto-merge is on afterwards; never raises `GhError`
  - test helper `make_pr(**overrides) -> dict`: open, `BLOCKED`, renovate-authored, `autoMergeRequest=None`, head `"a" * 40`, one `IN_PROGRESS` check run

- [ ] **Step 1: Write the failing tests**

`can_auto_merge`:

| Test | PR | Expected |
| --- | --- | --- |
| `test_blocked_with_running_check` | `make_pr()` | `True` |
| `test_blocked_on_code_scanning_only` | all checks `SUCCESS` | `True` |
| `test_other_states` | `CLEAN`, `UNSTABLE`, `UNKNOWN`, `DIRTY`, `DRAFT` | `False` |
| `test_failed_check` | one check run `COMPLETED`/`FAILURE` | `False` |
| `test_pending_commit_status` | adds `{"context": "renovate/stability-days", "state": "PENDING"}` | `False` |
| `test_bot_is_rebasing` | body has `- [x] <!-- rebase-check -->` | `False` |

`enable_auto_merge`, with `verify_pr` and `run_gh` mocked:

- `test_enables_pinned_to_head`: returns `True`; the one `run_gh` call is `api graphql`, its query contains `enablePullRequestAutoMerge` and `mergeMethod: REBASE`, and its arguments include `head=` plus the PR's SHA
- `test_refused_pr_is_not_enabled`: `verify_pr` returns `"workflow-edited"`; returns `False`, no `run_gh` call
- `test_already_enabled`: returns `True`, no `run_gh` call
- `test_pushed_to_after_enabling`: already on, `verify_pr` returns `"foreign-commit"`, then `"unsigned-commit"`; returns `False` and calls `gh pr merge 1 --repo ArloL/x --disable-auto`
- `test_hand_enabled_stays_on`: already on, `verify_pr` returns `"workflow-edited"`; no `run_gh` call
- `test_gh_error_is_not_fatal`: `run_gh` raises `GhError`; returns `False`. Repeat with `verify_pr` raising

- [ ] **Step 2: Run them**

Run: `uv run python -m unittest -v`
Expected: errors, `module 'merge_bot_prs' has no attribute 'can_auto_merge'`

- [ ] **Step 3: Implement**

- `can_auto_merge`: a check with a `status` key is a check run, otherwise a commit status. Reuse `check_pending` and `check_passing`.
- `verify_and_disarm`: disable only for `foreign-commit` and `unsigned-commit`, the two refusals a push can cause. Other refusals leave auto-merge alone, since the user may have enabled it by hand on a PR the script refuses.
- `enable_auto_merge`: skip a PR that is not open. Verify even when auto-merge is already on. Log when enabling, when disabling and on error.

- [ ] **Step 4: Run the tests again.** Expected: `OK`

- [ ] **Step 5: Commit** as `Add auto-merge helpers`

### Task 2: Enable it while waiting on CI

**Files:**
- Modify: `merge_bot_prs.py` (`wait_for_ci`, `merge_pr`, `process_pr`)
- Test: `test_merge_bot_prs.py`

**Interfaces:**
- Consumes: `can_auto_merge`, `enable_auto_merge`, `verify_and_disarm`, `make_pr`
- Produces: `wait_for_ci(pr, poll_interval=15)`, signature unchanged

- [ ] **Step 1: Write the failing tests** (`get_pr`, `enable_auto_merge` and `time.sleep` mocked)

- `test_enables_once_after_first_poll`: three pending polls, then passing; `enable_auto_merge` is called exactly once, with the second poll's PR
- `test_waits_until_eligible`: second poll `UNKNOWN`, third `BLOCKED`; called once, with the third
- `test_merged_by_github_while_waiting`: pending, then `state="MERGED"`; returns the merged PR
- `test_merge_already_in_progress_is_retried`: `subprocess.run` fails with `GraphQL: Merge already in progress (mergePullRequest)`, then succeeds; `merge_pr` returns `"merged"`

- [ ] **Step 2: Run them.** Expected: the first, second and fourth fail

- [ ] **Step 3: Implement**

- `wait_for_ci`: while checks are pending, from the second poll on, call `enable_auto_merge` the first time the PR is eligible or already has auto-merge. Skipping the first poll gives Renovate time to post `stability-days` on a new head.
- `merge_pr`: add `Merge already in progress` to `retryable`. This wording is from memory, so match it case-insensitively.
- `process_pr`: call `verify_and_disarm` where it calls `verify_pr`.

- [ ] **Step 4: Run all tests.** Expected: `OK`

- [ ] **Step 5: Commit** as `Enable auto-merge while waiting on CI`

### Task 3: Process uncoordinated PRs first

**Files:**
- Modify: `merge_bot_prs.py` (`process_repository`), `AGENTS.md`, `README.md`
- Test: `test_merge_bot_prs.py`

**Interfaces:**
- Consumes: `enable_auto_merge`, `changed_workflow_files`, `wait_for_known_merge_state`
- Produces: `split_by_coordination(prs) -> tuple[list, list]`: `(uncoordinated, workflow)`, each in input order

- [ ] **Step 1: Write the failing tests**

- `test_split_keeps_order`: PRs 1 to 4, where 1 and 3 change workflow files; gives `[2, 4]` and `[1, 3]`
- `test_lookup_error_goes_last`: `changed_workflow_files` raises `GhError` for PR 1 of 2; gives `[2]` and `[1]`
- `test_enables_whole_first_group_before_processing`: PRs 1 (workflow), 2 and 3; calls run in the order enable 2, enable 3, process 2, process 3, process 1
- `test_error_while_enabling_keeps_the_tally`: `get_pr` raises `GhError` the first time it is called for PR 2; every PR still gets a result

- [ ] **Step 2: Run them.** Expected: all four fail

- [ ] **Step 3: Implement**

Enable on `wait_for_known_merge_state(get_pr(pr))`, catching `GhError` per PR. Leave the serial loop's body alone.

- [ ] **Step 4: Run all tests.** Expected: `OK`

- [ ] **Step 5: Update `AGENTS.md`, and the order and auto-merge steps in `README.md`**

- How it works: the new order, and where auto-merge is enabled
- Design decisions: why the mutation and not `gh pr merge --auto`; why pending commit statuses exclude a PR; why workflow PRs are enabled one at a time
- Provenance checks: the head is pinned only when auto-merge is enabled; which refusals switch it off
- Running: `uv run python -m unittest`

- [ ] **Step 6: Commit** as `Process PRs that need no rebase first`

### Task 4: Live check and PR

- [ ] **Step 1: Run `uv run merge_bot_prs.py --debug --count 5`** in the background with a watcher. This merges real PRs.

Expected: no `error-` outcome, and within each repo no workflow PR starts before the others. If any PR had CI running, `gh pr view <n> --repo <repo> --json autoMergeRequest` shows auto-merge on, or the PR has merged. If none did, report the mutation as not exercised live.

- [ ] **Step 2: Push, open a PR and run `gh pr merge --auto --rebase`**, then watch its checks until it merges.

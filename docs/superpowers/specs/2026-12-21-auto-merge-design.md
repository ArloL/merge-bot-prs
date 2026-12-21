# Uncoordinated PRs first, auto-merge where possible

## Why

PRs that need no rebase should not queue behind ones that do, and merges
should finish when the script is not running.

## Design

1. **Order.** Within a repo, PRs that change no workflow file go first.
   Workflow PRs follow one at a time, each rebased as before.
2. **Auto-merge, first group.** Before the serial pass, run `verify_pr` on each
   PR and enable auto-merge if it is waiting on required checks. Green PRs
   merge directly, as before.
3. **Auto-merge, workflow PRs.** Only the one being processed, after its rebase.
4. **Follow-through.** The serial pass still visits every PR and handles lost
   jobs, conflicts and stale merge refs.

Enable only when all of these hold:

- the repo allows auto-merge and the PR is `BLOCKED`. No required checks means
  never `BLOCKED`, which excludes `nvd-cves`
- no check is failing, and none pending is a commit status. Auto-merge ignores
  non-required checks, so it would merge past `renovate/stability-days`
- `verify_pr` returns nothing

Use the `enablePullRequestAutoMerge` mutation with `expectedHeadOid`, not
`gh pr merge --auto`: `gh` merges at once when the PR is `CLEAN` or `UNSTABLE`.

## Accepted limits

- The head is pinned only when auto-merge is enabled. A later push by an
  account or app with write access merges unverified.
- When base moves, code scanning can block a PR until the next run gives it a
  new head.

## Approaches

- **Script enables it (chosen).** Keeps `verify_pr` and covers both bots.
- **Renovate's `automerge`.** Needs no script, but skips `verify_pr`, misses
  dependabot and needs config in every repo.
- **Enable on every PR at once.** Simplest, but workflow PRs merging together
  bring back the refused tag pushes of rss-to-mail#546 and #548.

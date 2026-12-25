# merge bot prs

This just makes my life easier by going through my organization and merges all
dependency updates the way I like it.

# Quickstart

```
uv run merge_bot_prs.py
```

# What it does

1. Get all non-archived repositories in the `arlol` GitHub organization.
2. For each repository (in parallel), fetches all open pull requests authored by `app/dependabot` or `app/renovate`.
3. In each repository, first merges one PR that changes a file in `.github/workflows/` but is green and up to date. Then takes the PRs that change no such file and enables GitHub's auto-merge on those still waiting for required checks, so they merge even if the script stops.
4. For each PR (serially per repo, the ones changing workflow files last):
   - If a rebase is already in progress (dependabot body text or renovate's rebase checkbox is checked), waits up to 30 minutes for the PR to be up to date. A conflicted PR whose renovate checkbox is already checked is left for the next run.
   - If the PR changes a file in `.github/workflows/` and is behind the base branch:
     - For dependabot: rebases the branch directly with `gh pr update-branch --rebase` (asking dependabot to rebase itself does not work when the PR is only behind on unrelated commits).
     - For renovate: checks the rebase checkbox in the PR body (unless already checked, in which case just waits).
     - Polls every 15 seconds until the PR is no longer rebasing and is up to date.
   - Once the PR is up to date, checks CI status:
     - If CI is still running, enables auto-merge and polls every 15 seconds until all checks complete or one fails. At most 3 repositories wait on macOS runners at a time, merges and rebases pause while 3 builds started by the script still have other jobs open, and a `homebrew-tap` PR waits until the repository it bumps is done. Once a repository's PRs are done, the newest build on its base branch is watched too, and jobs that never got a runner are run again.
     - If CI failed, skips the PR.
   - Before merging, checks that the PR really is the bot's work: every commit authored by the bot and signed by GitHub, the branch not a fork, no workflow file changed beyond its `uses:` lines, and at least one status check actually ran. Anything else is skipped and reported rather than merged.
   - Merges with rebase strategy, pinned to the exact commit that was verified.

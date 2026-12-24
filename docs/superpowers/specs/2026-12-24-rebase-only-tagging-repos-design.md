# Rebase workflow PRs only in repos that push tags

## Why

The up-front rebase exists because GitHub refuses a tag push from `GITHUB_TOKEN`
when `main` has newer workflow files. Repos that never push a tag pay for it
with a CI run per PR and gain nothing. On 2026-12-24 that was 30 of 51.

## Design

- `pushes_tags(repository)`: does the repo have any tag? Cached for the run.
- `needs_coordination(pr)`: the PR changes a workflow file and its repo pushes
  tags. Decides the up-front rebase and the one-at-a-time order.
- A failed lookup never merges unrebased: the PR goes last and is asked again,
  and a second failure ends as `error-gh`.
- Provenance checks and the rebases after failed CI or a stale merge ref stay.

## Approaches

- **Any tag exists** (picked): one request, tests the thing that gets refused.
- **Any release exists**: a tag can exist without a release.
- **Search workflows for `calver-tag-action`**: misses that repo itself, which
  uses `$/`, and any future way of tagging.

## Accepted limits

- Workflow PRs in untagged repos can merge on CI that ran against an older base,
  as other PRs already do.
- Several base builds can start together there: GitHub's auto-merge ignores
  `MAX_BUILDS`.
- A new repo is unprotected until its first tag.

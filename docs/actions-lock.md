# Keeping `.github/workflows/actions.lock` current

Every Storytold repository with workflows carries `.github/workflows/actions.lock`. It records the
commit behind each action a workflow runs, so an action's tag moving cannot change what a run
executes. The `Lockfile` workflow ([`lockfile.yml`](../.github/workflows/lockfile.yml)) fails when
the lockfile and the workflows disagree, which means the lockfile has to be regenerated whenever a
workflow changes.

## After editing a workflow

Run the command CI runs, from the repository root:

```sh
gh extension install github/gh-actions-lock --pin v0.4.1   # once
gh actions-lock
```

Commit `.github/workflows/actions.lock` with the workflow change. `gh actions-lock --verify`
reproduces the CI check locally and exits non-zero when the lockfile is stale.

To advance a branch ref, such as `storytold/craft-common-actions@main`, to its current upstream
commit, run `gh actions-lock --relock` and review the lockfile diff before committing. Plain
`gh actions-lock` does not advance a locked branch ref.

Two rules for pins:
- In workflows covered by the lockfile, use full version tags (`actions/checkout@v7.0.1`).
  GitHub runs the commit recorded in the lockfile.
- Keep inline commit SHAs in reusable composite actions, accompanied by accurate version comments.
  Other repositories can call them without a lockfile.

## Why Dependabot updates it

Each repository's `.github/dependabot.yml` lists `github-actions`. When Dependabot opens a version
update for an action in an onboarded workflow, it regenerates the matching `actions.lock` entry in
the same pull request. Nothing else is needed, and no bot touches the lockfile on its own.

Renovate does not read `actions.lock`, so it would leave the lockfile stale after an action bump.
That is why action updates go through Dependabot.

Dependabot only maintains workflows that are already onboarded: a newly added workflow needs one
`gh actions-lock` run before its actions are managed, and the `Lockfile` check will ask for it.

## What the check covers

`lockfile.yml` runs on every pull request, on pushes to the default branch, and on demand. It
installs the extension at a pinned version and runs `gh actions-lock --verify`, which fails both on
drift between workflows and lockfile, and on a locked pin whose tag no longer resolves to the
recorded commit.

Apps can call this job from their pull request, push and manual triggers:
```yaml
jobs:
  lockfile:
    permissions:
      contents: read
    uses: storytold/craft-common-actions/.github/workflows/lockfile.yml@main
```
The shared job checks out and verifies the caller's lockfile. It needs no
inherited secrets. The verifier's own step actions use immutable commit pins.

## Sonar

SonarCloud's `githubactions:S7637` can flag a step action tag even when
`actions.lock` pins it. The lockfile does not pin reusable workflow calls
(`jobs.<id>.uses`), including the shared verifier call above. Do not exclude
all workflow files from this rule or treat a reusable workflow reference as
pinned by the lockfile. Keep any intentional shared-workflow branch policy
separate from lockfile coverage.

# Keeping `.github/workflows/actions.lock` current

`.github/workflows/actions.lock` records the commit behind each action a workflow runs, including
the actions those actions use, so an action's tag moving cannot change what a run executes. It is
written by the `gh actions-lock` extension and never edited by hand. The `Lockfile` workflow
([`lockfile.yml`](../.github/workflows/lockfile.yml)) fails when the lockfile and the workflows
disagree, so the lockfile has to be regenerated whenever a workflow changes.

## After editing a workflow

When every workflow is covered, run these commands from the repository root.

```sh
gh extension install github/gh-actions-lock --pin v0.5.1   # once
gh actions-lock
```

Commit `.github/workflows/actions.lock` with the workflow change. `gh actions-lock --verify`
reproduces the CI check locally and exits non-zero when the lockfile is stale.

A workflow that runs `storytold/craft-common-actions/actions/<name>@main` steps directly or
through repository-local composite actions stays out of the lockfile, because an entry would hold
those steps at one commit instead of `main`. Do not onboard it. Pass the other workflows to
`gh actions-lock` by path and pin the excluded workflow's other actions inline to full commit SHAs. `storytold/craft-common-actions` must never appear in the lockfile.

When a workflow is renamed, deleted, or starts using shared action steps, a scoped update can
leave stale workflow entries and unused dependencies. In a clean checkout, remove the generated
`.github/workflows/actions.lock` and run the command printed by the verifier for the remaining
workflows. Review every regenerated pin against the previous file and verify the same paths
with `gh actions-lock --verify` before committing.

### Rules for pins

- In a workflow outside the lockfile (one with `storytold/craft-common-actions/actions/<name>@main`
  steps), every other action from another repository carries an inline commit SHA.
- In workflows covered by the lockfile, use full version tags (`actions/checkout@v7.0.1`). The run
  uses the commit recorded in the lockfile (see [What enforces the lockfile](#what-enforces-the-lockfile)).
- Same-repository actions are referenced as `$/actions/<name>`, which loads the action from the
  workflow's own commit, so it needs no lockfile entry of its own.
  `gh actions-lock --migrate-local-actions` rewrites `./actions/<name>` to this form.
- Keep inline commit SHAs, with accurate version comments, in the composite actions under
  `actions/`. Other repositories call them without this lockfile, and a lockfile cannot be
  attached to an action file. From v0.5.0 the tool never edits action files and locks such a SHA
  under every workflow that reaches the action; the runner refuses a run whose workflow entry
  lacks it, so do not generate the lockfile with an older release.

## Check an app repository's lockfile

`lockfile.yml` is also a reusable workflow (`on: workflow_call`, no inputs, no secrets). An app
repository calls it from a workflow that runs on its pull requests and pushes, beside its gate:

```yaml
jobs:
  lockfile:
    permissions:
      contents: read
    uses: storytold/craft-common-actions/.github/workflows/lockfile.yml@main
```

The job checks out the caller at the commit under test and runs `gh actions-lock --verify` against
the caller's `.github/workflows/actions.lock`, with the caller's read-only `GITHUB_TOKEN`. That
token reads public actions and the caller's own repository; an app whose workflows use private
actions from another repository needs a different token, which this workflow does not take.

Onboard the calling workflow and the other covered workflows by passing their paths to
`gh actions-lock` in the app checkout. Commit the lockfile with the workflow call.

## What the check runs

`lockfile.yml` runs on every pull request and push to `main` here, on demand, and in every caller.
It installs gh-actions-lock v0.5.1 from the official release asset (`linux-amd64`) through
[`actions/verified-tool-download`](../actions/verified-tool-download/action.yml), which fails
unless the file matches the SHA-256 pinned in the workflow, so neither the tag nor the release can
change which binary runs. `--verify` runs on the workflows listed in the lockfile and writes nothing; it fails on drift
between those workflows and the lockfile and on a locked commit the runner would reject. Before
it, the same step fails when the lockfile records `storytold/craft-common-actions`, and when a
workflow outside the lockfile has step actions but reaches no
`storytold/craft-common-actions/actions/<name>@main` step (directly or through local composites),
or has another repository's action that is not at a full commit SHA.

To move to a newer release, change `version`, `url` and `sha256` together in `lockfile.yml`, taking
the checksum from the release asset's digest
(`gh api repos/github/gh-actions-lock/releases/tags/<tag> --jq '.assets[] | [.name, .digest]'`),
and update the local install command above.

## What enforces the lockfile

Three things, with different reach:

1. **The runner.** For a workflow that has an entry in the lockfile, GitHub Actions runs the locked
   commit for each step action, and rejects the run when that commit is not reachable from the
   recorded tag or branch or the action's repository identity changed. GitHub documents this as
   the behaviour of an onboarded workflow, with no setting to turn it on. A workflow with no entry
   is not affected: its tags resolve at run time as before.
2. **This check.** `lockfile.yml` fails a pull request that adds a workflow or a `uses:` without
   updating the lockfile, so a tag ref does not reach `main` unlocked. It blocks merging only where
   the check is required by branch protection or a ruleset.
3. **The "Require lockfile" policy.** A repository, organization or enterprise setting that blocks
   runs of targeted workflows that are not onboarded. Nothing in this repository turns it on. It is
   separate from "Require actions to be pinned to a full-length commit SHA", which an onboarded
   workflow satisfies. While it is active, a workflow that calls a reusable workflow from a
   repository that is not onboarded is blocked too.

Sources: [Workflow dependency lockfiles](https://docs.github.com/en/actions/concepts/security/workflow-dependency-lockfiles),
[Enforce workflow lockfiles](https://docs.github.com/en/actions/how-tos/administer/enforce-workflow-lockfiles),
[Require lockfile](https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution#require-lockfile).

## What the lockfile does not cover

- **Reusable workflow calls** (`jobs.<id>.uses`), including an app's
  `uses: storytold/craft-common-actions/.github/workflows/<file>@main`. The caller's lockfile does
  not pin which commit of the reusable workflow runs: `@main` still takes the current `main`. The
  actions inside that reusable workflow are locked by this repository's lockfile, as of the commit
  of the workflow that runs.
- **Workflows with `storytold/craft-common-actions/actions/<name>@main` steps.** They have no
  lockfile entry, so those steps run the current `main`, and the runner does not enforce a
  lockfile for them. Their other actions are pinned by the inline commit SHAs the check requires.
- Container images, the runner image, inputs and secrets.

## Why Dependabot updates it

Each repository's `.github/dependabot.yml` lists `github-actions`. When Dependabot opens a version
update for an action in an onboarded workflow, it regenerates the matching `actions.lock` entry in
the same pull request. It does not onboard a new workflow: that needs one `gh actions-lock` run, and
the `Lockfile` check asks for it.

Renovate does not read `actions.lock`, so it would leave the lockfile stale after an action bump.
That is why action updates go through Dependabot.

## Sonar

SonarCloud's `githubactions:S7637` flags a step action tag even when `actions.lock` pins it, so
`sonar-project.properties` ignores that rule for `.github/workflows/**`. Sonar's ignore settings
take a rule and a file pattern, not a line or a YAML key, so the exclusion also covers reusable
workflow calls (`jobs.<id>.uses`), which the lockfile does not pin. `tests/test_actions_lock.py`
checks those calls instead: in this repository's workflows each one must be a same-repository
workflow (`$/` or `./`) or another repository's workflow pinned to a full commit SHA. Do not treat
a reusable workflow reference as pinned by the lockfile.

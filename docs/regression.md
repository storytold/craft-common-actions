# Shared Craft regression suites

The runner uses Python 3.9+ and Git. Apps own their scenario catalog and adapters. The same CLI is used locally and by `.github/workflows/regression.yml`.

## Profiles

| Profile | Behavior |
| --- | --- |
| `quick` | Run the applicable scenarios. `--base` or repeated `--changed-path` selects cases from app paths, declared fixtures, and adapter files. Cases with no patterns always run. A catalog change or unavailable Git base selects the full quick profile. Failed assertions are advisory. An invalid catalog or runner configuration is an execution error. |
| `release` | Run against packages staged by a build producer. A required scenario must pass on each of its declared targets. Required failures, skips, artifact mismatches, and unevaluated required performance checks produce a failing exit status. |
| `verify-release` | Compute the dry-run decision for the candidate from the expected manifest, current staged bytes, and the supplied reports. Missing, failed, skipped, duplicate, or stale required evidence blocks it. Optional scenarios still produce evidence. |

## App catalog

Commit a version 1 JSON file with the app's regression adapters and pin each authored or licensed fixture by SHA-256. This example shows two entry points for the same interaction.

```json
{
  "version": 1,
  "app": "example-app",
  "targets": {
    "linux-x64": {"host_os": "linux", "host_arch": "x64"}
  },
  "interactions": {
    "open-document": {"command": ["linux-x64"], "desktop-menu": ["linux-x64"]}
  },
  "fixtures": {
    "document": {"path": "tests/fixtures/sample.txt", "sha256": "replace-with-the-fixture-sha256"}
  },
  "scenarios": {
    "open-command": {
      "profiles": ["quick"],
      "targets": ["linux-x64"],
      "covers": [{"interaction": "open-document", "entry_point": "command"}],
      "fixtures": ["document"],
      "command": ["{python}", "tests/regression/check_open.py", "{fixture:document}"],
      "timeout_seconds": 30,
      "paths": ["crates/engine/**", "tests/**", "Cargo.lock"]
    },
    "open-from-package": {
      "profiles": ["release"],
      "targets": ["linux-x64"],
      "covers": [{"interaction": "open-document", "entry_point": "desktop-menu"}],
      "fixtures": ["document"],
      "artifacts": ["linux-package"],
      "command": ["{python}", "tests/regression/check_package.py", "{artifact:linux-package}", "{fixture:document}"],
      "timeout_seconds": 180
    }
  }
}
```

Target IDs can distinguish guest OS, package format, or hardware. Each target declares the OS and architecture of the host that executes its adapter. A VM adapter records its guest version in its evidence. A release scenario whose evidence is for observation only can set `"required": false`. Use string argument arrays for adapters and POSIX-relative path patterns for changed paths. `{root}`, `{work}`, `{python}`, `{revision}`, `{fixture:<id>}`, and `{artifact:<id>}` substitute whole arguments.

List adapter scripts and their local support files in `adapter_files`, using paths relative to the catalog directory. The runner hashes their bytes as part of the scenario definition. Release verification rejects reports from an earlier adapter implementation.

The runner starts adapters from the app checkout with a temporary profile and an allowlist of inherited environment settings. Adapters write one version 1 JSON object to `CRAFT_REGRESSION_RESULT` and put relevant screenshots, traces, or other diagnostics in `CRAFT_REGRESSION_EVIDENCE`. The result has a `status` of `passed`, `failed`, or `skipped`, with a `message` on failures and skips. Reuse `craft_testkit::regression::Report` in Rust adapters. A passing adapter also exits successfully.

### Build an interaction suite

1. Pick one interaction, entry point, and representative fixture. Launch the staged app once and reuse the session for its checks.
2. Name the behaviors that matter in the scenario's `checks` array. Check the direct result and any durable effect the interaction promises, such as retaining the change after reopening a document.
3. Collect performance samples from the same operation where possible. Warm up the session, reset the input state between samples, and time a documented boundary. Record the unit and environment. Use separate scenarios for entry points or environments that need different fixtures, processes, or hardware.
4. Save diagnostics that explain a failed assertion, such as measured dimensions or the document that was reopened. Start by observing performance and calibrate a budget once you have comparable runs.

For a scenario declaring `"checks": ["document-changes", "change-survives-reopen"]`, one adapter verdict might look like this:

```json
{
  "version": 1,
  "status": "passed",
  "checks": {
    "document-changes": {"status": "passed"},
    "change-survives-reopen": {"status": "passed"}
  },
  "environment": {"renderer": "cpu", "transport": "stdio"},
  "measurements": {"command-round-trip": {"unit": "ms", "samples": [1.2, 1.3, 1.4]}}
}
```

A passing verdict must report every declared check exactly once, with status `passed`. Failed checks include a message. If setup or a check fails, report the completed checks and the failure as the scenario verdict. The runner and release verifier both enforce this contract. Catalogs that report a single overall verdict can omit `checks`. JUnit retains one entry per scenario.

Adapters close the OS resources they start. On POSIX, an adapter timeout or a CLI interruption sends `SIGTERM` to the adapter's process group and allows its remaining children up to 30 seconds for cleanup. The macOS disk-image adapter uses this interval to eject its private mount. GitHub Actions can end a cancelled job sooner. A timeout fails the scenario. An interrupted CLI exits with a nonzero status. Use isolated test workers with access limited to the packages and fixtures under test.

The runner preserves logs and the verdict under `scenarios/<scenario-id>/`, with the relative location in each report row's `evidence` field. It publishes `report.json` only after the suite report and `junit.xml` have been written. The JSON report includes interaction coverage, elapsed time, the source commit and catalog fingerprint, and verified input hashes. Every invocation uses a new output directory, so reruns preserve first-attempt evidence.

Quick scenarios can use already-built executables from the calling build job. Stage the executable and its SHA-256 under a named artifact ID in `candidate.json` with the producer's full source commit. Pass `--candidate` and `--artifacts-dir` with the quick run. The runner checks the commit and input bytes using the same contract as the release profile. A quick report is advisory and cannot satisfy release coverage.

Rust components can use the shared `craft_regression.libtest` adapter with a staged test executable from their existing build and exact test names. Use a test binary produced by a trusted build. The adapter assigns its own filename to a private copy, using an `.exe` suffix on Windows, and passes test names as individual arguments after `--`. The adapter resolves each request against the binary's test list and records the outcome and runtime. This keeps compilation and staging measurable independently of the quick suite.

`verify-release` reports timing for the supplied reports that match the candidate and catalog. `runner_seconds` totals the time spent across workers. `active_wall_seconds` measures how long at least one worker was running a suite. `wall_seconds` spans the first start through the last finish and includes any gaps between attempts. Compare wall times from synchronized runner clocks. Reports without usable timestamps are counted under `untimed_reports`. The release verification workflow includes the verdict and timings in its job summary. Use job timestamps for queueing, checkout, build, and artifact transfers.

Declare release-critical catalog entries in `release_coverage`, an array of objects with `interaction`, `entry_point`, and `target`. Promotion requires proof of each entry from a passing required release scenario. This catches missing coverage even when a critical interaction has yet to receive a scenario.

Use `python3 -B "$RUNNER" coverage --manifest tests/regression/catalog.json` to review the plan across all targets without building or launching the app. Each row names its quick, release, and required release scenarios. `without_scenarios` counts catalog entries with no scenario in either profile. `without_required_release_scenarios` counts entries declared in `release_coverage` that lack a required scenario. Review the catalog against the app's supported interaction inventory to identify entries that still need to be declared. Check runner reports and the release decision for execution evidence.

Pass `--interaction-inventory` to compare a catalog with an app-exported snapshot. The snapshot contains `version: 1`, `app`, the full source `revision`, and `interactions` in the same shape as the catalog. Use exact, case-sensitive command IDs. The comparison lists missing catalog entries and counts listed entries with planned scenarios. Runner reports record execution coverage separately.

## Run locally

From the app checkout, set `RUNNER` to the path to `scripts/craft-regression.py` in a local copy of this repository.

Use `check-release` for a release catalog that fits on one target. It checks the target and required artifact IDs before hashing the packages. It then runs the suite and writes the verifier's decision alongside the reports. A blocked decision returns a nonzero exit code.

```sh
python3 -B "$RUNNER" check-release --manifest tests/regression/brush-pressure.json \
  --target macos-arm64 --artifacts-dir dist/release \
  --artifact macos-universal-dmg example.dmg --output evidence/release-1
```

Use `--artifact-glob ID PATTERN` when the staged filename varies by release. Quote the pattern and match a single file in the staging directory. Failures before the suite starts, such as a missing package or incompatible worker, write `preflight-error.json`. GitHub Actions uses its job summary file under `RUNNER_TEMP`. Locally, use `--summary PATH` inside the output directory's parent for `check-release`, or inside the working directory for `verify-release`.

`check-release` records elapsed time for catalog validation and package inventory, the test suite, and evidence verification in `release-decision.json` and the job summary. Use Actions step timings to include the tooling checkout and evidence upload.

On a release push or manual run on `release`, a Craft app can set `release-regression-manifests` to a JSON object mapping release targets to catalog paths in its checkout. Each catalog is single-target and declares at least one required release scenario for the staged package.

| Release target | Catalog artifact ID | Staged package |
| --- | --- | --- |
| `macos-arm64` | `macos-universal-dmg` | Universal DMG |
| `windows-x64` | `windows-x64-msi` | x64 MSI |
| `windows-arm64` | `windows-arm64-msi` | Arm64 MSI |
| `linux-x64` | `linux-x64-appimage` | x64 AppImage |
| `linux-arm64` | `linux-arm64-appimage` | Arm64 AppImage |

Existing callers can continue setting `macos-regression-manifest` for the universal macOS job. Choose one input for that target. An omitted or empty catalog map schedules no regression workers. With neither catalog input set, the existing packaging and draft steps run as usual.

The version job runs `preflight-release` before building, including on scheduled dry runs. It checks that each catalog resolves inside the app checkout and matches the release app, host, artifact ID, and required coverage. It also checks required fixtures and adapter files. Scenario execution runs only during real releases.

Targets in `release-regression-manifests` download the staged packages to fresh GitHub-hosted test runners with read-only repository access and no release environment. Declare an AppImage that the adapter executes in the scenario's `executables` array to restore its execute bit after download. Flatpak and Arch can consume the regular Linux build artifacts independently of these checks. The regression job uploads evidence even when a check fails. Each passing worker uploads a separate approval inventory for its target. The draft job requires all configured approvals and matches the approved package digests against its `SHA256SUMS.txt` before creating or updating the draft.

Apps with an executable `packaging/linux/flatpak-oci.sh` set `stage-flatpak-oci: true` when opting into these catalogs. Their OCI assets then follow the app's publication workflow after the signed draft, so a failed test can't expose an unsigned registry update. An OCI publication retry uses the retained layouts from the successful release run. Once those artifacts expire, producing fresh layouts for a new release version may be necessary.

### Pilot the packaged release gate

Pilot the shared workflow in one desktop app before enabling catalogs across the app fleet. The shared workflow owns package staging and approval evidence. Each app owns its offline fixtures and assertions. A starter suite can check the packaged version on launch, reopen a document after saving an edit, and assert a property of the resulting export.

1. Run an unpublished release candidate with two configured targets in the same workflow run. Confirm that both approve the exact packages added to the draft.
2. Run a candidate with one deliberately failing assertion. Confirm that the draft stays untouched and the other target still uploads evidence.
3. Run with both catalog inputs omitted. Confirm that the normal draft path still works. For a pilot app that previously pushed OCI directly, confirm that `stage-flatpak-oci` retains the layouts for later publication.

Record the source commit, Actions run, and candidate checksums for each run. Keep the pilot drafts unpublished.

Run the same preflight locally without a package.

```sh
python3 -B "$RUNNER" preflight-release --manifest tests/regression/brush-pressure.json \
  --app photocraft --target macos-arm64 --host macos arm64 --artifact-id macos-universal-dmg
```

Omit `--target` from `plan` to get the matrix for a profile. It lists the host, staged artifact IDs and selected scenarios for every target with work. Add `--scenario` to find the targets for a single case. The plan creates no test processes. Pass an explicit target to `run` on the matching host.

```sh
python3 -B "$RUNNER" plan --manifest tests/regression/catalog.json \
  --profile quick --target linux-x64 --base main
python3 -B "$RUNNER" run --manifest tests/regression/catalog.json \
  --profile quick --target linux-x64 --scenario open-command --output evidence/quick-1
```

For a release, stage the actual package in the build job. Generate its inventory from the checkout that built it. The command reads the source commit and hashes the staged bytes in place. Use the same command for quick-profile binaries.

```sh
python3 -B "$RUNNER" inventory --manifest tests/regression/catalog.json \
  --artifacts-dir staged --artifact linux-package example.rpm > staged/candidate.json
```

Repeat `--artifact ID RELATIVE_PATH` for a build that produces multiple artifacts. Use paths relative to the staging directory.

```sh
python3 -B "$RUNNER" run --manifest tests/regression/catalog.json \
  --profile release --target linux-x64 --candidate staged/candidate.json \
  --artifacts-dir staged --output evidence/release-linux-1
python3 -B "$RUNNER" verify-release --manifest tests/regression/catalog.json \
  --candidate staged/candidate.json --artifacts-dir staged \
  --report evidence/release-linux-1/report.json
```

Pass one `--report` for each report needed to cover the required matrix. Use one authoritative attempt per scenario and target when collecting release reports. The dry run hashes the staged files again and requires every staged artifact to be named by a required scenario. In CI, select the expected catalog and candidate inventory from the trusted release inputs and collect reports from known workflow jobs. Keep publishing and its credentials in the existing protected release workflow.

The decision lists each required case with a status and the paths and SHA-256 hashes of its supplied reports. `interaction_coverage` lists the entry points and targets proved by accepted evidence. The verification workflow summarizes unresolved cases and uploads the full decision for inspection.

Release reports fingerprint the release scenarios, their targets and fixtures, and required interaction coverage separately from the complete catalog. Edits limited to the quick profile preserve matching release evidence. If a legacy report contains only the full catalog hash, pass `--previous-manifest` with the exact trusted catalog snapshot that produced that report. The verifier compares both catalogs' release requirements and validates the candidate and selected scenario definitions before accepting the report.

When a report contains several scenarios and one needs a retry, rerun that scenario with `--scenario` into a fresh output directory. Use `--report-case REPORT SCENARIO` once for each case you want to reuse from the original report. Supply the targeted retry with `--report`. This command reuses the original `open-from-package` result and takes `export-from-package` from the retry.

```sh
python3 -B "$RUNNER" verify-release --manifest tests/regression/catalog.json \
  --candidate staged/candidate.json --artifacts-dir staged \
  --report-case evidence/first-run/report.json open-from-package \
  --report evidence/export-retry/report.json
```

Selected cases go through the same validation as whole reports, and the verifier still requires every case in the release matrix. Timing includes each source report's full duration once, including the work spent on cases later retried.

## Performance observations

An adapter can add `"environment": {"renderer": "cpu"}` and `"measurements": {"frame-time": {"unit": "ms", "samples": [9.2, 10.0, 9.5]}}` to its result. Record only measurements actually collected by the adapter. For frame timings, reuse samples from the Craft automation frame trace or existing benchmarks and keep renderer identity, viewport, and refresh-rate conditions in the environment labels.

The job summary and release decision show the sample count, median, p95, and maximum for each metric. The runner report retains the raw samples. Scenario and job durations measure the regression runner's overhead and help diagnose slow CI.

A scenario can declare a budget such as:

```json
{
  "metric": "frame-time",
  "unit": "ms",
  "statistic": "p95",
  "min_samples": 30,
  "mode": "advisory",
  "max_regression_percent": 15,
  "min_delta": 1
}
```

Budgets support `median`, `p95` (nearest rank), and `max`. Use an absolute `max`, a relative `max_regression_percent`, or both. A relative comparison requires a passing behavioral observation from a known-good report and an explicit runner class. Run both builds under the same scenario definition, fixtures, host environment, and adapter environment, and pass the earlier `report.json` as `--baseline`. The baseline can still supply its measurements if only the comparison against an earlier baseline was unverified. Review noise before changing a budget to required.

The release verifier recalculates required budgets from the recorded samples. Pass the trusted baseline to `verify-release --baseline PATH` for relative budgets. Repeat the flag for multiple targets. The decision records the baseline digests. Use `check-release --baseline PATH --runner-class CLASS` to run and verify a single target in one command.

Changing a budget preserves a baseline when the workload is unchanged. The runner fingerprints the workload separately from the full scenario policy. A change to the adapter, fixture, or scenario settings requires fresh comparable samples. The release verifier still checks the full scenario fingerprint when authorizing the current package.

For the built-in macOS release gate, set `macos-regression-runner-class` to a stable label for the worker configuration. Start with observation-only runs. When you have a known-good `report.json` from that class, review it and store it in the app checkout. Point `macos-regression-baseline` at its relative path and add a budget to the catalog. Preflight checks the report's app, profile, target, runner class, and workload fingerprints for required relative budgets.

The macOS worker compares the exact OS release and version, plus the environment the adapter reports. Preflight runs before the macOS worker starts, so a runner image update can still invalidate the baseline at test time. After an update, run the same scenario in observation-only mode on the new worker image with a known-good package. Review and store the fresh `report.json`, update `macos-regression-baseline` if its path changed, and then use the required budget again.

## Reuse in Actions

Call `regression-matrix.yml` when a job should run a profile on all eligible targets. Configure a runner for each selected target in the `runners` JSON input, such as `{"linux-x64":{"runner":"ubuntu-24.04","runner_class":"linux-release-x64"}}`. The planner selects cases from the app catalog, pins the app commit, and skips the matrix when no quick cases match. Each worker receives its scenario IDs and fetches only the pinned commit. Use `scenario` for a single case or omit it for the full selection. The default is one worker at a time.

For native input cases that require opt-in, add `"desktop_input": true` to the dedicated runner's entry in the matrix, or set the `desktop_input` input on the single-target workflow. The workflow enables native input only for opted-in release jobs. Configure a disposable desktop session and the OS permissions needed by the test on that worker.

For a release matrix, have the verification job run after the matrix even if a worker fails, so it can produce the blocking receipt. Pass the returned `source_ref` and `report_artifact_prefix` to `regression-verify-release.yml` with the same-run candidate artifact ID and `matrix_result: ${{ needs.regression.result }}` using the caller's matrix job ID. GitHub's failed-job retry can keep the current reports from successful targets and replace the reports from rerun targets. The verifier checks the matrix result plus the candidate, policy, and required cases. Each attempt's diagnostic archive remains available under its attempt number.

Use explicit `report_artifact_ids` when assembling evidence from targeted attempts in the same run. Matrix workers and the verifier stage their files in a fresh job directory, including on self-hosted workers.

The worker reads candidate inventories and automatic baselines from within the staged candidate bundle. Reports discovered with `--reports-dir` must resolve inside that directory. Use `--report PATH` to supply a report from another location explicitly.

The verifier uploads `release-decision.json` when it can evaluate the evidence. Input errors and failed candidate or report downloads block the job and produce `preflight-error.json` in the same decision archive. The job summary identifies the stage that failed. Decision archives and default worker report archives include the job's check-run ID so repeated calls can publish independently. Caller-specified worker report names are used as supplied.

To reuse passing cases from a full report alongside a targeted retry, pass the two artifact IDs and a `report_case_selection` map such as `{"regression-release-macos-arm64-all-1/report.json":["macos-dmg-signature"]}`. Reports named in the map contribute only the selected cases. The targeted report can be supplied in full. The local equivalent is `--reports-dir` with `--report-selection` pointing to that JSON file.

When a job has a staged candidate, Actions validates the target against its worker and plans cases before it downloads the package. An empty quick plan writes a zero-case report without downloading the build. An empty release plan stops before download. An explicit scenario or a matching quick change still uses the staged candidate.

List any staged program the adapter launches in the scenario's `executables` array, using IDs from its `artifacts` array. Actions can remove Unix execute permissions when transporting zipped artifacts. The reusable job restores the owner's execute bit for those files after checking their SHA-256. The same repair is available for an unpacked local download through `run --restore-executable-modes`. [GitHub artifact permissions](https://github.com/actions/upload-artifact#permission-loss)

Call the reusable workflow from an app repository with the catalog path, profile, target ID, and runner label. Set an optional scenario ID for targeted runs. For an automatic quick check, pass the base commit for affected-path selection. When the quick profile uses a test executable from an existing job, pass that job's staged artifact ID. For a release, pass the staged artifact ID and full source commit. A manual dispatch can name the workflow run ID that staged the artifact in the calling repository. The job uploads reports and diagnostics and shows advisory failures in its run summary.

The worker summary shows the first reason for a failed or skipped case or performance budget. The full report keeps the complete message. If the worker cannot produce a readable report, it writes `preflight-error.json` with the stage that stopped the run.

For relative performance budgets, include a trusted `baseline.json` in a single-target staged bundle or one file per target under `baselines/<target>.json` for a matrix. Workers read the baseline for their target, and the verifier reads the baselines from the same staging bundle.

Use a pinned revision of this workflow when wiring an app caller. The workflow returns the evidence artifact ID. Call `regression-verify-release.yml` with the candidate artifact ID and the evidence artifact IDs collected from the release jobs. Have the protected promotion job depend on that verification. The reusable workflows use read permissions and produce evidence or a dry-run decision.

## Framework verification

```sh
python3 -B -m unittest discover -s tests -p test_craft_regression.py -v
```

The tests use an authored miniature document reader and local package fixtures. They exercise the actual CLI with a known-bad and corrected package and cover rejected missing, failed, stale, and mutated release evidence. Product adapters supply the real app, OS, and hardware scenarios.

In the shared repository, `test-craft-regression.yml` runs the runner fixtures on Python 3.9 and 3.13 on Linux. The Python 3.13 job also runs the release workflow's shell command with passing, failing, and missing staged packages. A macOS job checks the bundle revision and mount cleanup using an authored disk image. These checks require no product build, signing credentials, or test VM.

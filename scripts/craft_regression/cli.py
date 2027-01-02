"""Inspect coverage, plan or run Craft suites, or dry-run a release decision."""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from html import escape
from pathlib import Path

from . import metrics
from .manifest import (
    Invalid, PROFILES, candidate_inventory, canonical_digest, checkout_manifest, file_within, ids, inventory_path, load_candidate,
    load_interaction_inventory, load_manifest, parse_json, read_json, require, staged_artifact_match, validate_candidate,
)
from .release import preflight_release, single_target_release_cases, verify_asset_checksums, verify_release
from .runner import changed_from, revision, run, scenario_digest, scenario_inputs, worker_host, workload_digest
from .summary import append_github_file, append_summary, console_text, release_summary


def parser():
    arguments = argparse.ArgumentParser(description=__doc__)
    commands = arguments.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        command = commands.add_parser(action)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--root", type=Path, default=Path.cwd())
        command.add_argument("--profile", choices=PROFILES, required=True)
        command.add_argument("--target", required=action == "run",
                             help="plan all targets when omitted" if action == "plan" else "target to run on this host")
        command.add_argument("--scenario", action="append", default=[])
        command.add_argument("--changed-path", action="append", default=[])
        command.add_argument("--base", help="Git base commit for quick profile path selection")
    commands.choices["plan"].add_argument("--check-host", action="store_true",
                                          help="validate the current worker against the selected target")
    execute = commands.choices["run"]
    execute.add_argument("--output", type=Path, required=True)
    execute.add_argument("--candidate", type=Path)
    execute.add_argument("--artifacts-dir", type=Path)
    execute.add_argument("--restore-executable-modes", action="store_true",
                         help="restore owner execute permission on verified artifacts declared as executables")
    execute.add_argument("--baseline", type=Path)
    execute.add_argument("--runner-class")

    coverage = commands.add_parser("coverage", help="list planned interaction coverage for all targets")
    coverage.add_argument("--manifest", type=Path, required=True)
    coverage.add_argument("--interaction-inventory", type=Path, help="compare against a snapshot of supported interactions")

    inventory = commands.add_parser("inventory", help="produce candidate.json for already-staged artifacts")
    inventory.add_argument("--manifest", type=Path, required=True)
    inventory.add_argument("--root", type=Path, default=Path.cwd(), help="checkout used to build the staged artifacts")
    inventory.add_argument("--artifacts-dir", type=Path, required=True)
    inventory.add_argument("--artifact", action="append", nargs=2, metavar=("ID", "RELATIVE_PATH"), required=True)

    preflight = commands.add_parser("preflight-release", help="validate the inputs for a single-target release before building")
    preflight.add_argument("--manifest", type=Path, required=True)
    preflight.add_argument("--root", type=Path, default=Path.cwd(), help="app checkout that contains the fixtures")
    preflight.add_argument("--target", required=True)
    preflight.add_argument("--artifact-id", action="append", required=True, help="ID of an artifact the release job will stage")
    preflight.add_argument("--app", help="app ID expected by the release workflow")
    preflight.add_argument("--host", nargs=2, metavar=("OS", "ARCH"), help="host OS and architecture expected by the release workflow")
    preflight.add_argument("--checkout-baseline", help="trusted baseline report relative to the app checkout")
    preflight.add_argument("--runner-class")

    check = commands.add_parser("check-release", help="inventory, test, and verify a staged candidate on one target")
    check.add_argument("--manifest", type=Path, required=True)
    check.add_argument("--root", type=Path, default=Path.cwd(), help="checkout used to build the staged artifacts")
    check.add_argument("--target", required=True)
    check.add_argument("--artifacts-dir", type=Path, required=True)
    check.add_argument("--artifact", action="append", nargs=2, metavar=("ID", "RELATIVE_PATH"), default=[])
    check.add_argument("--artifact-glob", action="append", nargs=2, metavar=("ID", "PATTERN"), default=[],
                       help="match exactly one staged filename in the artifact directory")
    baseline = check.add_mutually_exclusive_group()
    baseline.add_argument("--baseline", type=Path, help="trusted earlier runner report for this target")
    baseline.add_argument("--checkout-baseline", help="trusted baseline report relative to the app checkout")
    check.add_argument("--runner-class")
    check.add_argument("--output", type=Path, required=True)
    check.add_argument("--restore-executable-modes", action="store_true",
                       help="restore owner execute permission for verified staged executables")
    check.add_argument("--summary", type=Path, help="append a Markdown release summary")
    check.add_argument("--github-output", action="store_true",
                       help="write the approved candidate to the GitHub Actions step output file")

    verify = commands.add_parser("verify-release", help="check evidence for promotion without publishing")
    verify.add_argument("--manifest", type=Path, required=True)
    verify.add_argument("--candidate", type=Path, required=True)
    verify.add_argument("--expected-revision",
                        help="full source commit authorized for promotion")
    verify.add_argument("--artifacts-dir", type=Path, required=True)
    verify.add_argument("--baseline", type=Path, action="append", default=[],
                        help="trusted earlier runner report, repeated for different targets")
    verify.add_argument("--report", type=Path, action="append", default=[])
    verify.add_argument("--previous-manifest", type=Path, action="append", default=[],
                        help="legacy report catalog snapshot with identical release requirements")
    verify.add_argument("--report-case", nargs=2, metavar=("REPORT", "SCENARIO"), action="append", default=[],
                        help="use only the named scenario from a release report; repeat to select multiple cases")
    verify.add_argument("--reports-dir", type=Path,
                        help="directory containing separately downloaded report artifacts")
    verify.add_argument("--report-selection", type=Path,
                        help="JSON mapping of report paths in --reports-dir to the scenario IDs to reuse")
    verify.add_argument("--summary", type=Path, help="append a Markdown release summary")
    verify.add_argument("--matrix-result", choices=("success", "failure", "cancelled", "skipped"),
                        help="GitHub Actions result of the matrix that ran these checks")

    assets = commands.add_parser("verify-release-assets",
                                 help="compare the approved candidate on stdin with the draft's SHA256SUMS")
    assets.add_argument("--expected-revision", required=True)
    return arguments


def release_reports(args):
    reports = list(args.report)
    cases = {}
    for report, scenario in args.report_case:
        cases.setdefault(Path(report).resolve(), []).append(scenario)
    require(args.report_selection is None or args.reports_dir is not None,
            "--report-selection requires --reports-dir")
    if args.reports_dir is None:
        return reports, cases

    root = args.reports_dir.resolve()
    require(root.is_dir(), "--reports-dir must be a directory")
    found = {}
    for path in [root / "report.json", *sorted(root.glob("*/report.json"))]:
        if path.is_file() or path.is_symlink():
            name = path.relative_to(root).as_posix()
            found[name] = file_within(root, path, f"discovered report {name}")
    if args.report_selection:
        selection, _ = read_json(args.report_selection)
        require(isinstance(selection, dict), "report selection must map report paths to scenario lists")
        for name, selected in selection.items():
            require(name in found, f"selected report does not exist under --reports-dir: {name}")
            scenario_names = ids(selected, f"scenario selection for {name}")
            require(scenario_names, f"scenario selection for {name} is empty")
            cases.setdefault(found[name], []).extend(scenario_names)
    reports.extend(path for path in found.values() if path not in cases)
    return reports, cases


def checkout_baseline(args, manifest, root):
    path = inventory_path(root, args.checkout_baseline, "release baseline")
    require(args.runner_class and args.runner_class.strip(), "a release baseline needs a configured runner class")
    baseline, _ = read_json(path)
    require(isinstance(baseline, dict) and type(baseline.get("version")) is int and baseline["version"] == 1,
            "unrecognized baseline report")
    host = baseline.get("host")
    require(baseline.get("app") == manifest.app and baseline.get("profile") == "release"
            and baseline.get("target") == args.target and isinstance(host, dict)
            and host.get("runner_class") == args.runner_class,
            "baseline app, profile, target, or runner class differs")
    for (name, target), scenario in manifest.required_release().items():
        budgets = [budget for budget in scenario.get("budgets", [])
                   if budget["mode"] == "required" and "max_regression_percent" in budget]
        if target != args.target or not budgets:
            continue
        inputs = scenario_inputs(manifest, name)
        row = {"scenario": name, "scenario_digest": canonical_digest(inputs), "workload_digest": workload_digest(inputs)}
        try:
            previous = metrics.baseline_scenario(baseline, row, scenario.get("checks", []))
            for budget in budgets:
                metrics.measurement_value(previous, budget)
        except Invalid as error:
            raise Invalid(f"release baseline for {name}: {error}") from error
    return baseline


def check_release(args):
    started = time.monotonic()
    output = args.output.resolve()
    try:
        root = args.root.resolve(strict=True)
        manifest = load_manifest(checkout_manifest(root, args.manifest))
        artifacts = args.artifacts_dir.resolve(strict=True)
        entries = args.artifact + [staged_artifact_match(artifacts, *entry) for entry in args.artifact_glob]
        require(entries, "provide at least one --artifact or --artifact-glob")
        single_target_release_cases(manifest, args.target, [name for name, _ in entries])
        runner_class = args.runner_class or None
        worker_host(manifest, args.target, runner_class)
        planned = manifest.plan("release", args.target)
        if args.checkout_baseline:
            baseline = checkout_baseline(args, manifest, root)
        else:
            baseline = read_json(args.baseline)[0] if args.baseline else None
        candidate = candidate_inventory(manifest, revision(root), artifacts, entries)
        suite_started = time.monotonic()
        report = run(manifest, root, output, "release", args.target, planned,
                     candidate=candidate, artifact_root=artifacts, baseline=baseline, runner_class=runner_class,
                     restore_executable_modes=args.restore_executable_modes)
    except (Invalid, OSError, subprocess.CalledProcessError) as error:
        if output.exists():
            raise
        output.mkdir(parents=True, exist_ok=False)
        elapsed = round(time.monotonic() - started, 6)
        problem = {"version": 1, "target": args.target, "message": str(error), "elapsed_seconds": elapsed}
        (output / "preflight-error.json").write_text(json.dumps(problem, indent=2) + "\n", encoding="utf-8")
        append_summary([
            "### Release check blocked during preflight",
            "",
            f"Blocked after {elapsed:.2f}s.",
            "",
            *(f"    {line}" for line in problem["message"].splitlines()),
        ], args.summary, root=output.parent)
        raise

    verification_started = time.monotonic()
    decision = verify_release(manifest, candidate, artifacts, [output / "report.json"], baselines={args.target: baseline})
    finished = time.monotonic()
    decision["check_timing"] = {
        "catalog_and_inventory_seconds": round(suite_started - started, 6),
        "suite_seconds": round(verification_started - suite_started, 6),
        "verification_seconds": round(finished - verification_started, 6),
        "total_seconds": round(finished - started, 6),
    }
    for filename, value in (("candidate.json", candidate), ("release-decision.json", decision)):
        (output / filename).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    release_summary(decision, args.summary, root=output.parent)
    if decision["allowed"] and args.github_output:
        append_github_file("GITHUB_OUTPUT", ["approved-candidate=" + json.dumps(candidate, separators=(",", ":"))])
    print_summary(report, output)
    print("Release check passed." if decision["allowed"] else "Release check blocked.")
    return int(not decision["allowed"])


def execute(args):
    if args.action == "check-release":
        return check_release(args)
    if args.action == "verify-release-assets":
        candidate = validate_candidate(parse_json(sys.stdin.buffer.read(), "approved candidate"))
        checksums = inventory_path(Path.cwd().resolve(), "SHA256SUMS.txt", "draft checksums")
        untested = verify_asset_checksums(candidate, args.expected_revision, checksums.read_bytes())
        verified = f"Verified {len(candidate['artifacts'])} tested release assets against SHA256SUMS."
        label = "Other checksummed files outside the regression gate"
        print(verified)
        if untested:
            line = f"{label}: " + ", ".join(repr(name) for name in untested)
            print(console_text(line, sys.stdout))
            append_summary([verified, "", f"**{label}**", "", *[f"- <code>{escape(repr(name))}</code>" for name in untested]])
        return 0

    if args.action == "preflight-release":
        root = args.root.resolve(strict=True)
        manifest = load_manifest(checkout_manifest(root, args.manifest))
        require(args.app is None or args.app == manifest.app,
                f"release expects app {args.app}, catalog names {manifest.app}")
        count = preflight_release(manifest, root, args.target, args.artifact_id, expected_host=args.host)
        needs_baseline = any(
            budget["mode"] == "required" and "max_regression_percent" in budget
            for scenario in manifest.required_release().values() for budget in scenario.get("budgets", [])
        )
        require(args.checkout_baseline or not needs_baseline, "required relative performance budgets need a baseline report")
        if args.checkout_baseline:
            checkout_baseline(args, manifest, root)
        print(f"Validated {count} required release scenarios for {manifest.app}/{args.target}.")
        return 0

    manifest = load_manifest(args.manifest)
    if args.action == "inventory":
        source = revision(args.root)
        artifact_root = args.artifacts_dir.resolve(strict=True)
        inventory = candidate_inventory(manifest, source, artifact_root, args.artifact)
        print(json.dumps(inventory, indent=2))
        return 0

    if args.action == "coverage":
        rows = manifest.planned_coverage()
        report = {
            "app": manifest.app,
            "manifest_digest": manifest.digest,
            "without_scenarios": sum(not row["quick_scenarios"] and not row["release_scenarios"] for row in rows),
            "without_required_release_scenarios": sum(
                row["required_interaction"] and not row["required_release_scenarios"] for row in rows
            ),
            "planned_coverage": rows,
        }
        if args.interaction_inventory:
            inventory, source, digest = load_interaction_inventory(args.interaction_inventory, manifest)
            planned = {(row["interaction"], row["entry_point"], row["target"]) for row in rows
                       if row["quick_scenarios"] or row["release_scenarios"]}
            report["interaction_inventory"] = {
                "revision": source,
                "sha256": digest,
                "entries": len(inventory),
                "entries_in_catalog": len(inventory & manifest.catalog),
                "entries_with_scenarios": len(inventory & planned),
                "absent_from_catalog": [
                    {"interaction": name, "entry_point": entry, "target": target}
                    for name, entry, target in sorted(inventory - manifest.catalog)
                ],
            }
        print(json.dumps(report, indent=2))
        return 0

    if args.action == "verify-release":
        candidate = load_candidate(args.candidate, manifest.app)
        if args.expected_revision is not None:
            require(candidate["revision"] == args.expected_revision,
                    "staged candidate differs from the authorized source revision")
        reports, report_cases = release_reports(args)
        previous_manifests = [load_manifest(path) for path in args.previous_manifest]
        baselines = {}
        for path in args.baseline:
            baseline, _ = read_json(path)
            target = baseline.get("target") if isinstance(baseline, dict) else None
            require(isinstance(target, str) and target in manifest.targets, f"{path}: baseline has no catalog target")
            require(target not in baselines, f"more than one baseline was supplied for {target}")
            baselines[target] = baseline
        decision = verify_release(manifest, candidate, args.artifacts_dir.resolve(strict=True), reports, report_cases,
                                  previous_manifests=previous_manifests, baselines=baselines)
        if args.matrix_result and args.matrix_result != "success":
            decision["allowed"] = False
            decision["reasons"].insert(0, f"release matrix result was {args.matrix_result}")
        release_summary(decision, args.summary, root=Path.cwd())
        print(json.dumps(decision, indent=2))
        return int(not decision["allowed"])

    root = args.root.resolve(strict=True)
    if args.action == "plan" and args.check_host:
        require(args.target is not None, "--check-host requires --target")
    changes = args.changed_path or None
    if args.base:
        require(args.profile == "quick", "--base is only supported in the quick profile")
        try:
            from_base = changed_from(root, args.base)
        except subprocess.CalledProcessError:
            from_base = None
        if from_base is None:
            print("Git base unavailable, running all quick scenarios", file=sys.stderr)
            changes = None
        else:
            changes = (changes or []) + from_base
    if args.target is None:
        matrix = manifest.plan_matrix(args.profile, args.scenario, changes, root=root)
        print(json.dumps({
            "app": manifest.app, "profile": args.profile, "manifest_digest": manifest.digest,
            "targets": [
                {
                    "target": target, **manifest.targets[target],
                    "artifacts": sorted({
                        item for scenario in cases.values() for item in scenario.get("artifacts", [])
                    }),
                    "scenarios": [
                        {"id": name, "digest": scenario_digest(manifest, name),
                         "required": args.profile == "release" and scenario.get("required", True)}
                        for name, scenario in cases.items()
                    ],
                }
                for target, cases in matrix.items()
            ],
        }, indent=2))
        return 0

    planned = manifest.plan(args.profile, args.target, args.scenario, changes, root=root)
    if args.action == "plan":
        if args.check_host:
            worker_host(manifest, args.target)
        print(json.dumps({
            "app": manifest.app, "profile": args.profile, "target": args.target,
            "scenarios": [{"id": name, "digest": scenario_digest(manifest, name)} for name in planned],
        }, indent=2))
        return 0

    require(bool(args.candidate) == bool(args.artifacts_dir), "--candidate and --artifacts-dir are required together")
    candidate = load_candidate(args.candidate, manifest.app) if args.candidate else None
    artifact_root = args.artifacts_dir.resolve(strict=True) if args.artifacts_dir else None
    baseline = read_json(args.baseline)[0] if args.baseline else None
    report = run(manifest, root, args.output.resolve(), args.profile, args.target, planned,
                 candidate=candidate, artifact_root=artifact_root, baseline=baseline, runner_class=args.runner_class,
                 restore_executable_modes=args.restore_executable_modes)
    print_summary(report, args.output)
    return int(args.profile == "release" and any(
        planned[name].get("required", True) and row["status"] != "passed"
        for name, row in report["results"].items()
    ))


def print_summary(report, output):
    for name, row in report["results"].items():
        line = f"{row['status']:7} {name} ({row['seconds']:.3f}s) {row.get('message', '')}".rstrip()
        print(console_text(line, sys.stdout))
    print(console_text(f"{len(report['results'])} scenarios, {report['seconds']:.3f}s; evidence: {output}", sys.stdout))


def exit_on_sigterm(signum, _frame):
    sys.exit(128 + signum)


def main(argv=None):
    if os.name == "posix":
        signal.signal(signal.SIGTERM, exit_on_sigterm)
    try:
        args = parser().parse_args(argv)
    except SystemExit as error:
        return error.code
    try:
        return execute(args)
    except (Invalid, OSError, subprocess.CalledProcessError) as error:
        print(console_text(f"craft-regression: {error}", sys.stderr), file=sys.stderr)
        return 2

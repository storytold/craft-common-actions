"""Plan or execute a regression job using its GitHub Actions inputs."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from craft_regression import cli
from craft_regression.manifest import (
    Invalid, checkout_manifest, file_within, identifier, ids, inventory_path, object_fields,
    parse_json, read_json, require, validate_candidate,
)
from craft_regression.runner import revision
from craft_regression.summary import append_github_file, append_summary, suite_summary_lines


RELEASE_PACKAGES = {
    "macos-arm64": ("macos-15", "release-macos-universal", "macos-universal-dmg", "*.dmg"),
    "windows-x64": ("windows-latest", "release-windows-x64", "windows-x64-msi", "*.msi"),
    "windows-arm64": ("windows-11-arm", "release-windows-arm64", "windows-arm64-msi", "*.msi"),
    "linux-x64": ("ubuntu-22.04", "release-linux-x86_64", "linux-x64-appimage", "*.AppImage"),
    "linux-arm64": ("ubuntu-24.04-arm", "release-linux-aarch64", "linux-arm64-appimage", "*.AppImage"),
}


def macos_release_options(target):
    if target != "macos-arm64":
        return []
    return [
        "--checkout-baseline=" + os.environ.get("REGRESSION_BASELINE", ""),
        "--runner-class=" + os.environ.get("REGRESSION_RUNNER_CLASS", ""),
    ]


def preflight_packaged_release():
    catalogs = parse_json(os.environ["CRAFT_RELEASE_MANIFESTS"], "release-regression-manifests")
    object_fields(catalogs, (), RELEASE_PACKAGES, label="release-regression-manifests")
    for target, catalog in catalogs.items():
        require(isinstance(catalog, str) and catalog.strip() and catalog.isprintable(),
                f"{target} needs a catalog path")

    app = os.environ["APP_NAME"]
    dry_run = os.environ.get("CRAFT_RELEASE_DRY_RUN") == "true"
    if catalogs:
        require(os.environ["GITHUB_REPOSITORY"].lower() == f"storytold/{app}".lower()
                and (dry_run or os.environ["GITHUB_EVENT_NAME"] in {"push", "workflow_dispatch"}),
                "release-regression-manifests requires a Craft app release push or manual run")
        if not dry_run and os.access("packaging/linux/flatpak-oci.sh", os.X_OK):
            require(os.environ.get("CRAFT_STAGE_FLATPAK_OCI") == "true",
                    "set stage-flatpak-oci for a regression-gated release with a Flatpak OCI publisher")
    require(not ("macos-arm64" in catalogs and os.environ.get("LEGACY_MACOS_MANIFEST")),
            "configure macos-arm64 in release-regression-manifests or macos-regression-manifest once")

    jobs = []
    for target, catalog in catalogs.items():
        runner, package, artifact, _ = RELEASE_PACKAGES[target]
        code = cli.main([
            "preflight-release", f"--manifest={catalog}", f"--app={app}", f"--target={target}",
            "--host", *target.split("-"), "--artifact-id", artifact, *macos_release_options(target),
        ])
        if code:
            return code
        jobs.append({"target": target, "manifest": catalog, "runner": runner, "package": package})

    append_github_file("GITHUB_OUTPUT", [
        "package-manifests=" + json.dumps(catalogs, separators=(",", ":")),
        "package-matrix=" + (json.dumps({"include": jobs}, separators=(",", ":")) if jobs and not dry_run else ""),
    ])
    return 0


def check_packaged_release():
    target = os.environ["CRAFT_TARGET"]
    _, _, artifact, pattern = RELEASE_PACKAGES[target]
    work = Path(tempfile.mkdtemp(prefix="release-regression-", dir=os.environ["RUNNER_TEMP"]))
    results = work / "results"
    append_github_file("GITHUB_OUTPUT", [f"evidence-path={results}"])
    code = cli.main([
        "check-release", "--manifest=" + os.environ["REGRESSION_MANIFEST"], f"--target={target}",
        "--artifacts-dir", os.environ["CRAFT_ARTIFACTS_DIR"], "--artifact-glob", artifact, pattern,
        "--output", str(results), "--restore-executable-modes",
        *macos_release_options(target),
    ])
    if code == 0:
        approval = work / f"approval-{target}.json"
        approval.write_bytes((results / "candidate.json").read_bytes())
        append_github_file("GITHUB_OUTPUT", [f"approval-path={approval}"])
    return code


def collect_packaged_release_evidence():
    catalogs = parse_json(os.environ["CRAFT_RELEASE_MANIFESTS"], "release regression targets")
    app = os.environ["APP_NAME"]
    source = os.environ["GITHUB_SHA"]
    artifacts = {}
    legacy_macos = bool(os.environ.get("LEGACY_MACOS_MANIFEST"))
    targets = list(catalogs)
    if legacy_macos:
        targets.append("macos-arm64")
    if not targets:
        return 0

    for target in targets:
        artifact = RELEASE_PACKAGES[target][2]
        if target == "macos-arm64" and legacy_macos:
            raw = os.environ.get("APPROVED_LEGACY_MACOS")
            require(raw, f"{target} produced no approved candidate")
            candidate = parse_json(raw, target)
        else:
            root = Path(os.environ["CRAFT_APPROVALS_DIR"]).resolve()
            path = root / f"approval-{target}.json"
            require(path.is_file(), f"{target} produced no approved candidate")
            candidate, _ = read_json(file_within(root, path, f"{target} approval"))
        inventory = validate_candidate(candidate, app=app)
        require(inventory["revision"] == source, f"{target} tested a different source commit")
        require(inventory["artifacts"].keys() == {artifact}, f"{target} approved unexpected package IDs")
        artifacts.update(inventory["artifacts"])

    candidate = {"version": 1, "app": app, "revision": source, "artifacts": artifacts}
    append_github_file("GITHUB_OUTPUT", ["approved-candidate=" + json.dumps(candidate, separators=(",", ":"))])
    return 0


def matrix_outputs(plan, root):
    runners = json.loads(os.environ["CRAFT_RUNNERS"])
    require(isinstance(runners, dict), "runners must be an object keyed by catalog target")
    jobs = []
    for planned in plan["targets"]:
        target = planned["target"]
        require(target in runners, f"no runner is configured for {target}")
        config = runners[target]
        object_fields(config, ("runner",), ("runner_class", "desktop_input"), label=f"runner for {target}")
        runner = config["runner"]
        runner_class = config.get("runner_class", "")
        require(isinstance(runner, str) and runner.strip() and isinstance(runner_class, str),
                f"runner for {target} must have a label and an optional runner class")
        desktop_input = config.get("desktop_input", False)
        require(type(desktop_input) is bool, f"desktop_input for {target} must be a boolean")
        cases = json.dumps([case["id"] for case in planned["scenarios"]], separators=(",", ":"))
        jobs.append({"target": target, "runner": runner, "runner_class": runner_class, "desktop_input": desktop_input,
                     "selected_scenarios": cases})
    require(jobs or plan["profile"] == "quick", "release profile selected no targets")
    return {
        "has_scenarios": "true" if jobs else "false",
        "matrix": json.dumps({"include": jobs}),
        "source_ref": revision(root),
        "report_artifact_prefix": f"regression-matrix-{uuid.uuid4().hex}",
    }


def app_catalog():
    root = Path("app").resolve()
    return root, checkout_manifest(root, root / os.environ["CRAFT_MANIFEST"])


def selection_args():
    scenario = os.environ.get("CRAFT_SCENARIO")
    base = os.environ.get("CRAFT_BASE")
    if planned := os.environ.get("CRAFT_SELECTED_SCENARIOS"):
        require(not (scenario or base), "a planned scenario list cannot be combined with a scenario or Git base")
        cases = ids(json.loads(planned), "planned scenarios")
        require(cases, "a planned scenario list cannot be empty")
        return [f"--scenario={name}" for name in cases]
    args = []
    if scenario:
        args.append(f"--scenario={scenario}")
    if base:
        args.append(f"--base={base}")
    return args


def write_preflight_error(directory, stage, message, *, target=None):
    receipt = {"version": 1, "stage": stage, "message": message}
    if target is not None:
        receipt["target"] = target
    directory.mkdir(exist_ok=True)
    (directory / "preflight-error.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def summarize_worker(directory):
    results = directory / "regression-results"
    path = results / "report.json"
    if path.is_file():
        try:
            report, _ = read_json(path)
            lines = suite_summary_lines(report)
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
            stage, message = "report", f"The regression report could not be read. {error}"
        else:
            append_summary(lines)
            return 0
    elif os.environ.get("CRAFT_PLAN_OUTCOME") in {"failure", "cancelled"}:
        stage, message = "plan", "Scenario planning stopped before the suite ran. See Plan regression scenarios."
    elif os.environ.get("CRAFT_DOWNLOAD_OUTCOME") in {"failure", "cancelled"}:
        stage, message = "candidate-download", "The staged candidate could not be downloaded. See Download the staged candidate."
    else:
        stage, message = "run", "The regression runner produced no report. See Run regression profile."

    write_preflight_error(results, stage, message, target=os.environ["CRAFT_TARGET"])
    append_summary(["### Craft regression", "", *(f"    {line}" for line in message.splitlines())])
    print(message, file=sys.stderr)
    return 2


def verification_error(directory, stage, message):
    write_preflight_error(directory, stage, message)
    append_summary(["### Release promotion blocked", "", *(f"    {line}" for line in message.splitlines())])
    print(message, file=sys.stderr)
    return 2


def validate_evidence_source(directory):
    prefix = os.environ["CRAFT_REPORT_PREFIX"]
    try:
        require(not (prefix and os.environ["CRAFT_REPORT_IDS"]), "select report artifact IDs or a matrix prefix")
        if prefix:
            require(re.fullmatch(r"regression-matrix-[0-9a-f]{32}", prefix), "invalid regression matrix evidence prefix")
            require(os.environ["CRAFT_MATRIX_RESULT"] in {"success", "failure", "cancelled", "skipped"},
                    "matrix evidence requires the dependency's matrix_result")
    except Invalid as error:
        return verification_error(directory, "evidence-source", str(error))
    return 0


def staged_directory(directory, name):
    root = directory.resolve()
    path = (root / name).resolve()
    require(root in path.parents, f"{name} must resolve inside the run directory")
    return path


def staged_baselines(candidate):
    paths = sorted(path for path in (candidate / "baselines").glob("*.json") if path.is_file() or path.is_symlink())
    if not paths:
        baseline = candidate / "baseline.json"
        if baseline.is_file() or baseline.is_symlink():
            paths = [baseline]
    baselines = {}
    for path in paths:
        name = path.relative_to(candidate).as_posix()
        baselines[name] = file_within(candidate, path, f"staged baseline {name}")
    return baselines


def verify(directory):
    if os.environ["CRAFT_CANDIDATE_DOWNLOAD"] != "success":
        return verification_error(directory, "candidate-download", "The staged release candidate could not be downloaded.")
    if os.environ["CRAFT_REPORT_IDS"] or os.environ["CRAFT_REPORT_PREFIX"]:
        if os.environ["CRAFT_REPORT_DOWNLOAD"] != "success":
            return verification_error(directory, "report-download", "The regression reports could not be downloaded.")
    try:
        root, manifest = app_catalog()
        source = revision(root)
        require(source == os.environ["CRAFT_SOURCE_REF"], "app checkout differs from the authorized source revision")
        candidate = staged_directory(directory, "staged-candidate")
        inventory = inventory_path(candidate, "candidate.json", "staged candidate inventory")
        args = [
            "verify-release",
            "--manifest", str(manifest), "--candidate", str(inventory),
            "--artifacts-dir", str(candidate), f"--expected-revision={source}",
        ]
        for baseline in staged_baselines(candidate).values():
            args.extend(["--baseline", str(baseline)])
        reports = staged_directory(directory, "regression-reports")
        if selection := os.environ.get("CRAFT_REPORT_SELECTION"):
            selection_path = directory / "regression-report-selection.json"
            selection_path.write_text(selection, encoding="utf-8")
            args.extend(["--report-selection", str(selection_path), "--reports-dir", str(reports)])
        elif reports.is_dir():
            args.extend(["--reports-dir", str(reports)])
        if matrix_result := os.environ.get("CRAFT_MATRIX_RESULT"):
            args.append(f"--matrix-result={matrix_result}")
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(args)
        decision = stdout.getvalue()
        if code in {0, 1} and decision.strip():
            (directory / "release-decision.json").write_text(decision, encoding="utf-8")
            sys.stdout.write(decision)
            sys.stderr.write(stderr.getvalue())
            return code
        return verification_error(directory, "verification", stderr.getvalue().strip() or "The verifier produced no decision.")
    except (Invalid, OSError, subprocess.CalledProcessError) as error:
        return verification_error(directory, "verification", str(error))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=(
        "prepare", "plan", "plan-matrix", "run", "summarize", "validate-evidence", "verify",
        "preflight-packaged-release", "check-packaged-release", "collect-packaged-release-evidence",
    ))
    action = parser.parse_args().action
    if action == "preflight-packaged-release":
        return preflight_packaged_release()
    if action == "check-packaged-release":
        return check_packaged_release()
    if action == "collect-packaged-release-evidence":
        return collect_packaged_release_evidence()
    if action == "prepare":
        directory = tempfile.mkdtemp(prefix="craft-regression-", dir=os.environ["RUNNER_TEMP"])
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"directory={directory}\n")
        return 0

    if action == "validate-evidence":
        return validate_evidence_source(Path(os.environ["CRAFT_RUN_DIR"]))
    if action == "verify":
        return verify(Path(os.environ["CRAFT_RUN_DIR"]))
    if action == "summarize":
        return summarize_worker(Path(os.environ["CRAFT_RUN_DIR"]))

    root, manifest = app_catalog()
    args = [
        "plan" if action == "plan-matrix" else action,
        "--root", str(root), "--manifest", str(manifest),
        f"--profile={os.environ['CRAFT_PROFILE']}",
    ]
    if action != "plan-matrix":
        args.append(f"--target={os.environ['CRAFT_TARGET']}")
    if action == "plan":
        args.append("--check-host")
    args.extend(selection_args())

    if action in {"plan", "plan-matrix"}:
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = cli.main(args)
        if code:
            return code
        plan = json.loads(stdout.getvalue())
        if action == "plan-matrix":
            outputs = matrix_outputs(plan, root)
        else:
            require(plan["scenarios"] or plan["profile"] == "quick", "release profile selected no scenarios")
            outputs = {"has_scenarios": "true" if plan["scenarios"] else "false"}
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            for key, value in outputs.items():
                output.write(f"{key}={value}\n")
        return 0

    directory = Path(os.environ.get("CRAFT_RUN_DIR", "."))
    args.extend(["--output", str(directory / "regression-results")])
    if runner_class := os.environ.get("CRAFT_RUNNER_CLASS"):
        args.append(f"--runner-class={runner_class}")
    if os.environ.get("CRAFT_CANDIDATE"):
        candidate = staged_directory(directory, "staged-candidate")
        inventory = inventory_path(candidate, "candidate.json", "staged candidate inventory")
        args.extend(["--candidate", str(inventory), "--artifacts-dir", str(candidate),
                     "--restore-executable-modes"])
        target = identifier(os.environ["CRAFT_TARGET"], "target ID")
        baselines = staged_baselines(candidate)
        baseline = baselines.get(f"baselines/{target}.json") or baselines.get("baseline.json")
        if baseline is not None:
            args.extend(["--baseline", str(baseline)])
    return cli.main(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Invalid, json.JSONDecodeError, OSError, subprocess.CalledProcessError) as error:
        print(f"craft-regression-workflow: {error}", file=sys.stderr)
        sys.exit(2)

"""Dry-run the promotion decision against local packages and runner reports."""

import re
from datetime import datetime

from . import metrics
from .manifest import Invalid, canonical_digest, number, read_json, relative_path, require
from .results import adapter_result, validate_passed_checks
from .runner import scenario_digest, scenario_inputs, verify_files, workload_digest


CHECKSUM_ESCAPES = {b"n": b"\n", b"r": b"\r", b"\\": b"\\"}


def verify_asset_checksums(candidate, expected_revision, checksums):
    require(candidate["revision"] == expected_revision, "tested candidate differs from the release source revision")
    published = {}
    for line in checksums.split(b"\n"):
        line = line.removesuffix(b"\r")
        escaped = line.startswith(b"\\")
        if escaped:
            line = line[1:]
        if line[64:66] in (b"  ", b" *"):
            filename = line[66:]
            if escaped:
                filename = re.sub(rb"\\([\\nr])", lambda match: CHECKSUM_ESCAPES[match[1]], filename)
            published.setdefault(filename, []).append(line[:64])
    tested = set()
    for artifact in candidate["artifacts"].values():
        filename = artifact["path"]
        require(relative_path(filename, "tested asset").name == filename,
                f"tested asset {filename!r} must be at the root of the draft")
        encoded_name = filename.encode("utf-8")
        matches = published.get(encoded_name, [])
        require(len(matches) == 1, f"expected one release checksum for tested asset {filename!r}; found {len(matches)}")
        require(matches[0] == artifact["sha256"].encode("ascii"),
                f"release SHA-256 differs from the tested asset {filename!r}")
        tested.add(encoded_name)
    return sorted(name.decode("utf-8", errors="backslashreplace") for name in published.keys() - tested)


def validate_report(report, manifest, candidate, release_digest, legacy_digests):
    require(isinstance(report, dict) and type(report.get("version")) is int and report["version"] == 1,
            "unrecognized runner report")
    require(report.get("app") == manifest.app and report.get("profile") == "release",
            "report must be from this app's release profile")
    require(report.get("revision") == candidate["revision"]
            and report.get("candidate_digest") == canonical_digest(candidate),
            "stale report: candidate differs")
    if "release_manifest_digest" in report:
        require(report["release_manifest_digest"] == release_digest, "stale report: release manifest differs")
    else:
        digest = report.get("manifest_digest")
        require(isinstance(digest, str) and digest in legacy_digests, "stale report: legacy test manifest differs")
    require(isinstance(report.get("target"), str) and report["target"] in manifest.targets,
            "report target is not in the manifest")
    target = manifest.targets[report["target"]]
    host = report.get("host")
    require(isinstance(host, dict) and host.get("os") == target["host_os"]
            and host.get("arch") == target["host_arch"], "report host differs from declared target")
    require(isinstance(report.get("results"), dict), "report lacks scenario results")


def validate_pass(row, name, manifest, candidate, report, baseline):
    require(isinstance(row, dict) and row.get("scenario") == name, f"malformed result for {name}")
    inputs = scenario_inputs(manifest, name)
    require(row.get("scenario_digest") == canonical_digest(inputs), f"stale scenario definition for {name}")
    if "workload_digest" in row:
        require(row["workload_digest"] == workload_digest(inputs), f"stale scenario workload for {name}")
    require(row.get("status") == "passed", f"{name} did not pass: {row.get('message', row.get('status'))}")
    require(type(row.get("exit_code")) is int and row["exit_code"] == 0, f"{name}: no successful adapter exit")
    adapter = adapter_result(row.get("adapter"))
    require(adapter["status"] == "passed", f"{name}: no passing adapter result")
    scenario = inputs["scenario"]
    validate_passed_checks(adapter, scenario.get("checks", []))
    fixtures = {key: manifest.fixtures[key]["sha256"] for key in scenario.get("fixtures", [])}
    require(row.get("fixtures") == fixtures, f"{name}: fixture evidence differs")
    artifacts = {key: candidate["artifacts"][key]["sha256"] for key in scenario.get("artifacts", [])}
    require(row.get("artifacts") == artifacts, f"{name}: artifact evidence differs")
    budgets = row.get("budgets", [])
    require(isinstance(budgets, list) and all(isinstance(budget, dict) for budget in budgets),
            f"{name}: malformed budget results")
    evaluations = metrics.evaluate(scenario.get("budgets", []), report, baseline, row)
    for evaluation in evaluations:
        if evaluation["mode"] != "required":
            continue
        metric = evaluation["metric"]
        require(evaluation["status"] == "passed",
                f"{name}: required performance budget {metric}: {evaluation.get('reason')}")
        matching = [budget for budget in budgets if budget.get("metric") == metric and budget.get("mode") == "required"]
        require(len(matching) == 1 and all(matching[0].get(key) == value for key, value in evaluation.items()),
                f"{name}: recorded performance verdict for {metric} differs from the measurements")
    return {"checks": adapter.get("checks", {}), "observations": metrics.observations(adapter), "budgets": evaluations}


def release_timing(reports):
    intervals = []
    runner_seconds = 0
    for report in reports:
        try:
            start = datetime.fromisoformat(report["started_at"])
            finish = datetime.fromisoformat(report["finished_at"])
            duration = number(report["seconds"], "report runtime")
            require(start.utcoffset() is not None and finish.utcoffset() is not None and finish >= start,
                    "unusable report timestamps")
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        intervals.append((start, finish))
        runner_seconds += duration

    intervals.sort()
    latest_finish = None
    active_wall_seconds = 0
    for start, finish in intervals:
        if latest_finish is None or start > latest_finish:
            latest_finish = start
        if finish > latest_finish:
            active_wall_seconds += (finish - latest_finish).total_seconds()
            latest_finish = finish

    return {
        "timed_reports": len(intervals),
        "untimed_reports": len(reports) - len(intervals),
        "runner_seconds": round(runner_seconds, 6),
        "wall_seconds": (latest_finish - intervals[0][0]).total_seconds() if intervals else None,
        "active_wall_seconds": round(active_wall_seconds, 6) if intervals else None,
    }


def select_results(report, scenarios, manifest, path, issues):
    target = report["target"]
    results = report["results"]
    planned = manifest.plan("release", target)
    for name in results:
        if name not in planned:
            issues.append(f"{path}: unexpected release scenario {name}/{target}")
    if scenarios is None:
        return results.items()

    selected = []
    for name in scenarios:
        if name not in results:
            issues.append(f"{path}: selected scenario {name}/{target} is missing from the report")
        else:
            selected.append((name, results[name]))
    return selected


def single_target_release_cases(manifest, target, artifact_ids):
    """Check that one target and its staged artifacts can satisfy the catalog."""
    require(target in manifest.targets, f"unknown test target {target}")
    required = manifest.required_release()
    require(required, "no required release scenarios declared")
    other_targets = sorted({name for _, name in required} - {target})
    require(not other_targets, f"single-target release cannot run required targets: {', '.join(other_targets)}")

    available = set(artifact_ids)
    expected = {name for scenario in required.values() for name in scenario.get("artifacts", [])}
    missing = sorted(expected - available)
    unused = sorted(available - expected)
    require(not missing, f"release scenarios require unstaged artifact IDs: {', '.join(missing)}")
    require(not unused, f"no required release scenario uses artifact IDs: {', '.join(unused)}")

    coverage = {
        (item["interaction"], item["entry_point"], target)
        for scenario in required.values() for item in scenario["covers"]
    }
    uncovered = sorted(manifest.release_coverage - coverage)
    require(not uncovered, "no required release scenario covers: " + ", ".join("/".join(row) for row in uncovered))
    return required


def preflight_release(manifest, root, target, artifact_ids, *, expected_host=None):
    """Check the release setup and required test inputs before packages are built."""
    required = single_target_release_cases(manifest, target, artifact_ids)
    host = manifest.targets[target]
    declared_host = (host["host_os"], host["host_arch"])
    if expected_host is not None:
        require(tuple(expected_host) == declared_host,
                f"{target} declares {'/'.join(declared_host)}, workflow expects {'/'.join(expected_host)}")
    for name, _ in required:
        scenario_digest(manifest, name)
    fixtures = {name for scenario in required.values() for name in scenario.get("fixtures", [])}
    verify_files(root, manifest.fixtures, sorted(fixtures), "fixture")
    return len(required)


def verify_release(manifest, candidate, artifact_root, report_paths, report_cases=None, *,
                   previous_manifests=(), baselines=None):
    release_digest = manifest.release_manifest_digest()
    legacy_digests = {manifest.digest}
    for previous in previous_manifests:
        require(previous.release_manifest_digest() == release_digest,
                "previous test manifest has different release requirements")
        legacy_digests.add(previous.digest)

    expected = manifest.required_release()
    issues = []
    if not expected:
        issues.append("no required release scenarios declared")
    cases = {
        (name, target): {"scenario": name, "target": target, "status": "missing", "reports": []}
        for name, target in sorted(expected)
    }
    matching_reports = {}
    artifact_ids = set(candidate["artifacts"])
    unusable_artifacts = set()
    for artifact in sorted(artifact_ids):
        try:
            verify_files(artifact_root, candidate["artifacts"], [artifact], "artifact")
        except (Invalid, OSError) as error:
            issues.append(str(error))
            unusable_artifacts.add(artifact)
    required_artifacts = {artifact for scenario in expected.values() for artifact in scenario.get("artifacts", [])}
    for artifact in sorted(artifact_ids - required_artifacts):
        issues.append(f"no required release scenario uses staged artifact {artifact}")
    missing_artifacts = required_artifacts - artifact_ids
    unusable_artifacts.update(missing_artifacts)
    for artifact in sorted(missing_artifacts):
        issues.append(f"release scenarios require missing artifact {artifact}")

    reports = [(path, None) for path in report_paths]
    reports.extend((report_cases or {}).items())
    for path, scenarios in reports:
        try:
            report, digest = read_json(path)
            validate_report(report, manifest, candidate, release_digest, legacy_digests)
        except (Invalid, OSError) as error:
            issues.append(f"{path}: {error}")
            continue
        matching_reports[digest] = report
        target = report["target"]
        baseline = (baselines or {}).get(target)
        for name, row in select_results(report, scenarios, manifest, path, issues):
            pair = (name, target)
            case = cases.get(pair)
            if case is None:
                continue
            case["reports"].append({"path": str(path), "sha256": digest})
            if len(case["reports"]) > 1:
                reason = f"duplicate evidence for {name}/{target}"
                issues.append(f"{path}: {reason}")
                case.pop("evidence", None)
                case.update(status="duplicate", reason=reason)
                continue
            try:
                unavailable = unusable_artifacts.intersection(expected[pair].get("artifacts", []))
                require(not unavailable, f"unverified staged artifacts: {', '.join(sorted(unavailable))}")
                evidence = validate_pass(row, name, manifest, candidate, report, baseline)
            except (Invalid, KeyError, OSError) as error:
                case.update(status="rejected", reason=str(error))
                issues.append(f"{path} ({name}/{target}): {error}")
            else:
                case.update(status="accepted", evidence=evidence)

    accepted = 0
    release_coverage = set(manifest.release_coverage)
    proved_coverage = set()
    for (name, target), case in cases.items():
        covers = {(item["interaction"], item["entry_point"], target) for item in expected[name, target]["covers"]}
        release_coverage.update(covers)
        if case["status"] == "missing":
            issues.append(f"missing required evidence for {name}/{target}")
        if case["status"] == "accepted":
            accepted += 1
            proved_coverage.update(covers)
    coverage = []
    for interaction, entry, target in sorted(release_coverage):
        key = (interaction, entry, target)
        required = key in manifest.release_coverage
        proved = key in proved_coverage
        if required and not proved:
            issues.append(f"missing required interaction coverage for {interaction}/{entry}/{target}")
        coverage.append({"interaction": interaction, "entry_point": entry, "target": target,
                         "required": required, "status": "verified" if proved else "missing"})
    return {"allowed": not issues, "app": manifest.app, "revision": candidate["revision"],
            "candidate_digest": canonical_digest(candidate),
            "baseline_digests": {target: canonical_digest(baseline) for target, baseline in (baselines or {}).items()
                                 if baseline is not None},
            "release_manifest_digest": release_digest, "required": len(expected), "accepted": accepted,
            "required_cases": list(cases.values()), "interaction_coverage": coverage, "reasons": issues,
            "timing": release_timing(matching_reports.values())}

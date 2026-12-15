"""Summaries for local files and GitHub Actions."""

import os
from html import escape
from pathlib import Path

from .manifest import Invalid
from .metrics import observations


def console_text(text, stream):
    encoding = stream.encoding or "utf-8"
    return text.encode(encoding, errors="backslashreplace").decode(encoding)


def append_lines(path, root, lines):
    destination = path.resolve()
    if (root.resolve() not in destination.parents or path.is_symlink()
            or (destination.exists() and not destination.is_file())):
        raise Invalid(f"{path.name} must be a regular file inside {root}")
    with destination.open("a", encoding="utf-8", errors="backslashreplace") as stream:
        stream.write("\n".join(lines) + "\n")


def append_github_file(variable, lines):
    if (path := os.environ.get(variable)) and (runner_temp := os.environ.get("RUNNER_TEMP")):
        append_lines(Path(path), Path(runner_temp), lines)
    else:
        raise Invalid(f"{variable} and RUNNER_TEMP are required for GitHub Actions output")


def append_summary(lines, path=None, *, root=None):
    if path is not None:
        append_lines(path, root, lines)
    elif os.environ.get("GITHUB_STEP_SUMMARY"):
        append_github_file("GITHUB_STEP_SUMMARY", lines)


def append_reason(lines, message, indent):
    reason = next((line.strip() for line in message.splitlines() if line.strip()), "")
    if reason:
        preview = reason[:240] + ("…" if len(reason) > 240 else "")
        lines.append(f"{indent}- <code>{escape(preview)}</code>")


def append_interaction_evidence(lines, checks, measurements, budgets):
    for name, check in checks.items():
        lines.append(f"  - `{name}` · {check['status']}")
        append_reason(lines, check.get("message", ""), "    ")
    for name, metric in measurements.items():
        lines.append(f"  - `{name}` · {metric['count']} samples · "
                     f"median {metric['median']:.4g}, p95 {metric['p95']:.4g}, max {metric['max']:.4g} {metric['unit']}")
    for budget in budgets:
        mode = budget.get("mode")
        label = f"{mode} budget" if mode in ("advisory", "required") else "budget"
        lines.append(f"  - `{budget['metric']}` {label} · {budget['status']}")
        append_reason(lines, budget.get("reason", ""), "    ")


def suite_summary_lines(report):
    lines = [
        f"### Craft regression · {report['profile']} · {report['target']}",
        "",
        f"Elapsed time {report['seconds']:.2f}s",
        "",
    ]
    if not report["results"]:
        lines.append("No scenarios matched the changed paths.")
    for name, result in report["results"].items():
        lines.append(f"- `{name}` · **{result['status']}**")
        append_reason(lines, result.get("message", ""), "  ")
        adapter = result.get("adapter", {})
        append_interaction_evidence(lines, adapter.get("checks", {}), observations(adapter), result.get("budgets", []))
    return lines


def release_summary(decision, path=None, *, root=None):
    timing = decision["timing"]
    verdict = "allowed" if decision["allowed"] else "blocked"
    lines = [
        f"### Release promotion {verdict}",
        "",
        f"- {decision['accepted']} of {decision['required']} required cases accepted",
    ]
    if check := decision.get("check_timing"):
        lines.extend([
            f"- {check['total_seconds']:.2f}s from catalog validation through the release decision",
            f"  - {check['catalog_and_inventory_seconds']:.2f}s for catalog validation and package inventory",
            f"  - {check['suite_seconds']:.2f}s for the test suite",
            f"  - {check['verification_seconds']:.2f}s for evidence verification",
        ])
    elif timing["timed_reports"]:
        lines.extend([
            f"- {timing['runner_seconds']:.2f}s of runner time",
            f"- {timing['active_wall_seconds']:.2f}s with tests running",
            f"- {timing['wall_seconds']:.2f}s from first report start to last finish",
        ])
    if timing["untimed_reports"]:
        lines.append(f"- {timing['untimed_reports']} reports without usable timing")
    for case in decision["required_cases"]:
        evidence = case.get("evidence", {})
        if any(evidence.values()):
            lines.append(f"- `{case['scenario']}` on `{case['target']}`")
            append_interaction_evidence(lines, evidence["checks"], evidence["observations"], evidence["budgets"])
    blocked = [case for case in decision["required_cases"] if case["status"] != "accepted"]
    if blocked:
        lines.extend(["", "| Target | Required case | Evidence |", "| --- | --- | --- |"])
        for case in blocked:
            lines.append(f"| `{case['target']}` | `{case['scenario']}` | {case['status']} |")
    if decision["reasons"]:
        lines.extend(["", "First blocking reason", ""])
        lines.extend(f"    {line}" for line in decision["reasons"][0].splitlines())
    append_summary(lines, path, root=root)

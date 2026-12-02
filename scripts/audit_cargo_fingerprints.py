"""Summarize Cargo fingerprint invalidations from CARGO_LOG=cargo::compiler::fingerprint=info.

Separates direct root-cause invalidations (env vars, mtime/filesystem drift, build-script
triggers, config/rustflags diffs, missing fingerprints) from cascaded dependency rebuilds.
"""

import argparse
import collections
import json
import pathlib
import re
import sys

CATEGORIES = (
    "env_changed",
    "mtime_changed",
    "build_script",
    "config_changed",
    "missing_fingerprint",
    "dep_changed",
    "other",
)

_FINGERPRINT_LINE_RE = re.compile(
    r"(?:fingerprint error for|dirty:?)\s+(?P<unit>.+?):\s*(?P<reason>.*)$"
)
_CONTINUATION_ERR_RE = re.compile(r"^\s*(?:Caused by:|err:)\s*(?P<detail>.+)$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text):
    """Remove ANSI color/style escape sequences from log text."""
    return _ANSI_RE.sub("", text)


def classify_reason(reason):
    """Map a Cargo fingerprint invalidation message to a diagnostic category."""
    low = reason.lower()
    if any(tok in low for tok in ("env var", "environment variable", "rerun-if-env-changed")):
        return "env_changed"
    if any(tok in low for tok in ("rerun-if-changed", "build script", "custom build", "custom-build")):
        return "build_script"
    if any(tok in low for tok in ("unit dependency", "dependency ", "local dependency", "dep fingerprint")):
        return "dep_changed"
    if any(
        tok in low
        for tok in ("stale:", "mtime", "filesystem status", "file modified", "changed \"", "newer than")
    ):
        return "mtime_changed"
    if any(
        tok in low
        for tok in ("configurations differ", "rustflags", "features", "profile", "metadata", "rustc")
    ):
        return "config_changed"
    if any(
        tok in low
        for tok in ("failed to read", "no such file", "missing", "not found", "fresh", "new (")
    ):
        return "missing_fingerprint"
    return "other"


def parse_fingerprint_log(text):
    """Parse Cargo fingerprint info logs and return structured invalidation counts and root causes."""
    cleaned = strip_ansi(text)
    events = []
    current = None

    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _FINGERPRINT_LINE_RE.search(line)
        if match:
            if current is not None:
                events.append(current)
            current = {
                "unit": match.group("unit").strip(),
                "reason": match.group("reason").strip(),
            }
            continue
        if current is not None:
            cont = _CONTINUATION_ERR_RE.search(raw_line)
            if cont:
                detail = cont.group("detail").strip()
                current["reason"] = f"{current['reason']}; {detail}".strip("; ")
                continue
            if "cargo::compiler::fingerprint" not in raw_line and raw_line.startswith((" ", "\t")):
                current["reason"] = f"{current['reason']}; {line}".strip("; ")
                continue
        if current is not None:
            events.append(current)
            current = None

    if current is not None:
        events.append(current)

    by_category = collections.Counter()
    root_causes = []
    cascaded_dep_rebuilds = 0

    for event in events:
        category = classify_reason(event["reason"])
        by_category[category] += 1
        entry = {
            "unit": event["unit"],
            "category": category,
            "reason": event["reason"],
        }
        if category == "dep_changed":
            cascaded_dep_rebuilds += 1
        else:
            root_causes.append(entry)

    return {
        "total_dirty_units": len(events),
        "root_cause_count": len(root_causes),
        "cascaded_dep_rebuilds": cascaded_dep_rebuilds,
        "by_category": {cat: by_category[cat] for cat in CATEGORIES if by_category[cat]},
        "root_causes": root_causes,
    }


def format_report(summary, top=20):
    """Format a human-readable summary of Cargo fingerprint invalidations."""
    lines = [
        f"Total dirty units: {summary['total_dirty_units']}",
        f"Root-cause invalidations: {summary['root_cause_count']}",
        f"Cascaded dependency rebuilds: {summary['cascaded_dep_rebuilds']}",
    ]
    if summary["by_category"]:
        lines.append("By category:")
        for cat, count in summary["by_category"].items():
            lines.append(f"  {cat}: {count}")
    if summary["root_causes"] and top > 0:
        lines.append(f"Top {min(top, len(summary['root_causes']))} root-cause invalidations:")
        for item in summary["root_causes"][:top]:
            lines.append(f"  [{item['category']}] {item['unit']}: {item['reason']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Analyze CARGO_LOG=cargo::compiler::fingerprint=info output."
    )
    parser.add_argument(
        "logfile",
        nargs="?",
        default="-",
        help="Path to Cargo log file, or '-' to read stdin (default: stdin).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument(
        "--top",
        type=int,
        default=20,
        help="Maximum number of root-cause entries to include in text output (default: 20).",
    )
    parser.add_argument(
        "--fail-on-root-causes",
        type=int,
        default=None,
        metavar="N",
        help="Exit with code 2 when root_cause_count >= N.",
    )
    args = parser.parse_args(argv)

    if args.logfile == "-":
        text = sys.stdin.read()
    else:
        path = pathlib.Path(args.logfile)
        if not path.is_file():
            print(f"error: log file not found: {path}", file=sys.stderr)
            return 1
        text = path.read_text(encoding="utf-8", errors="replace")

    summary = parse_fingerprint_log(text)
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(format_report(summary, top=max(0, args.top)))

    if args.fail_on_root_causes is not None and summary["root_cause_count"] >= args.fail_on_root_causes:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

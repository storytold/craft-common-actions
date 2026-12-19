"""Summarize Cargo fingerprint invalidations from CARGO_LOG=cargo::core::compiler::fingerprint=info.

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

_UNIT_HEADER_RE = re.compile(r"fingerprint (?:error|dirty) for\s+(?P<rest>.+)$")
_INDENTED_REASON_RE = re.compile(
    r"(?:cargo::(?:core::)?compiler::fingerprint:\s{2,}(?:dirty|err|Caused by):\s*|^\s+(?:dirty|err|Caused by):\s*)(?P<detail>.+)$"
)
_STANDALONE_DIRTY_RE = re.compile(r"^\s*(?:INFO\s+)?(?:cargo::(?:core::)?compiler::fingerprint:\s*)?dirty:\s*(?P<rest>.+)$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _split_unit_and_reason(rest):
    """Split '<unit>: <reason>' without breaking on colons inside '{...}', '(...)', '[...]', or URLs."""
    depth_curly = 0
    depth_paren = 0
    depth_sq = 0
    in_backtick = False
    n = len(rest)
    for i, ch in enumerate(rest):
        if ch == "`":
            in_backtick = not in_backtick
        elif not in_backtick:
            if ch == "{":
                depth_curly += 1
            elif ch == "}" and depth_curly > 0:
                depth_curly -= 1
            elif ch == "(":
                depth_paren += 1
            elif ch == ")" and depth_paren > 0:
                depth_paren -= 1
            elif ch == "[":
                depth_sq += 1
            elif ch == "]" and depth_sq > 0:
                depth_sq -= 1
            elif (
                ch == ":"
                and depth_curly == 0
                and depth_paren == 0
                and depth_sq == 0
                and i + 1 < n
                and rest[i + 1] == " "
            ):
                return rest[:i].strip(), rest[i + 2 :].strip()
    return rest.strip(), ""


def strip_ansi(text):
    """Remove ANSI color/style escape sequences from log text."""
    return _ANSI_RE.sub("", text)


def classify_reason(reason):
    """Map a Cargo fingerprint invalidation message to a diagnostic category."""
    low = reason.lower()
    if any(
        tok in low
        for tok in ("env var", "envvars", "envvarchanged", "changedenv", "environment variable", "rerun-if-env-changed")
    ):
        return "env_changed"
    if any(tok in low for tok in ("rerun-if-changed", "rerunifchanged", "build script", "custom build", "custom-build")):
        return "build_script"
    if any(
        tok in low
        for tok in ("unit dependency", "unitdependency", "local dependency", "dep fingerprint", "staledependency")
    ):
        return "dep_changed"
    if any(
        tok in low
        for tok in ("stale:", "mtime", "filesystem status", "file modified", "changed \"", "newer than")
    ):
        return "mtime_changed"
    if any(
        tok in low
        for tok in (
            "configurations differ",
            "configsettingschanged",
            "targetconfigurationchanged",
            "rustflags",
            "features",
            "profile",
            "metadata",
            "rustc",
        )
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
        header = _UNIT_HEADER_RE.search(raw_line)
        if header and ("cargo::" in raw_line or raw_line.lstrip().startswith("fingerprint error for")):
            if current is not None:
                events.append(current)
            unit, reason = _split_unit_and_reason(header.group("rest"))
            current = {"unit": unit, "reason": reason}
            if not reason:
                continue
            continue
        if current is not None:
            cont = _INDENTED_REASON_RE.search(raw_line)
            if cont:
                detail = cont.group("detail").strip()
                current["reason"] = f"{current['reason']}; {detail}".strip("; ")
                continue
            if "cargo::" not in raw_line and raw_line.startswith((" ", "\t")):
                current["reason"] = f"{current['reason']}; {line}".strip("; ")
                continue
        standalone = _STANDALONE_DIRTY_RE.search(raw_line)
        if standalone:
            if current is not None:
                events.append(current)
            unit, reason = _split_unit_and_reason(standalone.group("rest"))
            current = {"unit": unit, "reason": reason}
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
        description="Analyze CARGO_LOG=cargo::core::compiler::fingerprint=info output."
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

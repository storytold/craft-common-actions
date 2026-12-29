#!/usr/bin/env python3
"""Write and check the craft-accessibility block in ACCESSIBILITY.md (RFC-0086).

The block holds `standards/app-accessibility.md` as it stood at a craft-contrib commit on main,
between `<!-- craft-accessibility:start source=<sha> sha256=<digest> -->` and
`<!-- craft-accessibility:end -->`. The text after the end marker is the repository's own
`## This application` section, and `write` keeps it. The bytes inside the block follow the same
rules as the craft-agents block in house_rules.py: the recorded digest must match them, they must
match the file at the recorded commit, and that commit must be on main. A repository without an
ACCESSIBILITY.md has nothing to check. A missing source is "could not check".
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import house_rules as rules  # noqa: E402  (shared normalization, digest and revision checks)

SOURCE = "standards/app-accessibility.md"
FILE = "ACCESSIBILITY.md"
END = "<!-- craft-accessibility:end -->"
START = re.compile(
    r"<!-- craft-accessibility:start source=(?P<source>[0-9a-f]{40}) sha256=(?P<sha>[0-9a-f]{64}) -->"
    r"(?:\r\n|\r|\n)"
)
MARKER = re.compile(r"<!--\s*craft-accessibility:")


def parse_block(text: str):
    """Return (block, span): the block dict and its half-open range, or (None, None) when absent."""
    markers = rules.without_fenced_examples(text)
    found = list(MARKER.finditer(markers))
    if not found:
        return None, None
    openers = [m for m in found if not text.startswith(END, m.start())]
    closers = [m for m in found if text.startswith(END, m.start())]
    if len(openers) != 1 or len(closers) != 1:
        raise ValueError("accessibility: expected one craft-accessibility block")
    match = START.match(text, openers[0].start())
    if match is None:
        raise ValueError("accessibility: malformed or unexpected block marker")
    closing = closers[0]
    if closing.start() < match.end():
        raise ValueError("accessibility: block is not closed")
    body = text[match.end() : closing.start()]
    position = closing.start() + len(END)
    # The end marker's line ending belongs to the generated block, not to the local text.
    if text.startswith("\r\n", position):
        position += 2
    elif text[position : position + 1] in ("\r", "\n"):
        position += 1
    block = {"source": match.group("source"), "sha256": match.group("sha"), "body": body}
    return block, (found[0].start(), position)


def render(sha: str, content: str) -> str:
    body = rules.normalize(content)
    return f"<!-- craft-accessibility:start source={sha} sha256={rules.digest(body)} -->\n{body}{END}\n"


def file_at(checkout: str, sha: str) -> str | None:
    recorded = rules.commit_sha(sha)
    if recorded is None:
        return None
    shown = rules.git(checkout, ["show", f"{recorded}:{SOURCE}"])
    return shown.stdout if shown.returncode == 0 else None


def check_text(text: str, source: str) -> tuple[list[str], list[str]]:
    """Return (failures, warnings) for the contents of ACCESSIBILITY.md."""
    checkout = rules.checkout_path(source)
    if checkout is None:
        return ["accessibility: could not check the craft-contrib checkout"], []
    try:
        block, _ = parse_block(text)
    except ValueError as error:
        return [str(error)], []
    if block is None:
        return ["accessibility: the craft-accessibility block is missing"], []
    body = rules.normalize(block["body"])
    if rules.digest(body) != block["sha256"]:
        return ["accessibility: craft-accessibility block does not match its sha256"], []
    state = rules.revision_state(checkout, block["source"])
    if state == "missing":
        return [f"accessibility: could not check craft-accessibility at {block['source']}"], []
    if state == "not-on-main":
        return [f"accessibility: craft-accessibility source {block['source']} is not on main"], []
    canonical = file_at(checkout, block["source"])
    if canonical is None:
        return [f"accessibility: could not check craft-accessibility at {block['source']}"], []
    if rules.normalize(canonical) != body:
        return [f"accessibility: craft-accessibility block does not match {SOURCE} at {block['source']}"], []
    if state != "older":
        return [], []
    main = rules.main_sha(checkout)
    current = file_at(checkout, main) if main is not None else None
    if current is None:
        return ["accessibility: could not check craft-accessibility at main"], []
    if rules.normalize(current) != body:
        return [], [f"accessibility: craft-accessibility is intact at {block['source']}, which is behind main"]
    return [], []


def target_file(directory: str) -> Path:
    checkout = rules.checkout_path(directory)
    if checkout is None:
        raise RuntimeError("accessibility: directory contains unsupported characters")
    root = Path(checkout).resolve()
    if not root.is_dir():
        raise RuntimeError("accessibility: directory is missing")
    return root / FILE


def write_block(directory: str, source: str, revision: str | None) -> str:
    """Write the craft-accessibility block at `revision` (default: main's head). Returns the revision."""
    checkout = rules.checkout_path(source)
    if checkout is None:
        raise RuntimeError("accessibility: could not read the craft-contrib checkout")
    if revision is None:
        sha = rules.main_sha(checkout)
        if sha is None:
            raise RuntimeError("accessibility: could not read the source revision")
    else:
        sha = rules.commit_sha(revision)
        if sha is None:
            raise RuntimeError("accessibility: the revision is not a full commit SHA")
        if rules.revision_state(checkout, sha) not in ("identical", "older"):
            raise RuntimeError(f"accessibility: {sha} is not on main")
    content = file_at(checkout, sha)
    if content is None:
        raise RuntimeError(f"accessibility: could not read {SOURCE} at {sha}")
    path = target_file(directory)
    if path.is_symlink():
        raise RuntimeError("accessibility: ACCESSIBILITY.md is a symbolic link; refusing to write through it")
    current = ""
    if path.is_file():
        with path.open(encoding="utf-8", newline="") as handle:
            current = handle.read()
    updated = apply_block(current, render(sha, content))
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(updated)
    return sha


def apply_block(current: str, rendered: str) -> str:
    """Replace the block with `rendered`, or put it first when there is none. Local text is kept."""
    block, span = parse_block(current) if current else (None, None)
    if span is None:
        bom = "\ufeff" if current.startswith("\ufeff") else ""
        return bom + rendered + current[len(bom) :]
    start, end = span
    return current[:start] + rendered + current[end:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("check", "write"))
    parser.add_argument("--directory", default=".")
    parser.add_argument("--source", required=True, help="checkout of storytold/craft-contrib with main history")
    parser.add_argument("--revision", help="write: full craft-contrib commit SHA on main (default: main's head)")
    args = parser.parse_args(argv)
    if args.mode == "write":
        try:
            write_block(args.directory, args.source, args.revision)
        except (OSError, UnicodeDecodeError) as error:
            # A directory, an unreadable file or bytes that are not UTF-8 where ACCESSIBILITY.md belongs.
            print(f"accessibility: could not write ACCESSIBILITY.md: {error}")
            return 2
        except (RuntimeError, ValueError) as error:
            print(error)
            return 2
        return 0
    try:
        path = target_file(args.directory)
    except RuntimeError as error:
        print(error)
        return 2
    if not path.is_file():
        # Only application repositories carry ACCESSIBILITY.md; nothing to check elsewhere.
        return 0
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        print(f"accessibility: could not check ACCESSIBILITY.md: {error}")
        return 2
    failures, warnings = check_text(text, args.source)
    for warning in warnings:
        print(f"::warning::{warning}" if os.environ.get("GITHUB_ACTIONS") else f"warning: {warning}")
    for failure in failures:
        print(failure)
    if any("could not check" in item for item in failures):
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

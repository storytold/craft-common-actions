#!/usr/bin/env python3
"""Check that an app does not pin a craft-libs revision that is on hold for it.

A craft-libs change that an app must prepare for puts a hold in `repin-holds.toml`, in the root of
craft-libs, in the same pull request. So every revision with the change has the hold, and an older
one does not:

    [[hold]]
    id = "artcraft-theme-id"
    pr = 9481
    apps = ["photocraft", "vectorcraft"]
    reason = "What changes, and what the app must do first."

The app lifts the hold in its root Cargo.toml, in the pull request that moves the pin and makes the
app ready, by naming the test that shows it:

    [workspace.metadata.craft-libs.lifted-holds]
    artcraft-theme-id = "a_saved_medium_grey_stays_grey"

Fails when:
  - the root Cargo.lock has a craft-libs revision with a hold for this app that the app has not
    lifted, or has lifted with a test that is not in its Rust files or is ignored;
  - the revision or its hold file cannot be read: a hold nobody could read is not a lifted one.

The check sees that the test exists. The app's own test run shows that it passes.

Usage: check_repin_holds.py [--directory DIR] [--app NAME]
The app is the repository name in $GITHUB_REPOSITORY unless --app names it. $GITHUB_TOKEN, when set,
is sent to https://api.github.com only. Needs Python 3.11 or newer.
"""
import argparse
import base64
import binascii
import os
from pathlib import Path
import re
import sys
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "check-pins"))
from check_pins import ApiError, GitHub, escape, lock_pins  # noqa: E402

LIBRARY = "craft-libs"
HOLD_FILE = "repin-holds.toml"
LIFTED = "workspace.metadata.craft-libs.lifted-holds"
HOLD_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
TEST_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SKIP_DIRS = {"target", "node_modules"}


class CheckError(Exception):
    """The check cannot tell whether the app is on hold; the message says why."""


def read_toml(path):
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise CheckError(f"cannot read {path.name}: {error}") from error


def library_pins(root):
    """[(owner/craft-libs, commit)] of the root Cargo.lock, each once. A fork of craft-libs counts:
    it can hold the same change."""
    path = root / "Cargo.lock"
    if not path.is_file():
        return []
    read_toml(path)  # lock_pins returns a broken file as a problem without pins; here it must fail.
    pins, _ = lock_pins("Cargo.lock", path.read_text(encoding="utf-8-sig"))
    return sorted({(pin.repo, pin.rev) for pin in pins if pin.repo.split("/")[1] == LIBRARY})


def holds_at(api, repo, rev):
    """The holds of repo's hold file at rev; none when that revision has no such file."""
    where = f"{repo}@{rev[:10]}"
    try:
        # The folder is listed first: asked for the file alone, GitHub answers 404 both when the
        # revision has no hold file and when it does not know the revision.
        listing = api.get(f"/repos/{repo}/contents?ref={rev}")
        if not isinstance(listing, list):
            raise CheckError(f"GitHub does not know {where}, so its {HOLD_FILE} cannot be read")
        if not any(isinstance(entry, dict) and entry.get("name") == HOLD_FILE for entry in listing):
            return []
        answer = api.get(f"/repos/{repo}/contents/{HOLD_FILE}?ref={rev}")
        text = base64.b64decode(answer["content"]).decode("utf-8")
        return parse_holds(tomllib.loads(text))
    except ApiError as error:
        raise CheckError(f"cannot read {HOLD_FILE} of {where}: {error}") from error
    except (KeyError, TypeError, ValueError, binascii.Error) as error:
        raise CheckError(f"{HOLD_FILE} of {where} is not valid: {error}") from error


def parse_holds(document):
    """The [[hold]] tables. Raises ValueError for one that this check would misread: a hold with a
    misspelled key must not pass as no hold."""
    holds = document.get("hold", [])
    if set(document) - {"hold"} or not isinstance(holds, list):
        raise ValueError("it may only have [[hold]] tables")
    for hold in holds:
        if not isinstance(hold, dict) or set(hold) != {"id", "pr", "apps", "reason"}:
            raise ValueError("a [[hold]] has exactly id, pr, apps and reason")
        if not isinstance(hold["id"], str) or not HOLD_ID.fullmatch(hold["id"]):
            raise ValueError("a hold's id is lowercase words joined by hyphens")
        if type(hold["pr"]) is not int or not isinstance(hold["reason"], str):
            raise ValueError(f"hold {hold['id']}: pr is a number and reason is text")
        apps = hold["apps"]
        if not isinstance(apps, list) or not all(isinstance(app, str) and app == app.lower() for app in apps):
            raise ValueError(f"hold {hold['id']}: apps is a list of lowercase repository names")
    return holds


def lifted_holds(root):
    """{hold id: test name} of the root Cargo.toml."""
    table = read_toml(root / "Cargo.toml")
    for key in LIFTED.split("."):
        table = table.get(key, {})
        if not isinstance(table, dict):
            raise CheckError(f"Cargo.toml: [{LIFTED}] is not a table")
    return table


def test_state(root, name):
    """"runs", "ignored" or "missing": what the app's Rust files say of the test called name."""
    # shortcut: reads the attribute lines right above the `fn`, not the syntax tree, so it does not
    # follow an attribute over several lines or a test in a file no module reaches. Upgrade when an
    # app needs either; its test run and the unreached-rs check cover the second.
    function = re.compile(rf"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?(?:async[ \t]+)?fn[ \t]+{name}[ \t]*[(<]", re.M)
    state = "missing"
    for directory, folders, files in os.walk(root):
        folders[:] = [folder for folder in folders if not folder.startswith(".") and folder not in SKIP_DIRS]
        for file in files:
            if not file.endswith(".rs"):
                continue
            try:
                text = Path(directory, file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue  # A dangling link in a fixture folder is no test.
            for match in function.finditer(text):
                attributes = attributes_above(text[:match.start()])
                if not any(re.match(r"#\[(?:\w+::)*test\b", line) for line in attributes):
                    continue
                if not any(re.search(r"\bignore\b", line) for line in attributes):
                    return "runs"
                state = "ignored"
    return state


def attributes_above(text):
    """The attribute lines directly above the end of text, comments between them left out."""
    attributes = []
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("#["):
            attributes.append(line)
        elif not line.startswith("//"):
            break
    return attributes


def problem_of(root, app, repo, rev, hold, lifted):
    """Why the hold still stands for the app, or None when the app has lifted it."""
    start = f'{app} may not use craft-libs {rev[:10]} yet: hold "{hold["id"]}" (https://github.com/{repo}/pull/{hold["pr"]}).'
    if hold["id"] not in lifted:
        return (f'{start} {hold["reason"]} Keep the older craft-libs revision, or make the app ready in this pull request and '
                f'lift the hold in the root Cargo.toml: [{LIFTED}] {hold["id"]} = "<the test that shows it>"')
    test = lifted[hold["id"]]
    if not isinstance(test, str) or not TEST_NAME.fullmatch(test):
        return f"{start} Cargo.toml lifts it, but not with the name of a test function."
    state = test_state(root, test)
    if state == "missing":
        return f"{start} Cargo.toml lifts it with the test {test}, which is not in the app's Rust files."
    if state == "ignored":
        return f"{start} Cargo.toml lifts it with the test {test}, which is ignored, so nothing runs it."
    return None


def check(root, app, api):
    """(problems, notes) for the app at root."""
    problems, notes = [], []
    lifted = None
    pins = library_pins(root)
    if not pins:
        notes.append("Cargo.lock has no craft-libs revision to check")
    for repo, rev in pins:
        holds = [hold for hold in holds_at(api, repo, rev) if app in hold["apps"]]
        if holds and lifted is None:
            lifted = lifted_holds(root)
        for hold in holds:
            problem = problem_of(root, app, repo, rev, hold, lifted)
            if problem:
                problems.append(problem)
            else:
                notes.append(f'Hold {hold["id"]} is lifted by the test {lifted[hold["id"]]}')
        if not holds:
            notes.append(f"{repo}@{rev[:10]} has no hold for {app}")
    return problems, notes


def main(argv=None, api=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--directory", default=".", help="the app's workspace root (default: .)")
    parser.add_argument("--app", help="the app's repository name (default: the one in $GITHUB_REPOSITORY)")
    args = parser.parse_args(argv)
    app = (args.app or os.environ.get("GITHUB_REPOSITORY", "").rpartition("/")[2]).lower()
    if not app:
        parser.error("name the app with --app, or set GITHUB_REPOSITORY")
    try:
        problems, notes = check(Path(args.directory), app, api or GitHub(token=os.environ.get("GITHUB_TOKEN") or None))
    except CheckError as error:
        problems, notes = [f"craft-libs repin holds: {error}"], []
    in_workflow = os.environ.get("GITHUB_ACTIONS") == "true"
    for problem in problems:
        print(f"::error title=craft-libs repin on hold::{escape(problem)}" if in_workflow else f"error: {problem}")
    # The texts come from files of two repositories; escaped, none of them starts a workflow command.
    for note in notes:
        print(escape(note))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

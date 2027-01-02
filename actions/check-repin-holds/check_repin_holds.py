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
    lifted, or has lifted with a test that is not in its Rust files, is ignored, is inside a function
    or a macro, or is under a #[cfg] that is not known to hold in a test build on Linux (a feature, say);
  - the revision or its hold file cannot be read: a hold nobody could read is not a lifted one.

The check reads the test in the app's code. It does not see the test run: a file that no module reaches,
or a #[cfg] on the `mod` line in another file, leaves the test out and still lifts the hold. So the review
of the app's pull request must ask for the line of the Linux gate's log in which the test passed.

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
from check_pins import (  # noqa: E402
    CHAR_LITERAL, MAX_FILE_BYTES, ApiError, FileTooLarge, GitHub, OutsideCheckout, blank_code, escape, lock_pins, read_file)

LIBRARY = "craft-libs"
HOLD_FILE = "repin-holds.toml"
LIFTED = "workspace.metadata.craft-libs.lifted-holds"
# A git URL whose repository, the last part of its path, is craft-libs; an owner of that name is not it.
LIBRARY_URL = re.compile(rf"://[^\s?#]*/{LIBRARY}(?:\.git)?/*(?=[\s?#]|\Z)", re.I)
HOLD_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
APP_NAME = re.compile(r"[a-z0-9._-]+")  # A repository name without its owner, in lowercase.
TEST_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SKIP_DIRS = {"target", "node_modules"}
# What test_states reads of Rust code: an attribute's start, brackets, the end of an item and the name
# of a function. A character comes first, so that a bracket in one is not read as a bracket.
RUST_TOKEN = re.compile(rf"{CHAR_LITERAL.pattern}|#\s*(?P<inner>!)?\s*\[|[()\[\]{{}};]|(?<![\w$])fn\s+(?:r#)?(?P<name>\w+)(?=\s*[(<])")
TEST_ATTRIBUTE = re.compile(r"\s*(?:::\s*)?(?:\w+\s*::\s*)*test\b")
IGNORE_ATTRIBUTE = re.compile(r"\s*(?:ignore\b|cfg_attr\b.*\bignore\b)", re.S)
CFG_ATTRIBUTE = re.compile(r"\s*cfg\s*\((.*)\)\s*", re.S)
# An attribute that adds the ones after its first comma when the condition before it holds.
CFG_ATTR = re.compile(r"\s*cfg_attr\s*\((.*)\)\s*", re.S)
ADDED_CFG = re.compile(r"\s*cfg_attr\b.*\bcfg\s*\(", re.S)
# What stands before the brace of a module. Its name is any word: \w lacks marks that Rust allows in one.
MODULE_START = re.compile(r"(?<![\w$#])mod\s+[^\s()\[\]{};]+\s*\Z")
PLAIN_STRING = re.compile(r'"[^"\\]*"')
# The conditions that are known in a test build on Linux, where gate-run runs this check.
KNOWN_CFG = {"test": True, "unix": True, "windows": False, "true": True, "false": False}


class CheckError(Exception):
    """The check cannot tell whether the app is on hold; the message says why."""


def read_toml(root, name):
    """(text, document) of a TOML file in root, read with the limits of read_file."""
    try:
        text = read_file(root, Path(name))
        return text, tomllib.loads(text)
    except OutsideCheckout as error:
        raise CheckError(f"cannot read {name}: it leads outside the checkout") from error
    except FileTooLarge as error:
        raise CheckError(f"cannot read {name}: it is larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB") from error
    except (OSError, ValueError) as error:
        raise CheckError(f"cannot read {name}: {error}") from error


def library_pins(root):
    """[(owner/craft-libs, commit)] of the root Cargo.lock, each once. A fork of craft-libs counts:
    it can hold the same change."""
    if not os.path.lexists(root / "Cargo.lock"):  # A link that leads nowhere is not a missing file: it fails below.
        return []
    text, _ = read_toml(root, "Cargo.lock")  # lock_pins returns a broken file as a problem without pins; here it must fail.
    pins, problems = lock_pins("Cargo.lock", text)
    for *_, problem in problems:  # Of any git source; one of craft-libs may have a hold that nobody read.
        if LIBRARY_URL.search(problem):
            raise CheckError(problem)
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
    ids = set()
    for hold in holds:
        if not isinstance(hold, dict) or set(hold) != {"id", "pr", "apps", "reason"}:
            raise ValueError("a [[hold]] has exactly id, pr, apps and reason")
        if not isinstance(hold["id"], str) or not HOLD_ID.fullmatch(hold["id"]):
            raise ValueError("a hold's id is lowercase words joined by hyphens")
        if hold["id"] in ids:  # An app lifts a hold by its id, so it would lift both.
            raise ValueError(f"two holds have the id {hold['id']}")
        ids.add(hold["id"])
        if type(hold["pr"]) is not int or not isinstance(hold["reason"], str):
            raise ValueError(f"hold {hold['id']}: pr is a number and reason is text")
        apps = hold["apps"]
        if not isinstance(apps, list) or not all(isinstance(app, str) and APP_NAME.fullmatch(app) for app in apps):
            raise ValueError(f"hold {hold['id']}: apps is a list of lowercase repository names without the owner")
    return holds


def lifted_holds(root):
    """{hold id: test name} of the root Cargo.toml."""
    _, table = read_toml(root, "Cargo.toml")
    for key in LIFTED.split("."):
        table = table.get(key, {})
        if not isinstance(table, dict):
            raise CheckError(f"Cargo.toml: [{LIFTED}] is not a table")
    return table


def test_state(root, name):
    """"runs", "ignored", "off" (left out by a condition), "nested" (not directly in a module) or "missing": what
    the app's Rust files say of the test called name."""
    # shortcut: reads each file on its own, not the crate, so it does not see a #[cfg] on the `mod` line
    # of another file or a file no module reaches. Upgrade when an app needs one; its test run and the
    # unreached-rs check cover the second.
    mentioned = re.compile(rf"\bfn\s+(?:r#)?{name}\b")  # blank_code is slow, so only for a file with the name.
    state = "missing"
    for directory, folders, files in os.walk(root):
        folders[:] = [folder for folder in folders if not folder.startswith(".") and folder not in SKIP_DIRS]
        for file in files:
            if not file.endswith(".rs"):
                continue
            try:
                text = read_file(root, Path(directory, file).relative_to(root))
            except (OSError, OutsideCheckout, FileTooLarge, UnicodeDecodeError):
                continue  # A dangling link in a fixture folder is no test, and a file from elsewhere is not the app's.
            for found in test_states(text, name) if mentioned.search(text) else ():
                if found == "runs":
                    return found
                state = found
    return state


class Group:
    """An open bracket of Rust code, or the file itself."""

    def __init__(self, opening=None, off=False, nested=False):
        self.opening = opening  # The RUST_TOKEN match of the bracket; None for the file.
        self.off = off  # A #[cfg] here or further out leaves the code out, or may do so.
        self.nested = nested  # A bracket here or further out is not a module's, so rustc lists no test in it.
        self.attributes = []  # (code, code without the text of strings) of each one on the next item.


def test_states(text, name):
    """"runs", "ignored", "off" or "nested" for each test called name in a Rust file."""
    code, bare = blank_code(text), blank_code(text, strings=True)  # Both as long as text.
    groups = [Group()]
    end = 0  # Of the token before.
    for token in RUST_TOKEN.finditer(bare):
        group = groups[-1]
        between, end = bare[end:token.start()], token.end()
        if token["name"]:
            made = [makes_test(*attribute) for attribute in group.attributes] if token["name"] == name else []
            if True in made or None in made:
                if group.nested:
                    yield "nested"
                elif True not in made or group.off or any(leaves_out(*attribute) for attribute in group.attributes):
                    yield "off"
                else:
                    yield "ignored" if any(IGNORE_ATTRIBUTE.match(words) for _, words in group.attributes) else "runs"
        elif token[0] == ";":
            group.attributes.clear()
        elif token[0][-1] in "([{":
            groups.append(Group(token, group.off or any(leaves_out(*attribute) for attribute in group.attributes),
                                group.nested or token[0] != "{" or not MODULE_START.search(between)))
        elif token[0] in ")]}" and len(groups) > 1:
            opening = groups.pop().opening
            group = groups[-1]
            attribute = tuple(source[opening.end():token.start()] for source in (code, bare))
            if opening["inner"]:
                group.off = group.off or leaves_out(*attribute)
            elif opening[0][0] == "#":
                group.attributes.append(attribute)
            elif token[0] == "}":
                group.attributes.clear()


def makes_test(attribute, words):
    """Whether an attribute makes a function a test in a test build on Linux: True, False, or None for a
    #[cfg_attr] that adds a test attribute under a condition that is not known to hold there."""
    if TEST_ATTRIBUTE.match(words):
        return True
    added = CFG_ATTR.fullmatch(words)
    if not added:
        return False
    condition, *attributes = split_arguments(words, *added.span(1))
    made = [makes_test(attribute[part], words[part]) for part in attributes]
    if True in made and holds(attribute[condition]):
        return True
    return None if True in made or None in made else False


def split_arguments(words, start, end):
    """The slices of words[start:end] between the commas that are in no bracket."""
    parts, depth = [], 0
    for at in range(start, end):
        if words[at] in "([{":
            depth += 1
        elif words[at] in ")]}":
            depth -= 1
        elif words[at] == "," and not depth:
            parts.append(slice(start, at))
            start = at + 1
    return [*parts, slice(start, end)]


def leaves_out(attribute, words):
    """Whether an attribute is a #[cfg] that is not known to hold in a test build on Linux."""
    condition = CFG_ATTRIBUTE.fullmatch(attribute)
    return not holds(condition[1]) if condition else bool(ADDED_CFG.match(words))


def holds(condition):
    """Whether a #[cfg] condition is known to hold in a test build on Linux."""
    rest = re.findall(r'\w+|"[^"]*"|\S', condition)
    try:
        return cfg_value(rest) is True and not rest
    except (IndexError, ValueError):
        return False  # Not a condition that Rust accepts.


def cfg_value(words):
    """True, False or, when this check cannot know it, None: the condition at the front of words, which
    it takes off. Words that it cannot read stay behind, and every condition around them is not known."""
    name = words.pop(0)
    if words[:1] == ["("]:
        words.pop(0)
        values = []
        while words[0] != ")":
            if words[0] == ",":
                raise ValueError("Missing cfg condition")
            values.append(cfg_value(words))
            if words[0] == ",":
                words.pop(0)
            elif words[0] != ")":
                return None
        words.pop(0)
        if name == "not":
            # Rust requires exactly one condition. A malformed not invalidates even an enclosing any.
            value, = values
            return None if value is None else not value
        if name not in ("all", "any"):
            return None
        decisive = name == "any"
        return decisive if decisive in values else None if None in values else not decisive
    if words[:1] != ["="]:
        return KNOWN_CFG.get(name)
    value = words[1]
    del words[:2]
    if not PLAIN_STRING.fullmatch(value):
        return None  # A raw string or one with an escape: not decoded, so not known.
    value = value[1:-1]
    if name in ("target_os", "target_family"):
        return value == ("linux" if name == "target_os" else "unix")
    return False if (name, value) == ("target_arch", "wasm32") else None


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
    if state == "nested":
        return (f"{start} Cargo.toml lifts it with the test {test}, which is inside a function, a macro or another block. "
                "Put it directly in a module, so that the test build lists it.")
    if state == "off":
        return (f"{start} Cargo.toml lifts it with the test {test}, which is under a #[cfg] or #[cfg_attr] that is not known "
                "to hold in a test build on Linux, so the gate may not run it.")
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
                notes.append(f'Hold {hold["id"]} is lifted by naming the test {lifted[hold["id"]]}. This check does not run it: '
                             "the review must see it pass in the log of the Linux gate")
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

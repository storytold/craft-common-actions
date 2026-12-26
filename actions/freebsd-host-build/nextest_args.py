#!/usr/bin/env python3
"""Split freebsd.yml's `cargo-test-extra-args` between `cargo nextest archive` and `cargo nextest run`.

With host-build, one machine builds the tests and another runs them, so the Cargo options go to the
build and the test names, the test harness options and the failure handling go to the run. The
options are spelled as the "Build and test" step spells them for `cargo nextest run`.

Usage: CARGO_TEST_EXTRA_ARGS=... nextest_args.py
Writes `archive` and `run`, each a JSON array, to GITHUB_OUTPUT, and `doc`, the arguments for
`cargo test --doc`, or null when cargo test would run no doc tests.
"""
import json
import os
import shlex
import sys
import tomllib

# cargo test options whose nextest spelling differs.
RENAMED = {"-j": "--build-jobs", "--jobs": "--build-jobs", "--profile": "--cargo-profile",
           "--message-format": "--cargo-message-format"}
# cargo test options that take the next argument as their value, and those whose value is optional.
VALUED = {"-p", "--package", "--exclude", "-F", "--features", "--lockfile-path", "--color", "--config", "-Z"}
OPTIONAL = {"--bin", "--example", "--test", "--bench"}
# These choose another command, workspace, target or output directory than the job sets up.
REFUSED = {"--doc", "--no-run", "--manifest-path", "--target", "--target-dir", "--artifact-dir"}
# With one of these, cargo test runs no doc tests.
TARGETS = {"--lib", "--bins", "--bin", "--tests", "--test", "--benches", "--bench", "--examples", "--example", "--all-targets"}
HARNESS = {"--exact", "--ignored", "--include-ignored", "--nocapture"}


class ArgumentError(Exception):
    """An argument that host-build cannot split."""


def following(options, index):
    if index + 1 >= len(options):
        raise ArgumentError(f"{options[index]} in cargo-test-extra-args needs a value")
    return options[index + 1]


def split(text):
    """The `cargo nextest archive`, `cargo nextest run` and `cargo test --doc` arguments for `text`.

    The last is None when the arguments select targets or name a test: cargo test then runs no doc tests.
    """
    arguments = shlex.split(text)
    end = arguments.index("--") if "--" in arguments else len(arguments)
    cargo, harness = arguments[:end], arguments[end + 1:]
    archive, run, names, index = [], [], [], 0
    doc = None if any(argument.split("=", 1)[0] in TARGETS for argument in cargo) else cargo
    while index < len(cargo):
        argument = cargo[index]
        name, joined, value = argument.partition("=")
        if name in REFUSED:
            raise ArgumentError(f"host-build does not take {name} in cargo-test-extra-args")
        if name == "--config":
            try:
                setting = tomllib.loads(value if joined else following(cargo, index))
            except tomllib.TOMLDecodeError:
                setting = {}
            build = setting.get("build", {})
            if not setting or "env" in setting or not isinstance(build, dict) or {"target-dir", "build-dir"} & set(build):
                raise ArgumentError("host-build takes --config only as KEY=VALUE, and not for env or build.target-dir")
        if argument == "--no-fail-fast":
            run.append(argument)
        elif argument in RENAMED:
            archive += [RENAMED[argument], following(cargo, index)]
            index += 1
        elif name in RENAMED and joined:
            archive += [RENAMED[name], value]
        elif argument.startswith("-j"):
            archive += ["--build-jobs", argument[2:]]
        elif argument in ("-q", "--quiet"):
            archive.append("--cargo-quiet")
        elif argument == "--verbose" or (argument.startswith("-v") and set(argument[1:]) == {"v"}):
            archive += ["--cargo-verbose"] * (1 if argument == "--verbose" else len(argument) - 1)
        elif argument in VALUED or (argument in OPTIONAL and not following([*cargo, "-"], index).startswith("-")):
            archive += [argument, following(cargo, index)]
            index += 1
        elif argument.startswith("-"):
            archive.append(argument)
        else:
            # cargo test's TESTNAME: cargo passes it to the harness ahead of the arguments after --.
            names.append(argument)
        index += 1
    if len(names) > 1:
        raise ArgumentError("cargo test takes one test name before --")
    filters, index = list(names), 0
    while index < len(harness):
        argument = harness[index]
        name, joined, value = argument.partition("=")
        if argument in ("--test-threads", "--skip"):
            value = following(harness, index)
            index += 1
        if name == "--test-threads":
            run += [name, value]
        elif name == "--skip":
            filters += [name, value]
        elif argument in HARNESS or not argument.startswith("-"):
            filters.append(argument)
        else:
            raise ArgumentError(f"cargo-nextest does not accept the test harness option {argument}")
        index += 1
    return archive, run + (["--", *filters] if filters else []), None if names else doc


def main():
    try:
        archive, run, doc = split(os.environ["CARGO_TEST_EXTRA_ARGS"])
    except (ArgumentError, ValueError) as error:
        print(f"::error title=FreeBSD host build::{error}", file=sys.stderr)
        return 1
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"archive={json.dumps(archive)}\nrun={json.dumps(run)}\ndoc={json.dumps(doc)}\n")
    print(f"cargo nextest archive: {shlex.join(archive)}\ncargo nextest run: {shlex.join(run)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

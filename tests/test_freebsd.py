"""Exercise the VM's actual run template with failing test/package commands.

Linux /bin/sh exercises the POSIX failure paths without building an app or booting
a VM. Native FreeBSD and Windows acceptance still belongs to the caller PR runs.
Requires PyYAML (python3-yaml on the hosted Ubuntu runner).
"""

import os
import shlex
import json
from types import SimpleNamespace
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
NEXTEST = ["nextest", "run", "--workspace", "--locked", "--no-tests=warn"]
DOC = ["test", "--workspace", "--locked", "--doc"]
WORKFLOW = Path(os.environ.get("FREEBSD_WORKFLOW", ROOT / ".github/workflows/freebsd.yml"))
DATA = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
STEPS = DATA["jobs"]["freebsd"]["steps"]
BUILD_STEP = next(step for step in STEPS if step.get("name") == "Build and test")
BUILD_TEMPLATE = BUILD_STEP["run"]
CROSS_STEP = next(step for step in STEPS if step.get("name") == "Set up the aarch64 cross toolchain")
PACKAGE_TEMPLATE = next(step["run"] for step in STEPS if step.get("name") == "Build and validate the FreeBSD package")


class FreeBSDRunTests(unittest.TestCase):
    def run_vm(self, *, command="", fail_test=0, package="valid", package_check=True,
               skip_tests=False, fonts=False, require_fonts=False, fail_build=False, arch="x86_64", restore_failed=False, checkpoint_failed=False,
               cross_env=None, root=False, build_extra_args="", test_extra_args="", build_jobs="4",
               runner=None, members=None, git_cli="false", package_app="", programs=("app", "app-cli")):
        if cross_env is None:
            cross_env = arch == "aarch64"
        inputs = {key: value.get("default", "") for key, value in DATA["on"]["workflow_call"]["inputs"].items()}
        inputs.update({
            "custom-test-command": command,
            "skip-tests": str(skip_tests).lower(),
            "run-package-check": str(package_check).lower(),
            "require-craft-fonts": str(require_fonts).lower(),
            "build-jobs": build_jobs,
            "cargo-build-extra-args": build_extra_args,
            "cargo-test-extra-args": test_extra_args,
            "cargo-git-fetch-with-cli": git_cli,
            "package-app": package_app,
        })
        if runner is not None:
            inputs["test-runner"] = runner

        def replace(match):
            key = match.group(1).strip()
            if key == "custom-test-command != ''":
                return str(bool(command)).lower()
            return inputs[key]

        def render(template):
            script = re.sub(r"\$\{\{ inputs\.(.*?) \}\}", replace, template)
            script = script.replace("${{ matrix.arch }}", arch)
            script = script.replace("${{ steps.cargo-cache.outcome }}", "failure" if restore_failed else "success")
            script = script.replace("${{ steps.package-cache.outcome }}", "failure" if checkpoint_failed else "success")
            # Redirect destructive cleanup to the fixture; never touch real guest paths.
            script = script.replace("/var/tmp/", str(work / "guest") + "/")
            return script.replace('. "$HOME/.cargo/env"', ': # isolated cargo/rustc shims')

        with tempfile.TemporaryDirectory(prefix="shared-freebsd-test-") as directory:
            work = Path(directory).resolve()
            tools = work / "tools"
            tools.mkdir()
            if fonts:
                (work / "craft-fonts").mkdir()
            cargo = tools / "cargo"
            # The doc-test check reads the workspace's targets from `cargo metadata`. Cargo sets a
            # target's doctest flag for lib, rlib and proc-macro targets; "nodoc" stands for doctest = false.
            members = {"app": ["bin"], "app-core": ["lib"]} if members is None else members
            ids = {name: f"path+file:///work/{name}#0.1.0" for name in members}
            (work / "metadata.json").write_text(json.dumps({
                "packages": [{"id": ids[name], "name": name, "version": "0.1.0",
                              "targets": [{"kind": [kind], "doctest": kind in ("lib", "rlib", "proc-macro")}
                                          if kind != "nodoc" else {"kind": ["lib"], "doctest": False}
                                          for kind in kinds]}
                             for name, kinds in members.items()],
                "workspace_members": list(ids.values()),
            }))
            cargo.write_text("""#!/bin/sh
set -eu
if [ "$1" = metadata ]; then
  python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@" >> "$PWD/metadata-args.jsonl"
  exec cat "$PWD/metadata.json"
fi
printf '%s|%s|%s|%s\\n' "$1" "${CRAFT_FONTS_DIR-}" "${CRAFT_FONTS_REQUIRED-}" "$*" >> "$PWD/cargo.log"
python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@" >> "$PWD/args.jsonl"
printf '%s\\n' "${CARGO_BUILD_TARGET-}" >> "$PWD/target.log"
printf '%s\\n' "$CARGO_BUILD_JOBS" >> "$PWD/jobs.log"
printf '%s\\n' "${CARGO_NET_GIT_FETCH_WITH_CLI-unset}" >> "$PWD/transport.log"
if [ "$1" = build ]; then
  [ "$FAIL_BUILD" = false ] || exit 31
else
  count=0
  if [ -f test-count ]; then count=$(cat test-count); fi
  count=$((count + 1))
  echo "$count" > test-count
  [ "$count" -ne "$FAIL_TEST" ] || exit 42
fi
""")
            cargo.chmod(0o755)
            for tool in ("git", "rustc"):
                path = tools / tool
                path.write_text("#!/bin/sh\nexit 0\n")
                path.chmod(0o755)
            # Like strip(1), it writes the same bytes for the same program each time.
            strip = tools / "strip"
            strip.write_text("""#!/bin/sh
set -eu
for file; do tr -d p < "$file" > "$file.stripped"; mv "$file.stripped" "$file"; done
case "$PACKAGE_MODE" in strip-fails*) exit 1 ;; esac
""")
            strip.chmod(0o755)
            if root:
                # A root guest: record the user switch, then run the tests as before.
                shims = {"id": '[ "$1" = -u ] && echo 0 || exit 1',
                         "su": 'echo "su|$*|$HOME" >> "$PWD/admin.log"; exec /bin/sh -c "$4"'}
                for tool in ("pw", "chmod", "chown"):
                    shims[tool] = 'echo "%s|$*" >> "$PWD/admin.log"' % tool
                for tool, body in shims.items():
                    path = tools / tool
                    path.write_text("#!/bin/sh\n" + body + "\n")
                    path.chmod(0o755)
            if package != "missing-script":
                path = work / "packaging/freebsd/package.sh"
                path.parent.mkdir(parents=True)
                path.write_text("""#!/bin/bash
set -euo pipefail
touch package-ran
echo "$*" > package-args
if [ "$PACKAGE_MODE" = recompiled ]; then echo again >> guest/craft-target/release/app-cli; fi
printf '%s\\n' "$CARGO_BUILD_JOBS" >> "$PWD/jobs.log"
printf 'package|%s|%s|%s\\n' "${CRAFT_FONTS_DIR-}" "${CRAFT_FONTS_REQUIRED-}" package >> "$PWD/package.log"
case "$PACKAGE_MODE" in
  failed) exit 43 ;;
  absent) exit 0 ;;
esac
mkdir -p dist/release stage/bin
echo fixture > stage/bin/app
target_arch="${TARGET_ARCH:-x86_64}"
if [ "${1-}" = --skip-build ]; then
  compiled=guest/craft-target/release
  cp "$compiled/app" "$compiled/app-cli" stage/bin/
  case "$PACKAGE_MODE" in
    stripped|strip-fails-packaged) strip stage/bin/app stage/bin/app-cli || true ;;
    wrong-program) echo other > stage/bin/app ;;
    wrong-cli) echo other > stage/bin/app-cli ;;
    swapped) cp "$compiled/app" stage/bin/app-cli; cp "$compiled/app-cli" stage/bin/app ;;
    no-cli) rm stage/bin/app-cli ;;
    cli-folder) rm stage/bin/app-cli; mkdir stage/bin/app-cli ;;
    cli-symlink) ln -sf app stage/bin/app-cli ;;
    hard-link) mkdir stage/lib; ln stage/bin/app stage/lib/app; ln stage/bin/app-cli stage/lib/app-cli ;;
    launcher) mkdir stage/lib; mv stage/bin/app stage/lib/app; echo 'exec ../lib/app' > stage/bin/app ;;
    other-elf) mkdir stage/lib; printf '\\177ELF other' > stage/lib/app ;;
  esac
fi
tar -czf "dist/release/app-freebsd-$target_arch.tar.gz" stage
if [ "$PACKAGE_MODE" = replaced-entry ]; then
  tar -cf twice.tar stage
  echo 'exec other' > stage/bin/app
  tar -rf twice.tar stage/bin/app
  gzip -c twice.tar > "dist/release/app-freebsd-$target_arch.tar.gz"
fi
if [ "$PACKAGE_MODE" = second-no-cli ]; then
  rm stage/bin/app-cli
  tar -czf "dist/release/other-freebsd-$target_arch.tar.gz" stage
fi
if [ "$PACKAGE_MODE" = corrupt ]; then
  echo corrupt > "dist/release/app-freebsd-$target_arch.tar.gz"
elif [ "$PACKAGE_MODE" = second-corrupt ]; then
  echo corrupt > "dist/release/other-freebsd-$target_arch.tar.gz"
elif [ "$PACKAGE_MODE" = multiple ]; then
  cp "dist/release/app-freebsd-$target_arch.tar.gz" "dist/release/other-freebsd-$target_arch.tar.gz"
fi
""")
            env = os.environ.copy()
            for key in ("CRAFT_FONTS_DIR", "CRAFT_FONTS_REQUIRED", "CARGO_NET_GIT_FETCH_WITH_CLI"):
                env.pop(key, None)
            # The VM wrapper forwards only the configured SSH SendEnv names.
            vm = next(step for step in STEPS if step.get("uses", "").startswith("step-security/freebsd-vm@"))
            forwarded = vm["with"]["envs"].split()
            configured = {**DATA["jobs"]["freebsd"].get("env", {}), **BUILD_STEP.get("env", {})}
            env.update({key: re.sub(r"\$\{\{ inputs\.(.*?) \}\}", replace, value)
                        for key, value in configured.items() if key in forwarded})
            env.update(PATH=str(tools) + os.pathsep + env["PATH"], FAIL_TEST=str(fail_test),
                       PACKAGE_MODE=package, FAIL_BUILD=str(fail_build).lower(),
                       TARGET_ARCH=arch, ARCH=arch, CARGO_HOME="/cargo", CARGO_TARGET_DIR="/target")
            if cross_env:
                (work / "guest/craft-cross").mkdir(parents=True)
                (work / "guest/craft-cross/env").write_text("export CARGO_BUILD_TARGET=aarch64-unknown-freebsd\n")
            for profile in ("debug", "release"):
                path = work / "guest/craft-target" / profile
                path.mkdir(parents=True)
                (path / "partial").write_text("incomplete cache transfer")
            if package_app:
                for name in programs:
                    (work / "guest/craft-target/release" / name).write_text(name)
            result = subprocess.run(["/bin/sh", "-c", render(BUILD_TEMPLATE)], cwd=work, env=env,
                                    text=True, capture_output=True, timeout=15)
            if result.returncode == 0 and package_check:
                # Separate processes share files, never shell exports.
                result = subprocess.run(["/bin/sh", "-c", render(PACKAGE_TEMPLATE)], cwd=work, env=env.copy(),
                                        text=True, capture_output=True, timeout=15)
            log = (work / "cargo.log").read_text().splitlines() if (work / "cargo.log").exists() else []
            targets = (work / "target.log").read_text().splitlines() if (work / "target.log").exists() else []
            admin = (work / "admin.log").read_text().splitlines() if (work / "admin.log").exists() else []
            package_log = (work / "package.log").read_text().splitlines() if (work / "package.log").exists() else []
            remaining = [p.parent.name for p in (work / "guest/craft-target").glob("*/partial")]
            args_log = work / "args.jsonl"
            args = [json.loads(line) for line in args_log.read_text().splitlines()] if args_log.exists() else []
            jobs = (work / "jobs.log").read_text().splitlines() if (work / "jobs.log").exists() else []
            transports = (work / "transport.log").read_text().splitlines() if (work / "transport.log").exists() else []
            metadata_log = work / "metadata-args.jsonl"
            metadata = [json.loads(line) for line in metadata_log.read_text().splitlines()] if metadata_log.exists() else []
            package_args = (work / "package-args").read_text().strip() if (work / "package-args").exists() else None
            outcome = dict(package_args=package_args, jobs=jobs, transports=transports, metadata=metadata, admin=admin, work=str(work), targets=targets, package_log=package_log, remaining=remaining, code=result.returncode, packaged=(work / "package-ran").exists(),
                           log=log, args=args, injected=(work / "injected").exists(), output=result.stdout + result.stderr)
            return outcome

    def test_build_test_and_package_share_the_requested_compilation_limit(self):
        for jobs in ("1", "4"):
            with self.subTest(jobs=jobs):
                result = self.run_vm(build_jobs=jobs, root=True)
                self.assertEqual(result["code"], 0, result)
                # The build, the nextest run, the doc tests and the package.
                self.assertEqual(result["jobs"], [jobs, jobs, jobs, jobs])
                self.assertTrue(result["packaged"])

    def test_the_callers_choice_of_git_transport_reaches_cargo_in_the_guest(self):
        for value in ("false", "true"):
            with self.subTest(value=value):
                result = self.run_vm(git_cli=value, root=True, package_check=False)
                self.assertEqual(result["code"], 0, result)
                # The build, the nextest run and the doc tests.
                self.assertEqual(result["transports"], [value, value, value])

    def test_extra_args_preserve_quotes_escapes_and_empty_values(self):
        value = '--features "feature one"\n\t-p path\\ with\\ spaces --config \'say "hi"\' ""'
        expected = ["--features", "feature one", "-p", "path with spaces", "--config", 'say "hi"', ""]
        build = ["build", "--workspace", "--all-targets", "--locked", *expected]
        # The empty argument is cargo test's TESTNAME: nextest gets it as a filter, and no doc tests run.
        for runner, tests in (("nextest", [NEXTEST + expected[:-1] + ["--", ""]]),
                              ("cargo-test", [["test", "--workspace", "--locked", *expected]])):
            with self.subTest(runner=runner):
                result = self.run_vm(build_extra_args=value, test_extra_args=value, root=True, package_check=False,
                                     runner=runner)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual(result["args"], [build, *tests])

    def test_extra_args_shell_syntax_is_literal(self):
        cases = [
            ("--features fixture; touch injected; #", ["--features", "fixture;", "touch", "injected;", "#"]),
            ("--features fixture\ntouch injected", ["--features", "fixture", "touch", "injected"]),
            ("--features fixture && touch injected", ["--features", "fixture", "&&", "touch", "injected"]),
            ("--features fixture | touch injected", ["--features", "fixture", "|", "touch", "injected"]),
            ("--features fixture > injected", ["--features", "fixture", ">", "injected"]),
            ('"$(touch injected)"', ["$(touch injected)"]),
            ('"`touch injected`"', ["`touch injected`"]),
            ('"$HOME" *', ["$HOME", "*"]),
            ("--features fixture\nCRAFT_TESTS\ntouch injected\n#",
             ["--features", "fixture", "CRAFT_TESTS", "touch", "injected", "#"]),
            ("--features fixture\nPY\ntouch injected\n#",
             ["--features", "fixture", "PY", "touch", "injected", "#"]),
        ]
        for key, index in (("build_extra_args", 0), ("test_extra_args", 1)):
            for value, expected in cases:
                with self.subTest(input=key, value=value):
                    result = self.run_vm(**{key: value}, root=True, package_check=False)
                    self.assertEqual(result["code"], 0, result)
                    self.assertFalse(result["injected"], result)
                    if index == 0:
                        self.assertEqual(result["args"][0], ["build", "--workspace", "--all-targets", "--locked", *expected])
                    else:
                        # One test name goes to nextest as a filter; cargo test takes two or more.
                        names = [arg for arg in expected if not arg.startswith("-") and arg != "fixture"]
                        tests = ([NEXTEST + [*expected[:-1], "--", *names]] if len(names) == 1
                                 else [["test", "--workspace", "--locked", *expected]])
                        self.assertEqual(result["args"][1:], tests)

    def test_extra_args_malformed_quotes_stop_before_cargo(self):
        for key, calls in (("build_extra_args", []),
                           ("test_extra_args", [["build", "--workspace", "--all-targets", "--locked"]])):
            with self.subTest(input=key):
                result = self.run_vm(**{key: '--features "unterminated'})
                self.assertNotEqual(result["code"], 0, result)
                self.assertEqual(result["args"], calls)
                self.assertFalse(result["packaged"], result)

    def test_extra_args_unused_test_input_is_not_evaluated(self):
        for options in ({"skip_tests": True}, {"arch": "aarch64"}, {"command": "cargo test --lib"}):
            with self.subTest(options=options):
                result = self.run_vm(test_extra_args='"; touch injected', package_check=False, **options)
                self.assertEqual(result["code"], 0, result)
                self.assertFalse(result["injected"], result)

    def test_each_failure_in_custom_chain_is_fatal_before_packaging(self):
        command = " && ".join("cargo test --group " + str(n) for n in range(1, 5))
        for group in range(1, 5):
            with self.subTest(group=group):
                result = self.run_vm(command=command, fail_test=group)
                self.assertEqual(result["code"], 42, result)
                self.assertFalse(result["packaged"], result)
                self.assertEqual(len(result["log"]), 1 + group, result)

    def test_each_failure_in_multiline_commands_stops_later_commands(self):
        command = "\n".join("cargo test --group " + str(n) for n in range(1, 5))
        for group in range(1, 5):
            with self.subTest(group=group):
                result = self.run_vm(command=command, fail_test=group)
                self.assertEqual(result["code"], 42, result)
                self.assertFalse(result["packaged"], result)
                self.assertEqual(len(result["log"]), 1 + group, result)

    def test_default_tests_must_pass_before_packaging(self):
        result = self.run_vm(fail_test=1)
        self.assertEqual(result["code"], 42, result)
        self.assertFalse(result["packaged"], result)

    def test_root_guest_runs_tests_as_an_ordinary_user(self):
        for command in ("", "cargo test --lib\ncargo test --doc"):
            with self.subTest(command=command):
                result = self.run_vm(command=command, root=True, package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertIn("pw|useradd craft-test -m -s /bin/sh", result["admin"], result)
                self.assertIn("chown|-R craft-test /target /cargo " + result["work"], result["admin"], result)
                self.assertIn("su|-m craft-test -c sh -eu|/home/craft-test", result["admin"], result)
                self.assertEqual(result["log"][0].split("|")[0], "build", result)
                self.assertGreater(len(result["log"]), 1, result)
                failed = self.run_vm(command=command, root=True, fail_test=1)
                self.assertEqual(failed["code"], 42, failed)
                self.assertFalse(failed["packaged"], failed)

    def test_build_failure_is_fatal_before_tests(self):
        result = self.run_vm(fail_build=True)
        self.assertEqual(result["code"], 31, result)
        self.assertEqual(len(result["log"]), 1, result)
        self.assertFalse(result["packaged"], result)

    def test_successful_custom_tests_reach_packaging(self):
        result = self.run_vm(command="cargo test --lib\ncargo test --doc")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(len(result["log"]), 3, result)
        self.assertTrue(result["packaged"], result)

    def test_skip_tests_still_checks_requested_package(self):
        result = self.run_vm(skip_tests=True, fail_test=1)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(len(result["log"]), 1, result)
        self.assertTrue(result["packaged"], result)

    def test_packaging_is_optional(self):
        result = self.run_vm(package_check=False, package="missing-script")
        self.assertEqual(result["code"], 0, result)
        self.assertFalse(result["packaged"], result)

    def test_requested_packaging_must_produce_readable_archives(self):
        for mode in ("missing-script", "failed", "absent", "corrupt", "second-corrupt"):
            with self.subTest(mode=mode):
                result = self.run_vm(package=mode)
                self.assertNotEqual(result["code"], 0, result)

    def test_all_valid_archives_are_readable(self):
        result = self.run_vm(package="multiple")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["output"].count("stage/bin/app"), 2, result)

    def test_required_fonts_reach_build_and_both_test_paths(self):
        for command in ("", "cargo test --lib\ncargo test --doc"):
            with self.subTest(command=command):
                result = self.run_vm(command=command, fonts=True, require_fonts=True)
                self.assertEqual(result["code"], 0, result)
                for line in result["log"] + result["package_log"]:
                    _, directory, required, _ = line.split("|", 3)
                    self.assertTrue(directory.endswith("/craft-fonts"), result)
                    self.assertEqual(required, "1", result)

    def test_required_missing_fonts_fail_before_build(self):
        result = self.run_vm(require_fonts=True)
        self.assertNotEqual(result["code"], 0, result)
        self.assertEqual(result["log"], [], result)

    def test_optional_fonts_remain_optional(self):
        for fonts in (True, False):
            with self.subTest(fonts=fonts):
                result = self.run_vm(fonts=fonts)
                self.assertEqual(result["code"], 0, result)
                for line in result["log"] + result["package_log"]:
                    _, directory, required, _ = line.split("|", 3)
                    self.assertEqual(bool(directory), fonts, result)
                    self.assertEqual(required, "", result)

    def test_failed_caches_fall_back_to_clean_build_and_package(self):
        result = self.run_vm(restore_failed=True, checkpoint_failed=True)
        self.assertEqual(result["code"], 0, result)
        self.assertTrue(result["packaged"], result)
        self.assertEqual(result["remaining"], [], result)

    def test_packaging_always_reclaims_debug_space(self):
        result = self.run_vm()
        self.assertEqual(result["code"], 0, result)
        self.assertNotIn("debug", result["remaining"], result)

    def test_matrix_defined_in_workflow(self):
        matrix = DATA["jobs"]["freebsd"].get("strategy", {}).get("matrix", {})
        self.assertIn("arch", matrix)
        expression = matrix["arch"].removeprefix("${{").removesuffix("}}").strip()
        expression = expression.replace("&&", "and").replace("||", "or").replace("inputs.host-build", "inputs.host_build")
        expression = expression.replace("inputs.nightly-app", "inputs.nightly_app")
        for event in ("pull_request", "pull_request_target", "push", "schedule", "workflow_dispatch"):
            for override in ("", '["aarch64"]', '["x86_64","aarch64"]'):
                for host_build, nightly in ((False, ""), (True, ""), (False, "app"), (True, "app")):
                    with self.subTest(event=event, override=override, host_build=host_build, nightly=nightly):
                        result = eval(expression, {"__builtins__": {}}, {
                            "fromJSON": json.loads, "github": SimpleNamespace(event_name=event),
                            "inputs": SimpleNamespace(architectures=override, host_build=host_build, nightly_app=nightly),
                        })
                        expected = json.loads(override) if override else (["x86_64"] if event.startswith("pull_request") else ["x86_64", "aarch64"])
                        # With host-build, only the x86_64 tests and package need the guest. A nightly has a package for each.
                        self.assertEqual(result, ["x86_64"] if host_build and not nightly else expected)

    def test_packaging_works_for_x86_64(self):
        result = self.run_vm(package="multiple")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["output"].count("stage/bin/app"), 2, result)

    def test_programs_compiled_on_linux_are_packaged_and_not_compiled_again(self):
        for app, package, programs, code, arguments in (
                ("", "valid", (), 0, ""), ("app", "valid", ("app", "app-cli"), 0, "--skip-build"),
                ("app", "recompiled", ("app", "app-cli"), 1, "--skip-build"), ("app", "valid", ("app",), 1, None),
                ("app", "failed", ("app", "app-cli"), 43, "--skip-build"), ("app", "absent", ("app", "app-cli"), 1, "--skip-build")):
            with self.subTest(app=app, package=package, programs=programs):
                result = self.run_vm(package_app=app, package=package, programs=programs)
                self.assertEqual((result["code"], result["package_args"]), (code, arguments), result)
                self.assertEqual("changed the programs compiled on Linux" in result["output"], package == "recompiled", result)

    def test_each_archive_has_to_contain_both_programs_compiled_on_linux(self):
        missing = "error: dist/release/%s-freebsd-x86_64.tar.gz does not contain the %s compiled on Linux"
        for package, errors in (
                ("valid", []), ("stripped", []), ("strip-fails", []), ("multiple", []), ("hard-link", []), ("launcher", []),
                ("strip-fails-packaged", [missing % ("app", "app"), missing % ("app", "app-cli")]),
                ("wrong-program", [missing % ("app", "app")]), ("replaced-entry", [missing % ("app", "app")]), ("wrong-cli", [missing % ("app", "app-cli")]),
                ("swapped", [missing % ("app", "app"), missing % ("app", "app-cli")]),
                ("no-cli", [missing % ("app", "app-cli")]), ("cli-folder", [missing % ("app", "app-cli")]),
                ("cli-symlink", [missing % ("app", "app-cli")]), ("second-no-cli", [missing % ("other", "app-cli")]),
                ("other-elf", ["error: stage/lib/app in dist/release/app-freebsd-x86_64.tar.gz is not the program compiled on Linux"])):
            with self.subTest(package=package):
                result = self.run_vm(package_app="app", package=package)
                self.assertEqual(result["code"], 1 if errors else 0, result)
                self.assertEqual([line for line in result["output"].splitlines() if line.startswith("error:")], errors, result)

    def test_archives_of_programs_compiled_in_the_vm_are_only_listed(self):
        result = self.run_vm()
        self.assertEqual(result["code"], 0, result)
        self.assertIn("stage/bin/app", result["output"], result)
        self.assertNotIn("app-cli", result["output"], result)

    def test_packaging_is_skipped_for_cross_compiled_aarch64(self):
        # package.sh builds for the guest's own architecture, which is always x86_64.
        # With host-build the guest restores no Cargo cache, so there is nothing to checkpoint.
        for name, host_build in (("Checkpoint tests and restore the release profile", " && !inputs.host-build"),
                                 ("Build and validate the FreeBSD package", "")):
            with self.subTest(step=name):
                step = next(step for step in STEPS if step.get("name") == name)
                self.assertEqual(step["if"].removesuffix(" && (matrix.part == 'all' || matrix.part == 'package')"),
                                 "inputs.run-package-check && matrix.arch != 'aarch64'" + host_build)

    def test_vm_is_always_x86_64(self):
        # An emulated aarch64 guest compiles about 23 times slower than the KVM-accelerated x86_64 one (#33).
        vm = next(step["with"] for step in STEPS if "with" in step and "prepare" in step["with"])
        self.assertNotIn("arch", vm)

    def test_aarch64_fails_closed_without_the_cross_env(self):
        result = self.run_vm(arch="aarch64", cross_env=False, package_check=False)
        self.assertNotEqual(result["code"], 0, result)
        self.assertIn("expected aarch64-unknown-freebsd", result["output"], result)
        self.assertEqual(result["log"], [], result)

    def test_aarch64_builds_for_the_cross_target_and_runs_no_tests(self):
        for command in ("", "cargo test --lib\ncargo test --doc"):
            with self.subTest(command=command):
                result = self.run_vm(command=command, arch="aarch64", cross_env=True, package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual([line.split("|")[0] for line in result["log"]], ["build"], result)
                self.assertEqual(result["targets"], ["aarch64-unknown-freebsd"], result)
                self.assertIn("tests built, not run", result["output"], result)

    def test_x86_64_builds_natively_and_runs_tests(self):
        result = self.run_vm(package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual([line.split("|")[0] for line in result["log"]], ["build", "nextest", "test"], result)
        self.assertEqual(result["targets"], ["", "", ""], result)

    def test_cargo_test_runner_keeps_one_cargo_test_run(self):
        result = self.run_vm(runner="cargo-test", test_extra_args="-j 1 -- --test-threads=1", package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["args"][1:], [["test", "--workspace", "--locked", "-j", "1", "--", "--test-threads=1"]])
        self.assertEqual(result["metadata"], [], result)

    def test_cargo_options_become_their_nextest_equivalents(self):
        # The doc tests still run under cargo test, so they get the arguments as written.
        cases = [
            ("-j 1", ["--build-jobs", "1"]),
            ("-j2", ["--build-jobs", "2"]),
            ("--jobs 3", ["--build-jobs", "3"]),
            ("--jobs=4", ["--build-jobs", "4"]),
            ("-j=5", ["--build-jobs", "5"]),
            ("--profile ci", ["--cargo-profile", "ci"]),
            ("--profile=release", ["--cargo-profile", "release"]),
            ("--message-format json-render-diagnostics", ["--cargo-message-format", "json-render-diagnostics"]),
            ("--message-format=json-render-diagnostics", ["--cargo-message-format", "json-render-diagnostics"]),
            ("-q", ["--cargo-quiet"]),
            ("--release --quiet", ["--release", "--cargo-quiet"]),
            ("-v", ["--cargo-verbose"]),
            ("--verbose", ["--cargo-verbose"]),
            ("-vv", ["--cargo-verbose", "--cargo-verbose"]),
            ("-v --verbose", ["--cargo-verbose", "--cargo-verbose"]),
            ("--no-fail-fast", ["--no-fail-fast"]),
            ("-- --test-threads=1", ["--test-threads", "1"]),
            ("-- --test-threads 2", ["--test-threads", "2"]),
            ("--features x -- --skip slow --test-threads=1 --exact",
             ["--features", "x", "--test-threads", "1", "--", "--skip", "slow", "--exact"]),
        ]
        for value, translated in cases:
            with self.subTest(value=value):
                result = self.run_vm(test_extra_args=value, package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual(result["args"][1:], [NEXTEST + translated, DOC + shlex.split(value)])

    def test_cargo_options_without_their_value_stop_before_the_tests(self):
        for value in ("-j", "--jobs", "--profile", "--message-format", "-- --test-threads", "--exclude", "--manifest-path"):
            with self.subTest(value=value):
                result = self.run_vm(test_extra_args=value, package_check=False)
                self.assertNotEqual(result["code"], 0, result)
                self.assertIn("needs a value", result["output"], result)
                self.assertEqual(result["args"][1:], [], result)

    def test_doc_tests_alone_run_under_cargo_test(self):
        result = self.run_vm(test_extra_args="--doc -- --test-threads=1", package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["args"][1:], [["test", "--workspace", "--locked", "--doc", "--", "--test-threads=1"]])

    def test_no_run_uses_only_cargo_test(self):
        result = self.run_vm(test_extra_args="--no-run", package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["args"][1:], [["test", "--workspace", "--locked", "--no-run"]])

    def test_a_failed_nextest_run_stops_before_the_doc_tests(self):
        result = self.run_vm(fail_test=1, package_check=False)
        self.assertEqual(result["code"], 42, result)
        self.assertEqual(result["args"][1:], [NEXTEST], result)

    def test_no_fail_fast_still_runs_the_doc_tests_and_fails(self):
        for fail_test in (1, 2):
            with self.subTest(failing_run=fail_test):
                result = self.run_vm(fail_test=fail_test, test_extra_args="--no-fail-fast", package_check=False)
                self.assertEqual(result["code"], 42, result)
                self.assertEqual(result["args"][1:], [NEXTEST + ["--no-fail-fast"], DOC + ["--no-fail-fast"]])

    def test_failed_doc_tests_fail_the_step(self):
        result = self.run_vm(fail_test=2)
        self.assertEqual(result["code"], 42, result)
        self.assertFalse(result["packaged"], result)

    def test_doc_tests_run_only_as_cargo_test_would_run_them(self):
        # cargo test runs no doc tests when a target is selected, and refuses --doc without a library.
        cases = [
            ("--lib", None, False),
            ("--test=it", None, False),
            ("--all-targets", None, False),
            ("", {"app": ["bin"]}, False),
            ("--exclude app-core", None, False),
            ("--exclude=app-*", None, False),
            ("--exclude app", None, True),
            ("", {"app": ["bin"], "macros": ["proc-macro"]}, True),
        ]
        for value, members, doc in cases:
            with self.subTest(value=value, members=members):
                result = self.run_vm(test_extra_args=value, members=members, package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual([call[:2] for call in result["args"][1:]],
                                 [["nextest", "run"], *([["test", "--workspace"]] if doc else [])], result)

    def test_test_name_is_a_harness_filter_and_skips_the_doc_tests(self):
        # cargo test passes TESTNAME to the harness ahead of the arguments after --, where nextest
        # applies --exact, and runs no doc tests for it.
        cases = [
            ("smoke", ["--", "smoke"]),
            ("smoke -- --exact", ["--", "smoke", "--exact"]),
            ("-p app-core smoke -- --exact", ["-p", "app-core", "--", "smoke", "--exact"]),
            ("--features x --bin app smoke", ["--features", "x", "--bin", "app", "--", "smoke"]),
            ("-- smoke --skip=slow --nocapture --include-ignored",
             ["--", "smoke", "--skip", "slow", "--nocapture", "--include-ignored"]),
        ]
        for value, translated in cases:
            with self.subTest(value=value):
                result = self.run_vm(test_extra_args=value, package_check=False)
                self.assertEqual(result["code"], 0, result)
                doc = [] if "--" not in value.split()[:1] else [DOC + shlex.split(value)]
                self.assertEqual(result["args"][1:], [NEXTEST + translated, *doc])

    def test_arguments_nextest_cannot_take_run_under_cargo_test(self):
        for value in ("-- --show-output", "-- --format=terse", "--release -- --list", "one two"):
            with self.subTest(value=value):
                result = self.run_vm(test_extra_args=value, package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual(result["args"][1:], [["test", "--workspace", "--locked", *shlex.split(value)]])
                self.assertIn("running cargo test instead of cargo-nextest", result["output"], result)

    def test_doc_tests_skip_libraries_without_doc_tests(self):
        # "nodoc" is doctest = false, which an explicit --doc would otherwise run; a cdylib has no doc tests.
        cases = [
            ({"app": ["bin"], "cdy": ["cdylib"]}, None),
            ({"app": ["bin"], "nodoc": ["nodoc"]}, None),
            ({"app-core": ["lib"], "nodoc": ["nodoc"], "app": ["bin"]}, ["--exclude", "nodoc"]),
            ({"app-core": ["lib"], "cdy": ["cdylib"]}, ["--exclude", "cdy"]),
            ({"macros": ["proc-macro"], "cdy": ["staticlib"]}, ["--exclude", "cdy"]),
        ]
        for members, skip in cases:
            with self.subTest(members=members):
                result = self.run_vm(test_extra_args="-- --test-threads=1", members=members, package_check=False)
                self.assertEqual(result["code"], 0, result)
                doc = [] if skip is None else [DOC + skip + ["--", "--test-threads=1"]]
                self.assertEqual(result["args"][1:], [NEXTEST + ["--test-threads", "1"], *doc])

    def test_exclusions_follow_package_id_specifications(self):
        cases = [
            ("app-core:0.1.0", False),
            ("app-core@0.1.0", False),
            ("app-core@0.1", False),
            ("app-*@0", False),
            ("path+file:///work/app-core#0.1.0", False),
            ("file:///work/app-core", False),
            ("file:///work/app-core#app-core@0.1.0", False),
            ("app-core@0.2.0", True),
            ("app-core:1", True),
            ("file:///elsewhere/app-core", True),
            ("app-cor", True),
        ]
        for spec, doc in cases:
            with self.subTest(spec=spec):
                result = self.run_vm(test_extra_args=f"--exclude {spec}", package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual(len(result["args"][1:]), 2 if doc else 1, result)

    def test_doc_test_check_reads_the_locked_workspace_the_tests_use(self):
        base = ["metadata", "--no-deps", "--format-version", "1", "--locked"]
        for value, chosen in (("", []),
                              ("--manifest-path sub/Cargo.toml --exclude app", ["--manifest-path", "sub/Cargo.toml"]),
                              ("--manifest-path=sub/Cargo.toml --config k=1", ["--manifest-path=sub/Cargo.toml", "--config", "k=1"])):
            with self.subTest(value=value):
                result = self.run_vm(test_extra_args=value, package_check=False)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual(result["metadata"], [base + chosen])

    def test_test_runner_is_validated_before_the_vm(self):
        check = next(step for step in STEPS if step.get("name") == "Validate the test runner")
        names = [step.get("name") for step in STEPS]
        self.assertLess(names.index(check["name"]), names.index("Start the FreeBSD VM"))
        self.assertEqual(DATA["jobs"]["freebsd"]["env"]["CRAFT_TEST_RUNNER"], "${{ inputs.test-runner }}")
        self.assertEqual(DATA["on"]["workflow_call"]["inputs"]["test-runner"]["default"], "nextest")
        for runner, code in (("nextest", 0), ("cargo-test", 0), ("", 1), ("cargo", 1), ("nextest; id", 1)):
            with self.subTest(runner=runner):
                result = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, "CRAFT_TEST_RUNNER": runner},
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, code, result)

    def test_nextest_is_installed_only_where_tests_run_under_it(self):
        install = next(step for step in STEPS if step.get("name") == "Install cargo-nextest in the guest")
        names = [step.get("name") for step in STEPS]
        self.assertLess(names.index(install["name"]), names.index("Build and test"))
        self.assertEqual(install["if"],
                         "matrix.arch == 'x86_64' && matrix.part != 'package' && !inputs.skip-tests && inputs.test-runner == 'nextest'")

    def run_install(self, digest):
        install = next(step for step in STEPS if step.get("name") == "Install cargo-nextest in the guest")
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            bin_dir = work / "bin"
            bin_dir.mkdir()
            shims = {
                "curl": 'for a; do [ "$prev" = -o ] && out=$a; prev=$a; done; echo "$@" > "$LOG/curl"; echo archive > "$out"',
                "sha256": f'echo {digest}',
                "tar": 'echo "$@" > "$LOG/tar"',
            }
            for tool, body in shims.items():
                (bin_dir / tool).write_text("#!/bin/sh\n" + body + "\n")
                (bin_dir / tool).chmod(0o755)
            script = install["run"].replace("/usr/local/bin/cargo-nextest nextest --version", "echo installed")
            result = subprocess.run(["/bin/sh", "-c", script], cwd=work, text=True, capture_output=True, timeout=15,
                                    env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(work)})
            curl = (work / "curl").read_text() if (work / "curl").exists() else ""
            return result, curl, (work / "tar").exists()

    def test_nextest_archive_must_match_its_pinned_checksum(self):
        pinned = re.search(r"sha256=([0-9a-f]{64})", next(
            step["run"] for step in STEPS if step.get("name") == "Install cargo-nextest in the guest")).group(1)
        result, curl, extracted = self.run_install(pinned)
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("cargo-nextest-0.9.150-x86_64-unknown-freebsd.tar.gz", curl)
        self.assertTrue(extracted, result)
        result, _, extracted = self.run_install("0" * 64)
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("does not match its pinned checksum", result.stderr)
        self.assertFalse(extracted, result)

    def test_cross_toolchain_is_only_set_up_for_aarch64(self):
        self.assertEqual(CROSS_STEP["if"], "matrix.arch == 'aarch64'")
        self.assertEqual(CROSS_STEP["shell"], "freebsd {0}")
        script = CROSS_STEP["run"]
        # The standard library comes from rustup, never from FreeBSD's lang/rust package.
        self.assertNotIn("rquery %v rust", script)
        self.assertNotIn("fetch -y -q rust", script)
        # The installed standard library must compile and link a program for the target.
        self.assertIn('rustc --edition 2021 --target "$target" -C linker="$X/cc"', script)
        self.assertIn("sha256 -q", script)
        self.assertIn("CARGO_BUILD_TARGET=$target", script)
        # After sourcing the env file, require the variable to actually be set.
        # An unset parameter in the unquoted heredoc does not always abort FreeBSD sh.
        self.assertIn('if [ "${CARGO_BUILD_TARGET:-}" != "$target" ]; then', script)
        self.assertIn("alsa-lib xorgproto", script)
        self.assertIn("pkg-config --print-errors --exists gdk-3.0 || true", script)
        # The env file is generated by an unquoted heredoc. Do not reference
        # PKG_CONFIG_PATH while generating it: that variable is assigned by a
        # different line in the heredoc and is unset in the generating shell.
        pkg_config_libdir = (
            "export PKG_CONFIG_LIBDIR=$S/usr/local/libdata/pkgconfig:"
            "$S/usr/local/lib/pkgconfig:$S/usr/local/share/pkgconfig:"
            "$S/usr/share/pkgconfig:$S/usr/libdata/pkgconfig"
        )
        self.assertIn(pkg_config_libdir, script)
        self.assertIn("./usr/libdata ./usr/share", script)
        self.assertNotIn("export PKG_CONFIG_LIBDIR=$PKG_CONFIG_PATH", script)
        result = subprocess.run(["/bin/sh", "-n", "-c", script], text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result)

    def run_std_install(self, rustup_status):
        # The section that installs the aarch64 standard library, with stand-ins for the
        # rustc and rustup that the prepare step puts in $HOME/.cargo/bin.
        script = CROSS_STEP["run"]
        body = script[script.index('export PATH="$HOME/.cargo/bin:$PATH"'):script.index("base=")]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            bin_dir = work / "home/.cargo/bin"
            bin_dir.mkdir(parents=True)
            shims = {
                "rustc": '[ "$1 $2" = "--print sysroot" ] && echo "$SYSROOT"',
                "rustup": f'echo "$@" >> "$LOG/rustup"\nexit {rustup_status}',
            }
            for tool, text in shims.items():
                (bin_dir / tool).write_text("#!/bin/sh\n" + text + "\n")
                (bin_dir / tool).chmod(0o755)
            env = {**os.environ, "HOME": str(work / "home"), "LOG": str(work),
                   "SYSROOT": str(work / "toolchains/1.100.0-x86_64-unknown-freebsd")}
            wrapper = f"target=aarch64-unknown-freebsd\n{body}\necho installed\n"
            result = subprocess.run(["/bin/sh", "-eu", "-c", wrapper], env=env, text=True, capture_output=True, timeout=15)
            rustup = (work / "rustup").read_text() if (work / "rustup").exists() else ""
            return result, rustup

    def test_cross_toolchain_adds_the_target_to_the_selected_toolchain(self):
        # rustup publishes aarch64-unknown-freebsd's standard library for the x86_64 host
        # toolchain, so the compiler and the standard library are the same release.
        result, rustup = self.run_std_install(0)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(rustup.strip(), "target add --toolchain 1.100.0-x86_64-unknown-freebsd aarch64-unknown-freebsd")
        self.assertIn("installed", result.stdout)

    def test_cross_toolchain_fails_when_rustup_cannot_add_the_target(self):
        result, _ = self.run_std_install(1)
        self.assertNotEqual(result.returncode, 0, result)
        self.assertNotIn("installed", result.stdout)
        self.assertEqual(
            result.stderr,
            "error: rustup could not add aarch64-unknown-freebsd to 1.100.0-x86_64-unknown-freebsd. "
            "Rust 1.98.0 is the first release to publish this target's standard library.\n",
        )

    def test_release_workflow_freebsd_matrix(self):
        release_path = ROOT / ".github/workflows/release.yml"
        release_data = yaml.load(release_path.read_text(), Loader=yaml.BaseLoader)
        job = release_data["jobs"]["freebsd"]
        self.assertEqual(job["strategy"]["matrix"]["arch"], "${{ fromJSON(inputs.freebsd-architectures) }}")
        # aarch64 is in the default now that app package.sh scripts honor CARGO_BUILD_TARGET (#39).
        default = release_data["on"]["workflow_call"]["inputs"]["freebsd-architectures"]["default"]
        self.assertEqual(json.loads(default), ["x86_64", "aarch64"])

    def test_release_workflow_cross_compiles_aarch64_like_ci(self):
        release = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        steps = release["jobs"]["freebsd"]["steps"]
        self.assertEqual(next(step for step in steps if step.get("name") == CROSS_STEP["name"]), CROSS_STEP)
        vm = next(step["with"] for step in steps if "with" in step and "prepare" in step["with"])
        self.assertNotIn("arch", vm)
        names = [step.get("name") for step in steps]
        self.assertLess(names.index(CROSS_STEP["name"]), names.index("Build and package"))

    def test_release_workflow_rejects_unsupported_architectures_before_the_vm(self):
        release = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        steps = release["jobs"]["freebsd"]["steps"]
        check = next(step for step in steps if step.get("name") == "Check the FreeBSD architecture")
        self.assertEqual(check["name"], "Check the FreeBSD architecture")
        self.assertEqual(check["env"]["ARCH"], "${{ matrix.arch }}")
        for arch, code in (("x86_64", 0), ("aarch64", 0), ("riscv64", 1), ("amd64", 1), ("", 1)):
            with self.subTest(arch=arch):
                result = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, "ARCH": arch},
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, code, result)

    def test_freebsd_workflow_rejects_unsupported_architectures_before_the_vm(self):
        workflow = yaml.load((ROOT / ".github/workflows/freebsd.yml").read_text(), Loader=yaml.BaseLoader)
        steps = workflow["jobs"]["freebsd"]["steps"]
        check = next(step for step in steps if step.get("name") == "Validate the architecture")
        self.assertEqual(check["env"]["ARCH"], "${{ matrix.arch }}")
        for arch, code in (("x86_64", 0), ("aarch64", 0), ("riscv64", 1), ("amd64", 1), ("", 1),
                           ("x86_64; id", 1), ("`touch injected`", 1)):
            with self.subTest(arch=arch):
                result = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, "ARCH": arch},
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, code, result)

    def vm_steps(self):
        release = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        for name, job in (("freebsd.yml", DATA["jobs"]["freebsd"]), ("release.yml", release["jobs"]["freebsd"])):
            vm = dict(next(step["with"] for step in job["steps"] if "with" in step and "prepare" in step["with"]))
            vm["run"] = next(step["run"] for step in job["steps"]
                             if step.get("shell") == "freebsd {0}" and ".cargo/env" in step["run"])
            yield name, vm

    def test_both_architectures_install_rust_with_rustup(self):
        # The x86_64 guest compiles both legs; FreeBSD's lang/rust package can be older than
        # the Rust release a caller requires.
        for name, vm in self.vm_steps():
            for arch in ("aarch64", "x86_64"):
                chosen, other = "sh.rustup.rs", "pkg-install -y rust"
                with self.subTest(workflow=name, arch=arch):
                    # Print the commands instead of installing anything.
                    with tempfile.TemporaryDirectory() as etc:
                        script = (vm["prepare"].replace("${{ matrix.arch }}", arch)
                                  .replace("pkg install", "echo pkg-install").replace("pkg update", "echo pkg-update")
                                  .replace("curl -", "echo curl -").replace("| sh -s --", "#")
                                  .replace("/usr/local/etc/pkg/repos", etc))
                        result = subprocess.run(["/bin/sh", "-eu", "-c", script], text=True, capture_output=True, timeout=15)
                        repos = sorted(p.name for p in Path(etc).iterdir())
                    self.assertEqual(result.returncode, 0, result)
                    self.assertIn(chosen, result.stdout, result)
                    self.assertNotIn(other, result.stdout, result)
                    # Neither leg changes the package branch.
                    self.assertEqual(repos, [], result)

    def test_run_step_works_without_a_rustup_environment(self):
        # A guest without $HOME/.cargo/env still reaches the build, so sourcing it must be optional.
        for name, vm in self.vm_steps():
            line = next(line.strip() for line in vm["run"].splitlines()
                        if ".cargo/env" in line and not line.strip().startswith("#"))
            with self.subTest(workflow=name), tempfile.TemporaryDirectory() as home:
                result = subprocess.run(["/bin/sh", "-eu", "-c", line], env={**os.environ, "HOME": home},
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result)


if __name__ == "__main__":
    unittest.main()

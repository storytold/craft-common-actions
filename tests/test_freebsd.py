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
               cross_env=None, root=False, build_extra_args="", test_extra_args="", build_jobs="4", check_only=False):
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
            "aarch64-check-only": str(check_only).lower(),
        })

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
            work = Path(directory)
            tools = work / "tools"
            tools.mkdir()
            if fonts:
                (work / "craft-fonts").mkdir()
            cargo = tools / "cargo"
            cargo.write_text("""#!/bin/sh
set -eu
printf '%s|%s|%s|%s\\n' "$1" "${CRAFT_FONTS_DIR-}" "${CRAFT_FONTS_REQUIRED-}" "$*" >> "$PWD/cargo.log"
python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@" >> "$PWD/args.jsonl"
printf '%s\\n' "${CARGO_BUILD_TARGET-}" >> "$PWD/target.log"
printf '%s\\n' "$CARGO_BUILD_JOBS" >> "$PWD/jobs.log"
if [ "$1" = build ] || [ "$1" = check ]; then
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
printf '%s\\n' "$CARGO_BUILD_JOBS" >> "$PWD/jobs.log"
printf 'package|%s|%s|%s\\n' "${CRAFT_FONTS_DIR-}" "${CRAFT_FONTS_REQUIRED-}" package >> "$PWD/package.log"
case "$PACKAGE_MODE" in
  failed) exit 43 ;;
  absent) exit 0 ;;
esac
mkdir -p dist/release stage/bin
echo fixture > stage/bin/app
target_arch="${TARGET_ARCH:-x86_64}"
tar -czf "dist/release/app-freebsd-$target_arch.tar.gz" stage
if [ "$PACKAGE_MODE" = corrupt ]; then
  echo corrupt > "dist/release/app-freebsd-$target_arch.tar.gz"
elif [ "$PACKAGE_MODE" = second-corrupt ]; then
  echo corrupt > "dist/release/other-freebsd-$target_arch.tar.gz"
elif [ "$PACKAGE_MODE" = multiple ]; then
  cp "dist/release/app-freebsd-$target_arch.tar.gz" "dist/release/other-freebsd-$target_arch.tar.gz"
fi
""")
            env = os.environ.copy()
            for key in ("CRAFT_FONTS_DIR", "CRAFT_FONTS_REQUIRED"):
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
            outcome = dict(jobs=jobs, admin=admin, work=str(work), targets=targets, package_log=package_log, remaining=remaining, code=result.returncode, packaged=(work / "package-ran").exists(),
                           log=log, args=args, injected=(work / "injected").exists(), output=result.stdout + result.stderr)
            return outcome

    def test_build_test_and_package_share_the_requested_compilation_limit(self):
        for jobs in ("1", "4"):
            with self.subTest(jobs=jobs):
                result = self.run_vm(build_jobs=jobs, root=True)
                self.assertEqual(result["code"], 0, result)
                self.assertEqual(result["jobs"], [jobs, jobs, jobs])
                self.assertTrue(result["packaged"])

    def test_extra_args_preserve_quotes_escapes_and_empty_values(self):
        value = '--features "feature one"\n\t-p path\\ with\\ spaces --config \'say "hi"\' ""'
        expected = ["--features", "feature one", "-p", "path with spaces", "--config", 'say "hi"', ""]
        result = self.run_vm(build_extra_args=value, test_extra_args=value, root=True, package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["args"], [
            ["build", "--workspace", "--all-targets", "--locked", *expected],
            ["test", "--workspace", "--locked", *expected],
        ])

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
                    base = (["build", "--workspace", "--all-targets", "--locked"] if index == 0
                            else ["test", "--workspace", "--locked"])
                    self.assertEqual(result["args"][index], [*base, *expected])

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
        expression = expression.replace("&&", "and").replace("||", "or")
        for event in ("pull_request", "pull_request_target", "push", "schedule", "workflow_dispatch"):
            for override in ("", '["aarch64"]', '["x86_64","aarch64"]'):
                with self.subTest(event=event, override=override):
                    result = eval(expression, {"__builtins__": {}}, {
                        "fromJSON": json.loads, "inputs": SimpleNamespace(architectures=override),
                        "github": SimpleNamespace(event_name=event),
                    })
                    expected = json.loads(override) if override else (["x86_64"] if event.startswith("pull_request") else ["x86_64", "aarch64"])
                    self.assertEqual(result, expected)

    def test_packaging_works_for_x86_64(self):
        result = self.run_vm(package="multiple")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["output"].count("stage/bin/app"), 2, result)

    def test_packaging_is_skipped_for_cross_compiled_aarch64(self):
        # package.sh builds for the guest's own architecture, which is always x86_64.
        for name in ("Checkpoint tests and restore the release profile", "Build and validate the FreeBSD package"):
            with self.subTest(step=name):
                step = next(step for step in STEPS if step.get("name") == name)
                self.assertTrue(step["if"].endswith("inputs.run-package-check && matrix.arch != 'aarch64'"), step["if"])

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

    def test_aarch64_check_only_type_checks_every_target_without_building(self):
        result = self.run_vm(arch="aarch64", check_only=True, package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["args"], [["check", "--workspace", "--all-targets", "--locked"]], result)
        self.assertEqual(result["targets"], ["aarch64-unknown-freebsd"], result)
        self.assertIn("tests type-checked, not built or run", result["output"], result)
        # The native leg still builds and runs its tests.
        native = self.run_vm(check_only=True, package_check=False)
        self.assertEqual(native["code"], 0, native)
        self.assertEqual([line.split("|")[0] for line in native["log"]], ["build", "test"], native)
        default = DATA["on"]["workflow_call"]["inputs"]["aarch64-check-only"]["default"]
        self.assertEqual(default, "false")

    def test_x86_64_builds_natively_and_runs_tests(self):
        result = self.run_vm(package_check=False)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual([line.split("|")[0] for line in result["log"]], ["build", "test"], result)
        self.assertEqual(result["targets"], ["", ""], result)

    def test_cross_toolchain_is_only_set_up_for_aarch64(self):
        self.assertEqual(CROSS_STEP["if"], "matrix.arch == 'aarch64'")
        self.assertEqual(CROSS_STEP["shell"], "freebsd {0}")
        script = CROSS_STEP["run"]
        # Full package versions may differ by PORTREVISION; a notice is enough.
        # Upstream Rust versions must still match or the step exits 1.
        self.assertIn('if [ "$host" != "$cross" ]; then', script)
        self.assertIn('if [ "$(pkg_rust_upstream "$host")" != "$(pkg_rust_upstream "$cross")" ]; then', script)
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

    def test_cross_toolchain_compares_upstream_rust_versions(self):
        # Ignore FreeBSD PORTREVISION (_N) and an optional epoch suffix when the
        # Rust release matches. rustc itself rejects an incompatible std (E0514).
        script = CROSS_STEP["run"]
        self.assertIn("E0514", script)
        self.assertIn('tar -xf "$X/cache/rust-$cross.pkg"', script)
        start = script.index("pkg_rust_upstream()")
        end = script.index("pkg $P fetch")
        body = script[start:end]

        def run_guard(host, cross):
            wrapper = f"host={shlex.quote(host)}\ncross={shlex.quote(cross)}\n{body}"
            return subprocess.run(["/bin/sh", "-eu", "-c", wrapper],
                                  text=True, capture_output=True, timeout=10)

        cases = [
            # host, cross, ok, notice
            ("1.98.1", "1.98.1", True, False),
            ("1.98.1_1", "1.98.1", True, True),
            ("1.98.1", "1.98.1_1", True, True),
            ("1.98.1_1", "1.98.1_2", True, True),
            ("1.98.1_1,1", "1.98.1,1", True, True),
            ("1.98.1,1", "1.98.1_1,1", True, True),
            ("1.98.1", "1.99.0", False, True),
            ("1.98.1_1", "1.99.0", False, True),
            ("1.98.1,1", "1.99.0,1", False, True),
        ]
        for host, cross, ok, notice in cases:
            with self.subTest(host=host, cross=cross):
                result = run_guard(host, cross)
                if ok:
                    self.assertEqual(result.returncode, 0, result)
                    self.assertNotIn("error:", result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0, result)
                    self.assertIn("error: lang/rust is", result.stderr)
                combined = result.stdout + result.stderr
                if notice:
                    self.assertIn("::notice::lang/rust is", combined)
                else:
                    self.assertNotIn("::notice::", combined)

        # The helper itself strips a trailing epoch and PORTREVISION and leaves the Rust release.
        # ${1%,*} contains a '}', so take the function through its closing brace line.
        match = re.search(r"pkg_rust_upstream\(\) \{.*?\n\}", script, re.S)
        self.assertIsNotNone(match)
        strip = match.group(0) + '\npkg_rust_upstream "$1"\n'
        expected = {
            "1.98.1": "1.98.1",
            "1.98.1_1": "1.98.1",
            "1.98.1_12": "1.98.1",
            "1.98.1,1": "1.98.1",
            "1.98.1_1,1": "1.98.1",
            "1.99.0_3,2": "1.99.0",
        }
        for version, upstream in expected.items():
            with self.subTest(strip=version):
                result = subprocess.run(["/bin/sh", "-eu", "-c", strip, "pkg_rust_upstream", version],
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(result.stdout.strip(), upstream, result)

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

    def test_aarch64_installs_rust_from_packages_and_x86_64_uses_rustup(self):
        # rustup has no aarch64-unknown-freebsd toolchain: the VM must not ask it for one.
        for name, vm in self.vm_steps():
            for arch, chosen, other in (("aarch64", "pkg-install -y rust", "sh.rustup.rs"),
                                        ("x86_64", "sh.rustup.rs", "pkg-install -y rust")):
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
                    # Only the cross-compiling aarch64 leg pins the quarterly package branch.
                    pinned = arch == "aarch64"
                    self.assertEqual(repos, ["FreeBSD.conf"] if pinned else [], result)

    def test_run_step_works_without_a_rustup_environment(self):
        # The lang/rust package writes no $HOME/.cargo/env, so sourcing it must be optional.
        for name, vm in self.vm_steps():
            line = next(line.strip() for line in vm["run"].splitlines()
                        if ".cargo/env" in line and not line.strip().startswith("#"))
            with self.subTest(workflow=name), tempfile.TemporaryDirectory() as home:
                result = subprocess.run(["/bin/sh", "-eu", "-c", line], env={**os.environ, "HOME": home},
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result)


if __name__ == "__main__":
    unittest.main()

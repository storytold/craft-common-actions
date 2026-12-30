"""Exercise the archive-build-env input: NAME=value pairs reach the instrumented build only."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
DATA = yaml.load((ROOT / ".github/workflows/sonarcloud.yml").read_text(), Loader=yaml.BaseLoader)
# Names the tests set through archive-build-env or read back in the fake cargo. The parent
# environment must not supply them, or the outcome depends on the machine running the tests.
OBSERVED = ("VECTORCRAFT_EMBED_FONTS", "EMBED", "features", "pair", "archive_pairs", "archive_line")
FAKE_CARGO = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CARGO_ARGS"
if [ "$1" = metadata ]; then echo '{"target_directory":"/nonexistent/target"}'; exit 0; fi
if [ "$1" = llvm-cov ] && [ "$2" = show-env ]; then exit 0; fi
if [ "$1" = nextest ] && [ "$2" = list ]; then echo '{"rust-build-meta":{"build-script-out-dirs":{}}}'; exit 0; fi
printf '%s %s %s %s %s %s\\n' "${VECTORCRAFT_EMBED_FONTS-unset}" "${EMBED-unset}" "${features-unset}" "${pair-unset}" "${archive_pairs-unset}" "${archive_line-unset}" >> "$CARGO_CALLS"
exit 0
"""


def _step(job, name):
    return next(s for s in job["steps"] if s.get("name") == name)


def _run_build_step(step, value, features=""):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        cargo = bin_dir / "cargo"
        cargo.write_text(FAKE_CARGO)
        cargo.chmod(0o755)
        calls = root / "calls"
        args = root / "args"
        env = {key: val for key, val in os.environ.items() if key not in OBSERVED}
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=root,
            env={**env, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CARGO_CALLS": str(calls),
                 "CARGO_ARGS": str(args), "GITHUB_OUTPUT": str(root / "output"),
                 "SQLX_OFFLINE_INPUT": "false", "CARGO_FEATURES": features,
                 "RUST_TEST_THREADS_INPUT": "", "COVERAGE_IGNORE": "", "CARGO_BUILD_JOBS": "2",
                 "ARCHIVE_BUILD_ENV": value, "RUNNER_TEMP": str(root)},
            capture_output=True,
            text=True,
        )
        seen = calls.read_text().splitlines() if calls.exists() else []
        argv = args.read_text().splitlines() if args.exists() else []
        return result, seen, argv


class SonarCloudArchiveEnvTests(unittest.TestCase):
    def setUp(self):
        self.build_step = _step(DATA["jobs"]["build"], "Build instrumented test archive")
        self.single_step = _step(DATA["jobs"]["sonarcloud"], "Generate Rust coverage")

    def test_input_is_an_optional_string_defaulting_to_empty(self):
        definition = DATA["on"]["workflow_call"]["inputs"]["archive-build-env"]
        self.assertEqual(definition["type"], "string")
        self.assertEqual(definition["required"], "false")
        self.assertEqual(definition["default"], "")

    def test_both_compile_steps_receive_it_and_shard_test_runs_do_not(self):
        self.assertEqual(self.build_step["env"]["ARCHIVE_BUILD_ENV"], "${{ inputs.archive-build-env }}")
        self.assertEqual(self.single_step["env"]["ARCHIVE_BUILD_ENV"], "${{ inputs.archive-build-env }}")
        coverage = DATA["jobs"]["coverage"]
        self.assertNotIn("ARCHIVE_BUILD_ENV", str(coverage))
        self.assertNotIn("ARCHIVE_BUILD_ENV", str(DATA["jobs"]["plan"]))

    def test_valid_pairs_are_exported_and_split_on_the_first_equals(self):
        for step in (self.build_step, self.single_step):
            with self.subTest(step=step["name"]):
                result, seen, _ = _run_build_step(step, "VECTORCRAFT_EMBED_FONTS=1\n\n   \nEMBED=a=b\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(seen)
                for line in seen:
                    self.assertTrue(line.startswith("1 a=b "), line)

    def test_pairs_named_like_the_script_working_variables_keep_their_values(self):
        # Regression: the parser used to assign `features` and `pair` itself, which overwrote an
        # accepted `features=enabled` or `pair=enabled` in both compile steps.
        value = "features=enabled\npair=enabled\narchive_pairs=enabled\narchive_line=enabled\nEMBED=last\n"
        for step in (self.build_step, self.single_step):
            with self.subTest(step=step["name"]):
                result, seen, argv = _run_build_step(step, value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(seen)
                for line in seen:
                    self.assertTrue(line.endswith(" enabled enabled enabled enabled"), line)

    def test_cargo_features_still_reach_the_compile_command_alongside_pairs(self):
        for step in (self.build_step, self.single_step):
            with self.subTest(step=step["name"]):
                result, _, argv = _run_build_step(step, "features=enabled", features="alpha,beta")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(any("--features alpha,beta" in line for line in argv), argv)

    def test_malformed_line_fails_before_cargo_runs(self):
        for value in ["NO_EQUALS_SIGN", "1BAD=2", "BAD-NAME=2", "=value"]:
            for step in (self.build_step, self.single_step):
                with self.subTest(step=step["name"], value=value):
                    result, seen, argv = _run_build_step(step, value)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("::error::archive-build-env lines must be NAME=value", result.stdout)
                    self.assertEqual(seen, [])
                    self.assertEqual(argv, [])

    def test_reserved_prefix_names_are_rejected_before_cargo_runs(self):
        for value in ["__craft_archive_pairs=x", "__craft_archive_line=x", "__craft_archive_anything=x",
                      "GITHUB_OUTPUT=/tmp/x", "RUNNER_TEMP=/tmp/x", "PATH=/tmp", "nextest_config=/tmp/x",
                      "test_status=0", "SAMPLED_RUST_TESTS=true", "CARGO_BUILD_JOBS=64", "SQLX_OFFLINE=false", "RANDOM=1", "BASHOPTS=x"]:
            for step in (self.build_step, self.single_step):
                with self.subTest(step=step["name"], value=value):
                    result, seen, argv = _run_build_step(step, value)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("is reserved for the workflow's own bookkeeping", result.stdout)
                    self.assertEqual(seen, [])
                    self.assertEqual(argv, [])

    def test_names_the_workflow_sets_itself_are_rejected(self):
        # A name the workflow sets (in its env block or with a later export in the step) would be
        # silently overwritten or would override the workflow's own setting, so each is refused.
        import re
        for step in (self.build_step, self.single_step):
            names = set(DATA["env"]) | set(re.findall(r"^\s*export ([A-Za-z_][A-Za-z0-9_]*)=", step["run"], re.M))
            if step is self.single_step:
                self.assertIn("PROPTEST_RNG_SEED", names)
            for name in sorted(names):
                with self.subTest(step=step["name"], name=name):
                    result, seen, argv = _run_build_step(step, f"{name}=x")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("is reserved for the workflow's own bookkeeping", result.stdout)
                    self.assertEqual(argv, [])

    def test_empty_input_changes_nothing(self):
        result, seen, _ = _run_build_step(self.build_step, "")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(seen and all(line == "unset unset unset unset unset unset" for line in seen), seen)


if __name__ == "__main__":
    unittest.main()

"""Exercise the archive-build-env input: NAME=value pairs reach the instrumented build only."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
DATA = yaml.load((ROOT / ".github/workflows/sonarcloud.yml").read_text(), Loader=yaml.BaseLoader)
FAKE_CARGO = """#!/usr/bin/env bash
if [ "$1" = metadata ]; then echo '{"target_directory":"/nonexistent/target"}'; exit 0; fi
if [ "$1" = llvm-cov ] && [ "$2" = show-env ]; then exit 0; fi
printf '%s %s\\n' "${VECTORCRAFT_EMBED_FONTS-unset}" "${EMBED-unset}" >> "$CARGO_CALLS"
exit 0
"""


def _step(job, name):
    return next(s for s in job["steps"] if s.get("name") == name)


def _run_build_step(step, value):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        cargo = bin_dir / "cargo"
        cargo.write_text(FAKE_CARGO)
        cargo.chmod(0o755)
        calls = root / "calls"
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=root,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CARGO_CALLS": str(calls),
                 "GITHUB_OUTPUT": str(root / "output"), "SQLX_OFFLINE_INPUT": "false",
                 "CARGO_FEATURES": "", "RUST_TEST_THREADS_INPUT": "", "COVERAGE_IGNORE": "",
                 "CARGO_BUILD_JOBS": "2", "ARCHIVE_BUILD_ENV": value},
            capture_output=True,
            text=True,
        )
        seen = calls.read_text().splitlines() if calls.exists() else []
        return result, seen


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
                result, seen = _run_build_step(step, "VECTORCRAFT_EMBED_FONTS=1\n\n   \nEMBED=a=b\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(seen)
                self.assertEqual(set(seen), {"1 a=b"})

    def test_malformed_line_fails_before_cargo_runs(self):
        for value in ["NO_EQUALS_SIGN", "1BAD=2", "BAD-NAME=2", "=value"]:
            for step in (self.build_step, self.single_step):
                with self.subTest(step=step["name"], value=value):
                    result, seen = _run_build_step(step, value)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("::error::archive-build-env lines must be NAME=value", result.stdout)
                    self.assertEqual(seen, [])

    def test_empty_input_changes_nothing(self):
        result, seen = _run_build_step(self.build_step, "")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen, ["unset unset"])


if __name__ == "__main__":
    unittest.main()

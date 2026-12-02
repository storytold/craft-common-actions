"""Unit tests for scripts/audit_cargo_fingerprints.py."""

import contextlib
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "audit_cargo_fingerprints", ROOT / "scripts/audit_cargo_fingerprints.py"
)
audit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit)


SAMPLE_LOG = """\
Compiling foo v0.1.0
\x1b[36mINFO\x1b[0m cargo::compiler::fingerprint: fingerprint error for app-text v0.1.0/BuildScript (build-script-build): current filesystem status shows we need to re-execute
    err: env var `CRAFT_FONTS_DIR` changed
INFO cargo::compiler::fingerprint: fingerprint error for app-ui v0.1.0/Check { test: false }: two configurations differ
INFO cargo::compiler::fingerprint: fingerprint error for app-core v0.1.0/Check { test: false }: stale: changed "crates/core/src/lib.rs"
INFO cargo::compiler::fingerprint: fingerprint error for app-bin v0.1.0/Check { test: false }: unit dependency `app-core` changed
INFO cargo::compiler::fingerprint: fingerprint error for app-cli v0.1.0/Check { test: false }: failed to read fingerprint file
"""


class ParseFingerprintLogTests(unittest.TestCase):
    def test_classifies_root_causes_and_cascaded_deps(self):
        summary = audit.parse_fingerprint_log(SAMPLE_LOG)
        self.assertEqual(summary["total_dirty_units"], 5)
        self.assertEqual(summary["root_cause_count"], 4)
        self.assertEqual(summary["cascaded_dep_rebuilds"], 1)
        self.assertEqual(
            summary["by_category"],
            {
                "env_changed": 1,
                "mtime_changed": 1,
                "config_changed": 1,
                "missing_fingerprint": 1,
                "dep_changed": 1,
            },
        )
        categories = [item["category"] for item in summary["root_causes"]]
        self.assertEqual(
            categories,
            ["env_changed", "config_changed", "mtime_changed", "missing_fingerprint"],
        )

    def test_build_script_and_empty_logs(self):
        empty = audit.parse_fingerprint_log("\n   \nCompiling ok v0.1.0\n")
        self.assertEqual(empty["total_dirty_units"], 0)
        self.assertEqual(empty["root_cause_count"], 0)
        self.assertEqual(empty["by_category"], {})

        bs = audit.parse_fingerprint_log(
            "INFO cargo::compiler::fingerprint: dirty: fonts v0.1.0: rerun-if-changed triggered"
        )
        self.assertEqual(bs["by_category"], {"build_script": 1})


class CliTests(unittest.TestCase):
    def test_json_output_and_fail_on_root_causes(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = pathlib.Path(tmp) / "fp.log"
            log_path.write_text(SAMPLE_LOG, encoding="utf-8")

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = audit.main([str(log_path), "--json", "--fail-on-root-causes", "4"])
            self.assertEqual(rc, 2)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["root_cause_count"], 4)

            stdout2 = io.StringIO()
            with contextlib.redirect_stdout(stdout2):
                rc2 = audit.main([str(log_path), "--top", "2", "--fail-on-root-causes", "5"])
            self.assertEqual(rc2, 0)
            self.assertIn("Top 2 root-cause invalidations:", stdout2.getvalue())

    def test_missing_file_returns_one(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = audit.main(["does-not-exist-12345.log"])
        self.assertEqual(rc, 1)
        self.assertIn("log file not found", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

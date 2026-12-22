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
    def test_warning_worktree_dirty_is_not_a_fingerprint_event(self):
        summary = audit.parse_fingerprint_log("warning: worktree dirty: true\n")
        self.assertEqual(summary["total_dirty_units"], 0)
        self.assertEqual(summary["root_cause_count"], 0)
        self.assertEqual(summary["by_category"], {})

    def test_warning_after_event_does_not_contaminate_reason(self):
        summary = audit.parse_fingerprint_log(
            "INFO cargo::core::compiler::fingerprint: fingerprint error for app v1/Check { test: false }: EnvVarChanged: FOO\n"
            "warning: worktree dirty: true\n"
        )
        self.assertEqual(summary["total_dirty_units"], 1)
        self.assertEqual(summary["root_causes"][0]["reason"], "EnvVarChanged: FOO")

    def test_fingerprint_dirty_header_and_two_line_producer_record(self):
        log = """\
INFO cargo::core::compiler::fingerprint: fingerprint dirty for app v1.0.0 (Check { test: false })
INFO cargo::core::compiler::fingerprint:     dirty: EnvVarsChanged: FOO
"""
        summary = audit.parse_fingerprint_log(log)
        self.assertEqual(summary["total_dirty_units"], 1)
        self.assertEqual(summary["by_category"], {"env_changed": 1})
        self.assertEqual(
            summary["root_causes"][0]["unit"],
            "app v1.0.0 (Check { test: false })",
        )

    def test_combines_header_detail_and_handles_requested_edge_cases(self):
        log = """\
INFO cargo::core::compiler::fingerprint: fingerprint error for app v1/Check { test: false }: EnvVarChanged: FOO
INFO cargo::core::compiler::fingerprint: fingerprint error for app v1/Check { test: true }: EnvVarsChanged: BAR
INFO cargo::core::compiler::fingerprint: fingerprint error for app v1/Check { test: maybe }: failed to read dependency /tmp/dependency missing
WARNING unrelated worktree dirty
"""
        summary = audit.parse_fingerprint_log(log)
        self.assertEqual(summary["total_dirty_units"], 3)
        self.assertEqual(summary["by_category"], {"env_changed": 2, "missing_fingerprint": 1})
        self.assertEqual(summary["root_causes"][0]["unit"], "app v1/Check { test: false }")
        self.assertEqual(summary["root_causes"][0]["reason"], "EnvVarChanged: FOO")

    def test_failed_to_read_dependency_path_is_not_dependency_cascade(self):
        self.assertEqual(
            audit.classify_reason("failed to read /tmp/dependency file"),
            "missing_fingerprint",
        )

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
        # Ensure colons inside '{ test: false }' do not truncate the unit name.
        self.assertEqual(
            summary["root_causes"][1],
            {
                "unit": "app-ui v0.1.0/Check { test: false }",
                "category": "config_changed",
                "reason": "two configurations differ",
            },
        )
        self.assertEqual(
            summary["root_causes"][0]["unit"],
            "app-text v0.1.0/BuildScript (build-script-build)",
        )
        self.assertIn("env var `CRAFT_FONTS_DIR` changed", summary["root_causes"][0]["reason"])

    def test_pairs_two_line_cargo_unit_and_reason_records(self):
        two_line_log = """\
INFO cargo::core::compiler::fingerprint: fingerprint error for app-render v0.1.0/Lib { test: false }
INFO cargo::core::compiler::fingerprint:     dirty: stale: changed "crates/render/src/lib.rs"
INFO cargo::core::compiler::fingerprint: fingerprint error for app-ui v0.1.0/Test { panic: "unwind" }
INFO cargo::core::compiler::fingerprint:     dirty: unit dependency `app-render` changed
"""
        summary = audit.parse_fingerprint_log(two_line_log)
        self.assertEqual(summary["total_dirty_units"], 2)
        self.assertEqual(summary["root_cause_count"], 1)
        self.assertEqual(summary["cascaded_dep_rebuilds"], 1)
        self.assertEqual(
            summary["root_causes"],
            [
                {
                    "unit": "app-render v0.1.0/Lib { test: false }",
                    "category": "mtime_changed",
                    "reason": 'stale: changed "crates/render/src/lib.rs"',
                }
            ],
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

    def test_classifies_cargo_debug_variants(self):
        cases = [
            (
                'FsStatusOutdated(StaleItem(ChangedEnv { var: "FOO", previous: Some("a"), current: Some("b") }))',
                "env_changed",
            ),
            ('RerunIfChangedOutputPathsChanged { old: ["a"], new: ["b"] }', "build_script"),
            ('RerunIfChangedOutputFileChanged { path: "build.rs" }', "build_script"),
            (
                'UnitDependencyInfoChanged { old_name: "core", old_fingerprint: 1, new_name: "core", new_fingerprint: 2 }',
                "dep_changed",
            ),
            ('UnitDependencyNameChanged { old_name: "a", new_name: "b" }', "dep_changed"),
            ("ConfigSettingsChanged", "config_changed"),
            ("TargetConfigurationChanged", "config_changed"),
        ]
        for reason, expected in cases:
            with self.subTest(reason=reason):
                self.assertEqual(audit.classify_reason(reason), expected)

        log = (
            'INFO cargo::core::compiler::fingerprint: fingerprint dirty for app v0.1.0 (Lib)\n'
            'INFO cargo::core::compiler::fingerprint:     dirty: UnitDependencyInfoChanged { old_name: "core", old_fingerprint: 1, new_name: "core", new_fingerprint: 2 }\n'
        )
        summary = audit.parse_fingerprint_log(log)
        self.assertEqual(summary["total_dirty_units"], 1)
        self.assertEqual(summary["root_cause_count"], 0)
        self.assertEqual(summary["cascaded_dep_rebuilds"], 1)
        self.assertEqual(summary["by_category"], {"dep_changed": 1})

    def test_real_cargo_1_99_1_log_ignores_interleaved_build_output(self):
        # Sanitized output from real `cargo 1.99.1 (5f94df478 2026-08-27)` with
        # `CARGO_LOG=cargo::compiler::fingerprint=info` and an intentional unused-variable warning.
        real_log = """\
   0.026164900s  INFO prepare_target{force=false package_id=fp-probe v0.1.0 (/workspace/probe) target="fp_probe"}: cargo::compiler::fingerprint: fingerprint dirty for fp-probe v0.1.0 (/workspace/probe)/Check { test: false }/TargetInner { name_inferred: true, ..: lib_target("fp_probe", ["lib"], "/workspace/probe/src/lib.rs", Edition2021) }
   0.028659700s  INFO prepare_target{force=false package_id=fp-probe v0.1.0 (/workspace/probe) target="fp_probe"}: cargo::compiler::fingerprint:     dirty: UnitDependencyInfoChanged { unit: UnitIndex(2) }
   0.032107200s  INFO prepare_target{force=false package_id=fp-probe v0.1.0 (/workspace/probe) target="build-script-build"}: cargo::compiler::fingerprint: fingerprint dirty for fp-probe v0.1.0 (/workspace/probe)/RunCustomBuild/TargetInner { ..: custom_build_target("build-script-build", "/workspace/probe/build.rs", Edition2021) }
   0.032142800s  INFO prepare_target{force=false package_id=fp-probe v0.1.0 (/workspace/probe) target="build-script-build"}: cargo::compiler::fingerprint:     dirty: EnvVarChanged { name: "PROBE_ENV", old_value: Some("changed3"), new_value: Some("changed4") }
   Compiling fp-probe v0.1.0 (/workspace/probe)
warning: unused variable: `unused_val`
 --> src/lib.rs:2:9
  |
2 |     let unused_val = 42;
  |         ^^^^^^^^^^ help: if this is intentional, prefix it with an underscore: `_unused_val`
  |
  = note: `#[warn(unused_variables)]` (part of `#[warn(unused)]`) on by default

warning: `fp-probe` (lib) generated 1 warning (run `cargo fix --lib -p fp-probe` to apply 1 suggestion)
    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.22s
"""
        summary = audit.parse_fingerprint_log(real_log)
        self.assertEqual(summary["total_dirty_units"], 2)
        self.assertEqual(summary["root_cause_count"], 1)
        self.assertEqual(summary["cascaded_dep_rebuilds"], 1)
        self.assertEqual(summary["by_category"], {"dep_changed": 1, "env_changed": 1})
        root = summary["root_causes"][0]
        self.assertEqual(root["category"], "env_changed")
        self.assertEqual(
            root["reason"],
            'EnvVarChanged { name: "PROBE_ENV", old_value: Some("changed3"), new_value: Some("changed4") }',
        )
        self.assertNotIn("Compiling", root["reason"])
        self.assertNotIn("src/lib.rs", root["reason"])
        self.assertNotIn("note:", root["reason"])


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

"""Exercise the installed CLI contract with authored local packages and fixtures."""

import hashlib
import io
import json
import os
import platform
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as xml
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from scripts.craft_regression import libtest, macos, manifest, release, runner, summary


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "craft-regression.py"
SYSTEM = {"Darwin": "macos", "Linux": "linux", "Windows": "windows", "FreeBSD": "freebsd"}

# A miniature document reader. The two package variants contain different implementations
# of the same visible behavior, so the regression test can distinguish bad and corrected bytes.
ADAPTER = """
import json
import os
import sys
from pathlib import Path

fixture = Path(sys.argv[1]).read_text()
package = json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv) > 2 else {}
rendered = fixture.strip() if package.get("trim", True) else fixture
result = {"version": 1, "status": "passed"}
if rendered != "document body":
    result = {"version": 1, "status": "failed", "message": "open: unexpected document text"}
if "checks" in package:
    result["checks"] = package["checks"]
if "metric" in package:
    result["measurements"] = {"open": {"unit": "ms", "samples": package["metric"]}}
    result["environment"] = {"renderer": package.get("renderer", "cpu")}
if package.get("mutate"):
    Path(sys.argv[2]).write_text("{}")
Path(os.environ["CRAFT_REGRESSION_RESULT"]).write_text(json.dumps(result))
"""

INTERRUPTIBLE_ADAPTER = """
import os
import signal
import sys
import time
from pathlib import Path

evidence = Path(os.environ["CRAFT_REGRESSION_EVIDENCE"])

def cleanup(*_):
    (evidence / "cleaned").touch()
    Path(os.environ["CRAFT_REGRESSION_RESULT"]).write_text('{"version":1,"status":"passed"}')
    sys.exit(0)

signal.signal(signal.SIGTERM, cleanup)
(evidence / "ready").touch()
time.sleep(20)
"""


def inventory(path):
    return {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


class RegressionCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "fixture", "--allow-empty")
        self.revision = self.git("rev-parse", "HEAD").strip()
        self.manifest = self.repo / "catalog.json"
        self.fixture = self.repo / "document.txt"
        self.fixture.write_text(" document body \n", encoding="utf-8")
        (self.repo / "probe.py").write_text(ADAPTER, encoding="utf-8")
        self.artifacts = self.root / "stage"
        self.artifacts.mkdir()
        self.candidate = self.artifacts / "candidate.json"
        self.package = self.artifacts / "candidate.package"
        target = self.host_target()
        quick = {
            "profiles": ["quick"], "targets": ["native"], "covers": [
                {"interaction": "open", "entry_point": "cli"}],
            "timeout_seconds": 5, "fixtures": ["document"],
            "command": ["{python}", "probe.py", "{fixture:document}"],
            "paths": ["src/*"],
        }
        release = dict(quick, profiles=["release"], artifacts=["portable"],
                       covers=[{"interaction": "open", "entry_point": "desktop"}],
                       command=quick["command"] + ["{artifact:portable}"])
        self.definition = {
            "version": 1, "app": "fixture-app", "targets": {"native": target},
            "interactions": {"open": {"cli": ["native"], "desktop": ["native"]}},
            "fixtures": {"document": inventory(self.fixture)},
            "scenarios": {"open-cli": quick, "open-portable": release},
        }
        self.save_manifest()
        self.stage(trim=True)

    @staticmethod
    def host_target():
        arch = platform.machine().lower()
        return {"host_os": SYSTEM[platform.system()],
                "host_arch": {"aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}.get(arch, arch)}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, text=True,
                              capture_output=True).stdout

    def save_manifest(self):
        self.manifest.write_text(json.dumps(self.definition), encoding="utf-8")

    def stage(self, **package):
        self.package.write_text(json.dumps(package), encoding="utf-8")
        self.candidate.write_text(json.dumps({
            "version": 1, "app": "fixture-app", "revision": self.revision,
            "artifacts": {"portable": inventory(self.package)},
        }), encoding="utf-8")

    def cli(self, action, *args, exit_code=0, timeout=20):
        env = dict(os.environ)
        env.pop("GITHUB_STEP_SUMMARY", None)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), action, "--manifest", str(self.manifest), *map(str, args)],
            cwd=self.repo, env=env, capture_output=True, text=True, timeout=timeout,
        )
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return result

    def report(self, output, *, profile="release", exit_code=0, extra=()):
        arguments = ["--profile", profile, "--target", "native", "--output", self.root / output]
        if profile == "release":
            arguments.extend(("--candidate", self.candidate, "--artifacts-dir", self.artifacts))
        self.cli("run", *arguments, *extra, exit_code=exit_code)
        path = self.root / output / "report.json"
        return json.loads(path.read_bytes()), path

    def decision(self, *reports, allowed, baselines=()):
        arguments = ["--candidate", self.candidate, "--artifacts-dir", self.artifacts]
        for report in reports:
            arguments.extend(("--report", report))
        for baseline in baselines:
            arguments.extend(("--baseline", baseline))
        reply = self.cli("verify-release", *arguments, exit_code=int(not allowed))
        decision = json.loads(reply.stdout)
        self.assertIs(decision["allowed"], allowed)
        return decision

    def test_known_bad_and_corrected_packages_use_the_same_scenario(self):
        self.stage(trim=False)
        bad, bad_path = self.report("bad", exit_code=1)
        self.assertEqual(bad["results"]["open-portable"]["message"], "open: unexpected document text")
        self.assertTrue(self.decision(bad_path, allowed=False)["reasons"])
        self.assertEqual(xml.parse(bad_path.with_name("junit.xml")).getroot().get("failures"), "1")

        self.stage(trim=True)
        good, good_path = self.report("good")
        self.assertEqual(
            good["results"]["open-portable"]["scenario_digest"],
            bad["results"]["open-portable"]["scenario_digest"],
        )
        self.assertEqual(self.decision(good_path, allowed=True)["accepted"], 1)
        self.assertIn("stale report", "\n".join(self.decision(bad_path, allowed=False)["reasons"]))
        bad_ref = self.cli("verify-release", "--candidate", self.candidate, "--artifacts-dir", self.artifacts,
                           "--report", good_path, "--expected-revision", "a" * 40, exit_code=2)
        self.assertIn("authorized source revision", bad_ref.stderr)

    @unittest.skipUnless(platform.system() == "Darwin", "requires macOS disk-image tools")
    def test_macos_adapter_checks_bundle_revision_and_ejects_the_image(self):
        contents = self.root / "image" / "Fixture.app" / "Contents"
        contents.mkdir(parents=True)
        (contents / "document.txt").write_text("document body", encoding="utf-8")
        (self.repo / "probe.py").write_text("""
import json
import os
from pathlib import Path

bundle = Path(os.environ["CRAFT_REGRESSION_BUNDLE"])
fixture = Path(os.environ["CRAFT_REGRESSION_FIXTURE"])
assert (bundle / "Contents/document.txt").read_text() == fixture.read_text().strip()
(Path(os.environ["CRAFT_REGRESSION_EVIDENCE"]) / "mount.txt").write_text(str(bundle.parent))
Path(os.environ["CRAFT_REGRESSION_RESULT"]).write_text(json.dumps({"version": 1, "status": "passed"}))
""", encoding="utf-8")
        release = self.definition["scenarios"]["open-portable"]
        release.update(timeout_seconds=75, command=[
            "{python}", "-B", "-m", "craft_regression.macos", "{artifact:portable}", "{work}",
            "{fixture:document}", "Fixture.app", "BuildCommit", "{revision}", "{python}", "probe.py",
        ])
        self.save_manifest()

        for label, build_commit in (("wrong", "0" * 40), ("correct", self.revision)):
            with self.subTest(label=label):
                (contents / "Info.plist").write_bytes(plistlib.dumps({"BuildCommit": build_commit}))
                image = self.artifacts / f"{label}.dmg"
                subprocess.run(["/usr/bin/hdiutil", "create", "-quiet", "-fs", "HFS+", "-format", "UDZO",
                                "-srcfolder", contents.parents[1], image], check=True, timeout=30)
                output = self.root / f"macos-{label}"
                passed = build_commit == self.revision
                self.cli("check-release", "--target", "native", "--artifacts-dir", self.artifacts,
                         "--artifact", "portable", image.name, "--output", output, exit_code=int(not passed), timeout=100)
                result = json.loads((output / "report.json").read_bytes())["results"]["open-portable"]
                mount = output / "scenarios/open-portable/mount.txt"
                if passed:
                    self.assertEqual(result["status"], "passed")
                    self.assertFalse(Path(mount.read_text(encoding="utf-8")).exists())
                else:
                    self.assertIn("bundle build commit differs", result["message"])
                    self.assertFalse(mount.exists(), "the probe ran against a package from the wrong commit")

    def test_failed_junit_write_does_not_publish_release_evidence(self):
        catalog = manifest.load_manifest(self.manifest)
        candidate = manifest.load_candidate(self.candidate, catalog.app)
        output = self.root / "interrupted"

        def fail_after_partial_write(path, report):
            self.assertEqual(report["results"]["open-portable"]["status"], "passed")
            path.write_text("<testsuite>", encoding="utf-8")
            raise OSError("could not finish writing JUnit")

        with mock.patch.object(runner, "write_junit", side_effect=fail_after_partial_write):
            with self.assertRaisesRegex(OSError, "could not finish writing JUnit"):
                runner.run(catalog, self.repo.resolve(), output, "release", "native",
                           catalog.plan("release", "native"), candidate=candidate,
                           artifact_root=self.artifacts.resolve())

        self.assertTrue((output / "scenarios/open-portable/adapter.json").is_file())
        self.assertEqual([path.name for path in output.iterdir()], ["scenarios"])
        blocked = self.decision(output / "report.json", allowed=False)
        self.assertEqual(blocked["accepted"], 0)
        self.assertEqual(blocked["required_cases"][0]["status"], "missing")

    def test_fails_closed_with_missing_skipped_or_duplicate_evidence(self):
        missing = self.decision(allowed=False)
        self.assertIn("missing required evidence", missing["reasons"][0])
        self.assertEqual(missing["required_cases"], [
            {"scenario": "open-portable", "target": "native", "status": "missing", "reports": []}
        ])
        _, passing = self.report("good")
        accepted = self.decision(passing, allowed=True)["required_cases"][0]
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(accepted["reports"], [{"path": str(passing), "sha256": inventory(passing)["sha256"]}])
        decision = self.decision(passing, passing, allowed=False)
        self.assertIn("duplicate evidence", decision["reasons"][0])
        self.assertEqual(decision["accepted"], 0)
        self.assertEqual(decision["required_cases"][0]["status"], "duplicate")
        self.assertEqual(len(decision["required_cases"][0]["reports"]), 2)

        probe = self.repo / "probe.py"
        probe.write_text(ADAPTER.replace('"status": "passed"', '"status": "skipped", "message": "no display"'),
                         encoding="utf-8")
        report, skipped = self.report("skipped", exit_code=1)
        self.assertEqual(report["results"]["open-portable"]["status"], "skipped")
        rejected = self.decision(skipped, allowed=False)["required_cases"][0]
        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("no display", rejected["reason"])

    def test_verifier_can_reuse_passing_cases_and_verify_only_the_retried_case(self):
        portable = self.definition["scenarios"]["open-portable"]
        portable["adapter_files"] = ["probe.py"]
        self.definition["scenarios"]["retry-portable"] = dict(portable, command=portable["command"] + ["retry"])
        self.save_manifest()
        probe = self.repo / "probe.py"
        record = 'Path(os.environ["CRAFT_REGRESSION_RESULT"])'
        probe.write_text(ADAPTER.replace(record, '''if sys.argv[-1] == "retry" and Path("unavailable").exists():
    result = {"version": 1, "status": "skipped", "message": "fixture temporarily unavailable"}
''' + record), encoding="utf-8")
        unavailable = self.repo / "unavailable"
        unavailable.touch()
        report, initial = self.report("initial", exit_code=1)
        self.assertEqual(report["results"]["open-portable"]["status"], "passed")
        self.assertEqual(report["results"]["retry-portable"]["status"], "skipped")
        unavailable.unlink()
        _, retried = self.report("targeted-retry", extra=("--scenario", "retry-portable"))

        staged = ("--candidate", self.candidate, "--artifacts-dir", self.artifacts)
        original_pass = ("--report-case", initial, "open-portable")
        retry_report = ("--report", retried)
        decision = json.loads(self.cli("verify-release", *staged, *original_pass, *retry_report).stdout)
        self.assertIs(decision["allowed"], True)
        self.assertEqual(decision["accepted"], 2)
        self.assertEqual(decision["timing"]["timed_reports"], 2)
        self.assertIn("duplicate evidence", "\n".join(self.decision(initial, retried, allowed=False)["reasons"]))

        downloaded = self.root / "downloaded"
        for name, report_path in (("full-run", initial), ("retry", retried)):
            directory = downloaded / name
            directory.mkdir(parents=True)
            shutil.copy2(report_path, directory / "report.json")
        selection = self.root / "selection.json"
        selection.write_text(json.dumps({"full-run/report.json": ["open-portable"]}), encoding="utf-8")
        restored = self.cli("verify-release", *staged, "--reports-dir", downloaded, "--report-selection", selection)
        decision = json.loads(restored.stdout)
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["accepted"], 2)
        selection.write_text(json.dumps({"missing/report.json": ["open-portable"]}), encoding="utf-8")
        invalid = self.cli("verify-release", *staged, "--reports-dir", downloaded, "--report-selection", selection,
                           exit_code=2)
        self.assertIn("selected report does not exist", invalid.stderr)

        duplicate = json.loads(self.cli("verify-release", *staged, *original_pass, *original_pass, *retry_report,
                                        exit_code=1).stdout)
        self.assertIn("duplicate evidence for open-portable/native", "\n".join(duplicate["reasons"]))
        missing = json.loads(self.cli("verify-release", *staged, "--report-case", retried, "open-portable",
                                      *retry_report, exit_code=1).stdout)
        self.assertIn("selected scenario open-portable/native is missing from the report",
                      "\n".join(missing["reasons"]))

    def test_exact_artifact_bytes_are_checked_during_run_and_promotion(self):
        _, passing = self.report("verified")
        self.package.write_text('{"changed": true}', encoding="utf-8")
        changed = self.decision(passing, allowed=False)
        self.assertIn("SHA-256 mismatch", changed["reasons"][0])
        self.assertEqual(changed["accepted"], 0)
        self.assertIn("unverified staged artifacts: portable", changed["required_cases"][0]["reason"])
        self.stage(trim=True, mutate=True)
        report, _ = self.report("mutates", exit_code=1)
        self.assertIn("artifact portable SHA-256 mismatch", report["results"]["open-portable"]["message"])

    def test_inventory_of_staged_files_can_drive_a_release_run(self):
        stage = ("--artifacts-dir", self.artifacts)
        entry = ("--artifact", "portable", self.package.name)
        expected = json.loads(self.candidate.read_text())
        generated = self.cli("inventory", *stage, *entry)
        self.assertEqual(json.loads(generated.stdout), expected)
        self.candidate.write_text(generated.stdout, encoding="utf-8")
        _, report = self.report("from-generated-inventory")
        self.assertEqual(self.decision(report, allowed=True)["accepted"], 1)

        unsafe = self.cli("inventory", *stage, "--artifact", "portable", "../repo/document.txt", exit_code=2)
        self.assertIn("must be a portable relative path", unsafe.stderr)
        duplicate = self.cli("inventory", *stage, *entry, *entry, exit_code=2)
        self.assertIn("duplicate artifact ID portable", duplicate.stderr)

    def test_hash_rejects_a_file_replaced_during_the_read(self):
        expected = self.package.read_bytes()
        replacement = self.package.with_name("replacement.package")
        replacement.write_bytes(b"x" * len(expected))
        source = hashlib.sha256()
        digest = mock.Mock(wraps=source)

        def replace_after_read(block):
            source.update(block)
            replacement.replace(self.package)

        digest.update.side_effect = replace_after_read
        with mock.patch.object(manifest.hashlib, "sha256", return_value=digest):
            with self.assertRaisesRegex(manifest.Invalid, "file changed while calculating SHA-256"):
                manifest.digest_file(self.package)
        self.assertEqual(source.hexdigest(), hashlib.sha256(expected).hexdigest())

    def test_single_target_release_check_retains_decisions_on_pass_and_failure(self):
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                self.stage(trim=allowed)
                output = self.root / f"check-{allowed}"
                summary = self.root / f"summary-{allowed}.md"
                self.cli(
                    "check-release", "--target", "native", "--artifacts-dir", self.artifacts,
                    "--artifact", "portable", self.package.name, "--output", output, "--summary", summary,
                    exit_code=int(not allowed),
                )
                candidate = json.loads((output / "candidate.json").read_text())
                self.assertEqual(candidate, json.loads(self.candidate.read_text()))
                decision = json.loads((output / "release-decision.json").read_text())
                self.assertIs(decision["allowed"], allowed)
                self.assertEqual(decision["accepted"], int(allowed))
                elapsed = decision["check_timing"]
                phases = [value for key, value in elapsed.items() if key != "total_seconds"]
                self.assertEqual(len(phases), 3)
                self.assertTrue(all(seconds >= 0 for seconds in phases))
                self.assertAlmostEqual(elapsed["total_seconds"], sum(phases), places=5)
                self.assertTrue((output / "junit.xml").is_file())
                text = summary.read_text(encoding="utf-8")
                self.assertIn("Release promotion allowed" if allowed else "Release promotion blocked", text)
                self.assertIn("from catalog validation through the release decision", text)
                if not allowed:
                    self.assertIn("open: unexpected document text", text)

    def test_catalog_preflight_rejects_unrunnable_requirements_without_a_build(self):
        shutil.rmtree(self.artifacts)
        release = self.definition["scenarios"]["open-portable"]
        release["adapter_files"] = ["probe.py"]
        adapter = self.repo / "probe.py"
        adapter.write_text("raise AssertionError('preflight must not launch adapters')\n", encoding="utf-8")
        self.save_manifest()
        command = ("preflight-release", "--target", "native")
        configured = (*command, "--artifact-id", "portable")
        self.cli(*configured, "--app", "fixture-app")

        swapped_host = "linux" if self.host_target()["host_os"] == "macos" else "macos"
        for flags, message in [
            (("--app", "other-app"), "catalog names fixture-app"),
            (("--host", swapped_host, "arm64"), f"workflow expects {swapped_host}/arm64"),
            (("--artifact-id", "other-package"), "no required release scenario uses artifact IDs: other-package"),
        ]:
            with self.subTest(flags=flags):
                self.assertIn(message, self.cli(*configured, *flags, exit_code=2).stderr)
        self.assertIn("unstaged artifact IDs: portable",
                      self.cli(*command, "--artifact-id", "other-package", exit_code=2).stderr)

        self.definition["release_coverage"] = [{"interaction": "open", "entry_point": "cli", "target": "native"}]
        self.save_manifest()
        self.assertIn("no required release scenario covers: open/cli/native", self.cli(*configured, exit_code=2).stderr)
        del self.definition["release_coverage"]
        self.save_manifest()

        self.fixture.write_bytes(b"fixture drift")
        self.assertIn("fixture document SHA-256 mismatch", self.cli(*configured, exit_code=2).stderr)
        adapter.unlink()
        self.assertIn("adapter file probe.py must exist", self.cli(*configured, exit_code=2).stderr)

    @unittest.skipUnless(os.name == "posix", "uses symbolic links")
    def test_packaging_gate_requires_the_catalog_to_resolve_inside_the_checkout(self):
        outside = self.root / "external-catalog.json"
        self.manifest.rename(outside)
        self.manifest.symlink_to(outside)
        expected = "catalog must be a file inside"
        result = self.cli("preflight-release", "--target", "native", "--artifact-id", "portable", exit_code=2)
        self.assertIn(expected, result.stderr)

        output = self.root / "catalog-rejected"
        self.cli("check-release", "--target", "native", "--artifacts-dir", self.artifacts,
                 "--artifact", "portable", self.package.name, "--output", output, exit_code=2)
        self.assertIn(expected, json.loads((output / "preflight-error.json").read_bytes())["message"])

    def test_release_preflight_requires_one_staged_file_and_preserves_failure_evidence(self):
        flags = ("--target", "native", "--artifacts-dir", self.artifacts, "--artifact-glob", "portable", "*.package")
        self.package.unlink()
        missing = self.root / "absent"
        summary = self.root / "summary.md"
        self.cli("check-release", *flags, "--output", missing, "--summary", summary, exit_code=2)
        problem = (missing / "preflight-error.json").read_bytes()
        error = json.loads(problem)
        self.assertIn("found 0", error["message"])
        self.assertGreaterEqual(error["elapsed_seconds"], 0)
        self.assertIn("blocked during preflight", summary.read_text(encoding="utf-8"))
        self.assertFalse((missing / "report.json").exists())

        self.stage(trim=True)
        (self.artifacts / ".hidden.package").touch()
        passing = self.root / "unique"
        self.cli("check-release", *flags, "--output", passing)
        decision = json.loads((passing / "release-decision.json").read_bytes())
        self.assertTrue(decision["allowed"])

        shutil.copyfile(self.package, self.artifacts / "second.package")
        ambiguous = self.root / "ambiguous"
        self.cli("check-release", *flags, "--output", ambiguous, exit_code=2)
        self.assertIn("found 2", json.loads((ambiguous / "preflight-error.json").read_bytes())["message"])
        self.cli("check-release", *flags, "--output", missing, exit_code=2)
        self.assertEqual((missing / "preflight-error.json").read_bytes(), problem)

    def test_release_preflight_explains_when_a_worker_cannot_run_the_target(self):
        actual = self.host_target()["host_arch"]
        expected = "x64" if actual == "arm64" else "arm64"
        self.definition["targets"]["native"]["host_arch"] = expected
        self.save_manifest()
        output = self.root / "wrong-worker"
        self.cli(
            "check-release", "--target", "native", "--artifacts-dir", self.artifacts,
            "--artifact", "portable", "not-staged.package", "--output", output, exit_code=2,
        )
        error = json.loads((output / "preflight-error.json").read_bytes())
        self.assertIn("this host is", error["message"])
        self.assertTrue(error["message"].endswith(f"/{actual}"))
        self.assertFalse((output / "release-decision.json").exists())

    def test_combined_release_rejects_a_multi_target_catalog_before_inventory(self):
        self.definition["targets"]["second"] = self.host_target()
        self.definition["interactions"]["open"]["desktop"].append("second")
        self.definition["scenarios"]["open-portable"]["targets"] = ["native", "second"]
        self.save_manifest()
        output = self.root / "wrong-release-plan"
        self.cli(
            "check-release", "--target", "native", "--artifacts-dir", self.artifacts,
            "--artifact", "portable", "not-staged.package", "--output", output, exit_code=2,
        )
        error = json.loads((output / "preflight-error.json").read_bytes())
        self.assertIn("single-target release cannot run required targets: second", error["message"])
        self.assertFalse((output / "report.json").exists())

    def test_promotion_rejects_evidence_from_an_earlier_adapter(self):
        self.definition["scenarios"]["open-portable"]["adapter_files"] = ["probe.py"]
        self.save_manifest()
        _, original = self.report("initial-implementation")
        self.decision(original, allowed=True)

        probe = self.repo / "probe.py"
        probe.write_text(ADAPTER + "\n# Revised test implementation\n", encoding="utf-8")
        stale = self.decision(original, allowed=False)
        self.assertIn("stale scenario definition", stale["reasons"][0])
        _, refreshed = self.report("revised-implementation")
        self.decision(refreshed, allowed=True)

    @unittest.skipUnless(os.name == "posix", "uses symbolic links")
    def test_discovered_reports_stay_inside_the_report_directory(self):
        _, report = self.report("passing-evidence")
        evidence = self.root / "downloaded"
        artifact = evidence / "artifact"
        artifact.mkdir(parents=True)
        discovered = artifact / "report.json"
        discovered.symlink_to(report)
        flags = ("--candidate", self.candidate, "--artifacts-dir", self.artifacts, "--reports-dir", evidence)
        result = self.cli("verify-release", *flags, exit_code=2)
        self.assertIn("discovered report artifact/report.json must be a file inside", result.stderr)
        self.decision(report, allowed=True)

        archived = evidence / "stored-report.json"
        shutil.copy2(report, archived)
        discovered.unlink()
        discovered.symlink_to(archived)
        decision = json.loads(self.cli("verify-release", *flags).stdout)
        self.assertEqual(decision["accepted"], 1)

    def test_required_interaction_needs_a_required_release_scenario(self):
        self.definition["interactions"]["export"] = {"desktop": ["native"]}
        portable = self.definition["scenarios"]["open-portable"]
        self.definition["scenarios"]["open-cli-release-preview"] = dict(
            portable, covers=self.definition["scenarios"]["open-cli"]["covers"], required=False
        )
        self.definition["release_coverage"] = [
            {"interaction": "open", "entry_point": "cli", "target": "native"},
        ]
        self.save_manifest()
        coverage = json.loads(self.cli("coverage").stdout)
        self.assertEqual(coverage["without_scenarios"], 1)
        self.assertEqual(coverage["without_required_release_scenarios"], 1)
        rows = {(row["interaction"], row["entry_point"], row["target"]): row for row in coverage["planned_coverage"]}
        self.assertEqual(rows["open", "cli", "native"]["quick_scenarios"], ["open-cli"])
        self.assertEqual(rows["open", "cli", "native"]["release_scenarios"], ["open-cli-release-preview"])
        self.assertEqual(rows["open", "cli", "native"]["required_release_scenarios"], [])
        self.assertEqual(rows["open", "desktop", "native"]["required_release_scenarios"], ["open-portable"])

        results, report = self.report("required-and-preview")
        self.assertEqual(results["results"]["open-cli-release-preview"]["status"], "passed")
        decision = self.decision(report, allowed=False)
        self.assertIn("missing required interaction coverage for open/cli/native", decision["reasons"])
        self.assertEqual(decision["interaction_coverage"], [
            {"interaction": "open", "entry_point": "cli", "target": "native", "required": True, "status": "missing"},
            {"interaction": "open", "entry_point": "desktop", "target": "native", "required": False, "status": "verified"},
        ])

    def test_interaction_inventory_distinguishes_unmapped_and_unplanned_commands(self):
        interactions = {
            "layer.openPreview": {"cli": ["native"]},
            "layer.closePreview": {"cli": ["native"]},
            "layer.openpreview": {"cli": ["native"]},
        }
        for name in ("layer.openPreview", "layer.closePreview"):
            self.definition["interactions"][name] = interactions[name]
        self.definition["scenarios"]["open-cli"]["covers"].append({"interaction": "layer.openPreview", "entry_point": "cli"})
        self.save_manifest()
        inventory = self.root / "interactions.json"
        inventory.write_text(json.dumps({"version": 1, "app": "fixture-app", "revision": self.revision,
                                         "interactions": interactions}), encoding="utf-8")
        output = self.cli("coverage", "--interaction-inventory", inventory)
        audit = json.loads(output.stdout)["interaction_inventory"]
        self.assertEqual((audit["entries"], audit["entries_in_catalog"], audit["entries_with_scenarios"]), (3, 2, 1))
        self.assertEqual(audit["absent_from_catalog"], [
            {"interaction": "layer.openpreview", "entry_point": "cli", "target": "native"}
        ])

    def test_verifier_requires_each_target_and_can_collect_reports_by_directory(self):
        self.definition["targets"]["native-second"] = self.host_target()
        self.definition["interactions"]["open"]["desktop"].append("native-second")
        self.definition["scenarios"]["open-portable"]["targets"] = ["native", "native-second"]
        self.save_manifest()
        first_report, first = self.report("matrix/native")
        self.assertIn("missing required evidence for open-portable/native-second",
                      self.decision(first, allowed=False)["reasons"])
        second_report, second = self.report("matrix/native-second", extra=("--target", "native-second"))
        first_report.update(started_at="2026-01-01T00:00:00+00:00", finished_at="2026-01-01T00:00:45+00:00",
                            seconds=45)
        second_report.update(started_at="2026-01-01T00:00:20+00:00", finished_at="2026-01-01T00:01:00+00:00",
                             seconds=40)
        first.write_text(json.dumps(first_report), encoding="utf-8")
        second.write_text(json.dumps(second_report), encoding="utf-8")
        result = self.cli("verify-release", "--candidate", self.candidate, "--artifacts-dir", self.artifacts,
                          "--reports-dir", self.root / "matrix", "--matrix-result", "success")
        decision = json.loads(result.stdout)
        self.assertEqual(decision["accepted"], 2)
        self.assertEqual(decision["timing"], {"timed_reports": 2, "untimed_reports": 0,
                                              "runner_seconds": 85, "wall_seconds": 60,
                                              "active_wall_seconds": 60})
        self.assertEqual(self.decision(first, second, first, allowed=False)["timing"], decision["timing"])
        blocked = self.cli("verify-release", "--candidate", self.candidate, "--artifacts-dir", self.artifacts,
                           "--reports-dir", self.root / "matrix", "--matrix-result", "cancelled", exit_code=1)
        self.assertEqual(json.loads(blocked.stdout)["reasons"], ["release matrix result was cancelled"])

        second_report.update(started_at="2026-01-01T00:02:00+00:00", finished_at="2026-01-01T00:02:40+00:00")
        second.write_text(json.dumps(second_report), encoding="utf-8")
        self.assertEqual(self.decision(second, first, allowed=True)["timing"],
                         {"timed_reports": 2, "untimed_reports": 0, "runner_seconds": 85, "wall_seconds": 160,
                          "active_wall_seconds": 85})

        del second_report["finished_at"]
        second.write_text(json.dumps(second_report), encoding="utf-8")
        self.assertEqual(self.decision(first, second, allowed=True)["timing"],
                         {"timed_reports": 1, "untimed_reports": 1, "runner_seconds": 45, "wall_seconds": 45,
                          "active_wall_seconds": 45})

    def test_pinned_fixture_and_policy_changes_are_visible(self):
        _, passing = self.report("verified")
        self.definition["scenarios"]["open-portable"]["timeout_seconds"] = 6
        self.save_manifest()
        self.assertIn("stale report", self.decision(passing, allowed=False)["reasons"][0])
        self.fixture.write_text("changed", encoding="utf-8")
        report, _ = self.report("quick", profile="quick")
        self.assertIn("fixture document SHA-256 mismatch", report["results"]["open-cli"]["message"])

    def test_release_evidence_survives_changes_to_quick_only_scenarios(self):
        previous = self.root / "previous-catalog.json"
        previous.write_bytes(self.manifest.read_bytes())
        report, passing = self.report("before-quick-edit")
        legacy = passing.with_name("legacy-report.json")
        del report["release_manifest_digest"]
        legacy.write_text(json.dumps(report), encoding="utf-8")
        self.assertEqual(self.decision(legacy, allowed=True)["accepted"], 1)

        self.definition["scenarios"]["open-cli"]["paths"] = ["src/*", "Cargo.lock"]
        self.save_manifest()
        self.assertEqual(self.decision(passing, allowed=True)["accepted"], 1)
        self.assertIn("legacy test manifest differs", self.decision(legacy, allowed=False)["reasons"][0])
        staged = ("--candidate", self.candidate, "--artifacts-dir", self.artifacts)
        reused = self.cli("verify-release", *staged, "--report", legacy, "--previous-manifest", previous)
        self.assertTrue(json.loads(reused.stdout)["allowed"])

        self.definition["release_coverage"] = [{"interaction": "open", "entry_point": "cli", "target": "native"}]
        self.save_manifest()
        self.assertIn("release manifest differs", self.decision(passing, allowed=False)["reasons"][0])
        rejected = self.cli("verify-release", *staged, "--report", legacy, "--previous-manifest", previous, exit_code=2)
        self.assertIn("different release requirements", rejected.stderr)

    def test_resultless_success_is_a_failure_and_quick_is_advisory(self):
        (self.repo / "probe.py").write_text("print('no verdict')", encoding="utf-8")
        report, path = self.report("quick", profile="quick")
        self.assertEqual([row["status"] for row in report["coverage"]], ["failed", "not_run"])
        self.assertIn("produced no result", report["results"]["open-cli"]["message"])
        self.assertIn("no verdict", (path.parent / "scenarios/open-cli/stdout.log").read_text())

    def test_suite_report_names_can_also_be_scenario_names(self):
        quick = self.definition["scenarios"].pop("open-cli")
        for name in ("report.json", "junit.xml"):
            self.definition["scenarios"][name] = quick
        self.save_manifest()
        report, path = self.report("suite-names", profile="quick")
        for name in ("report.json", "junit.xml"):
            result = report["results"][name]
            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["evidence"], f"scenarios/{name}")
            self.assertTrue((path.parent / result["evidence"] / "adapter.json").is_file())
        xml.parse(path.with_name("junit.xml"))

    def test_quick_can_consume_a_separately_built_artifact_for_this_commit(self):
        quick = self.definition["scenarios"]["open-cli"]
        quick["artifacts"] = ["portable"]
        quick["command"].append("{artifact:portable}")
        self.save_manifest()
        staged = ("--candidate", self.candidate, "--artifacts-dir", self.artifacts)
        report, report_path = self.report("quick-staged", profile="quick", extra=staged)
        self.assertEqual(report["results"]["open-cli"]["status"], "passed")
        self.assertEqual(report["results"]["open-cli"]["artifacts"], {"portable": inventory(self.package)["sha256"]})
        self.assertFalse(self.decision(report_path, allowed=False)["allowed"])

        self.package.write_text('{"trim":false}', encoding="utf-8")
        invalid, _ = self.report("quick-changed-binary", profile="quick", extra=staged)
        self.assertIn("SHA-256 mismatch", invalid["results"]["open-cli"]["message"])

        candidate = json.loads(self.candidate.read_text())
        candidate["revision"] = "0" * 40
        self.candidate.write_text(json.dumps(candidate), encoding="utf-8")
        result = self.cli("run", "--profile", "quick", "--target", "native",
                          "--output", self.root / "quick-wrong-revision", *staged, exit_code=2)
        self.assertIn("candidate revision differs from checkout", result.stderr)

    def test_workflow_plans_before_using_a_staged_build(self):
        quick = self.definition["scenarios"]["open-cli"]
        quick["artifacts"] = ["portable"]
        quick["command"].append("{artifact:portable}")
        self.save_manifest()
        app = self.root / "app"
        shutil.copytree(self.repo, app)
        output = self.root / "step-output.txt"
        args = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py"))]
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_PROFILE="quick", CRAFT_TARGET="native",
                   CRAFT_BASE=self.revision, CRAFT_SCENARIO="", CRAFT_CANDIDATE="", CRAFT_SELECTED_SCENARIOS="",
                   CRAFT_RUN_DIR=str(self.root), GITHUB_OUTPUT=str(output))

        subprocess.run([*args, "plan"], cwd=self.root, env=env, check=True, timeout=10)
        self.assertEqual(output.read_text(), "has_scenarios=false\n")
        subprocess.run([*args, "run"], cwd=self.root, env=env, check=True, timeout=10, capture_output=True)
        results = self.root / "regression-results"
        empty = json.loads((results / "report.json").read_text())
        self.assertEqual(empty["results"], {})
        self.assertIsNone(empty["candidate_digest"])
        runner_temp = self.root / "runner-temp"
        runner_temp.mkdir()
        env["RUNNER_TEMP"] = str(runner_temp)
        subprocess.run([*args, "prepare"], cwd=self.root, env=env, check=True, timeout=10)
        directory = Path(output.read_text().splitlines()[-1].removeprefix("directory="))
        self.assertEqual(directory.parent, runner_temp)
        self.assertEqual(list(directory.iterdir()), [])
        env.update(CRAFT_SCENARIO="open-cli", CRAFT_CANDIDATE="1234", CRAFT_RUN_DIR=str(directory))
        subprocess.run([*args, "plan"], cwd=self.root, env=env, check=True, timeout=10)
        self.assertEqual(output.read_text().splitlines()[-1], "has_scenarios=true")
        shutil.copytree(self.artifacts, directory / "staged-candidate")
        subprocess.run([*args, "run"], cwd=self.root, env=env, check=True, timeout=10, capture_output=True)
        matched = json.loads((directory / "regression-results/report.json").read_text())
        self.assertEqual(matched["results"]["open-cli"]["status"], "passed")
        self.assertEqual(matched["results"]["open-cli"]["artifacts"], {"portable": inventory(self.package)["sha256"]})
        self.assertEqual(json.loads((results / "report.json").read_text()), empty)

    def test_workflow_matrix_pins_source_and_requires_a_runner_for_each_target(self):
        self.definition["targets"]["second"] = self.host_target()
        self.definition["interactions"]["open"]["desktop"].append("second")
        self.definition["scenarios"]["open-portable"]["targets"] = ["native", "second"]
        self.save_manifest()
        shutil.copytree(self.repo, self.root / "app")
        command = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py")), "plan-matrix"]
        output = self.root / "step-output.txt"
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_PROFILE="release",
                   CRAFT_BASE="", CRAFT_SCENARIO="", GITHUB_OUTPUT=str(output),
                   CRAFT_RUNNERS=json.dumps({"native": {"runner": "native-label"}}))
        unavailable = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(unavailable.returncode, 2)
        self.assertIn("no runner is configured for second", unavailable.stderr)
        self.assertFalse(output.exists())

        env["CRAFT_RUNNERS"] = json.dumps({
            "native": {"runner": "native-label"},
            "second": {"runner": "next-label", "runner_class": "perf-pool", "desktop_input": True},
        })
        subprocess.run(command, cwd=self.root, env=env, check=True, timeout=10)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(outputs["has_scenarios"], "true")
        self.assertEqual(outputs["source_ref"], self.revision)
        self.assertRegex(outputs["report_artifact_prefix"], r"^regression-matrix-[0-9a-f]{32}$")
        self.assertEqual(json.loads(outputs["matrix"])["include"], [
            {"target": "native", "runner": "native-label", "runner_class": "", "desktop_input": False,
             "selected_scenarios": '["open-portable"]'},
            {"target": "second", "runner": "next-label", "runner_class": "perf-pool", "desktop_input": True,
             "selected_scenarios": '["open-portable"]'},
        ])

        runner_config = json.loads(env["CRAFT_RUNNERS"])
        runner_config["second"]["desktop_input"] = "true"
        env["CRAFT_RUNNERS"] = json.dumps(runner_config)
        invalid = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("desktop_input for second must be a boolean", invalid.stderr)

        env.update(CRAFT_PROFILE="quick", CRAFT_BASE=self.revision, CRAFT_RUNNERS="{}")
        subprocess.run(command, cwd=self.root, env=env, check=True, timeout=10)
        latest = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(latest["has_scenarios"], "false")
        self.assertEqual(json.loads(latest["matrix"])["include"], [])

    def test_release_worker_plan_checks_host_and_case_selection_before_download(self):
        checkout = self.root / "app"
        shutil.copytree(self.repo, checkout)
        manifest_path = checkout / self.manifest.name
        output = self.root / "plan-output.txt"
        runner = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py")), "plan"]
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_PROFILE="release", CRAFT_TARGET="native",
                   CRAFT_BASE="", CRAFT_SCENARIO="", CRAFT_SELECTED_SCENARIOS="", GITHUB_OUTPUT=str(output))
        subprocess.run(runner, cwd=self.root, env=env, check=True, timeout=10)
        self.assertEqual(output.read_text(), "has_scenarios=true\n")
        output.unlink()

        other_arch = "x64" if self.host_target()["host_arch"] == "arm64" else "arm64"
        self.definition["targets"]["native"]["host_arch"] = other_arch
        manifest_path.write_text(json.dumps(self.definition), encoding="utf-8")
        wrong_host = subprocess.run(runner, cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(wrong_host.returncode, 2)
        self.assertIn("this host is", wrong_host.stderr)
        self.assertFalse(output.exists())

        self.definition["targets"]["native"] = self.host_target()
        self.definition["scenarios"]["open-portable"]["profiles"] = ["quick"]
        manifest_path.write_text(json.dumps(self.definition), encoding="utf-8")
        empty = subprocess.run(runner, cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(empty.returncode, 2)
        self.assertIn("release profile selected no scenarios", empty.stderr)
        self.assertFalse(output.exists())

    def test_quick_matrix_worker_uses_planned_scenarios_from_a_shallow_checkout(self):
        self.definition["scenarios"]["open-docs"] = dict(self.definition["scenarios"]["open-cli"], paths=["docs/**"])
        self.save_manifest()
        commit = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgSign=false", "commit", "-qm")
        self.git("add", ".")
        self.git(*commit, "catalog")
        base = self.git("rev-parse", "HEAD").strip()
        source = self.repo / "src"
        source.mkdir()
        (source / "reader.txt").touch()
        self.git("add", "src")
        self.git(*commit, "reader change")
        shutil.copytree(self.repo, self.root / "app")

        runner = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py"))]
        outputs = self.root / "matrix.txt"
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_PROFILE="quick", CRAFT_BASE=base,
                   CRAFT_SCENARIO="", CRAFT_SELECTED_SCENARIOS="", GITHUB_OUTPUT=str(outputs),
                   CRAFT_RUNNERS='{"native":{"runner":"fixture-worker"}}')
        subprocess.run([*runner, "plan-matrix"], cwd=self.root, env=env, check=True, timeout=10)
        plan = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
        job, = json.loads(plan["matrix"])["include"]
        self.assertEqual(json.loads(job["selected_scenarios"]), ["open-cli"])

        worker = self.root / "worker"
        worker.mkdir()
        app = worker / "app"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.repo.as_uri(), app], check=True, timeout=10)
        shallow = subprocess.check_output(["git", "-C", app, "rev-parse", "--is-shallow-repository"], text=True)
        self.assertEqual(shallow.strip(), "true")
        history = subprocess.run(["git", "-C", app, "cat-file", "-e", f"{base}^{{commit}}"], capture_output=True)
        self.assertNotEqual(history.returncode, 0)

        env.update(CRAFT_TARGET=job["target"], CRAFT_BASE="", CRAFT_SELECTED_SCENARIOS=job["selected_scenarios"],
                   CRAFT_CANDIDATE="", CRAFT_RUN_DIR=str(worker))
        subprocess.run([*runner, "run"], cwd=worker, env=env, check=True, capture_output=True, timeout=10)
        report = json.loads((worker / "regression-results/report.json").read_bytes())
        self.assertEqual(report["revision"], plan["source_ref"])
        self.assertEqual(list(report["results"]), ["open-cli"])

        env["CRAFT_SELECTED_SCENARIOS"] = "[]"
        empty = subprocess.run([*runner, "plan"], cwd=worker, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(empty.returncode, 2)
        self.assertIn("a planned scenario list cannot be empty", empty.stderr)

    def test_release_workflow_exports_a_decision_or_a_preflight_error(self):
        _, report = self.report("passing")
        shutil.copytree(self.repo, self.root / "app")
        runner = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py"))]
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_SOURCE_REF=self.revision,
                   CRAFT_REPORT_IDS="", CRAFT_REPORT_PREFIX="regression-matrix-" + "a" * 32,
                   CRAFT_MATRIX_RESULT="success", CRAFT_REPORT_SELECTION="",
                   CRAFT_CANDIDATE_DOWNLOAD="success", CRAFT_REPORT_DOWNLOAD="success")
        for label, command, settings, exit_code, stage, message in (
            ("missing-matrix-status", "validate-evidence", {"CRAFT_MATRIX_RESULT": ""}, 2, "evidence-source",
             "matrix evidence requires the dependency's matrix_result"),
            ("candidate-download-failed", "verify", {"CRAFT_CANDIDATE_DOWNLOAD": "failure"}, 2, "candidate-download",
             "candidate could not be downloaded"),
            ("report-download-failed", "verify", {"CRAFT_REPORT_DOWNLOAD": "failure"}, 2, "report-download",
             "reports could not be downloaded"),
            ("bad-source-revision", "verify", {"CRAFT_SOURCE_REF": "0" * 40}, 2, "verification",
             "app checkout differs from the authorized source revision"),
            ("cancelled-matrix", "verify", {"CRAFT_MATRIX_RESULT": "cancelled"}, 1, None, "matrix result was cancelled"),
            ("passing", "verify", {}, 0, None, "1 of 1 required cases accepted"),
        ):
            with self.subTest(label=label):
                directory = self.root / f"verify-{label}"
                directory.mkdir()
                shutil.copytree(self.artifacts, directory / "staged-candidate")
                reports = directory / "regression-reports"
                reports.mkdir()
                shutil.copy2(report, reports / "report.json")
                summary = directory / "summary.md"
                result = subprocess.run(
                    [*runner, command], cwd=self.root, capture_output=True, text=True, timeout=10,
                    env=dict(env, CRAFT_RUN_DIR=str(directory), GITHUB_STEP_SUMMARY=str(summary),
                             RUNNER_TEMP=str(self.root), **settings),
                )
                self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
                self.assertIn(message, summary.read_text(encoding="utf-8"))
                error = directory / "preflight-error.json"
                decision = directory / "release-decision.json"
                if stage:
                    self.assertEqual(json.loads(error.read_bytes())["stage"], stage)
                    self.assertFalse(decision.exists())
                else:
                    self.assertEqual(json.loads(decision.read_bytes())["allowed"], exit_code == 0)
                    self.assertFalse(error.exists())

    @unittest.skipUnless(os.name == "posix", "uses symbolic links")
    def test_worker_and_verifier_keep_automatic_inputs_inside_the_staged_bundle(self):
        _, report = self.report("passing")
        shutil.copytree(self.repo, self.root / "app")
        runner = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py"))]
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_SOURCE_REF=self.revision,
                   CRAFT_TARGET="native", CRAFT_PROFILE="release", CRAFT_CANDIDATE="1234", CRAFT_SELECTED_SCENARIOS="",
                   CRAFT_SCENARIO="", CRAFT_BASE="", CRAFT_REPORT_IDS="1235", CRAFT_REPORT_PREFIX="",
                   CRAFT_MATRIX_RESULT="", CRAFT_REPORT_SELECTION="", CRAFT_CANDIDATE_DOWNLOAD="success",
                   CRAFT_REPORT_DOWNLOAD="success")

        for action in ("run", "verify"):
            for source, expected in [
                ("external-directory", "staged-candidate must resolve inside the run directory"),
                ("external-inventory", "staged candidate inventory must be a file inside"),
                ("external-baseline", "staged baseline baselines/native.json must be a file inside"),
                ("internal-baseline", None),
            ]:
                with self.subTest(action=action, source=source):
                    directory = self.root / f"{action}-{source}"
                    directory.mkdir()
                    candidate = directory / "staged-candidate"
                    if source == "external-directory":
                        candidate.symlink_to(self.artifacts, target_is_directory=True)
                    else:
                        shutil.copytree(self.artifacts, candidate)
                    if source == "external-inventory":
                        (candidate / "candidate.json").unlink()
                        (candidate / "candidate.json").symlink_to(self.candidate)
                    if source.endswith("-baseline"):
                        baselines = candidate / "baselines"
                        baselines.mkdir()
                        baseline = report
                        if source == "internal-baseline":
                            baseline = candidate / "stored-baseline.json"
                            shutil.copy2(report, baseline)
                        (baselines / "native.json").symlink_to(baseline)
                    reports = directory / "regression-reports"
                    reports.mkdir()
                    shutil.copy2(report, reports / "report.json")

                    result = subprocess.run([*runner, action], cwd=self.root, capture_output=True, text=True, timeout=10,
                                            env=dict(env, CRAFT_RUN_DIR=str(directory)))
                    self.assertEqual(result.returncode, 2 if expected else 0, result.stdout + result.stderr)
                    if expected:
                        self.assertIn(expected, result.stderr)
                        self.assertFalse((directory / "regression-results/report.json").exists())
                        self.assertFalse((directory / "release-decision.json").exists())
                    elif action == "verify":
                        verdict = json.loads((directory / "release-decision.json").read_bytes())
                        self.assertTrue(verdict["allowed"])
                        self.assertIn("native", verdict["baseline_digests"])

    def test_worker_summary_surfaces_case_reasons_and_missing_evidence(self):
        report, _ = self.report("quick", profile="quick")
        report["results"]["open-cli"].update(
            status="failed", message="Expected <stroke width>\nFull adapter diagnostics",
            budgets=[{"metric": "open", "status": "failed", "reason": "absolute limit exceeded"}],
        )
        runner = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py")), "summarize"]

        for label, data, plan, download, stage, expected in [
            ("advisory-failure", json.dumps(report), "success", "success", None, "Expected &lt;stroke width&gt;"),
            ("failed-plan", None, "failure", "skipped", "plan", "Scenario planning stopped"),
            ("failed-download", None, "success", "failure", "candidate-download", "could not be downloaded"),
            ("missing-report", None, "success", "success", "run", "produced no report"),
            ("invalid-report", "{", "success", "success", "report", "report could not be read"),
        ]:
            with self.subTest(label=label):
                directory = self.root / label
                results = directory / "regression-results"
                results.mkdir(parents=True)
                if data is not None:
                    (results / "report.json").write_text(data, encoding="utf-8")
                summary = directory / "summary.md"
                result = subprocess.run(
                    runner, cwd=self.root, capture_output=True, text=True, timeout=10,
                    env=dict(os.environ, CRAFT_RUN_DIR=str(directory), CRAFT_TARGET="native", RUNNER_TEMP=str(self.root),
                             CRAFT_PLAN_OUTCOME=plan, CRAFT_DOWNLOAD_OUTCOME=download, GITHUB_STEP_SUMMARY=str(summary)),
                )
                self.assertEqual(result.returncode, 2 if stage else 0, result.stderr)
                text = summary.read_text(encoding="utf-8")
                self.assertIn(expected, text)
                receipt = results / "preflight-error.json"
                if stage:
                    error = json.loads(receipt.read_bytes())
                    self.assertEqual((error["target"], error["stage"]), ("native", stage))
                else:
                    self.assertIn("absolute limit exceeded", text)
                    self.assertNotIn("Full adapter diagnostics", text)
                    self.assertFalse(receipt.exists())

    @unittest.skipUnless(os.name == "posix", "uses Unix executable permissions")
    def test_workflow_can_run_a_verified_binary_after_actions_strips_its_execute_bit(self):
        quick = self.definition["scenarios"]["open-cli"]
        quick.update(artifacts=["portable"], executables=["portable"], adapter_files=["probe.py"])
        quick["command"].append("{artifact:portable}")
        self.save_manifest()
        self.package.write_text("#!/bin/sh\nprintf '%s\\n' 'document body'\n", encoding="utf-8")
        self.package.chmod(0o644)
        candidate = json.loads(self.candidate.read_text())
        candidate["artifacts"]["portable"] = inventory(self.package)
        self.candidate.write_text(json.dumps(candidate), encoding="utf-8")
        (self.repo / "probe.py").write_text('''
import json
import os
import subprocess
import sys
from pathlib import Path

assert subprocess.check_output([sys.argv[2]], text=True).strip() == Path(sys.argv[1]).read_text().strip()
Path(os.environ["CRAFT_REGRESSION_RESULT"]).write_text(json.dumps({"version": 1, "status": "passed"}))
''', encoding="utf-8")
        staged = ("--candidate", self.candidate, "--artifacts-dir", self.artifacts)
        without, _ = self.report("without-mode-restore", profile="quick", extra=staged)
        self.assertEqual(without["results"]["open-cli"]["status"], "failed")

        shutil.copytree(self.repo, self.root / "app")
        downloaded = self.root / "staged-candidate"
        shutil.copytree(self.artifacts, downloaded)
        env = dict(os.environ, CRAFT_MANIFEST=self.manifest.name, CRAFT_PROFILE="quick", CRAFT_TARGET="native",
                   CRAFT_BASE="", CRAFT_SCENARIO="", CRAFT_CANDIDATE="1234", CRAFT_SELECTED_SCENARIOS="",
                   CRAFT_RUN_DIR=str(self.root))
        command = [sys.executable, "-B", str(SCRIPT.with_name("craft-regression-workflow.py")), "run"]
        subprocess.run(command, cwd=self.root, env=env, check=True, timeout=10, capture_output=True)
        restored = json.loads((self.root / "regression-results/report.json").read_text())
        self.assertEqual(restored["results"]["open-cli"]["status"], "passed")
        self.assertTrue(os.access(downloaded / self.package.name, os.X_OK))
        self.assertEqual(inventory(downloaded / self.package.name), candidate["artifacts"]["portable"])

    def test_path_selection_and_explicit_scenario_selection(self):
        args = ["--profile", "quick", "--target", "native"]
        self.assertEqual(json.loads(self.cli("plan", *args, "--changed-path", "notes.md").stdout)["scenarios"], [])
        self.git("branch", "comparison")
        for base in (self.revision, "comparison", "HEAD"):
            with self.subTest(base=base):
                plan = json.loads(self.cli("plan", *args, "--base", base).stdout)
                self.assertEqual(plan["scenarios"], [])
        for selected in (("--changed-path", "src/editor.rs"), ("--scenario", "open-cli"), ("--base", "unknown")):
            found = json.loads(self.cli("plan", *args, *selected).stdout)["scenarios"]
            self.assertEqual([row["id"] for row in found], ["open-cli"])

    def test_quick_plan_resolves_git_changes_relative_to_the_app_root(self):
        app = self.repo / "app"
        self.manifest = app / "catalog.json"
        (app / "src").mkdir(parents=True)
        self.save_manifest()
        args = ("--profile", "quick", "--target", "native", "--root", app)
        (app / "src" / "editor.rs").touch()
        self.git("add", "app/src/editor.rs")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "edit the app")
        plan = json.loads(self.cli("plan", *args, "--base", self.revision).stdout)
        self.assertEqual([row["id"] for row in plan["scenarios"]], ["open-cli"])
        app_change = self.git("rev-parse", "HEAD").strip()
        (self.repo / "src").mkdir()
        (self.repo / "src" / "unrelated.rs").touch()
        self.git("add", "src/unrelated.rs")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "edit outside the app")
        plan = json.loads(self.cli("plan", *args, "--base", app_change).stdout)
        self.assertEqual(plan["scenarios"], [])

    @unittest.skipUnless(os.name == "posix", "uses a symbolic link to the checkout")
    def test_quick_plan_matches_a_catalog_loaded_through_a_checkout_alias(self):
        alias = self.root / "checkout"
        alias.symlink_to(self.repo, target_is_directory=True)
        self.manifest = alias / self.manifest.name
        result = self.cli("plan", "--profile", "quick", "--target", "native",
                          "--root", self.repo, "--changed-path", self.manifest.name)
        self.assertEqual([row["id"] for row in json.loads(result.stdout)["scenarios"]], ["open-cli"])

    def test_quick_plans_include_changed_catalog_fixtures_and_adapters(self):
        self.manifest = self.repo / "regression/catalog.json"
        self.manifest.parent.mkdir()
        (self.manifest.parent / "probe.py").write_text(ADAPTER, encoding="utf-8")
        (self.manifest.parent / "preview.py").write_text(ADAPTER, encoding="utf-8")
        other_fixture = self.repo / "preview.txt"
        other_fixture.write_text("document body", encoding="utf-8")
        self.definition["fixtures"]["preview"] = inventory(other_fixture)
        self.definition["targets"]["second"] = self.host_target()
        self.definition["interactions"]["open"]["cli"].append("second")
        quick = self.definition["scenarios"]["open-cli"]
        quick["adapter_files"] = ["probe.py"]
        quick["command"] = ["{python}", "regression/probe.py", "{fixture:document}"]
        self.definition["scenarios"]["open-preview"] = dict(
            quick, targets=["second"], fixtures=["preview"], adapter_files=["preview.py"], paths=["preview/**"],
            command=["{python}", "regression/preview.py", "{fixture:preview}"],
        )
        self.save_manifest()

        for changed, expected in [
            ("document.txt", {"native": ["open-cli"]}),
            ("preview.txt", {"second": ["open-preview"]}),
            ("regression/probe.py", {"native": ["open-cli"]}),
            ("regression/preview.py", {"second": ["open-preview"]}),
            ("regression/catalog.json", {"native": ["open-cli"], "second": ["open-preview"]}),
            ("probe.py", {}),
        ]:
            with self.subTest(changed=changed):
                plan = json.loads(self.cli("plan", "--profile", "quick", "--changed-path", changed).stdout)
                actual = {row["target"]: [case["id"] for case in row["scenarios"]] for row in plan["targets"]}
                self.assertEqual(actual, expected)

        self.fixture.write_text("unexpected document", encoding="utf-8")
        selected, _ = self.report("fixture-change", profile="quick", extra=("--changed-path", self.fixture.name))
        self.assertEqual(list(selected["results"]), ["open-cli"])
        self.assertIn("fixture document SHA-256 mismatch", selected["results"]["open-cli"]["message"])

    @unittest.skipUnless(os.name == "posix", "uses symbolic links")
    def test_quick_plan_notices_changed_links_along_inputs(self):
        target = self.repo / "v2"
        target.mkdir()
        (target / "probe.py").write_text(ADAPTER)
        linked_fixture = target / self.fixture.name
        shutil.copyfile(self.fixture, linked_fixture)
        real = self.repo / "real"
        real.mkdir()
        (self.repo / "entry").symlink_to(real, target_is_directory=True)
        (real / "alias").symlink_to("../v2", target_is_directory=True)
        self.definition["scenarios"]["open-cli"]["adapter_files"] = ["entry/alias/probe.py"]
        self.definition["fixtures"]["document"]["path"] = f"entry/alias/{self.fixture.name}"
        self.save_manifest()
        for changed in ("entry", "real/alias", "v2/probe.py", f"v2/{self.fixture.name}"):
            with self.subTest(changed=changed):
                plan = json.loads(self.cli("plan", "--profile", "quick", "--target", "native",
                                           "--changed-path", changed).stdout)
                self.assertEqual([row["id"] for row in plan["scenarios"]], ["open-cli"])

    def test_plan_matrix_lists_only_eligible_targets_for_the_selection(self):
        self.definition["targets"]["second"] = self.host_target()
        self.definition["interactions"]["open"]["desktop"].append("second")
        original = self.definition["scenarios"]["open-portable"]
        self.definition["scenarios"]["package-check"] = dict(original, targets=["second"], required=False)
        self.save_manifest()

        release = ("--profile", "release")
        matrix = json.loads(self.cli("plan", *release).stdout)["targets"]
        self.assertEqual([(row["target"], row["artifacts"]) for row in matrix],
                         [("native", ["portable"]), ("second", ["portable"])])
        self.assertEqual([(row["scenarios"][0]["id"], row["scenarios"][0]["required"]) for row in matrix],
                         [("open-portable", True), ("package-check", False)])
        selected = json.loads(self.cli("plan", *release, "--scenario", "package-check").stdout)["targets"]
        self.assertEqual(selected, [matrix[1]])
        wrong_profile = self.cli("plan", *release, "--scenario", "open-cli", exit_code=2)
        self.assertIn("open-cli is unavailable for release", wrong_profile.stderr)
        quick = json.loads(self.cli("plan", "--profile", "quick", "--changed-path", "notes.md").stdout)
        self.assertEqual(quick["targets"], [])

    def test_interaction_evidence_requires_each_check_and_reports_observations(self):
        self.definition["scenarios"]["open-portable"]["checks"] = ["visible", "round-trips"]
        self.save_manifest()
        passing = {"status": "passed"}
        self.stage(checks={"visible": passing})
        incomplete, _ = self.report("missing-check", exit_code=1)
        self.assertIn("missing behavior check: round-trips", incomplete["results"]["open-portable"]["message"])

        self.stage(checks={"visible": passing, "round-trips": passing}, metric=[5, 1, 3])
        output = self.root / "measured"
        summary_path = self.root / "interaction-summary.md"
        self.cli("check-release", "--target", "native", "--artifacts-dir", self.artifacts,
                 "--artifact", "portable", self.package.name, "--output", output, "--summary", summary_path)
        decision = json.loads((output / "release-decision.json").read_bytes())
        evidence = decision["required_cases"][0]["evidence"]
        self.assertEqual(evidence["checks"], {"visible": passing, "round-trips": passing})
        self.assertEqual(evidence["observations"]["open"], {"unit": "ms", "count": 3, "median": 3, "p95": 5, "max": 5})
        self.assertIn("3 samples · median 3, p95 5", summary_path.read_text(encoding="utf-8"))

        report = json.loads((output / "report.json").read_bytes())
        report["results"]["open-portable"]["adapter"]["checks"]["round-trips"] = {
            "status": "failed", "message": "saved text differs",
        }
        inconsistent = self.root / "failed-round-trip.json"
        inconsistent.write_text(json.dumps(report), encoding="utf-8")
        blocked = self.decision(inconsistent, allowed=False)
        self.assertIn("behavior check round-trips failed: saved text differs", blocked["reasons"][0])

    def test_checkout_baseline_can_compare_an_existing_workload_under_a_new_budget(self):
        scenario = self.definition["scenarios"]["open-portable"]
        scenario["adapter_files"] = ["probe.py"]
        self.save_manifest()
        self.stage(metric=[1, 2, 3])
        _, original = self.report("initial-observation", extra=("--runner-class", "native"))
        original.replace(self.repo / "baseline.json")
        scenario["budgets"] = [{"metric": "open", "unit": "ms", "statistic": "p95", "min_samples": 3,
                                "mode": "required", "max_regression_percent": 25}]
        self.save_manifest()

        preflight = ("preflight-release", "--target", "native", "--artifact-id", "portable")
        self.assertIn("need a baseline report", self.cli(*preflight, exit_code=2).stderr)
        baseline_args = ("--checkout-baseline", "baseline.json", "--runner-class", "native")
        self.cli(*preflight, *baseline_args)
        mismatch = self.cli(*preflight, *baseline_args[:-1], "other-worker", exit_code=2)
        self.assertIn("baseline app, profile, target, or runner class differs", mismatch.stderr)

        check = ("check-release", "--target", "native", "--artifacts-dir", self.artifacts,
                 "--artifact", "portable", self.package.name)
        self.stage(metric=[1, 2, 3.5])
        self.cli(*check, *baseline_args, "--output", self.root / "within-calibrated-budget")
        self.stage(metric=[1, 2, 6])
        output = self.root / "over-calibrated-budget"
        self.cli(*check, *baseline_args, "--output", output, exit_code=1)
        result = json.loads((output / "report.json").read_bytes())["results"]["open-portable"]
        self.assertEqual(result["budgets"][0]["reason"], "relative limit exceeded")

        scenario["budgets"][0]["mode"] = "advisory"
        self.save_manifest()
        output = self.root / "over-advisory-budget"
        self.cli(*check, *baseline_args, "--output", output)
        decision = json.loads((output / "release-decision.json").read_bytes())
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["required_cases"][0]["evidence"]["budgets"][0]["status"], "failed")

        scenario["budgets"][0]["mode"] = "required"
        self.save_manifest()
        (self.repo / "probe.py").write_text(ADAPTER + "\n# a different probe\n", encoding="utf-8")
        rejected = self.cli(*preflight, *baseline_args, exit_code=2)
        self.assertIn("different scenario workload", rejected.stderr)
        output = self.root / "different-workload"
        self.cli(*check, *baseline_args, "--output", output, exit_code=2)
        result = json.loads((output / "preflight-error.json").read_bytes())
        self.assertIn("different scenario workload", result["message"])

    def test_relative_budget_includes_the_exact_decimal_limit(self):
        self.stage(metric=[0.3])
        _, baseline = self.report("decimal-baseline", extra=("--runner-class", "native"))
        self.definition["scenarios"]["open-portable"]["budgets"] = [{
            "metric": "open", "unit": "ms", "statistic": "median", "min_samples": 1,
            "mode": "required", "max_regression_percent": 10,
        }]
        self.save_manifest()
        for samples, allowed in (([0.329], True), ([0.33], True), ([0.32, 0.34], True), ([0.331], False)):
            with self.subTest(samples=samples):
                self.stage(metric=samples)
                report, path = self.report(f"decimal-{samples[0]}", exit_code=int(not allowed),
                                           extra=("--runner-class", "native", "--baseline", baseline))
                row = report["results"]["open-portable"]
                self.assertEqual(row["budgets"][0]["status"], "passed" if allowed else "failed")
                self.decision(path, allowed=allowed, baselines=[baseline])

    def test_budget_report_records_the_statistic_used_for_its_verdict(self):
        budget = {"metric": "open", "unit": "ms", "statistic": "median", "min_samples": 2, "mode": "required", "max": 0.15}
        self.definition["scenarios"]["open-portable"]["budgets"] = [budget]
        self.save_manifest()
        self.stage(metric=[0.1, 0.2])
        report, path = self.report("exact-median")
        actual = report["results"]["open-portable"]["budgets"][0]
        self.assertEqual((actual["actual"], actual["status"]), (0.15, "passed"))
        self.decision(path, allowed=True)

    def test_console_encoding_keeps_the_quick_run_exit_status(self):
        result = {"version": 1, "status": "failed", "message": "description \ud800"}
        (self.repo / "probe.py").write_text(
            "import os\nfrom pathlib import Path\n"
            f"Path(os.environ['CRAFT_REGRESSION_RESULT']).write_text({json.dumps(result)!r})",
            encoding="utf-8",
        )
        output = self.root / "unicode-result"
        with mock.patch.dict(os.environ, PYTHONIOENCODING="utf-8:strict"):
            reply = self.cli("run", "--profile", "quick", "--target", "native", "--output", output)
        self.assertIn(r"description \ud800", reply.stdout)
        report = json.loads((output / "report.json").read_bytes())
        self.assertEqual(report["results"]["open-cli"]["message"], result["message"])

    def test_respects_required_budget_and_rejects_mismatched_baseline(self):
        self.definition["scenarios"]["open-portable"]["budgets"] = [{
            "metric": "open", "unit": "ms", "statistic": "p95", "min_samples": 3,
            "mode": "required", "max_regression_percent": 20, "min_delta": 1,
        }]
        self.save_manifest()
        self.stage(trim=True, metric=[8, 9, 10])
        _, baseline_path = self.report("recording", exit_code=1, extra=("--runner-class", "native"))

        # The known-good adapter passed its assertions. The initial run reported the
        # comparison as unverified because there was no earlier baseline.
        extra = ("--baseline", baseline_path, "--runner-class", "native")
        self.stage(trim=True, metric=[8, 9, 11])
        _, within = self.report("within", extra=extra)
        self.assertIn("relative budget needs a baseline report", self.decision(within, allowed=False)["reasons"][0])
        paired = self.decision(within, allowed=True, baselines=[baseline_path])
        self.assertIn("native", paired["baseline_digests"])
        output = self.root / "relative-check"
        self.cli("check-release", "--target", "native", "--artifacts-dir", self.artifacts,
                 "--artifact", "portable", self.package.name, "--output", output, *extra)
        self.assertTrue(json.loads((output / "release-decision.json").read_bytes())["allowed"])

        other = self.root / "other-baseline.json"
        data = json.loads(baseline_path.read_bytes())
        data["host"]["runner_class"] = "different-worker"
        other.write_text(json.dumps(data), encoding="utf-8")
        rejected = self.decision(within, allowed=False, baselines=[other])
        self.assertIn("runner environment differs", rejected["reasons"][0])

        self.stage(trim=True, metric=[8, 9, 13])
        report, _ = self.report("slower", exit_code=1, extra=extra)
        self.assertEqual(report["results"]["open-portable"]["budgets"][0]["reason"], "relative limit exceeded")
        self.stage(trim=True, metric=[8, 9, 10], renderer="gpu")
        report, _ = self.report("different", exit_code=1, extra=extra)
        self.assertIn("environments differ", report["results"]["open-portable"]["budgets"][0]["reason"])

    def test_release_verifier_recalculates_required_budget_from_recorded_samples(self):
        self.definition["scenarios"]["open-portable"]["budgets"] = [{
            "metric": "open", "unit": "ms", "statistic": "p95", "min_samples": 3, "mode": "required", "max": 10,
        }]
        self.save_manifest()
        self.stage(trim=True, metric=[8, 9, 10])
        _, valid = self.report("within-absolute-budget")
        self.decision(valid, allowed=True)

        for samples, reason in (([8, 9, 90], "absolute limit exceeded"), ([8], "insufficient samples"),
                                ([8, 9, 9], "recorded performance verdict for open differs")):
            with self.subTest(samples=samples):
                report = json.loads(valid.read_bytes())
                report["results"]["open-portable"]["adapter"]["measurements"]["open"]["samples"] = samples
                changed = self.root / "inconsistent-measurements.json"
                changed.write_text(json.dumps(report), encoding="utf-8")
                blocked = self.decision(changed, allowed=False)
                self.assertIn(reason, blocked["reasons"][0])

    def test_rejects_coverage_missing_from_catalog(self):
        self.definition["scenarios"]["open-cli"]["covers"][0]["entry_point"] = "menu"
        self.save_manifest()
        result = self.cli("plan", "--profile", "quick", "--target", "native", exit_code=2)
        self.assertIn("undeclared coverage", result.stderr)

    def test_bounds_adapter_runtime(self):
        self.definition["scenarios"]["open-cli"]["timeout_seconds"] = 1
        self.save_manifest()
        (self.repo / "probe.py").write_text("import time; time.sleep(30)", encoding="utf-8")
        report, _ = self.report("quick", profile="quick")
        self.assertIn("timed out", report["results"]["open-cli"]["message"])
        self.assertLess(report["seconds"], 20)

    @unittest.skipUnless(os.name == "posix", "POSIX adapters can handle SIGTERM")
    def test_timed_out_adapter_can_release_its_resources(self):
        self.definition["scenarios"]["open-portable"]["timeout_seconds"] = 3
        self.save_manifest()
        (self.repo / "probe.py").write_text(INTERRUPTIBLE_ADAPTER, encoding="utf-8")
        report, path = self.report("timeout", exit_code=1)
        self.assertIn("timed out", report["results"]["open-portable"]["message"])
        self.assertTrue((path.parent / "scenarios/open-portable/cleaned").is_file())
        self.assertEqual(self.decision(path, allowed=False)["accepted"], 0)

    @unittest.skipUnless(os.name == "posix", "POSIX adapters can handle SIGTERM")
    def test_terminating_cli_allows_adapter_cleanup(self):
        self.definition["scenarios"]["open-portable"]["timeout_seconds"] = 60
        self.save_manifest()
        (self.repo / "probe.py").write_text(INTERRUPTIBLE_ADAPTER, encoding="utf-8")
        output = self.root / "cancelled"
        command = [
            sys.executable, "-B", str(SCRIPT), "run", "--manifest", str(self.manifest),
            "--profile", "release", "--target", "native", "--output", str(output),
            "--candidate", str(self.candidate), "--artifacts-dir", str(self.artifacts),
        ]
        with subprocess.Popen(command, cwd=self.repo) as process:
            try:
                deadline = time.monotonic() + 10
                ready = output / "scenarios/open-portable/ready"
                while time.monotonic() < deadline and process.poll() is None and not ready.exists():
                    time.sleep(0.05)
                self.assertTrue(ready.is_file(), "adapter did not start")
                process.terminate()
                self.assertEqual(process.wait(timeout=10), 128 + signal.SIGTERM)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertTrue((output / "scenarios/open-portable/cleaned").is_file())
        self.assertFalse((output / "report.json").exists())


class OutputBoundaries(unittest.TestCase):
    def test_workflow_files_stay_inside_runner_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            outside = root / "existing.txt"
            outside.write_text("keep me\n", encoding="utf-8")
            inside = runner_temp / "summary.md"
            with mock.patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(inside), RUNNER_TEMP=str(runner_temp)):
                summary.append_summary(["first"])
                summary.append_summary(["renamed \ud800"])
            self.assertEqual(inside.read_text(encoding="utf-8"), "first\nrenamed \\ud800\n")
            with mock.patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(outside), RUNNER_TEMP=str(runner_temp)):
                with self.assertRaisesRegex(manifest.Invalid, "must be a regular file inside"):
                    summary.append_summary(["unexpected write"])
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep me\n")


class InputBoundaries(unittest.TestCase):
    def test_checksums_match_gnu_escaped_names_and_identify_other_assets(self):
        digest = hashlib.sha256(b"tested package").hexdigest()
        filename = "app\n-macos-universal.dmg"
        source = "a" * 40
        candidate = {"revision": source, "artifacts": {"dmg": {"path": filename, "sha256": digest}}}
        record = b"\\" + digest.encode("ascii") + b"  app\\n-macos-universal.dmg\n"
        checksums = record + digest.encode("ascii") + b"  app-cli.zip\n"
        self.assertEqual(release.verify_asset_checksums(candidate, source, checksums), ["app-cli.zip"])
        with self.assertRaisesRegex(manifest.Invalid, "found 2"):
            release.verify_asset_checksums(candidate, source, checksums + record)

        candidate["artifacts"]["dmg"]["path"] = "app.dmg\r"
        literal_carriage_return = digest.encode("ascii") + b"  app.dmg\r\n"
        self.assertEqual(release.verify_asset_checksums(candidate, source, literal_carriage_return), [])

    def test_inventory_paths_reject_nul_before_filesystem_access(self):
        with self.assertRaisesRegex(manifest.Invalid, "fixture must be a portable relative path"):
            manifest.relative_path("file\0name", "fixture")

    def test_evidence_json_validates_float_values_and_nesting_errors(self):
        self.assertEqual(manifest.parse_json('{"samples":[1e3]}', "result"), {"samples": [1000.0]})
        for data in ('{"samples":[1e999]}', '{"samples":[Infinity]}'):
            with self.subTest(data=data), self.assertRaisesRegex(manifest.Invalid, "non-finite JSON number"):
                manifest.parse_json(data, "result")
        with mock.patch.object(manifest.json, "loads", side_effect=RecursionError):
            with self.assertRaisesRegex(manifest.Invalid, "result: JSON nesting limit exceeded"):
                manifest.parse_json("[]", "result")


class AdapterCleanup(unittest.TestCase):
    def test_workspace_cleanup_error_preserves_completed_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            stderr = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict")
            with mock.patch.object(runner.tempfile, "TemporaryDirectory") as temporary, \
                    mock.patch.object(runner, "execute", return_value=0), mock.patch("sys.stderr", stderr):
                temporary.return_value.name = directory
                temporary.return_value.cleanup.side_effect = OSError("workspace still in use by café")
                scenario = {"command": ["adapter"], "timeout_seconds": 5}
                self.assertEqual(runner.run_adapter(scenario, work, work, {}, {}, "fixture"), 0)
            with stderr:
                stderr.flush()
                self.assertIn(rb"workspace still in use by caf\xe9", stderr.buffer.getvalue())

    @unittest.skipUnless(os.name == "posix", "process-group cleanup uses POSIX signals")
    def test_waits_for_the_group_after_the_leader_exits(self):
        process = mock.Mock()
        process.poll.return_value = 0
        with mock.patch.object(runner, "signal_group", side_effect=[True, True, False]) as send, \
                mock.patch.object(runner.time, "sleep") as wait:
            runner.terminate(process)
        self.assertEqual(send.call_args_list, [mock.call(process, signal.SIGTERM), mock.call(process, 0), mock.call(process, 0)])
        wait.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "process-group cleanup uses POSIX signals")
    def test_exiting_process_group_may_no_longer_accept_signals(self):
        with mock.patch.object(runner.os, "killpg", side_effect=PermissionError):
            self.assertFalse(runner.signal_group(mock.Mock(), 0))

    @unittest.skipUnless(os.name == "posix", "the disk-image adapter handles POSIX cancellation")
    def test_disk_image_cleanup_uses_the_device_reported_by_attach(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            work = root / "work"
            work.mkdir()
            image = root / "fixture.dmg"
            image.touch()
            device = "/dev/disk99"
            attachment = subprocess.CompletedProcess([], 0, stdout=plistlib.dumps({"system-entities": [{"dev-entry": device}]}))
            with mock.patch.object(macos.subprocess, "run", return_value=attachment) as command, \
                    mock.patch.object(macos.subprocess, "check_output") as discovery:
                with macos.mounted_disk_image(image, work) as mount:
                    self.assertTrue(mount.is_dir())
            discovery.assert_not_called()
            command.assert_called_with(["/usr/bin/hdiutil", "detach", "-force", device],
                                       check=True, timeout=15, start_new_session=True)
            self.assertFalse(mount.exists())

    @unittest.skipUnless(os.name == "posix", "the disk-image adapter handles POSIX cancellation")
    def test_disk_image_cleanup_finishes_before_propagating_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            work = root / "work"
            work.mkdir()
            image = root / "fixture.dmg"
            image.touch()
            device = "/dev/disk99"
            listing = {"images": [{"image-path": str(work / "candidate.dmg"), "system-entities": [{"dev-entry": device}]}]}

            def cancel_during_listing(*args, **kwargs):
                signal.raise_signal(signal.SIGTERM)
                return plistlib.dumps(listing)

            previous = signal.signal(signal.SIGTERM, macos.interrupt)
            try:
                with mock.patch.object(macos.subprocess, "run", side_effect=[subprocess.TimeoutExpired("hdiutil", 30), None]) as command, \
                        mock.patch.object(macos.subprocess, "check_output", side_effect=cancel_during_listing):
                    with self.assertRaises(InterruptedError):
                        with macos.mounted_disk_image(image, work):
                            self.fail("timed-out attach yielded a mount")
            finally:
                signal.signal(signal.SIGTERM, previous)
            command.assert_called_with(["/usr/bin/hdiutil", "detach", "-force", device],
                                       check=True, timeout=15, start_new_session=True)
            attachment_command = command.call_args_list[0].args[0]
            mount = attachment_command[attachment_command.index("-mountpoint") + 1]
            self.assertFalse(mount.exists())

    def test_invalid_bundle_metadata_gets_a_failed_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory).resolve()
            contents = mount / "Fixture.app" / "Contents"
            contents.mkdir(parents=True)
            (contents / "Info.plist").write_bytes(plistlib.dumps([]))
            result = mount / "verdict.json"
            args = ["craft-regression-macos", "image.dmg", "work", "fixture", "Fixture.app", "BuildCommit", "a" * 40, "adapter"]
            with mock.patch.object(macos, "mounted_disk_image", return_value=nullcontext(mount)), \
                    mock.patch.object(macos.signal, "signal"), mock.patch.object(sys, "argv", args), \
                    mock.patch.dict(os.environ, CRAFT_REGRESSION_RESULT=str(result)):
                self.assertEqual(macos.main(), 1)
            verdict = json.loads(result.read_bytes())
            self.assertEqual(verdict, {"version": 1, "status": "failed", "message": "macOS bundle build info must be a dictionary"})

    @unittest.skipUnless(os.name == "posix", "process-group cleanup uses POSIX signals")
    def test_cancellation_during_timeout_cleanup_is_delivered_after_waiting(self):
        for wait_error in (None, subprocess.TimeoutExpired("adapter", 10)):
            with self.subTest(wait_error=wait_error):
                process = mock.Mock()
                process.poll.return_value = 0
                process.wait.side_effect = wait_error

                def cancel(_signum, _frame):
                    process.wait.assert_called_once_with(timeout=10)
                    raise SystemExit(143)

                previous = signal.signal(signal.SIGTERM, cancel)
                try:
                    with mock.patch.object(runner, "signal_group", side_effect=[True, True, False]) as send, \
                            mock.patch.object(runner.time, "sleep", side_effect=lambda _: signal.raise_signal(signal.SIGTERM)):
                        with self.assertRaises(SystemExit) as raised:
                            runner.terminate(process)
                    self.assertEqual(raised.exception.code, 143)
                    self.assertEqual(send.call_args_list, [mock.call(process, signal.SIGTERM), mock.call(process, 0), mock.call(process, 0)])
                finally:
                    signal.signal(signal.SIGTERM, previous)

class LibtestAdapter(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.binary = self.root / "staged-tests"
        self.binary.touch()
        self.work = self.root / "work"
        self.work.mkdir()

    def test_rejects_malformed_names_before_launching_the_binary(self):
        for cases in ([], [""], ["--not-a-test-name"], ["module::case\n"]):
            with self.subTest(cases=cases), mock.patch.object(libtest.subprocess, "run") as run:
                with self.assertRaisesRegex(manifest.Invalid, "Rust test names must be"):
                    libtest.check(self.binary, self.work, cases, self.root)
                run.assert_not_called()

    def test_rejects_unlisted_names_without_running_any_tests(self):
        inventory = subprocess.CompletedProcess([], 0, stdout="paint::pressure: test\n", stderr="")
        with mock.patch.object(libtest.subprocess, "run", return_value=inventory) as run:
            with self.assertRaisesRegex(manifest.Invalid, "compiled test binary is missing paint::other"):
                libtest.check(self.binary, self.work, ["paint::pressure", "paint::other"], self.root)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:], ["--list"])

    def test_runs_a_listed_name_as_one_exact_positional_argument(self):
        name = "paint::café"
        inventory = subprocess.CompletedProcess([], 0, stdout=f"{name}: test\npaint::color: test\n", stderr="")
        passed = subprocess.CompletedProcess([], 0, stdout=f"test {name} - should panic ... ok\n", stderr="")
        self.binary = self.binary.with_name("tmp")
        self.binary.touch()
        (self.work / "tmp").mkdir()
        with mock.patch.object(libtest.subprocess, "run", side_effect=[inventory, passed]) as run:
            libtest.check(self.binary, self.work, [name], self.root)
        self.assertEqual(run.call_count, 2)
        executable = run.call_args_list[0].args[0][0]
        self.assertEqual(executable.parent.parent, self.work)
        self.assertEqual(executable.name, "rust-tests.exe" if os.name == "nt" else "rust-tests")
        self.assertTrue(self.binary.is_file())
        run.assert_called_with([executable, "--exact", "--color", "never", "--", name],
                               check=False, capture_output=True, encoding="utf-8", errors="replace")
        records = json.loads((self.root / "rust-tests.json").read_text(encoding="utf-8"))
        self.assertEqual([(row["test"], row["passed"]) for row in records], [(name, True)])

        not_run = subprocess.CompletedProcess([], 0, stdout="running 0 tests\n", stderr="")
        with mock.patch.object(libtest.subprocess, "run", side_effect=[inventory, not_run]):
            with self.assertRaisesRegex(manifest.Invalid, "Rust checks failed"):
                libtest.check(self.binary, self.work, [name], self.root)
        records = json.loads((self.root / "rust-tests.json").read_bytes())
        self.assertEqual([(row["test"], row["passed"]) for row in records], [(name, False)])


if __name__ == "__main__":
    unittest.main()

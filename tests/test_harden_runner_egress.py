"""Harden-Runner blocks egress on Linux jobs unless a reason to audit is written down here.

A Linux job either blocks (its own allow list) or takes the policy from its caller
(`egress-policy`, default `audit`, plus the caller's `allowed-endpoints`). Windows and
macOS legs always audit. A new job that audits on Linux fails here until it blocks, or
until it is listed in AUDIT with the reason.
"""
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
FROM_CALLER = "${{ runner.os == 'Linux' && inputs.egress-policy || 'audit' }}"
ENDPOINT = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+:[0-9]{1,5}$")

NO_RUNS = "no run in the audit logs (Nov to Dec 2026) to take an allow list from"
FEW_RUNS = "too few runs in the audit logs to trust an allow list"
NEW_JOB = "Harden-Runner added in #567 or #481 (Dec 2026); no audit runs yet to take an allow list from"
AUDIT = {
    ("cold-cache-clear.yml", "cold-cache-clear"): NO_RUNS,
    ("flatpak-oci.yml", "publish-oci"): NO_RUNS,
    ("freebsd-download-diagnostic.yml", "download"): FEW_RUNS,
    ("freebsd-toolchain-diagnostic.yml", "setup"): FEW_RUNS,
    ("gate.yml", "result"): NO_RUNS,
    ("main-ci-turn.yml", "turn"): NO_RUNS,
    ("nightly-diagnostics.yml", "metadata"): NEW_JOB,
    ("nightly-notify-website.yml", "notify-website"): NO_RUNS,
    ("nightly-oci.yml", "push-oci"): NO_RUNS,
    ("nightly-release-no-key.yml", "offline"): NEW_JOB,
    ("nightly-release.yml", "sign-linux"): NEW_JOB,
    ("nightly-release.yml", "verify-linux"): NEW_JOB,
    ("nightly-signing-unix.yml", "linux"): NO_RUNS,
    ("nightly-unix.yml", "git-sources"): NO_RUNS,
    ("nightly-unix.yml", "linux"): NO_RUNS,
    ("nightly-unix.yml", "linux-signing-config"): NEW_JOB,
    ("nightly-unix.yml", "macos-signing-config"): NEW_JOB,
    ("nightly-unsigned.yml", "attest"): NEW_JOB,
    ("nightly-unsigned.yml", "attest-linux"): NEW_JOB,
    ("nightly-unsigned.yml", "attest-linux-packages"): NEW_JOB,
    ("nightly-unsigned.yml", "attest-macos"): NEW_JOB,
    ("nightly-unsigned.yml", "attest-macos-intel"): NEW_JOB,
    ("nightly-unsigned.yml", "select-platforms"): NEW_JOB,
    ("nightly-windows.yml", "git-sources"): NO_RUNS,
    ("nightly-windows.yml", "signing-config"): NEW_JOB,
    ("nightly.yml", "attest-nightly"): NEW_JOB,
    ("nightly.yml", "identity"): NO_RUNS,
    ("nightly.yml", "publish-nightly"): NEW_JOB,
    ("nightly.yml", "stage-nightly"): NEW_JOB,
    ("nightly.yml", "status"): NEW_JOB,
    ("photo-boot-measurement.yml", "bootstrap"): FEW_RUNS,
    ("photo-runtime-plan-audit.yml", "planned-graph"): FEW_RUNS,
    ("photo-target-projection.yml", "planned-graph"): FEW_RUNS,
    ("photo-unit-graph.yml", "planned-graph"): FEW_RUNS,
    ("regression-matrix.yml", "plan"): NEW_JOB,
    ("sonarcloud-scan.yml", "scan"): "secretless OIDC pilot (Jan 2027); destinations unverified until a live run is observed, then promote to block before CI cutover",
    ("regression-verify-release.yml", "verify"): NEW_JOB,
    ("supply-chain.yml", "attest"): NO_RUNS,
    ("test-craft-regression.yml", "test"): NEW_JOB,
    ("test-mysql-test-fixture.yml", "smoke"): NEW_JOB,
    ("test-mysql-test-fixture.yml", "smoke-default"): NEW_JOB,
    ("test-nightly-feed-windows.yml", "reads"): NEW_JOB,
    ("test-windows-install-policy.yml", "reusable-workflow-log"): NEW_JOB,
}


def harden_steps():
    for path in WORKFLOWS:
        data = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for job_id, job in (data.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if "step-security/harden-runner@" in step.get("uses", ""):
                    yield path.name, job_id, job, step, data


STEPS = tuple(harden_steps())
CALLER_ENDPOINTS = "${{ inputs.allowed-endpoints }}"


def runner_text(job):
    """Every label the job can run on, as text: runs-on plus a matrix it picks from."""
    return (str(job.get("runs-on", "")) + " " + str(job.get("strategy", ""))).lower()


def runtime_runner_matrix(job):
    # gate's matrix.os and docker-build's matrix.platform.runner come from JSON
    # supplied at runtime. Other axes (shards, targets) do not select the runner.
    matrix = job.get("strategy", {}).get("matrix", {})
    axes = re.findall(r"matrix\.([\w-]+)", str(job.get("runs-on", "")))
    if isinstance(matrix, str):
        return bool(axes) and "${{" in matrix
    return any("${{" in str(matrix.get(axis, "")) for axis in axes)


def can_run_on_linux(job):
    return runtime_runner_matrix(job) or "ubuntu" in runner_text(job) or "linux" in str(job.get("runs-on", "")).lower()


def only_linux(job):
    text = runner_text(job)
    return not runtime_runner_matrix(job) and can_run_on_linux(job) and not any(os in text for os in ("windows", "macos"))


def entries(step):
    return re.sub(r"\$\{\{.*?\}\}", " ", step.get("with", {}).get("allowed-endpoints", ""), flags=re.S).split()


class HardenRunnerEgressTests(unittest.TestCase):
    def test_linux_jobs_block_or_take_the_callers_policy(self):
        for file, job_id, job, step, _ in STEPS:
            policy = step.get("with", {}).get("egress-policy")
            if policy in ("block", FROM_CALLER) or (file, job_id) in AUDIT:
                continue
            with self.subTest(workflow=file, job=job_id):
                # Audit is left only where the job never runs on Linux.
                self.assertFalse(can_run_on_linux(job))

    def test_listed_audit_jobs_still_audit(self):
        found = {(file, job_id): step.get("with", {}).get("egress-policy") for file, job_id, _, step, _ in STEPS}
        for key in AUDIT:
            with self.subTest(job=key):
                self.assertEqual(found.get(key), "audit", "a job that blocks now: drop it from AUDIT")

    def test_block_never_reaches_a_windows_or_macos_leg(self):
        for file, job_id, job, step, _ in STEPS:
            if step.get("with", {}).get("egress-policy") == "block":
                with self.subTest(workflow=file, job=job_id):
                    self.assertTrue(only_linux(job))

    def test_caller_policy_defaults_to_audit_and_adds_the_callers_endpoints(self):
        for file, job_id, _, step, data in STEPS:
            if step.get("with", {}).get("egress-policy") != FROM_CALLER:
                continue
            with self.subTest(workflow=file, job=job_id):
                inputs = data["on"]["workflow_call"]["inputs"]
                # Callers use @main: one that passes nothing keeps auditing.
                self.assertEqual(inputs["egress-policy"]["default"], "audit")
                self.assertEqual(inputs["allowed-endpoints"]["default"], "")
                self.assertTrue(step["with"]["allowed-endpoints"].rstrip().endswith(CALLER_ENDPOINTS))

    def test_caller_commands_and_runtime_runners_keep_the_policy_input(self):
        jobs = {(file, job_id): (job, step) for file, job_id, job, step, _ in STEPS}
        for key in [
            ("nightly-check.yml", "synthetic"),
            ("pr-lint.yml", "lint"),
            ("docker-build.yml", "build"),
            ("gate.yml", "lint"),
        ]:
            with self.subTest(job=key):
                job, step = jobs[key]
                self.assertTrue(can_run_on_linux(job))
                self.assertEqual(step["with"]["egress-policy"], FROM_CALLER)

    def test_github_access_does_not_depend_on_domain_discovery(self):
        for file, job_id, _, step, _ in STEPS:
            if step["with"]["egress-policy"] not in ("block", FROM_CALLER):
                continue
            with self.subTest(workflow=file, job=job_id):
                required = {"github.com:443", "api.github.com:443"}
                if (file, job_id) == ("release.yml", "release"):
                    required.add("uploads.github.com:443")
                if (file, job_id) in {("publish-flatpak-oci.yml", "push"), ("release.yml", "flatpak"),
                                     ("docker-build.yml", "build"), ("docker-build.yml", "merge")}:
                    required.add("ghcr.io:443")
                self.assertSetEqual(required.difference(entries(step)), set())

    def test_freebsd_fixture_host_keeps_the_apt_mirrors_for_its_qemu_install(self):
        # The VM action apt-installs QEMU on the host; under block those mirrors must stay listed.
        apt_mirrors = {
            "archive.ubuntu.com:80", "archive.ubuntu.com:443",
            "azure.archive.ubuntu.com:80", "azure.archive.ubuntu.com:443",
            "ftp.tu-chemnitz.de:443",
            "mirrors.dotsrc.org:443", "mirrors.edge.kernel.org:443",
            "ports.ubuntu.com:80", "ports.ubuntu.com:443",
            "security.ubuntu.com:80", "security.ubuntu.com:443",
        }
        lists = {(file, job_id): set(entries(step)) for file, job_id, _, step, _ in STEPS}
        for key in [("cargo-runner-fixtures.yml", "freebsd")]:
            with self.subTest(job=key):
                self.assertSetEqual(apt_mirrors.difference(lists[key]), set())

    def test_optional_download_and_publication_paths_are_allowed(self):
        lists = {(file, job_id): set(entries(step)) for file, job_id, _, step, _ in STEPS}
        for key in [("freebsd.yml", "host-build"), ("freebsd.yml", "freebsd"), ("release.yml", "freebsd")]:
            with self.subTest(job=key):
                self.assertIn("archive.freebsd.org:443", lists[key])
        for key in [("publish-flatpak-oci.yml", "push"), ("release.yml", "flatpak")]:
            with self.subTest(job=key):
                for endpoint in ("auth.docker.io:443", "registry-1.docker.io:443"):
                    self.assertIn(endpoint, lists[key])

    def test_allow_lists_are_host_and_port(self):
        for file, job_id, _, step, _ in STEPS:
            listed = entries(step)
            with self.subTest(workflow=file, job=job_id):
                # A host without its port is not an entry Harden-Runner can match.
                for entry in listed:
                    self.assertRegex(entry, ENDPOINT)


if __name__ == "__main__":
    unittest.main()

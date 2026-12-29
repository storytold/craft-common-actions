"""nightly-macos.yml runs nightly.sh in a shell of the architecture it packages, runs every cargo
command natively, and records cargo's timings without changing any other argument. The two jobs of a
build in stages use one Nightly identity."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/nightly-macos.yml"


def build_step(name):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]["steps"]
    found = [step["run"] for step in steps if step.get("name") == name]
    assert len(found) == 1
    return found[0]


def run(script, *arguments, **options):
    return subprocess.run(["bash", "-c", script, "bash", *arguments], capture_output=True, text=True, **options)


class NightlyMacosTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # A space in the path checks that the real cargo's path is quoted.
        self.tools = self.root / "real tools"
        self.tools.mkdir()
        # Stands in for macOS's arch(1), so the tests also run on Linux.
        self.tool("arch", 'export SHELL_ARCH="${1#-}"\nshift\nexec "$@"\n')
        self.env = {**os.environ, "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}"}
        self.env.pop("SHELL_ARCH", None)

    def tool(self, name, body):
        path = self.tools / name
        path.write_text(f"#!/bin/bash\n{body}")
        path.chmod(0o755)

    def test_cargo_runs_natively_and_only_builds_get_the_timings_flag(self):
        self.tool("cargo", 'printf "%s:" "$SHELL_ARCH"\nprintf "<%s>" "$@"\nexit 7\n')
        path_file = self.root / "github-path"
        env = {**self.env, "RUNNER_TEMP": str(self.root), "GITHUB_PATH": str(path_file)}
        run(build_step("Run cargo natively and record the time of each crate"), env=env, check=True)
        # The state that the x86_64 build's script leaves for the cargo commands it runs.
        env["SHELL_ARCH"] = "x86_64"
        env["PATH"] = f"{path_file.read_text().strip()}{os.pathsep}{env['PATH']}"
        for arguments, expected in (
            (["build", "--locked", "-p", "two words"], "arm64:<build><--timings><--locked><-p><two words>"),
            (["metadata", "--locked"], "arm64:<metadata><--locked>"),
        ):
            with self.subTest(arguments=arguments):
                result = run('cargo "$@"', *arguments, env=env)
                self.assertEqual((result.stdout, result.returncode), (expected, 7))

    def test_nightly_script_runs_in_a_shell_of_the_architecture_it_packages(self):
        packaging = self.root / "packaging/macos"
        packaging.mkdir(parents=True)
        (packaging / "nightly.sh").write_text(
            'printf "%s,%s,%s" "${SHELL_ARCH:-native}" "$DEMO_BUILD_CHANNEL" "$*"\n')
        for nightly_arch, shell, stage, arguments in (
            ("aarch64", "native", "all", ""),
            ("x86_64", "x86_64", "all", ""),
            ("x86_64", "x86_64", "libraries", " --stage libraries"),
        ):
            with self.subTest(arch=nightly_arch, stage=stage):
                result = run(build_step("Run the app's Nightly script"), cwd=self.root, check=True,
                             env={**self.env, "PREFIX": "DEMO", "NIGHTLY_ARCH": nightly_arch,
                                  "NIGHTLY_STAGE": stage})
                self.assertEqual(result.stdout, f"{shell},nightly-v1,--arch {nightly_arch}{arguments}")

    def test_link_job_keeps_the_identity_of_the_libraries_job(self):
        self.tool("git", f"echo {'a' * 40}\n")
        self.tool("python3", "echo 1.2.3\n")
        self.tool("date", 'echo "$TODAY"\n')

        def identity(job, stage, today, attempt):
            files = {name: self.root / f"{job}-{name}" for name in ("GITHUB_ENV", "GITHUB_OUTPUT")}
            run(build_step("Prepare a Nightly identity for this commit"), cwd=self.root, check=True,
                env={**self.env, **{name: str(path) for name, path in files.items()}, "APP_NAME": "demo",
                     "RUNNER_TEMP": str(self.root), "GITHUB_RUN_NUMBER": "7", "GITHUB_RUN_ATTEMPT": attempt,
                     "NIGHTLY_ARCH": "aarch64", "NIGHTLY_STAGE": stage, "TODAY": today})
            return [path.read_text() for path in files.values()]

        libraries = identity("libraries", "libraries", "2026-01-01", "1")
        self.assertIn("DEMO_BUILD_DATE=2026-01-01\n", libraries[0])
        # The link job of a rerun starts on another day.
        self.assertEqual(identity("link", "link-package", "2026-01-02", "2"), libraries)
        self.assertNotEqual(identity("whole", "all", "2026-01-02", "2"), libraries)

    def test_both_stages_record_their_inputs_after_every_checkout(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        for job, next_mode in (("libraries", "save"), ("build", "restore")):
            with self.subTest(job=job):
                steps = jobs[job]["steps"]
                uses = [step.get("uses", "") for step in steps]
                handovers = [index for index, name in enumerate(uses) if "/build-stage-handover@" in name]
                self.assertEqual([steps[index]["with"]["mode"] for index in handovers], ["prepare", next_mode])
                self.assertEqual(steps[handovers[0]]["with"]["target"], "${{ matrix.arch }}-apple-darwin")
                sources = [index for index, name in enumerate(uses) if "checkout" in name or "rust-toolchain" in name]
                self.assertEqual(len(sources), 3)
                self.assertLess(max(sources), handovers[0])


if __name__ == "__main__":
    unittest.main()

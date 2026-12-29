"""nightly-macos.yml runs nightly.sh in a shell of the architecture it packages, runs every cargo
command natively, and records cargo's timings without changing any other argument."""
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
        for nightly_arch, shell in (("aarch64", "native"), ("x86_64", "x86_64")):
            with self.subTest(arch=nightly_arch):
                result = run(build_step("Build the unsigned Nightly bundle"), cwd=self.root, check=True,
                             env={**self.env, "PREFIX": "DEMO", "NIGHTLY_ARCH": nightly_arch})
                self.assertEqual(result.stdout, f"{shell},nightly-v1,--arch {nightly_arch}")


if __name__ == "__main__":
    unittest.main()

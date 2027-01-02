"""nightly-unsigned.yml normally compiles the Intel macOS app on Apple silicon: nightly.sh runs in an x86_64
shell, cargo runs natively, and the Intel job accepts only the archive that was compiled for it."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/nightly-unsigned.yml"


def step(job, name):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]
    found = [item["run"] for item in steps if item.get("name") == name]
    assert len(found) == 1
    return found[0]


class IntelCompileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # A space in the path checks that the real cargo's path is quoted.
        self.tools = self.root / "real tools"
        self.tools.mkdir()
        self.env = {**os.environ, "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}",
                    "RUNNER_TEMP": str(self.root)}
        self.env.pop("SHELL_ARCH", None)

    def tool(self, name, body):
        path = self.tools / name
        path.write_text(f"#!/bin/bash\n{body}")
        path.chmod(0o755)

    def run_step(self, job, name, **env):
        return subprocess.run(["bash", "-c", step(job, name)], capture_output=True, text=True,
                              cwd=self.root, env={**self.env, **env})

    def test_nightly_script_runs_as_x86_64_and_cargo_runs_natively(self):
        # Stands in for macOS's arch(1), so the test also runs on Linux.
        self.tool("arch", 'export SHELL_ARCH="${1#-}"\nshift\nexec "$@"\n')
        self.tool("python3", 'echo "export DEMO_BUILD_CHANNEL=nightly-v1"\n')
        self.tool("cargo", 'printf "cargo:%s:" "$SHELL_ARCH"\nprintf "<%s>" "$@"\nexit 7\n')
        packaging = self.root / "packaging/macos"
        packaging.mkdir(parents=True)
        (packaging / "nightly.sh").write_text(
            'echo "script:$SHELL_ARCH:$DEMO_BUILD_CHANNEL:$*"\ncargo build -p "two words"\n')
        result = self.run_step("compile-macos-intel", "Compile unsigned package only", NIGHTLY_APP="demo",
                               NIGHTLY_VERSION="1", NIGHTLY_SOURCE_COMMIT="2", NIGHTLY_BUILD_DATE="3")
        self.assertEqual(result.stdout,
                         "script:x86_64:nightly-v1:--arch x86_64\ncargo:arm64:<build><-p><two words>", result.stderr)
        self.assertEqual(result.returncode, 7)

    def test_loopcraft_builds_on_intel_without_translating_the_shell_or_cargo(self):
        self.tool("arch", "exit 17\n")
        self.tool("python3", 'echo "export LOOPCRAFT_BUILD_CHANNEL=nightly-v1"\n')
        self.tool("cargo", 'echo "cargo:$*"\nexit 7\n')
        packaging = self.root / "packaging/macos"
        packaging.mkdir(parents=True)
        (packaging / "nightly.sh").write_text('echo "$LOOPCRAFT_BUILD_CHANNEL:$*"\ncargo build\n')
        result = self.run_step("compile-macos-intel", "Compile unsigned package only", NIGHTLY_APP="loopcraft",
                               NIGHTLY_VERSION="1", NIGHTLY_SOURCE_COMMIT="2", NIGHTLY_BUILD_DATE="3")
        self.assertEqual(result.stdout, "nightly-v1:--arch x86_64\ncargo:build\n", result.stderr)
        self.assertEqual(result.returncode, 7)

    def test_intel_job_accepts_only_the_plan_and_the_archive_that_were_compiled(self):
        archive = self.root / "nightly-dist/macos-x86_64/demo.zip"
        plan = self.root / ".unsigned-plan/plan.json"
        compiled = {archive: "compiled archive", plan: "compiled plan"}
        for path, contents in compiled.items():
            path.parent.mkdir(parents=True)
            path.write_text(contents)
        output = self.root / "output"
        missing = self.run_step("compile-macos-intel", "Hash the plan and the compiled archive",
                                BUILT_ASSET="missing.zip", GITHUB_OUTPUT=str(output))
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(output.exists())
        hashed =self.run_step("compile-macos-intel", "Hash the plan and the compiled archive",
                               BUILT_ASSET="demo.zip", GITHUB_OUTPUT=str(output))
        self.assertEqual(hashed.returncode, 0, hashed.stderr)
        digests = dict(line.split("=") for line in output.read_text().splitlines())
        handed = {"PLAN_SHA256": digests["plan-sha256"], "ARCHIVE_SHA256": digests["archive-sha256"]}
        for changed, env, accepted in ((None, handed, True), (plan, handed, False), (archive, handed, False),
                                       (None, {**handed, "PLAN_SHA256": ""}, False),
                                       (None, {**handed, "ARCHIVE_SHA256": ""}, False)):
            with self.subTest(changed=changed and changed.name, env=env):
                for path, contents in compiled.items():
                    path.write_text("other" if path == changed else contents)
                result = self.run_step("build-macos-intel", "Require the archive that was compiled for this plan",
                                       BUILT_ASSET="demo.zip", **env)
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

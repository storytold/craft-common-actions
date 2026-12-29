"""actions/build-stage-handover: a second job that restores the target folder of the first one
compiles no crate again, although its checkout and its Cargo home are new."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "actions/build-stage-handover/handover.sh"
BUILD_SCRIPT = 'fn main() { println!("cargo::rerun-if-changed=data"); }\n'


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class BuildStageHandoverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # Cargo and git print resolved paths, and macOS's temporary folder is a symbolic link.
        self.root = Path(directory.name).resolve()
        self.cargo_home = self.root / "cargo-home"
        self.target = self.root / "work" / "target"
        self.archive = self.root / "artifact" / "target.tar.zst"
        self.env = {**os.environ, "CARGO_HOME": str(self.cargo_home), "CARGO_TARGET_DIR": str(self.target),
                    "CARGO_INCREMENTAL": "0"}
        for name in ("RUSTFLAGS", "RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_TARGET"):
            self.env.pop(name, None)

    def run_command(self, *command, cwd=None, check=True):
        result = subprocess.run([str(part) for part in command], cwd=cwd or self.root, env=self.env,
                                capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def handover(self, *arguments, cwd=None, check=True):
        return self.run_command("bash", SCRIPT, *arguments, cwd=cwd, check=check)

    def git(self, cwd, *arguments):
        return self.run_command("git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                                *arguments, cwd=cwd).stdout.strip()

    def commit_all(self, folder):
        self.git(folder, "init", "-q")
        self.git(folder, "add", "-A")
        self.git(folder, "commit", "-qm", "all")
        return self.git(folder, "rev-parse", "HEAD")

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("zstd"), "needs cargo and zstd")
    def test_second_job_compiles_no_crate_again(self):
        dependency = self.root / "dependency"
        write(dependency / "Cargo.toml", '[package]\nname = "dependency"\nversion = "0.1.0"\nedition = "2021"\n')
        write(dependency / "src/lib.rs", "")
        write(dependency / "build.rs", BUILD_SCRIPT)
        write(dependency / "data/file", "")
        revision = self.commit_all(dependency)
        origin = self.root / "origin"
        write(origin / "Cargo.toml",
              '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\n'
              f'dependency = {{ git = "{dependency.as_uri()}", rev = "{revision}" }}\n')
        write(origin / "src/main.rs", "fn main() {}\n")
        write(origin / "build.rs", BUILD_SCRIPT)
        write(origin / "data/file", "")
        self.run_command("cargo", "generate-lockfile", cwd=origin)
        self.commit_all(origin)

        checkout = self.root / "work" / "app"

        def start_job():
            for folder in (checkout, self.cargo_home, self.target):
                shutil.rmtree(folder, ignore_errors=True)
            self.git(self.root, "clone", "-q", origin, checkout)
            self.handover("prepare", cwd=checkout)

        start_job()
        first = self.run_command("cargo", "build", "--locked", "-v", cwd=checkout).stderr
        self.assertIn("Compiling dependency", first)
        self.assertIn("Compiling app", first)
        self.handover("pack", self.target, self.archive)

        start_job()
        self.handover("unpack", self.target, self.archive)
        second = self.run_command("cargo", "build", "--locked", "-v", cwd=checkout).stderr
        self.assertIn("Fresh dependency", second)
        self.assertIn("Fresh app", second)
        self.assertTrue(os.access(self.target / "debug" / "app", os.X_OK))

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_unpack_does_not_mix_two_builds(self):
        write(self.target / "file", "first")
        self.handover("pack", self.target, self.archive)
        write(self.target / "file", "second")
        refused = self.handover("unpack", self.target, self.archive, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already exists", refused.stderr)
        self.assertEqual((self.target / "file").read_text(), "second")

    @unittest.skipUnless(shutil.which("cargo"), "needs cargo")
    def test_prepare_refuses_a_target_folder_with_a_build(self):
        self.env.pop("CARGO_TARGET_DIR")
        self.env.pop("CARGO_BUILD_TARGET_DIR", None)
        write(self.root / "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
        write(self.root / ".cargo/config.toml", '[build]\ntarget-dir = "build-output"\n')
        source = self.root / "src/lib.rs"
        write(source, "")
        self.run_command("cargo", "generate-lockfile")
        self.env["CARGO_CACHE_RUSTC_INFO"] = "0"
        self.run_command("cargo", "build", "--locked")
        self.assertFalse((self.root / "build-output/.rustc_info.json").exists())
        before = source.stat().st_mtime_ns
        refused = self.handover("prepare", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already holds a build", refused.stderr)
        self.assertEqual(source.stat().st_mtime_ns, before)

    def test_pack_reports_a_missing_folder(self):
        refused = self.handover("pack", self.target, self.archive, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"{self.target} does not exist", refused.stderr)
        self.assertFalse(self.archive.exists())


if __name__ == "__main__":
    unittest.main()

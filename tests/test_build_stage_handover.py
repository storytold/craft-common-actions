"""actions/build-stage-handover: a second job that restores the target folder of the first one
compiles no crate again, although its checkout and its Cargo home are new. The restore fails when
the inputs of the two jobs differ."""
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
        self.inputs = self.root / "inputs.txt"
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
            self.handover("prepare", self.inputs, cwd=checkout)

        start_job()
        first = self.run_command("cargo", "build", "--locked", "-v", cwd=checkout).stderr
        self.assertIn("Compiling dependency", first)
        self.assertIn("Compiling app", first)
        self.handover("pack", self.target, self.archive, self.inputs)

        start_job()
        self.handover("unpack", self.target, self.archive, self.inputs)
        second = self.run_command("cargo", "build", "--locked", "-v", cwd=checkout).stderr
        self.assertIn("Fresh dependency", second)
        self.assertIn("Fresh app", second)
        self.assertTrue(os.access(self.target / "debug" / "app", os.X_OK))

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_unpack_does_not_mix_two_builds(self):
        write(self.inputs, "target: host\n")
        write(self.target / "file", "first")
        self.handover("pack", self.target, self.archive, self.inputs)
        write(self.target / "file", "second")
        refused = self.handover("unpack", self.target, self.archive, self.inputs, check=False)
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
        refused = self.handover("prepare", self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already holds a build", refused.stderr)
        self.assertEqual(source.stat().st_mtime_ns, before)

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("zstd"), "needs cargo and zstd")
    def test_restore_refuses_a_build_with_other_inputs(self):
        app = self.root / "work" / "app"
        fonts = app / "craft-fonts"
        write(app / "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
        write(app / "src/lib.rs", "")
        write(app / ".gitignore", "/craft-fonts\n")
        self.run_command("cargo", "generate-lockfile", cwd=app)
        app_commit = self.commit_all(app)
        write(fonts / "font", "first")
        fonts_commit = self.commit_all(fonts)
        first_target = "aarch64-apple-darwin"

        self.handover("prepare", self.inputs, first_target, cwd=app)
        recorded = self.inputs.read_text()
        for line in (f"target: {first_target}", f"commit of .: {app_commit}", f"commit of ./craft-fonts: {fonts_commit}",
                     self.run_command("rustc", "-vV").stdout.strip()):
            self.assertIn(line, recorded)
        write(self.target / "file", "first")
        self.handover("pack", self.target, self.archive, self.inputs)
        shutil.rmtree(self.target)

        def restore(target=first_target):
            self.handover("prepare", self.inputs, target, cwd=app)
            return self.handover("unpack", self.target, self.archive, self.inputs, check=False)

        def refuse(result, difference):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("the inputs of this job differ", result.stderr)
            self.assertIn(difference, result.stderr)
            self.assertFalse(self.target.exists())

        refuse(restore("x86_64-apple-darwin"), "+target: x86_64-apple-darwin")

        # The ref of the fonts checkout moved between the two jobs. The file times do not show it.
        write(fonts / "font", "other")
        self.git(fonts, "commit", "-qam", "moved")
        refuse(restore(), "+commit of ./craft-fonts: ")
        self.git(fonts, "checkout", "-q", fonts_commit)

        write(app / "src/lib.rs", "// changed\n")
        self.git(app, "commit", "-qam", "changed")
        refuse(restore(), "+commit of .: ")
        self.git(app, "checkout", "-q", app_commit)

        write(self.inputs, recorded.replace("release: ", "release: 0."))
        refuse(self.handover("unpack", self.target, self.archive, self.inputs, check=False), "+release: 0.")

        # Git's own tests use this variable for a checkout of another user, as in a container job.
        self.env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
        same = restore()
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertEqual((self.target / "file").read_text(), "first")

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_save_and_restore_need_the_recorded_inputs(self):
        write(self.target / "file", "first")
        refused = self.handover("pack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("run mode prepare first", refused.stderr)
        self.assertFalse(self.archive.exists())

        write(self.inputs, "target: host\n")
        self.handover("pack", self.target, self.archive, self.inputs)
        shutil.rmtree(self.target)
        self.inputs.unlink()
        refused = self.handover("unpack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("run mode prepare first", refused.stderr)

        write(self.inputs, "target: host\n")
        (self.archive.parent / "inputs.txt").unlink()
        refused = self.handover("unpack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("does not list the inputs", refused.stderr)
        self.assertFalse(self.target.exists())

    @unittest.skipUnless(shutil.which("cargo"), "needs cargo")
    def test_prepare_needs_a_git_checkout(self):
        write(self.root / "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
        write(self.root / "src/lib.rs", "")
        self.run_command("cargo", "generate-lockfile")
        refused = self.handover("prepare", self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is not the root of a Git checkout", refused.stderr)

    def test_pack_reports_a_missing_folder(self):
        refused = self.handover("pack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"{self.target} does not exist", refused.stderr)
        self.assertFalse(self.archive.exists())


if __name__ == "__main__":
    unittest.main()

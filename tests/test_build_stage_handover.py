"""actions/build-stage-handover: a second job that restores the target folder of the first one
compiles no crate again, although its checkout and its Cargo home are new. The restore fails when
the inputs of the two jobs differ. The first job can continue a build from a cache."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "actions/build-stage-handover/handover.sh"
# The full path: Windows looks in its system folder first, which can hold the bash of WSL.
BASH = shutil.which("bash")
BUILD_SCRIPT = 'fn main() { println!("cargo::rerun-if-changed=data"); }\n'
OLD = 978307200  # 2001-01-01


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())


def remove(folder):
    # Windows does not delete the read-only files of a Git repository.
    for path in folder.rglob("*") if os.name == "nt" else ():
        path.chmod(0o700)
    if folder.exists():
        shutil.rmtree(folder)


class BuildStageHandoverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # Cargo and git print resolved paths, and macOS's temporary folder is a symbolic link.
        self.root = Path(directory.name).resolve()
        self.cargo_home = self.root / "cargo-home"
        self.origin = self.root / "origin"
        self.checkout = self.root / "work" / "app"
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
        return self.run_command(BASH, SCRIPT, *arguments, cwd=cwd, check=check)

    def git(self, cwd, *arguments):
        return self.run_command("git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                                *arguments, cwd=cwd).stdout.strip()

    def commit_all(self, folder):
        self.git(folder, "init", "-q")
        self.git(folder, "add", "-A")
        self.git(folder, "commit", "-qm", "all")
        return self.git(folder, "rev-parse", "HEAD")

    def make_origin(self):
        """A repository with the crates app and member, and a Git dependency."""
        dependency = self.root / "dependency"
        write(dependency / "Cargo.toml", '[package]\nname = "dependency"\nversion = "0.1.0"\nedition = "2021"\n')
        write(dependency / "src/lib.rs", "")
        write(dependency / "build.rs", BUILD_SCRIPT)
        write(dependency / "data/file", "")
        revision = self.commit_all(dependency)
        write(self.origin / "Cargo.toml",
              '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\n'
              f'member = {{ path = "member" }}\ndependency = {{ git = "{dependency.as_uri()}", rev = "{revision}" }}\n')
        for source in ("src/main.rs", "examples/late.rs"):
            write(self.origin / source, 'fn main() { println!("first"); }\n')
        write(self.origin / "build.rs", BUILD_SCRIPT)
        write(self.origin / "data/file", "")
        write(self.origin / "member/Cargo.toml", '[package]\nname = "member"\nversion = "0.1.0"\nedition = "2021"\n')
        write(self.origin / "member/src/lib.rs", "")
        self.run_command("cargo", "generate-lockfile", cwd=self.origin)
        self.commit_all(self.origin)

    def start_job(self):
        """A new checkout and Cargo home, and no target folder, as on a new runner."""
        for folder in (self.target, self.checkout, self.cargo_home):
            remove(folder)
        self.git(self.root, "clone", "-q", self.origin, self.checkout)

    def build(self, *arguments):
        return self.run_command("cargo", "build", "--locked", "-v", *arguments, cwd=self.checkout).stderr

    def run_program(self, name):
        return self.run_command(self.target / "debug" / (f"{name}.exe" if os.name == "nt" else name)).stdout.strip()

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("zstd"), "needs cargo and zstd")
    def test_second_job_compiles_no_crate_again(self):
        self.make_origin()
        self.start_job()
        self.handover("prepare", self.inputs, cwd=self.checkout)
        first = self.build()
        for crate in ("dependency", "member", "app"):
            self.assertIn(f"Compiling {crate}", first)
        self.handover("pack", self.target, self.archive, self.inputs)

        self.start_job()
        self.handover("prepare", self.inputs, cwd=self.checkout)
        self.handover("unpack", self.target, self.archive, self.inputs)
        second = self.build()
        for crate in ("dependency", "member", "app"):
            self.assertIn(f"Fresh {crate}", second)
        self.assertEqual(self.run_program("app"), "first")

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("zstd"), "needs cargo and zstd")
    def test_first_job_continues_a_build_from_a_cache(self):
        # In the checkout, as most callers have it.
        self.target = self.checkout / "target"
        self.env["CARGO_TARGET_DIR"] = str(self.target)
        self.make_origin()
        self.start_job()
        self.build("--examples", "--bins")
        # Build scripts can clone repositories into the target folder. The second job has none of
        # them when it records its inputs.
        write(self.target / "clone/file", "")
        self.commit_all(self.target / "clone")
        cache = self.root / "cache"
        self.target.rename(cache)
        for source in ("src/main.rs", "examples/late.rs"):
            write(self.origin / source, 'fn main() { println!("changed"); }\n')
        self.git(self.origin, "commit", "-qam", "changed")

        # The first job: actions/restore-mtimes gives only the changed files a new time.
        self.start_job()
        for path in [self.checkout, *self.checkout.rglob("*")]:
            os.utime(path, (OLD, OLD))
        for source in ("src/main.rs", "examples/late.rs"):
            os.utime(self.checkout / source)
        cache.rename(self.target)
        self.handover("prepare", self.inputs, "", "true", cwd=self.checkout)
        first = self.build()
        self.assertIn("Fresh dependency", first)
        self.assertIn("Fresh member", first)
        self.assertIn("Compiling app", first)
        self.handover("pack", self.target, self.archive, self.inputs)

        # The second job. Its sources need the old time, so prepare must not get restored-build.
        self.start_job()
        self.handover("prepare", self.inputs, "", "true", cwd=self.checkout)
        refused = self.handover("unpack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("run mode prepare without restored-build before mode restore", refused.stderr)
        self.assertFalse(self.target.exists())
        self.handover("prepare", self.inputs, cwd=self.checkout)
        self.handover("unpack", self.target, self.archive, self.inputs, cwd=self.checkout)
        self.assertNotIn("Compiling", self.build())
        self.assertEqual(self.run_program("app"), "changed")
        self.assertFalse((self.archive.parent / "times.json").exists())
        self.handover("pack", self.target, self.archive, self.inputs)
        other_target = self.target.with_name("other-target")
        refused = self.handover("unpack", other_target, self.archive, self.inputs,
                                cwd=self.checkout, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("run mode prepare without restored-build before mode restore", refused.stderr)
        self.assertFalse(other_target.exists())

        # A third job builds the example, which only the cache has built. Its source changed since.
        self.start_job()
        self.handover("prepare", self.inputs, cwd=self.checkout)
        self.handover("unpack", self.target, self.archive, self.inputs, cwd=self.checkout)
        self.assertIn("Fresh member", self.build("--examples"))
        self.assertEqual(self.run_program("examples/late"), "changed")

    def test_prepare_refuses_another_value_of_restored_build(self):
        for value in ("yes", ""):
            refused = self.handover("prepare", self.inputs, "", value, check=False)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("restored-build must be true or false", refused.stderr)
            self.assertFalse(self.inputs.exists())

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

    @unittest.skipUnless(shutil.which("cargo"), "needs cargo")
    def test_prepare_with_a_separate_build_folder(self):
        build = self.checkout / "build-output"
        self.env["CARGO_BUILD_BUILD_DIR"] = str(build)
        write(self.checkout / "Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\n')
        write(self.checkout / "src/lib.rs", "")
        self.run_command("cargo", "generate-lockfile", cwd=self.checkout)
        metadata = self.run_command("cargo", "metadata", "--no-deps", "--format-version", "1",
                                    "--locked", cwd=self.checkout)
        if not json.loads(metadata.stdout).get("build_directory"):
            self.skipTest("cargo metadata does not report build_directory")
        commit = self.commit_all(self.checkout)
        outputs = self.checkout / "outputs"
        write(outputs / "clone/file", "")
        self.commit_all(outputs / "clone")
        if os.name == "nt":  # A symbolic link needs a privilege there.
            outputs.rename(build)
        else:
            build.symlink_to(outputs)
            (self.checkout / "sources").symlink_to("src")
            (self.checkout / "dangling").symlink_to("missing")
        # restore-mtimes gives most files the old time, which the next job needs too.
        os.utime(self.checkout / "src", (OLD, OLD))

        refused = self.handover("prepare", self.inputs, cwd=self.checkout, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("build-output already holds a build", refused.stderr)
        self.handover("prepare", self.inputs, "", "true", cwd=self.checkout)
        inputs = self.inputs.read_text()
        self.assertIn(f"commit of .: {commit}", inputs)
        self.assertNotIn("clone", inputs)
        times = json.loads(Path(f"{self.inputs}.times").read_text(encoding="utf-8"))
        self.assertIn("src/lib.rs", times)
        self.assertEqual(times["src"], OLD * 10**9)
        self.assertFalse(any("clone" in path for path in times))
        # Unpacking makes a real folder at the path of a link, and its time comes from the archive.
        self.assertNotIn(build.name, times)
        if os.name != "nt":
            self.assertLessEqual({"sources", "dangling"}, times.keys())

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

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_unpack_with_times_needs_a_git_checkout(self):
        write(self.inputs, "target: host\n")
        write(self.target / "file", "first")
        self.handover("pack", self.target, self.archive, self.inputs)
        write(self.archive.parent / "times.json", "{}")
        remove(self.target)

        refused = self.handover("unpack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is not the root of a Git checkout", refused.stderr)
        self.assertFalse(self.target.exists())

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_unpack_restores_times_for_paths_that_exist(self):
        (self.root / ".git").mkdir()
        write(self.inputs, "target: host\n")
        write(self.target / "file", "first")
        self.handover("pack", self.target, self.archive, self.inputs)
        remove(self.target)

        regular = self.root / "regular"
        write(regular, "")
        recorded_time = OLD * 1_000_000_000
        times = {"missing": recorded_time, regular.name: recorded_time}
        supports_link_times = os.utime in os.supports_follow_symlinks
        if supports_link_times:
            link_target = self.root / "link-target"
            write(link_target, "")
            os.utime(link_target, (OLD + 2, OLD + 2))
            target_time = link_target.stat().st_mtime_ns
            link = self.root / "link"
            link.symlink_to(link_target.name)
            times[link.name] = recorded_time
        write(self.archive.parent / "times.json", json.dumps(times))

        self.handover("unpack", self.target, self.archive, self.inputs)

        self.assertFalse(os.path.lexists(self.root / "missing"))
        self.assertEqual(regular.stat().st_mtime_ns, recorded_time)
        if supports_link_times:
            self.assertEqual(link.lstat().st_mtime_ns, recorded_time)
            self.assertEqual(link_target.stat().st_mtime_ns, target_time)

    def test_pack_reports_a_missing_folder(self):
        refused = self.handover("pack", self.target, self.archive, self.inputs, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"{self.target} does not exist", refused.stderr)
        self.assertFalse(self.archive.exists())


if __name__ == "__main__":
    unittest.main()

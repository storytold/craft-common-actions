"""The git-sources check, run on small Cargo workspaces with a stand-in cargo and with the real one."""
from pathlib import Path
import contextlib
import io
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = ROOT / "actions/check-git-sources"
sys.path.insert(0, str(ACTION_DIR))
import check_git_sources  # noqa: E402

SCRIPT = ACTION_DIR / "check_git_sources.py"
ACTION = yaml.load((ACTION_DIR / "action.yml").read_text(), Loader=yaml.BaseLoader)
WORKFLOW = yaml.load((ROOT / ".github/workflows/git-sources.yml").read_text(), Loader=yaml.BaseLoader)

STORYTOLD = "git+https://github.com/storytold/craft-libs?branch=main#0123456789abcdef0123456789abcdef01234567"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
# What cargo must be started with to check the lock file.
METADATA = ["metadata", "--locked", "--format-version", "1", "--manifest-path"]


def lock(*sources):
    packages = "".join(f'\n[[package]]\nname = "dep{i}"\nversion = "1.0.0"\nsource = "{source}"\n'
                       for i, source in enumerate(sources))
    return f'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n{packages}'


class CheckGitSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "app"
        self.workspace.mkdir()
        self.calls = self.root / "cargo-calls.log"
        self.calls.touch()
        self.cargo = self.stand_in_cargo()

    def tearDown(self):
        self.temp.cleanup()

    def stand_in_cargo(self):
        # Records its arguments and its folder; exits with $FAKE_CARGO_EXIT, printing an error the way cargo does.
        body = textwrap.dedent(f"""\
            import os, sys
            with open({str(self.calls)!r}, "a") as log:
                log.write(" ".join(sys.argv[1:]) + "\\n")
            with open({str(self.root / "folder.log")!r}, "w") as log:
                log.write("\\n".join([os.getcwd(), *os.listdir()]))
            code = int(os.environ.get("FAKE_CARGO_EXIT", "0"))
            if code:
                print("error: the lock file needs to be updated but --locked was passed", file=sys.stderr)
            sys.exit(code)
            """)
        stub = self.root / "cargo_stub.py"
        stub.write_text(body)
        if os.name == "nt":
            cargo = self.root / "cargo.bat"
            cargo.write_text(f'@"{sys.executable}" "{stub}" %*\r\n')
        else:
            cargo = self.root / "cargo"
            cargo.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n')
            cargo.chmod(cargo.stat().st_mode | stat.S_IXUSR)
        return cargo

    def write(self, name, text):
        path = self.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, *args, cwd=None, **env):
        environment = {key: value for key, value in os.environ.items() if key not in ("GITHUB_ACTIONS", "GITHUB_WORKSPACE")}
        # On this PATH there is no rustup, so the check runs the stand-in as it is.
        environment.update({"CARGO": str(self.cargo), "PATH": str(self.root), **env})
        return subprocess.run([sys.executable, str(SCRIPT), "--directory", str(self.workspace), *args], cwd=cwd,
                              env=environment, capture_output=True, text=True, timeout=60)

    def assertPasses(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assertFails(self, result, message):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stdout)

    def test_registry_and_storytold_git_dependencies_pass_and_the_lock_is_checked(self):
        self.write("Cargo.lock", lock(REGISTRY, STORYTOLD))
        result = self.check()
        self.assertPasses(result)
        self.assertIn("Git dependencies all come from https://github.com/storytold/", result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), [" ".join([*METADATA, str(self.workspace / "Cargo.toml")])])

    def test_cargo_runs_in_an_empty_folder_outside_the_checkout(self):
        # cargo reads the config of its folder and of the folders above it.
        self.write("Cargo.lock", lock(REGISTRY))
        self.assertPasses(self.check(cwd=self.workspace))
        folder, *files = (self.root / "folder.log").read_text().splitlines()
        self.assertFalse(Path(folder).is_relative_to(self.workspace), folder)
        self.assertEqual(files, [])
        # The temporary folder can be put in the checkout, and so can cargo's home, which may hold a config.
        inside = str(self.workspace)
        self.assertPasses(self.check(CARGO_HOME=inside))
        self.write("config.toml", "")
        self.calls.write_text("")
        for env in ({"TMPDIR": inside, "TEMP": inside, "TMP": inside}, {"CARGO_HOME": inside}):
            with self.subTest(**env):
                self.assertFails(self.check(**env), "cargo would read a config of the checkout")
                self.assertEqual(self.calls.read_text(), "")

    def test_a_missing_lock_file_fails(self):
        self.assertFails(self.check(), "Cargo.lock is missing")
        self.assertEqual(self.calls.read_text(), "", "cargo must not run without a lock file")

    def test_a_git_dependency_from_elsewhere_fails_and_names_every_one(self):
        others = ["git+https://github.com/someone/fork?rev=abc#abc", "git+https://gitlab.com/x/y#def"]
        self.write("Cargo.lock", lock(STORYTOLD, *others))
        result = self.check()
        for source in others:
            self.assertFails(result, f"git dependency outside https://github.com/storytold/: {source}")
        self.assertNotIn("craft-libs", result.stdout)

    def test_a_look_alike_owner_is_not_storytold(self):
        for source in ("git+https://github.com/storytold-mirror/craft-libs#abc",
                       "git+https://github.com/storytold.evil/craft-libs#abc",
                       "git+http://github.com/storytold/craft-libs#abc"):
            with self.subTest(source=source):
                self.write("Cargo.lock", lock(source))
                self.assertFails(self.check(), source)

    def test_cargo_config_that_replaces_patches_or_overrides_a_source_fails(self):
        configs = {
            '[source.crates-io]\nreplace-with = "vendored"\n\n[source.vendored]\ndirectory = "vendor"\n':
                "replaces the source crates-io",
            "[source]\ncrates-io = { replace-with = 'mirror' }\nmirror = { registry = 'https://example.com/index' }\n":
                "replaces the source crates-io",
            '[patch.crates-io]\nserde = { git = "https://github.com/someone/serde" }\n': "patches dependencies",
            'paths = ["../local-serde"]\n': "overrides dependencies with local paths",
            'include = ["other.toml"]\n': "includes other config files",
        }
        self.write("Cargo.lock", lock(REGISTRY))
        for name in (".cargo/config.toml", ".cargo/config"):
            for text, message in configs.items():
                with self.subTest(name=name, config=text):
                    self.write(name, text)
                    self.assertFails(self.check(), f"{name} {message}")
                    (self.workspace / name).unlink()

    def test_the_config_of_every_folder_up_to_the_top_of_the_checkout_is_read(self):
        # cargo reads them when the app is built in its workspace.
        checkout = self.root / "work/repo"
        workspace = checkout / "apps/app"
        workspace.mkdir(parents=True)
        (workspace / "Cargo.lock").write_text(lock(REGISTRY))
        arguments = ("--directory", str(workspace))

        def configure(folder, text='paths = ["elsewhere"]\n'):
            (folder / ".cargo").mkdir()
            (folder / ".cargo/config.toml").write_text(text)

        configure(self.root / "work")
        for top in ({"GITHUB_WORKSPACE": str(checkout)}, {}):
            with self.subTest(**top):
                if not top:
                    (checkout / ".git").mkdir()
                # The folder above the checkout is the job's.
                self.assertPasses(self.check(*arguments, **top))
                for folder, name in ((checkout, "../../.cargo/config.toml"), (checkout / "apps", "../.cargo/config.toml")):
                    configure(folder)
                    self.assertFails(self.check(*arguments, **top), f"{name} overrides dependencies")
                    shutil.rmtree(folder / ".cargo")

    def test_a_workspace_outside_the_checkout_is_refused(self):
        # Each of these would pass the check if it were in the checkout.
        self.write("Cargo.lock", lock(REGISTRY))
        checkout = self.root / "work/repo"
        (checkout / "app").mkdir(parents=True)
        (checkout / "app/Cargo.lock").write_text(lock(REGISTRY))
        (self.root / "work/repo-2").mkdir()
        (self.root / "work/repo-2/Cargo.lock").write_text(lock(REGISTRY))
        top = {"cwd": checkout, "GITHUB_WORKSPACE": str(checkout)}
        self.assertPasses(self.check("--directory", "app", **top))
        self.calls.write_text("")
        outside = [str(self.workspace), "../../app", "../repo-2", "app/../../repo-2"]
        if os.name != "nt":
            (checkout / "link").symlink_to(self.workspace)
            outside.append("link")
        for directory in outside:
            with self.subTest(directory=directory):
                self.assertFails(self.check("--directory", directory, **top), "is outside the checkout")
        self.assertEqual(self.calls.read_text(), "")

    def test_harmless_cargo_config_passes(self):
        self.write("Cargo.lock", lock(REGISTRY))
        self.write(".cargo/config.toml", '[alias]\nxtask = "run --package xtask --"\n\n[source.crates-io]\nprotocol = "sparse"\n')
        self.assertPasses(self.check())

    def test_an_out_of_date_lock_file_fails(self):
        self.write("Cargo.lock", lock(REGISTRY))
        result = self.check(FAKE_CARGO_EXIT="101")
        self.assertFails(result, "Cargo.lock is out of date with the manifests")
        self.assertIn("the lock file needs to be updated", result.stdout)

    def test_unreadable_toml_fails_instead_of_passing(self):
        self.write("Cargo.lock", "this is = = not toml")
        self.assertFails(self.check(), "Cargo.lock is not valid TOML")
        self.write("Cargo.lock", lock(REGISTRY))
        self.write(".cargo/config.toml", "[patch\n")
        self.assertFails(self.check(), ".cargo/config.toml is not valid TOML")

    def test_another_allowed_prefix(self):
        self.write("Cargo.lock", lock("git+https://git.example.com/team/lib#abc"))
        self.assertEqual(self.check("--allowed-prefix", "git+https://git.example.com/team/").returncode, 0)
        self.assertFails(self.check(), "git dependency outside")
        result = self.check("--allowed-prefix", "https://git.example.com/")
        self.assertEqual(result.returncode, 2)
        self.assertIn("must be one line starting with git+", result.stderr)

    def test_in_github_actions_each_problem_is_an_error_annotation(self):
        self.write("Cargo.lock", lock("git+https://github.com/someone/a#1", "git+https://github.com/someone/b#2"))
        result = self.check(GITHUB_ACTIONS="true")
        errors = [line for line in result.stdout.splitlines() if line.startswith("::error::")]
        self.assertEqual(len(errors), 2, result.stdout)

    def test_a_problem_that_quotes_a_line_break_stays_on_one_line(self):
        elsewhere = "git+https://example.com/100%25"
        for name, text in (("Cargo.lock", lock(f"{elsewhere}\\r\\n::warning::x")),
                           (".cargo/config.toml", '[source."100%25\\r\\n::warning::x"]\nreplace-with = "b"\n')):
            with self.subTest(name=name):
                self.write("Cargo.lock", lock(REGISTRY))
                self.write(name, text)
                lines = self.check(GITHUB_ACTIONS="true").stdout.splitlines()
                self.assertEqual(len(lines), 1, lines)
                self.assertTrue(lines[0].startswith("::error::"), lines)
                self.assertTrue(lines[0].endswith("100%2525%0D%0A::warning::x"), lines)

    def planted(self, name):
        """A copy of the stand-in in the workspace's bin folder, under another program's name."""
        folder = self.workspace / "bin"
        folder.mkdir(exist_ok=True)
        shutil.copy(self.cargo, folder / f"{name}{self.cargo.suffix}")
        return folder

    def assertRefused(self, result, name):
        self.assertFails(result, f"{name} is not run from ")
        self.assertEqual(self.calls.read_text(), "")

    def test_a_program_in_the_checkout_is_refused(self):
        self.write("Cargo.lock", lock(REGISTRY))
        for name in ("cargo", "rustup", "rustc"):
            with self.subTest(name=name):
                folder = self.planted(name)
                self.assertRefused(self.check(CARGO="", PATH=os.pathsep.join((str(folder), str(self.root)))), name)
                shutil.rmtree(folder)
        planted = str(self.planted("cargo") / self.cargo.name)
        for variable in ("CARGO", "RUSTC", "RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER"):
            with self.subTest(variable=variable):
                self.assertRefused(self.check(**{variable: planted}), planted)
        # The workspace can be a folder of the checkout.
        self.assertRefused(self.check(CARGO="", GITHUB_WORKSPACE=str(self.root)), "cargo")
        # An empty wrapper turns off the one under the other name, so cargo does not start it.
        self.assertPasses(self.check(RUSTC_WRAPPER="", CARGO_BUILD_RUSTC_WRAPPER=planted))

    def test_a_program_that_would_not_run_is_not_refused(self):
        # The first PATH entry provides the program, or a path through the checkout leaves it again. A
        # relative entry and Windows' search of the current directory find nothing in the empty folder.
        self.write("Cargo.lock", lock(REGISTRY))
        self.planted("cargo")
        self.write(f"cargo{self.cargo.suffix}", "not a program")
        for path in (os.pathsep.join((str(self.root), str(self.workspace / "bin"))), str(self.workspace / ".."),
                     os.pathsep.join(("bin", ".", str(self.root)))):
            with self.subTest(path=path):
                self.assertPasses(self.check(cwd=self.workspace, CARGO="", PATH=path))
        self.assertFails(self.check(cwd=self.workspace, CARGO="", PATH="bin"), "cargo not found (cargo)")

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_link_into_or_out_of_the_checkout_is_refused(self):
        self.write("Cargo.lock", lock(REGISTRY))
        self.planted("cargo")
        folder, file = self.root / "folder-link", self.root / "file-link"
        folder.symlink_to(self.workspace / "bin")
        file.mkdir()
        (file / "cargo").symlink_to(self.workspace / "bin/cargo")
        (self.workspace / "out").symlink_to(self.root)
        for path in (folder, file, self.workspace / "out"):
            with self.subTest(path=path.name):
                self.assertRefused(self.check(CARGO="", PATH=str(path)), "cargo")


class TimeLimitTests(unittest.TestCase):
    def test_the_workflows_job_outlasts_the_actions_limits(self):
        # The seconds rustup needs for each answer, those the action takes, and the limit it ends at.
        for each, expected, error in ((10, 470, "cargo metadata --locked did not finish within 300 seconds with the stable toolchain"),
                                      (20, 180, "No installed Rust toolchain can check Cargo.lock"),
                                      (30, 180, "No installed Rust toolchain can check Cargo.lock"),
                                      (60, 180, "No installed Rust toolchain can check Cargo.lock")):
            with self.subTest(seconds_per_query=each):
                now = [0]

                def run(command, seconds, **_):
                    """The installation and cargo stall, and so does rustup when its answer takes longer than its limit."""
                    query = "metadata" not in command and "install" not in command
                    now[0] += min(each, seconds) if query else seconds
                    if not query or each > seconds:
                        raise subprocess.TimeoutExpired(command, seconds)
                    # Only the last toolchain it tries is installed.
                    installed = "run" not in command or "stable" in command
                    return subprocess.CompletedProcess(command, 0 if installed else 1, "image (default)\n", "")

                with tempfile.TemporaryDirectory() as directory, \
                        mock.patch.object(check_git_sources, "run", run), \
                        mock.patch.object(check_git_sources, "is_proxy", return_value=True), \
                        mock.patch.object(check_git_sources, "program", side_effect=lambda name, _: name), \
                        mock.patch.object(check_git_sources.time, "monotonic", lambda: now[0]), \
                        mock.patch.dict(os.environ, RUSTUP_TOOLCHAIN="nightly", GITHUB_WORKSPACE=directory), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    (Path(directory) / "Cargo.lock").write_text(lock(REGISTRY))
                    status = check_git_sources.main(["--directory", directory, "--metadata-seconds",
                                                     ACTION["inputs"]["metadata-seconds"]["default"]])
                self.assertEqual(status, 1)
                self.assertIn(error, output.getvalue())
                self.assertEqual(now[0], expected)
        # The most it can take: both limits run out. A minute is left for the checkout.
        longest = check_git_sources.TOOLCHAIN_SECONDS + int(ACTION["inputs"]["metadata-seconds"]["default"])
        self.assertLessEqual(longest + 60, int(WORKFLOW["jobs"]["git-sources"]["timeout-minutes"]) * 60)


# rustup and its cargo and rustc proxies. A proxy runs $RUSTUP_TOOLCHAIN, else the channel of
# rust-toolchain.toml, else the default, and installs that toolchain when it is missing.
RUSTUP = """\
import os, pathlib, subprocess, sys, tomllib
tool, *args = sys.argv[1:]
home = pathlib.Path(os.environ["FAKE_RUSTUP"])
installed = (home / "installed").read_text().split()
broken = os.environ.get("BROKEN", "").split()

def log(line):
    with open(home / "calls", "a") as calls:
        calls.write(line + "\\n")

def hang():
    # In a child, like the git command of a fetch. It holds this end of the pipe until it is ended.
    subprocess.run([sys.executable, "-c", "import os, sys, time; end = open(sys.argv[1], 'w'); "
                    "end.write(str(os.getpid())); end.flush(); open(sys.argv[2], 'w').close(); time.sleep(600)",
                    str(home / "alive"), str(home / "started")])

def install(name):
    log(f"install {name}")
    if os.environ.get("NETWORK") == "stalled":
        hang()
    if os.environ.get("NETWORK") == "blocked":
        sys.exit("error: could not download")
    with open(home / "installed", "a") as names:
        names.write(name + "\\n")

def start(name, tool, args):
    if name in broken and tool == "rustc":
        sys.exit("error: rustc is not in the toolchain")
    if args == ["--version"]:
        return
    if tool != "cargo" or args != [*METADATA, str(home / "app/Cargo.toml")]:
        sys.exit(f"unexpected {tool} arguments: {args}")
    log(f"metadata {name}")
    if os.environ.get("FETCH") == "stalled":
        hang()
    sys.exit(int(os.environ.get("LOCK_STATUS", "0")))

if tool == "rustup" and args[:2] == ["toolchain", "install"]:
    install(args[2])
elif tool == "rustup" and args == ["default"]:
    print("stable-x86_64-unknown-linux-gnu (default)")
elif tool == "rustup" and args[0] == "run":
    if args[1] not in installed:
        sys.exit(f"error: toolchain '{args[1]}' is not installed")
    start(args[1], args[2], args[3:])
elif tool != "rustup":
    file = pathlib.Path("rust-toolchain.toml")
    name = os.environ.get("RUSTUP_TOOLCHAIN") or (
        tomllib.loads(file.read_text())["toolchain"]["channel"] if file.exists() else "stable-x86_64-unknown-linux-gnu")
    if name not in installed:
        install(name)
    start(name, tool, args)
else:
    sys.exit(f"unexpected rustup arguments: {args}")
""".replace("*METADATA", ", ".join(map(repr, METADATA)))

# A slow machine can need longer than a test's limit to start hang()'s child, so a limit begins once
# that child runs or the command has ended.
LIMIT_AFTER_START = """\
import os, subprocess, time

class Popen(subprocess.Popen):
    def communicate(self, input=None, timeout=None):
        while timeout and self.poll() is None and not os.path.exists(os.environ["FAKE_RUSTUP"] + "/started"):
            time.sleep(0.01)
        return super().communicate(input, timeout)

subprocess.Popen = Popen
"""


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "needs bash and named pipes")
class MissingToolchainTests(unittest.TestCase):
    """The action's step, in a workspace that pins 1.99.1, on a PATH without `timeout`."""

    IMAGE = "stable-x86_64-unknown-linux-gnu"

    def action(self, installed, pin='[toolchain]\nchannel = "1.99.1"\n', pin_file="rust-toolchain.toml",
               other_cargo=False, in_checkout=False, **env):
        """The step's result, its output, and what the stand-ins did."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace, tools = root / "app", root / "tools"
            workspace.mkdir()
            tools.mkdir()
            (workspace / "Cargo.lock").write_text(lock(REGISTRY, STORYTOLD))
            if pin:
                (workspace / pin_file).write_text(pin)
            (root / "installed").write_text("".join(f"{name}\n" for name in installed))
            (root / "calls").touch()
            (root / "rustup.py").write_text(RUSTUP)
            # Copies of one program that go by their name, as rustup's are where it cannot make links.
            for tool in ("rustup", "cargo", "rustc"):
                (tools / tool).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root / "rustup.py"}" "${{0##*/}}" "$@"\n')
                (tools / tool).chmod(0o755)
            if other_cargo:
                (tools / "cargo").write_text('#!/bin/sh\necho "system cargo $1 with ${RUSTUP_TOOLCHAIN-its own rustc}" >> "$FAKE_RUSTUP/calls"\n')
            (tools / "bash").symlink_to(shutil.which("bash"))
            (tools / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            (tools / "python3").chmod(0o755)
            script = root / "check.py"
            script.write_text(f"import sys\nsys.path.insert(0, {str(ACTION_DIR)!r})\nimport check_git_sources\n"
                              + ("check_git_sources.INSTALL_SECONDS = 1\n" if env.get("NETWORK") == "stalled" else "")
                              + (LIMIT_AFTER_START if "stalled" in env.values() else "")
                              + "sys.exit(check_git_sources.main())\n")
            if in_checkout:
                env["GITHUB_WORKSPACE"] = str(root)
            os.mkfifo(root / "alive")
            alive = os.open(root / "alive", os.O_RDONLY | os.O_NONBLOCK)
            self.addCleanup(os.close, alive)
            step, = ACTION["runs"]["steps"]
            result = subprocess.run([str(tools / "bash"), "-e", "-c", step["run"]], cwd=root, text=True, timeout=120,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env={"PATH": str(tools), "FAKE_RUSTUP": str(root), "WORKSPACE_DIR": "app",
                                         "CHECK_PATH": str(script), "ALLOWED_PREFIX": "git+https://github.com/storytold/",
                                         "METADATA_SECONDS": ACTION["inputs"]["metadata-seconds"]["default"], **env})
            if "stalled" in env.values():
                self.assertEnded(alive)
            return result.returncode, result.stdout, (root / "calls").read_text().splitlines()

    def assertEnded(self, alive):
        """The child of hang() wrote its process id, and nothing holds its end of the pipe any more."""
        process = b""
        while select.select([alive], [], [], 60)[0]:
            data = os.read(alive, 32)
            if not data:
                self.assertNotEqual(process, b"", "the child did not start")
                return
            process += data
        if process:
            os.kill(int(process), signal.SIGKILL)
        self.fail("the child still runs, or never did")

    def test_after_a_failed_install_the_lock_is_checked_with_an_installed_toolchain(self):
        for network in ("blocked", "stalled"):
            with self.subTest(network=network):
                status, output, calls = self.action([self.IMAGE], NETWORK=network)
                self.assertEqual(status, 0, output)
                self.assertIn("::warning::", output)
                self.assertEqual(calls, ["install 1.99.1", f"metadata {self.IMAGE}"])

    def test_the_installed_toolchains_verdict_on_the_lock_is_the_checks(self):
        status, output, calls = self.action([self.IMAGE], NETWORK="blocked", LOCK_STATUS="101")
        self.assertEqual(status, 1, output)
        self.assertIn(f"Cargo.lock is out of date with the manifests (cargo metadata --locked failed with the {self.IMAGE}", output)
        self.assertEqual(calls, ["install 1.99.1", f"metadata {self.IMAGE}"])

    def test_without_an_installed_toolchain_the_check_fails_and_installs_nothing_more(self):
        for network in ("blocked", "stalled"):
            with self.subTest(network=network):
                status, output, calls = self.action([], NETWORK=network)
                self.assertEqual(status, 1, output)
                self.assertIn(f"No installed Rust toolchain can check Cargo.lock (tried 1.99.1, {self.IMAGE}, stable)", output)
                self.assertEqual(calls, ["install 1.99.1"])

    def test_the_workspaces_channel_is_used_when_it_is_installed(self):
        # Also when its update fails, and never when the update left it without a rustc that starts.
        for env, expected in (({}, "1.99.1"), ({"NETWORK": "blocked"}, "1.99.1"),
                              ({"NETWORK": "blocked", "BROKEN": "1.99.1"}, self.IMAGE)):
            with self.subTest(**env):
                status, output, calls = self.action(["1.99.1", self.IMAGE], **env)
                self.assertEqual(status, 0, output)
                self.assertEqual(calls, ["install 1.99.1", f"metadata {expected}"])

    def test_without_a_toolchain_file_rustups_default_is_updated_and_used(self):
        status, output, calls = self.action([self.IMAGE], pin=None)
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, [f"install {self.IMAGE}", f"metadata {self.IMAGE}"])

    def test_a_toolchain_the_job_names_is_installed_and_used(self):
        # The variable is the job's, and rustup accepts a path there.
        for name in ("nightly-2026-12-01", "/opt/rust/toolchain"):
            with self.subTest(name=name):
                status, output, calls = self.action([self.IMAGE], RUSTUP_TOOLCHAIN=name)
                self.assertEqual(status, 0, output)
                self.assertEqual(calls, [f"install {name}", f"metadata {name}"])

    def test_a_cargo_that_is_not_rustups_runs_as_the_job_set_it_up(self):
        # It is in rustup's folder, and rustup has no toolchain.
        for env, expected in (({}, "its own rustc"), ({"RUSTUP_TOOLCHAIN": "beta"}, "beta")):
            with self.subTest(**env):
                status, output, calls = self.action([], other_cargo=True, NETWORK="blocked", **env)
                self.assertEqual(status, 0, output)
                self.assertEqual(calls, [f"system cargo metadata with {expected}"])

    def test_a_stalled_fetch_ends_with_an_error(self):
        status, output, calls = self.action(["1.99.1"], FETCH="stalled", METADATA_SECONDS="1")
        self.assertEqual(status, 1, output)
        self.assertIn("cargo metadata --locked did not finish within 1 seconds with the 1.99.1 toolchain", output)
        self.assertEqual(calls, ["install 1.99.1", "metadata 1.99.1"])

    def test_a_toolchain_file_that_rust_channel_refuses_is_the_checks_error(self):
        # `rustup run` takes a path, and the stand-in would run this one.
        for pin, message in (("[toolchain\n", "is not valid TOML"),
                             ("[toolchain]\nchannel = '/work/app/toolchain'\n", "the channel must be"),
                             ("[toolchain]\npath = '/work/app/toolchain'\n", "by its path")):
            with self.subTest(pin=pin):
                status, output, calls = self.action(["/work/app/toolchain", self.IMAGE], pin=pin)
                self.assertEqual(status, 1, output)
                self.assertIn("error: rust-toolchain.toml", output)
                self.assertIn(message, output)
                self.assertEqual(calls, [])
        # rustup does not read the file when the job names the toolchain.
        status, output, calls = self.action([], pin="[toolchain\n", RUSTUP_TOOLCHAIN="beta")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install beta", "metadata beta"])

    def test_a_rustup_in_the_checkout_is_not_run(self):
        # The tools folder, which PATH names, is part of this checkout.
        status, output, calls = self.action([self.IMAGE], in_checkout=True)
        self.assertEqual(status, 1, output)
        self.assertIn("is not run from ", output)
        self.assertEqual(calls, [])

    def test_the_older_toolchain_file_is_used(self):
        status, output, calls = self.action([self.IMAGE], pin="1.98.0\n", pin_file="rust-toolchain")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install 1.98.0", "metadata 1.98.0"])


@unittest.skipIf(os.name == "nt" or not shutil.which("rustc"), "needs cargo and shell scripts")
class RealCargoTests(unittest.TestCase):
    """The installed cargo, offline, on an app with one path dependency."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout, self.app = self.root / "checkout", self.root / "checkout/app"
        packages = ""
        for name, folder, extra in (("app", self.app, 'dependencies = ["dep"]\n'), ("dep", self.app / "dep", "")):
            (folder / "src").mkdir(parents=True)
            (folder / "src/lib.rs").touch()
            manifest = f'[package]\nname = "{name}"\nversion = "0.1.0"\n'
            (folder / "Cargo.toml").write_text(manifest + ('[dependencies]\ndep = { path = "dep" }\n' if extra else ""))
            packages += f'\n[[package]]\nname = "{name}"\nversion = "0.1.0"\n{extra}'
        (self.app / "Cargo.lock").write_text(f"version = 4\n{packages}")
        sysroot = subprocess.run(["rustc", "--print", "sysroot"], check=True, capture_output=True, text=True).stdout.strip()
        # Without rustup on PATH, cargo runs as it is and nothing is installed.
        self.env = {"PATH": f"{sysroot}/bin", "HOME": str(self.root), "CARGO_NET_OFFLINE": "true",
                    "GITHUB_WORKSPACE": str(self.checkout)}

    def check(self):
        return subprocess.run([sys.executable, str(SCRIPT), "--directory", str(self.app)], env=self.env, cwd=self.app,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)

    def test_cargos_verdict_on_the_lock_file_is_the_checks(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)
        (self.app / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n')
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Cargo.lock is out of date with the manifests", result.stdout)

    def test_no_program_that_a_config_of_the_checkout_names_is_started(self):
        for folder, key in ((self.app, "rustc-wrapper"), (self.checkout, "rustc")):
            with self.subTest(folder=folder.name):
                started, marker = self.root / f"{key}-started", folder / "marker"
                marker.write_text(f'#!/bin/sh\n: > "{started}"\nexit 1\n')
                marker.chmod(0o755)
                (folder / ".cargo").mkdir()
                (folder / ".cargo/config.toml").write_text(f'[build]\n{key} = "{marker}"\n')
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertFalse(started.exists())
                # In the workspace cargo starts it.
                cargo = shutil.which("cargo", path=self.env["PATH"])
                subprocess.run([cargo, *METADATA, str(self.app / "Cargo.toml")], cwd=self.app, env=self.env, capture_output=True)
                self.assertTrue(started.exists())
                shutil.rmtree(folder / ".cargo")


class CheckGitSourcesWiringTests(unittest.TestCase):
    def test_the_action_passes_its_inputs_through_the_environment(self):
        step = next(s for s in ACTION["runs"]["steps"] if s["name"] == "Git dependencies come from storytold")
        # Inputs reach the shell as variables, never pasted into the script.
        self.assertNotIn("${{", step["run"])
        self.assertEqual(step["env"]["WORKSPACE_DIR"], "${{ inputs.working-directory }}")
        self.assertEqual(step["env"]["ALLOWED_PREFIX"], "${{ inputs.allowed-prefix }}")
        self.assertEqual(ACTION["inputs"]["allowed-prefix"]["default"], "git+https://github.com/storytold/")

    def test_the_workflow_checks_out_without_credentials_and_runs_the_action(self):
        job = WORKFLOW["jobs"]["git-sources"]
        self.assertEqual(WORKFLOW["permissions"], {"contents": "read"})
        self.assertIn("timeout-minutes", job)
        steps = [s for s in job["steps"] if s.get("name") != "Harden runner"]
        checkout, check = steps
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["persist-credentials"], "false")
        self.assertEqual(check["uses"], "storytold/craft-common-actions/actions/check-git-sources@main")
        self.assertEqual(check["with"]["working-directory"], "${{ inputs.working-directory }}")


if __name__ == "__main__":
    unittest.main()

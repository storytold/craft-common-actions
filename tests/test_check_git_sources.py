"""The git-sources check, run on small Cargo workspaces with a stand-in cargo."""
from pathlib import Path
import ast
import ntpath
import os
import shutil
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
import deadline  # noqa: E402

SCRIPT = ACTION_DIR / "check_git_sources.py"
ACTION = yaml.load((ACTION_DIR / "action.yml").read_text(), Loader=yaml.BaseLoader)
WORKFLOW = yaml.load((ROOT / ".github/workflows/git-sources.yml").read_text(), Loader=yaml.BaseLoader)

STORYTOLD = "git+https://github.com/storytold/craft-libs?branch=main#0123456789abcdef0123456789abcdef01234567"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"


def lock(*sources):
    packages = "".join(f'\n[[package]]\nname = "dep{i}"\nversion = "1.0.0"\nsource = "{source}"\n'
                       for i, source in enumerate(sources))
    return f'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n{packages}'


class CheckGitSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "app"
        self.workspace.mkdir()
        self.calls = self.root / "cargo-calls.log"
        self.calls.touch()
        self.cargo = self.stand_in_cargo()

    def tearDown(self):
        self.temp.cleanup()

    def stand_in_cargo(self):
        # Records its arguments; exits with $FAKE_CARGO_EXIT, printing an error the way cargo does.
        body = textwrap.dedent(f"""\
            import os, sys
            with open({str(self.calls)!r}, "a") as log:
                log.write(" ".join(sys.argv[1:]) + "\\n")
            with open({str(self.root / "rustc.log")!r}, "w") as log:
                log.write(repr([os.environ.get(name) for name in ("RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS")]))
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
        environment = {key: value for key, value in environment.items() if value is not None}
        return subprocess.run([sys.executable, str(SCRIPT), "--directory", str(self.workspace), *args], cwd=cwd,
                              env=environment, capture_output=True, text=True, timeout=60)

    def assertFails(self, result, message):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stdout)

    def test_registry_and_storytold_git_dependencies_pass_and_the_lock_is_checked(self):
        self.write("Cargo.lock", lock(REGISTRY, STORYTOLD))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Git dependencies all come from https://github.com/storytold/", result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), ["metadata --locked --format-version 1"])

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
            '[registry]\nglobal-credential-providers = ["cargo:token"]\n': "names a credential provider",
            '[registries.team]\ncredential-provider = "cargo:token"\n': "names a credential provider",
            '[credential-alias]\nteam = ["provider"]\n': "names a credential provider",
            'include = ["other.toml"]\n': "includes other config files",
            '[env]\nLD_LIBRARY_PATH = "lib"\nCRAFT_FONTS_DIR = "fonts"\n': "sets LD_LIBRARY_PATH ([env])",
            '[env]\nPath = { value = "bin", force = true }\n': "sets Path ([env])",
        }
        self.write("Cargo.lock", lock(REGISTRY))
        for name in (".cargo/config.toml", ".cargo/config"):
            for text, message in configs.items():
                with self.subTest(name=name, config=text):
                    self.write(name, text)
                    self.assertFails(self.check(), f"{name} {message}")
                    (self.workspace / name).unlink()

    def test_harmless_cargo_config_passes(self):
        self.write("Cargo.lock", lock(REGISTRY))
        self.write(".cargo/config.toml", '[alias]\nxtask = "run --package xtask --"\n\n[source.crates-io]\nprotocol = "sparse"\n')
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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
        self.assertFails(result, f"{name}{self.cargo.suffix if '/' in name else ''} is not run from ")
        self.assertEqual(self.calls.read_text(), "")

    def test_a_program_in_the_checkout_is_refused(self):
        self.write("Cargo.lock", lock(REGISTRY))
        for name in ("cargo", "rustup", "rustc"):
            with self.subTest(name=name):
                folder = self.planted(name)
                self.assertRefused(self.check(CARGO="", PATH=os.pathsep.join((str(folder), str(self.root)))), name)
                shutil.rmtree(folder)
        self.assertRefused(self.check(CARGO=str(self.planted("cargo") / self.cargo.name)), "")
        # The workspace can be a folder of the checkout.
        self.assertRefused(self.check(CARGO="", GITHUB_WORKSPACE=str(self.root)), "cargo")

    def test_a_cargo_on_a_relative_path_entry_is_refused(self):
        self.write("Cargo.lock", lock(REGISTRY))
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(self.cargo, directory)
            self.assertRefused(self.check(cwd=directory, CARGO="", PATH=os.pathsep.join((".", str(self.root)))), "cargo")

    def test_a_relative_path_is_also_looked_up_in_the_workspace_cargo_runs_in(self):
        self.write("Cargo.lock", lock(REGISTRY))
        self.planted("rustc")
        self.assertRefused(self.check(cwd=self.root, PATH=os.pathsep.join(("bin", str(self.root)))), "rustc")
        self.assertRefused(self.check(cwd=self.root, RUSTC=f"bin/rustc{self.cargo.suffix}"), "bin/rustc")

    def test_a_program_that_would_not_run_is_not_refused(self):
        # The first PATH entry provides the program, or a path through the checkout leaves it again.
        self.write("Cargo.lock", lock(REGISTRY))
        self.planted("cargo")
        for path in (os.pathsep.join((str(self.root), "bin")), str(self.workspace / "..")):
            with self.subTest(path=path):
                result = self.check(CARGO="", PATH=path)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_link_into_or_out_of_the_checkout_is_refused(self):
        self.write("Cargo.lock", lock(REGISTRY))
        self.planted("cargo")
        links = self.root / "links"
        links.symlink_to(self.workspace / "bin")
        self.assertRefused(self.check(CARGO="", PATH=str(links)), "cargo")
        (self.workspace / "out").symlink_to(self.root)
        self.assertRefused(self.check(CARGO="", PATH=str(self.workspace / "out")), "cargo")

    @unittest.skipUnless(os.name == "nt", "Windows searches the current directory before PATH")
    def test_a_cargo_in_the_current_directory_is_refused_on_windows(self):
        self.write("Cargo.lock", lock(REGISTRY))
        self.assertRefused(self.check(cwd=self.planted("cargo"), CARGO=""), "cargo")

    def test_the_checkouts_config_does_not_choose_the_rustc_cargo_starts(self):
        # cargo reads these variables before build.rustc and the wrappers of .cargo/config.toml.
        self.write("Cargo.lock", lock(REGISTRY))
        unset = dict.fromkeys(("RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS"))
        job = {**unset, "RUSTC": "/opt/rustc", "RUSTC_WRAPPER": "sccache", "RUSTFLAGS": "-Dwarnings"}
        config_names = {**unset, **{f"CARGO_BUILD_{name}": value for name, value in job.items()}}
        for env, expected in ((unset, ["rustc", "", "", ""]), (job, ["/opt/rustc", "sccache", "", "-Dwarnings"]),
                              (config_names, ["/opt/rustc", "sccache", "", "-Dwarnings"])):
            with self.subTest(**env):
                self.assertEqual(self.check(**env).returncode, 0)
                self.assertEqual(ast.literal_eval((self.root / "rustc.log").read_text()), expected)

    def test_a_cargo_outside_the_checkout_runs(self):
        self.write("Cargo.lock", lock(REGISTRY))
        result = self.check(CARGO="", GITHUB_WORKSPACE=str(self.workspace))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["metadata --locked --format-version 1"])
        self.assertFails(self.check(CARGO="", PATH=str(self.workspace)), "cargo not found (cargo)")


class DeadlineTests(unittest.TestCase):
    def test_on_windows_the_command_is_ended_by_the_systems_taskkill(self):
        process = mock.Mock(pid=4321)
        with mock.patch.object(deadline.os, "name", "nt"), mock.patch.object(deadline.subprocess, "run") as run:
            deadline.stop(process)
        program, *arguments = run.call_args.args[0]
        self.assertTrue(ntpath.isabs(program), program)
        self.assertEqual(ntpath.basename(program), "taskkill.exe")
        self.assertEqual(arguments, ["/T", "/F", "/PID", "4321"])


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class InstallRustTests(unittest.TestCase):
    STEP = next(s for s in ACTION["runs"]["steps"] if s["name"] == "Install Rust")

    def install(self, workspace, rustup=True, status=0, deadline=ACTION_DIR / "deadline.py", **env):
        """Where the step runs the installer, or None when it does not, and what the step prints."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app").mkdir()
            tools = root / "tools"
            tools.mkdir()
            (root / "install.sh").write_text(f'basename "$PWD" > "$RAN"\nexit {status}\n')
            if rustup:
                (tools / "rustup").write_text("#!/bin/sh\n")
                (tools / "rustup").chmod(0o755)
            for tool in ("bash", "basename", "python3"):
                (tools / tool).symlink_to(shutil.which(tool))
            result = subprocess.run([str(tools / "bash"), "-e", "-c", self.STEP["run"]], cwd=root, capture_output=True, text=True,
                                    env={"PATH": str(tools), "INSTALL": str(root / "install.sh"),
                                         "DEADLINE": str(deadline), "CHECK_PATH": str(SCRIPT),
                                         "WORKSPACE_DIR": workspace, "RAN": str(root / "ran"), **env})
            self.assertEqual(result.returncode, 0, result.stderr)
            return (root / "ran").read_text().strip() if (root / "ran").exists() else None, result.stdout

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_the_workspaces_channel_is_installed_when_there_is_one_to_install(self):
        self.assertEqual(self.install("app"), ("app", ""))
        self.assertEqual(self.install("missing"), (None, ""))
        self.assertEqual(self.install("app", rustup=False), (None, ""))

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_failed_install_warns_and_leaves_the_check_to_run(self):
        ran, output = self.install("app", status=1)
        self.assertEqual(ran, "app")
        self.assertIn("::warning::", output)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_the_program_with_a_deadline_is_named_by_its_full_path(self):
        # The step is in the workspace, where Python on Windows would look for a bare name first.
        with tempfile.TemporaryDirectory() as directory:
            show = Path(directory) / "show.py"
            show.write_text("import sys\nprint(sys.argv[2])\n")
            for env in ({}, {"RUSTUP_TOOLCHAIN": "beta"}):
                with self.subTest(**env):
                    self.assertTrue(os.path.isabs(self.install("app", deadline=show, **env)[1].strip()))


# rustup and its cargo and rustc proxies. A proxy runs $RUSTUP_TOOLCHAIN, else the channel of
# rust-toolchain.toml, else the default, and installs that toolchain when it is missing.
RUSTUP = """\
import os, pathlib, subprocess, sys, time, tomllib
tool, *args = sys.argv[1:]
home = pathlib.Path(os.environ["FAKE_RUSTUP"])
installed = (home / "installed").read_text().split()
broken = os.environ.get("BROKEN", "").split()

def log(line):
    with open(home / "calls", "a") as calls:
        calls.write(line + "\\n")

def hang():
    # In a child that keeps this process's output open, like the git command of a fetch.
    subprocess.run([sys.executable, "-c", "import time; time.sleep(600)"])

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
    if args[:1] == ["metadata"]:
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
"""


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "needs bash and symbolic links")
class MissingToolchainTests(unittest.TestCase):
    """Both steps of the action, in a workspace that pins 1.99.1, on a PATH without `timeout`."""

    IMAGE = "stable-x86_64-unknown-linux-gnu"

    def action(self, installed, limits=None, pin='[toolchain]\nchannel = "1.99.1"\n', pin_file="rust-toolchain.toml",
               other_cargo=False, in_checkout=False, **env):
        """The check's result, its output with the install step's, and what the stand-ins did."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, tools = root / "app", root / "tools"
            workspace.mkdir()
            tools.mkdir()
            (workspace / "Cargo.lock").write_text(lock(REGISTRY, STORYTOLD))
            if pin:
                (workspace / pin_file).write_text(pin)
            (root / "installed").write_text("".join(f"{name}\n" for name in installed))
            (root / "calls").touch()
            (root / "rustup.py").write_text(RUSTUP)
            for tool in ("rustup", "cargo", "rustc"):
                (tools / tool).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root / "rustup.py"}" {tool} "$@"\n')
                (tools / tool).chmod(0o755)
            for tool in ("bash", "dirname", "sed"):
                (tools / tool).symlink_to(shutil.which(tool))
            (tools / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            (tools / "python3").chmod(0o755)
            path = str(tools)
            if other_cargo:
                system = root / "system"
                system.mkdir()
                (system / "cargo").write_text('#!/bin/sh\necho "system cargo $1" >> "$FAKE_RUSTUP/calls"\n')
                (system / "cargo").chmod(0o755)
                path = f"{system}{os.pathsep}{tools}"
            if in_checkout:
                env["GITHUB_WORKSPACE"] = str(root)
            output = ""
            for step in ACTION["runs"]["steps"]:
                script = step["run"]
                for old, new in (limits or {}).items():
                    script = script.replace(old, new)
                # A process the deadline leaves behind keeps the output open and runs into this timeout.
                result = subprocess.run([str(tools / "bash"), "-e", "-c", script], cwd=root, text=True, timeout=60,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        env={"PATH": path, "FAKE_RUSTUP": str(root), "WORKSPACE_DIR": "app",
                                             "DEADLINE": str(ACTION_DIR / "deadline.py"), "CHECK_PATH": str(SCRIPT),
                                             "INSTALL": str(ROOT / "actions/rust-channel/install.sh"),
                                             "ALLOWED_PREFIX": "git+https://github.com/storytold/",
                                             "METADATA_SECONDS": ACTION["inputs"]["metadata-seconds"]["default"], **env})
                output += result.stdout
            return result.returncode, output, (root / "calls").read_text().splitlines()

    def test_after_a_failed_install_the_lock_is_checked_with_an_installed_toolchain(self):
        for network, limits in (("blocked", None), ("stalled", {" 120 ": " 1 "})):
            with self.subTest(network=network):
                status, output, calls = self.action([self.IMAGE], limits, NETWORK=network)
                self.assertEqual(status, 0, output)
                self.assertIn("::warning::", output)
                self.assertEqual(calls, ["install 1.99.1", f"metadata {self.IMAGE}"])

    def test_the_installed_toolchains_verdict_on_the_lock_is_the_checks(self):
        status, output, calls = self.action([self.IMAGE], NETWORK="blocked", LOCK_STATUS="101")
        self.assertEqual(status, 1, output)
        self.assertIn(f"Cargo.lock is out of date with the manifests (cargo metadata --locked failed with the {self.IMAGE}", output)
        self.assertEqual(calls, ["install 1.99.1", f"metadata {self.IMAGE}"])

    def test_without_an_installed_toolchain_the_check_fails_and_installs_nothing(self):
        for network, limits in (("blocked", None), ("stalled", {" 120 ": " 1 "})):
            with self.subTest(network=network):
                status, output, calls = self.action([], limits, NETWORK=network)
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

    def test_without_a_toolchain_file_rustups_default_is_used(self):
        # The stand-in keeps the updated stable beside the default, which a job can set to another one.
        status, output, calls = self.action([self.IMAGE], pin=None)
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install stable", f"metadata {self.IMAGE}"])

    def test_a_toolchain_the_job_names_is_installed_and_used(self):
        status, output, calls = self.action([self.IMAGE], RUSTUP_TOOLCHAIN="nightly-2026-12-01")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install nightly-2026-12-01", "metadata nightly-2026-12-01"])

    def test_a_cargo_that_is_not_rustups_needs_no_toolchain(self):
        status, output, calls = self.action([], other_cargo=True, NETWORK="blocked")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install 1.99.1", "system cargo metadata"])

    def test_a_stalled_fetch_ends_with_an_error(self):
        status, output, calls = self.action(["1.99.1"], FETCH="stalled", METADATA_SECONDS="1")
        self.assertEqual(status, 1, output)
        self.assertIn("cargo metadata --locked did not finish within 1 seconds with the 1.99.1 toolchain", output)
        self.assertEqual(calls, ["install 1.99.1", "metadata 1.99.1"])

    def test_an_unreadable_toolchain_file_is_the_checks_error(self):
        status, output, calls = self.action([self.IMAGE], pin="[toolchain\n")
        self.assertEqual(status, 1, output)
        self.assertIn("rust-toolchain.toml is not valid TOML", output)
        self.assertEqual(calls, [])
        # rustup does not read the file when the job names the toolchain.
        status, output, calls = self.action([], pin="[toolchain\n", RUSTUP_TOOLCHAIN="beta")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install beta", "metadata beta"])

    def test_a_toolchain_file_that_names_a_path_is_refused(self):
        # `rustup run` takes a path, and the stand-in would run this one.
        for pin in ("[toolchain]\nchannel = '/work/app/toolchain'\n", "[toolchain]\npath = '/work/app/toolchain'\n"):
            for other_cargo in (False, True):
                with self.subTest(pin=pin, other_cargo=other_cargo):
                    status, output, calls = self.action(["/work/app/toolchain", self.IMAGE], pin=pin, other_cargo=other_cargo)
                    self.assertEqual(status, 1, output)
                    self.assertIn("error: rust-toolchain.toml", output)
                    self.assertEqual(calls, [])

    def test_a_rustup_in_the_checkout_is_not_run_by_either_step(self):
        # The tools folder, which PATH names, is part of this checkout.
        status, output, calls = self.action([self.IMAGE], in_checkout=True)
        self.assertEqual(status, 1, output)
        self.assertIn("is not run from ", output)
        self.assertEqual(calls, [])

    def test_a_job_can_name_a_toolchain_by_its_path(self):
        # The variable is the job's, and rustup accepts a path there.
        path = "/opt/rust/toolchain"
        status, output, calls = self.action([path], RUSTUP_TOOLCHAIN=path, NETWORK="blocked")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, [f"install {path}", f"metadata {path}"])

    def test_the_older_toolchain_file_is_used(self):
        status, output, calls = self.action([self.IMAGE], pin="1.98.0\n", pin_file="rust-toolchain")
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["install 1.98.0", "metadata 1.98.0"])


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

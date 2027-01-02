"""freebsd.yml's host-build: the FreeBSD build on the Linux runner and the test run in the guest."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from unittest import mock

import yaml

from test_gate import Expression

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "actions/freebsd-host-build"
DATA = yaml.load((ROOT / ".github/workflows/freebsd.yml").read_text(), Loader=yaml.BaseLoader)
HOST, GUEST = DATA["jobs"]["host-build"], DATA["jobs"]["freebsd"]


def load(name):
    spec = importlib.util.spec_from_file_location(f"freebsd_host_build_{name}", ACTION / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sysroot, nextest_args = load("sysroot"), load("nextest_args")


def step(job, name):
    return next(s for s in job["steps"] if s.get("name") == name)


class SplitTests(unittest.TestCase):
    def split(self, text):
        archive, run, _ = nextest_args.split(text)
        return archive, run

    def test_doc_tests_get_cargos_arguments_unless_targets_or_a_test_are_selected(self):
        for text, expected in (("", []), ("-j2 --features a -- --skip slow", ["-j2", "--features", "a"]), ("--lib", None),
                               ("--test=it", None), ("--all-targets", None), ("name", None)):
            with self.subTest(text=text):
                self.assertEqual(nextest_args.split(text)[2], expected)

    def test_build_options_go_to_the_archive_and_the_rest_to_the_run(self):
        config = """--config 'build.rustc-wrapper="packaging/freebsd/rustc-wrapper.py"'"""
        value = 'build.rustc-wrapper="packaging/freebsd/rustc-wrapper.py"'
        cases = {
            "": ([], []),
            f"{config} --no-fail-fast": (["--config", value], ["--no-fail-fast"]),
            "-j 2 -p app --features a,b": (["--build-jobs", "2", "-p", "app", "--features", "a,b"], []),
            "-j2 --jobs=3 --profile ci -vv --quiet": (
                ["--build-jobs", "2", "--build-jobs", "3", "--cargo-profile", "ci", "--cargo-verbose", "--cargo-verbose",
                 "--cargo-quiet"], []),
            "--exclude app --lib --test it": (["--exclude", "app", "--lib", "--test", "it"], []),
            "--test": (["--test"], []),
            "name -- --exact --test-threads 2 --skip slow": (
                [], ["--test-threads", "2", "--", "name", "--exact", "--skip", "slow"]),
            "-- --test-threads=3 --skip=slow --ignored": (
                [], ["--test-threads", "3", "--", "--skip", "slow", "--ignored"]),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.split(text), expected)

    def test_arguments_the_split_cannot_honor_are_errors(self):
        for text in ("--doc", "--no-run", "--target x", "--target=x", "--target-dir=/x", "--manifest-path x", "--config env.A=1", "--config=env.A=1",
                     "--config 'env = {}'", "--config ci.toml", """--config 'build.target-dir="/x"'""",
                     """--config '"build".target-dir="/x"'""", """--config 'build={target-dir="/x"}'""", "one two", "-- --report-time",
                     "-p", "-- --skip", "-- --test-threads"):
            with self.subTest(text=text), self.assertRaises(nextest_args.ArgumentError):
                self.split(text)

    def test_writes_both_arrays_for_the_later_steps(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            env = {"GITHUB_OUTPUT": str(output), "CARGO_TEST_EXTRA_ARGS": "-p app --no-fail-fast"}
            with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(nextest_args.main(), 0)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual({k: json.loads(v) for k, v in values.items()}, {
                "archive": ["-p", "app"], "run": ["--no-fail-fast"], "doc": ["-p", "app", "--no-fail-fast"]})


class PackageTests(unittest.TestCase):
    CATALOG = [
        {"name": "gtk3", "version": "3", "deps": {"glib": {"version": "2"}}},
        {"name": "glib", "version": "1", "deps": {}},
        {"name": "glib", "version": "2", "deps": {"gtk3": {"version": "3"}}},
        {"name": "glib", "version": "3", "deps": {}},
    ]

    def test_resolves_the_dependency_versions(self):
        catalog = sysroot.read_catalog(json.dumps(package) for package in self.CATALOG)
        resolved = [(p["name"], p["version"]) for p in sysroot.resolve(catalog, ["gtk3"])]
        self.assertEqual(resolved, [("glib", "2"), ("gtk3", "3")])
        # pkg(8) installs the repository's version when the one a package was built with is gone.
        catalog["app"] = [{"name": "app", "version": "1", "deps": {"glib": {"version": "0"}}}]
        self.assertEqual([p["version"] for p in sysroot.resolve(catalog, ["app"])], ["1", "3"])
        with self.assertRaisesRegex(sysroot.SysrootError, "no package named missing"):
            sysroot.resolve(catalog, ["missing"])

    def test_package_checksums(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package"
            path.write_bytes(b"package")
            current = sysroot.package_checksum(path)
            # 512 bits in five-bit digits after the version.
            self.assertRegex(current, r"^2\$[a-z0-9]{103}$")
            legacy = hashlib.sha256(b"package").hexdigest()
            for expected in (current, legacy):
                self.assertTrue(sysroot.check_package(path, expected))
            for expected in ("", "2$", legacy[:-1], "0" * 64, current[:-1]):
                self.assertFalse(sysroot.check_package(path, expected), expected)
            path.write_bytes(b"changed")
            for expected in (current, legacy):
                self.assertFalse(sysroot.check_package(path, expected))

    def test_release_names(self):
        for value in ("15.1", "15.1-STABLE", "15.1-RELEASE"):
            self.assertEqual(sysroot.release_version(value), "15.1")
        for value in ("", "15", "15.1/..", "15.1 x", "15.1-BETA1", "main"):
            with self.subTest(value=value), self.assertRaises(sysroot.SysrootError):
                sysroot.release_version(value)


@unittest.skipUnless(shutil.which("openssl") and shutil.which("zstd"), "needs openssl and zstd")
class SysrootTests(unittest.TestCase):
    """make_sysroot against a release server and package repository in a folder."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.files = {}
        self.key = self.work / "key.pem"
        subprocess.run(["openssl", "genrsa", "-out", self.key, "2048"], check=True, capture_output=True)
        self.public = subprocess.run(["openssl", "rsa", "-in", self.key, "-pubout"], check=True, capture_output=True).stdout
        self.publish()

    def archive(self, members):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name, content in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        return data.getvalue()

    def zstd(self, data):
        return subprocess.run(["zstd", "-q", "-c"], input=data, check=True, capture_output=True).stdout

    def publish(self, fingerprint=None, server=None, signed=None):
        server = server or sysroot.RELEASES
        fingerprint = fingerprint or hashlib.sha256(self.public).hexdigest()
        base = self.archive({
            "./usr/include/stdio.h": b"base",
            "./lib/libc.so.7": b"base",
            "./usr/lib/libc.so": b"base",
            "./usr/libdata/pkgconfig/zlib.pc": b"base",
            "./usr/share/keys/pkg/trusted/key": f'function: "sha256"\nfingerprint: "{fingerprint}"\n'.encode(),
            "./etc/passwd": b"not part of the sysroot",
        })
        package = self.zstd(self.archive({"+MANIFEST": b"{}", "/usr/local/lib/libX11.so": b"package"}))
        path = self.work / "package"
        path.write_bytes(package)
        catalog = json.dumps({"name": "libX11", "version": "1", "deps": {}, "repopath": "All/libX11~2$a.pkg",
                              "sum": sysroot.package_checksum(path)}).encode()
        digest = signed or hashlib.sha256(catalog).hexdigest().encode()
        signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key], input=digest, check=True,
                                   capture_output=True).stdout
        repository = f"{sysroot.PACKAGES}/FreeBSD:15:amd64/quarterly"
        release = f"{server}/amd64/amd64/15.1-RELEASE"
        self.files = {
            f"{release}/MANIFEST": f"base.txz\t{hashlib.sha256(base).hexdigest()}\t1\tbase\n".encode(),
            f"{release}/base.txz": base,
            f"{repository}/packagesite.pkg": self.zstd(self.archive({
                "packagesite.yaml": catalog, "packagesite.yaml.pub": self.public, "packagesite.yaml.sig": signature})),
            f"{repository}/All/libX11~2%24a.pkg": package,
        }

    def make(self, root="root"):
        def fetch(url, destination, missing_ok=False):
            if url in self.files:
                Path(destination).write_bytes(self.files[url])
                return True
            if missing_ok:
                return False
            raise sysroot.SysrootError(f"could not fetch {url}")

        with mock.patch.object(sysroot, "fetch", fetch), mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()):
            return sysroot.make_sysroot("x86_64", "15.1-STABLE", self.work / root, ["libX11"])

    def change(self, suffix, data):
        url = next(url for url in self.files if url.endswith(suffix))
        self.files[url] = data

    def test_base_and_package_files_reach_the_sysroot(self):
        environment = self.make()
        tree = self.work / "root/sysroot"
        files = sorted(str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file())
        self.assertEqual(files, ["lib/libc.so.7", "usr/include/stdio.h", "usr/lib/libc.so", "usr/libdata/pkgconfig/zlib.pc",
                                 "usr/local/lib/libX11.so", "usr/share/keys/pkg/trusted/key"])
        self.assertEqual(sorted(p.name for p in (self.work / "root").iterdir()), ["c++", "cc", "sysroot"])
        self.assertEqual(environment["CARGO_BUILD_TARGET"], "x86_64-unknown-freebsd")
        for name in ("CARGO_TARGET_X86_64_UNKNOWN_FREEBSD_LINKER", "CC_x86_64_unknown_freebsd", "CXX_x86_64_unknown_freebsd"):
            self.assertTrue(os.access(environment[name], os.X_OK), name)
        # The host's own pkg-config lookups stay as they are.
        self.assertEqual([name for name in environment if name.startswith("PKG_CONFIG") and not name.endswith("_x86_64_unknown_freebsd")], [])

    def test_the_wrappers_pass_the_target_and_the_arguments(self):
        environment = self.make()
        tools = self.work / "tools"
        tools.mkdir()
        for name in ("clang", "clang++"):
            (tools / name).write_text('#!/bin/sh\nprintf "%s\\n" "$0" "$@"\n')
            (tools / name).chmod(0o755)
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}
        for variable, compiler in (("CC", "clang"), ("CXX", "clang++")):
            lines = subprocess.run([environment[f"{variable}_x86_64_unknown_freebsd"], "-c", "a b.c"], env=env, check=True,
                                   capture_output=True, text=True).stdout.splitlines()
            self.assertEqual(Path(lines[0]).name, compiler)
            self.assertIn("--target=x86_64-unknown-freebsd15.1", lines)
            self.assertIn(f"--sysroot={self.work}/root/sysroot", lines)
            self.assertEqual(lines[-2:], ["-c", "a b.c"])

    def test_a_release_moved_to_the_archive_is_found_there(self):
        self.publish(server=sysroot.ARCHIVE)
        self.assertTrue(self.make())
        self.files = {url: data for url, data in self.files.items() if "RELEASE" not in url}
        with self.assertRaisesRegex(sysroot.SysrootError, "no FreeBSD 15.1-RELEASE"):
            self.make("second")

    def test_a_retry_leaves_no_file_of_the_first_package_set(self):
        self.publish()
        second = dict(self.files)
        repository = f"{sysroot.PACKAGES}/FreeBSD:15:amd64/quarterly"
        old = self.zstd(self.archive({"+MANIFEST": b"{}", "/usr/local/lib/libOld.so": b"old"}))
        broken = b"not an archive"
        entries = []
        for name, data in (("libOld", old), ("libX11", second[f"{repository}/All/libX11~2%24a.pkg"]), ("zbroken", broken)):
            path = self.work / name
            path.write_bytes(data)
            deps = {"libOld": {"version": "1"}, "zbroken": {"version": "1"}} if name == "libX11" else {}
            entries.append(json.dumps({"name": name, "version": "1", "deps": deps, "repopath": f"All/{name}.pkg",
                                       "sum": sysroot.package_checksum(path)}))
            self.files[f"{repository}/All/{name}.pkg"] = data
        catalog = "\n".join(entries).encode()
        signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key],
                                   input=hashlib.sha256(catalog).hexdigest().encode(), check=True, capture_output=True).stdout
        self.files[f"{repository}/packagesite.pkg"] = self.zstd(self.archive({
            "packagesite.yaml": catalog, "packagesite.yaml.pub": self.public, "packagesite.yaml.sig": signature}))
        first = dict(self.files)
        catalogs = [first, second]

        def fetch(url, destination, missing_ok=False):
            if url.endswith("/packagesite.pkg"):
                self.files = catalogs.pop(0)
            if url in self.files:
                Path(destination).write_bytes(self.files[url])
                return True
            if missing_ok:
                return False
            raise sysroot.SysrootError(f"could not fetch {url}")

        with mock.patch.object(sysroot, "fetch", fetch), mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()):
            sysroot.make_sysroot("x86_64", "15.1", self.work / "retry", ["libX11"])
        tree = self.work / "retry/sysroot/usr/local/lib"
        self.assertEqual(sorted(p.name for p in tree.iterdir()), ["libX11.so"])

    def test_changed_downloads_are_refused(self):
        changes = {
            "base.txz does not match": lambda: self.change("base.txz", b"changed"),
            "does not match its catalog checksum": lambda: self.change("a.pkg", b"changed"),
            "key that base.txz does not list": lambda: self.publish(fingerprint="0" * 64),
            "signature does not match": lambda: self.publish(signed=b"another catalog"),
        }
        for index, (message, change) in enumerate(changes.items()):
            with self.subTest(message=message):
                self.publish()
                change()
                with self.assertRaisesRegex(sysroot.SysrootError, message):
                    self.make(f"changed-{index}")


class ToolchainTests(unittest.TestCase):
    STEP = next(s for s in yaml.load((ACTION / "action.yml").read_text(), Loader=yaml.BaseLoader)["runs"]["steps"]
                if s["name"] == "Add the FreeBSD target to the Rust toolchain")

    def test_an_older_stable_on_the_image_is_updated_before_it_is_used(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "release").write_text("1.100.0\n")
            (work / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "stable"\n')
            tools = work / "tools"
            tools.mkdir()
            # Installing the channel updates it, as rustup does. The later commands record the release they use.
            (tools / "rustup").write_text('#!/bin/sh\nif [ "$1 $2 $3" = "toolchain install stable" ]; then echo 1.101.0 > "$WORK/release"; '
                                          'else echo "$1 $(cat "$WORK/release")" >> "$WORK/calls"; fi\n')
            (tools / "rustc").write_text('#!/bin/sh\necho "rustc $(cat "$WORK/release")" >> "$WORK/calls"\n'
                                         'if [ "$1" = --print ]; then echo /rustup/toolchains/stable; fi\n')
            for tool in tools.iterdir():
                tool.chmod(0o755)
            result = subprocess.run(["bash", "-e", "-c", self.STEP["run"]], cwd=work, text=True, capture_output=True, check=False,
                                    env={**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "WORK": str(work),
                                         "GITHUB_ACTION_PATH": str(ACTION), "CARGO_BUILD_TARGET": "x86_64-unknown-freebsd"})
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [line.split() for line in (work / "calls").read_text().splitlines()]
            self.assertIn("target", [command for command, _ in calls])
            self.assertEqual({release for _, release in calls}, {"1.101.0"})


class WorkflowTests(unittest.TestCase):
    def evaluate(self, expression, **inputs):
        defaults = {"host-build": False, "skip-tests": False, "run-package-check": False, "architectures": "", "nightly-app": "",
                    "test-vms": 1, "package-check-job": False, "package-app": "", "runtime-library-check": "fail"}
        built, programs, x86_64 = inputs.pop("built", "success"), inputs.pop("programs", None), inputs.pop("x86_64", None)
        matrix = {"arch": inputs.pop("arch", "x86_64"), "part": inputs.pop("part", "all")}

        class Workflow(Expression):
            def call(self, name, args):
                return args[1] in args[0] if name == "contains" else super().call(name, args)

        return Workflow({"inputs": {**defaults, **inputs}, "cancelled": False, "matrix": matrix,
                         "needs": {"host-build": {"result": built, "outputs": {"programs": programs, "x86_64-build": x86_64}}},
                         "github": {"event_name": "push"}})(expression if "${{" in expression else "${{ " + expression + " }}")

    def test_host_build_is_opt_in(self):
        definition = DATA["on"]["workflow_call"]["inputs"]["host-build"]
        self.assertEqual((definition["type"], definition["default"]), ("boolean", "false"))
        self.assertFalse(self.evaluate(HOST["if"]))
        self.assertTrue(self.evaluate(GUEST["if"]))
        self.assertEqual(self.evaluate(GUEST["name"]), "FreeBSD 15 x86_64 (build + test)")

    def test_the_guest_job_runs_when_it_has_x86_64_work(self):
        for inputs, expected in (({}, True), ({"skip-tests": True}, False),
                                 ({"skip-tests": True, "run-package-check": True}, True),
                                 ({"architectures": '["aarch64"]'}, False),
                                 ({"architectures": '["x86_64","aarch64"]'}, True)):
            with self.subTest(inputs=inputs):
                self.assertEqual(bool(self.evaluate(GUEST["if"], **{"host-build": True}, **inputs)), expected)

    def test_a_nightly_is_compiled_on_linux_and_packaged_for_each_architecture(self):
        nightly = {"nightly-app": "app", "skip-tests": True, "architectures": '["x86_64","aarch64"]'}
        unsigned = yaml.load((ROOT / ".github/workflows/nightly-unsigned.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(unsigned["on"]["workflow_call"]["inputs"]["freebsd-host-build"]["default"], "false")
        forwarded = unsigned["jobs"]["build-freebsd-packages"]["with"]["host-build"]
        for host_build in (False, True):
            with self.subTest(host_build=host_build):
                inputs = {**nightly, "host-build": self.evaluate(forwarded, **{"freebsd-host-build": host_build})}
                self.assertTrue(self.evaluate(GUEST["if"], **inputs))
                program = step(GUEST, "Create FreeBSD 15.1 native packages")["with"]["nightly-program"]
                download = step(GUEST, "Download the nightly program compiled on Linux")
                self.assertEqual(self.evaluate(program, **inputs), download["with"]["path"] if host_build else "")
                self.assertEqual(bool(self.evaluate(download["if"], **inputs)), host_build)
        # A failed compile of either architecture packages nothing.
        self.assertFalse(self.evaluate(GUEST["if"], **nightly, **{"host-build": True, "built": "failure"}))
        for name, expected in (("Compile the nightly program", True), ("Build the workspace and its tests", False)):
            self.assertEqual(bool(self.evaluate(step(HOST, name)["if"], part="tests", **nightly)), expected)
            self.assertEqual(bool(self.evaluate(step(HOST, name)["if"], part="tests")), not expected)

    def test_each_test_and_the_package_check_run_in_one_vm_only(self):
        package = {"host-build": True, "run-package-check": True}
        halves, thirds = ["1/2", "2/2"], ["1/3", "2/3", "3/3"]
        for inputs, tests, checks, names in (
                ({}, [], ["all"], ["build + test"]),
                ({"run-package-check": True}, [], ["all"], ["build + test"]),
                (package, ["all"], ["all"], ["test"]),
                ({**package, "package-check-job": True}, ["tests"], ["package"], ["test", "package"]),
                ({**package, "test-vms": 3}, thirds, ["package"], ["test 1/3", "test 2/3", "test 3/3", "package"]),
                ({**package, "test-vms": 2, "package-check-job": True}, halves, ["package"], ["test 1/2", "test 2/2", "package"]),
                ({"host-build": True, "test-vms": 4}, ["1/4", "2/4", "3/4", "4/4"], [], [f"test {n}/4" for n in range(1, 5)]),
                ({"host-build": True, "package-check-job": True}, ["all"], [], ["test"]),
                ({**package, "test-vms": 3, "skip-tests": True}, [], ["all"], ["test"]),
                ({"host-build": True, "nightly-app": "app", "skip-tests": True}, [], [], ["package"])):
            with self.subTest(inputs=inputs):
                parts = self.evaluate(GUEST["strategy"]["matrix"]["part"], **inputs)

                def legs(name):
                    return [part for part in parts if self.evaluate(step(GUEST, name)["if"], part=part, **inputs)]

                self.assertEqual([self.evaluate(GUEST["name"], part=part, **inputs) for part in parts],
                                 [f"FreeBSD 15 x86_64 ({name})" for name in names])
                for name in ("Download the tests built on Linux", "Copy the tests to the guest", "Run the tests built on Linux"):
                    self.assertEqual(legs(name), tests, name)
                expected = checks if inputs.get("run-package-check") else []
                for name in ("Build and validate the FreeBSD package", "Check the package's shared libraries on a base system"):
                    self.assertEqual(legs(name), expected, name)
                self.assertEqual(legs("Create FreeBSD 15.1 native packages"), ["all"] if "nightly-app" in inputs else expected)

    def test_each_vm_runs_its_part_of_the_archive(self):
        run = step(GUEST, "Run the tests built on Linux")
        program = re.search(r"<<'PY'\n(.*?)\nPY\n", run["run"], re.S)[1]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "run-args.json").write_text('["--no-fail-fast", "--", "--skip", "slow"]')
            cargo = work / "cargo"
            cargo.write_text('#!/bin/sh\necho "$*"\n')
            cargo.chmod(0o755)
            for part, partition in (("all", ""), ("tests", ""), ("1/3", " --partition hash:1/3"), ("3/3", " --partition hash:3/3")):
                with self.subTest(part=part):
                    result = subprocess.run(["python3", "-c", program.replace("/var/tmp/craft-tests", str(work))], text=True,
                                            capture_output=True, check=False, cwd=work,
                                            env={**os.environ, "PATH": f"{work}:{os.environ['PATH']}",
                                                 **{name: self.evaluate(value, part=part) for name, value in run["env"].items()}})
                    self.assertEqual(result.returncode, 0, result)
                    self.assertTrue(result.stdout.endswith(
                        f" --no-tests=warn -E platform(target){partition} --no-fail-fast -- --skip slow\n"), result.stdout)
        # ssh passes only the variables in this list to the guest, the app's own build variables included.
        vm = step(GUEST, "Start the FreeBSD VM")["with"]["envs"]
        self.assertLessEqual({"CRAFT_TEST_PART", "CRAFT_PACKAGE_APP"}, set(vm.split()))
        self.assertIn(" ${{ needs.host-build.outputs.package-variables }} ", vm)

    def test_the_programs_of_the_package_are_compiled_once_for_x86_64(self):
        matrix = HOST["strategy"]["matrix"]
        self.assertEqual(matrix["exclude"], [{"arch": "aarch64", "part": "programs"}])
        package = {"host-build": True, "run-package-check": True, "package-app": "app"}
        for inputs, parts in ((package, ["tests", "programs"]), ({**package, "package-app": ""}, ["tests"]),
                              ({**package, "run-package-check": False}, ["tests"]),
                              ({**package, "nightly-app": "app"}, ["tests"])):
            with self.subTest(inputs=inputs):
                self.assertEqual(self.evaluate(matrix["part"], **inputs), parts)
        self.assertEqual(self.evaluate(HOST["name"], part="tests", arch="aarch64"), "FreeBSD 15 aarch64 (build on Linux)")
        self.assertEqual(self.evaluate(HOST["name"], part="programs"), "FreeBSD 15 x86_64 (compile the package on Linux)")
        # Each build step belongs to one of the two parts.
        work = {"tests": ["Build the workspace and its tests", "Install cargo-nextest", "Check for doc tests", "Archive the tests",
                          "Upload the tests", "Run the tests of procedural macros"],
                "programs": ["Check that package.sh can package compiled programs", "Resolve the version of the package",
                             "Export the app's build variables", "Compile the programs of the package",
                             "Upload the programs of the package"]}
        for owner, names in work.items():
            for name in names:
                for part in work:
                    with self.subTest(step=name, part=part):
                        self.assertEqual(bool(self.evaluate(step(HOST, name)["if"], part=part, **package)), part == owner)

    def test_the_guest_packages_with_the_version_and_date_of_the_compiled_programs(self):
        values = {"steps.version.outputs.version": "1.2.3", "steps.version.outputs.date": "2026-03-04", "inputs.package-app": "app"}

        def resolve(text):
            """The text with each output of the Linux job replaced by what that job resolved."""
            text = re.sub(r"needs\.host-build\.outputs\.([\w-]+)", lambda match: HOST["outputs"][match[1]][3:-2].strip(), text)
            return re.sub(r"\$\{\{ (.*?) \}\}", lambda match: values[match[1]], text)

        expected = {"app-name": "app", "version": "1.2.3", "date": "2026-03-04"}
        for job, name in ((HOST, "Export the app's build variables"), (GUEST, "Export the build variables of the compiled programs")):
            with self.subTest(step=name):
                self.assertEqual({key: resolve(value) for key, value in step(job, name)["with"].items()}, expected)

    def test_compiled_programs_reach_the_guest_unchanged_and_executable(self):
        for missing in (False, True):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                cargo = work / "cargo"
                cargo.write_text('#!/bin/sh\necho "$* $CARGO_PROFILE_RELEASE_CODEGEN_UNITS" > "$HOME/calls"\n'
                                 'out="$CARGO_TARGET_DIR/$CARGO_BUILD_TARGET/release"\nmkdir -p "$out"\n'
                                 'for name in app app-cli; do printf "the program $name" > "$out/$name"; chmod 755 "$out/$name"; done\n'
                                 + ('rm "$out/app-cli"\n' if missing else ""))
                (work / "ssh").write_text('#!/bin/sh\n[ "$1" = freebsd ] && exec sh -c "$2"\nexit 9\n')
                for tool in (cargo, work / "ssh"):
                    tool.chmod(0o755)
                env = {**os.environ, "PATH": f"{work}:{os.environ['PATH']}", "HOME": str(work), "GITHUB_OUTPUT": str(work / "output"),
                       "CARGO_TARGET_DIR": str(work / "target"), "CARGO_BUILD_TARGET": "x86_64-unknown-freebsd", "PACKAGE_APP": "app"}
                env.pop("CARGO_PROFILE_RELEASE_CODEGEN_UNITS", None)
                result = subprocess.run(["bash", "-e", "-c", step(HOST, "Compile the programs of the package")["run"]], env=env,
                                        text=True, capture_output=True, check=False)
                self.assertEqual((work / "calls").read_text(),
                                 "build --release --locked --target x86_64-unknown-freebsd -p app -p app-cli 16\n")
                if missing:
                    self.assertNotEqual(result.returncode, 0, result)
                    self.assertFalse((work / "output").exists())
                    continue
                self.assertEqual(result.returncode, 0, result)
                self.assertRegex((work / "output").read_text(), r"\Aartifact=freebsd-programs-x86_64-[0-9a-fA-F-]{36}\n\Z")
                copy = step(GUEST, "Copy the programs compiled on Linux to the guest")["run"].replace("/var/tmp/", f"{work}/guest/")
                result = subprocess.run(["bash", "-e", "-c", copy], env=env, text=True, capture_output=True, check=False)
                self.assertEqual(result.returncode, 0, result)
                release = work / "guest/craft-target/release"
                self.assertEqual({path.name: path.read_text() for path in release.iterdir()},
                                 {"app": "the program app", "app-cli": "the program app-cli"})
                self.assertTrue(all(os.access(path, os.X_OK) for path in release.iterdir()))

    def test_package_sh_without_skip_build_stops_before_the_compile(self):
        check = step(HOST, "Check that package.sh can package compiled programs")
        self.assertLess(HOST["steps"].index(check), HOST["steps"].index(step(HOST, "Set up the FreeBSD cross toolchain")))
        for text, code in ((None, 1), ("cargo build --release\n", 1), ("case $1 in --skip-build) ;; esac\n", 0)):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                if text is not None:
                    script = Path(directory) / "packaging/freebsd/package.sh"
                    script.parent.mkdir(parents=True)
                    script.write_text(text)
                result = subprocess.run(["bash", "-e", "-c", check["run"]], cwd=directory, text=True, capture_output=True, check=False)
                self.assertEqual((result.returncode, "accepts --skip-build" in result.stdout), (code, bool(code)), result)

    def test_a_package_job_needs_only_the_programs_it_packages(self):
        has = step(GUEST, "Check that the Linux build has the programs")
        for programs, code in (("", 1), ("freebsd-programs-x86_64-1", 0)):
            result = subprocess.run(["bash", "-e", "-c", has["run"]], env={**os.environ, "PROGRAMS": programs},
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, code, result)
        # An artifact counts only when its upload succeeded; its name is known before that.
        for output, maker, upload in (("tests", "archive", "Upload the tests"),
                                      ("programs", "programs", "Upload the programs of the package")):
            for uploaded, expected in (("", ""), ("17", "artifact")):
                with self.subTest(output=output, uploaded=uploaded):
                    steps = {maker: {"outputs": {"artifact": "artifact"}},
                             step(HOST, upload)["id"]: {"outputs": {"artifact-id": uploaded}}}
                    self.assertEqual(Expression({"steps": steps})(HOST["outputs"][output]), expected)
        names = [s.get("name") for s in GUEST["steps"]]
        self.assertLess(names.index(has["name"]), names.index("Start the FreeBSD VM"))
        transfers = ("Download the programs compiled on Linux", "Export the build variables of the compiled programs",
                     "Copy the programs compiled on Linux to the guest")
        # The tests run before a download that can fail and without the build variables of the package.
        order = [names.index(name) for name in ("Run the tests built on Linux", "Check the Linux build", *transfers,
                                                "Build and validate the FreeBSD package")]
        self.assertEqual(order, sorted(order))
        # The part, the app, the uploaded programs, and which checks and transfers run.
        for part, app, programs, needs_programs, needs_tests, needs_linux, transfer in (
                ("package", "app", "artifact", True, False, False, True), ("package", "app", None, True, False, False, False),
                ("package", "", None, False, True, False, False), ("all", "app", "artifact", False, True, True, True),
                ("all", "app", None, False, True, True, False), ("1/3", "app", "artifact", False, True, True, False),
                ("tests", "app", "artifact", False, True, True, False)):
            with self.subTest(part=part, app=app, programs=programs):
                inputs = {"host-build": True, "run-package-check": True, "part": part, "package-app": app, "programs": programs}
                self.assertEqual(bool(self.evaluate(has["if"], **inputs)), needs_programs)
                self.assertEqual(bool(self.evaluate(step(GUEST, "Check that the Linux build has tests")["if"], **inputs)), needs_tests)
                self.assertEqual(bool(self.evaluate(step(GUEST, "Check the Linux build")["if"], **inputs)), needs_linux)
                for name in transfers:
                    self.assertEqual(bool(self.evaluate(step(GUEST, name)["if"], **inputs)), transfer, name)

    def test_options_of_the_linux_build_are_refused_without_it(self):
        check = step(GUEST, "Check for options that need host-build")
        self.assertTrue(self.evaluate(check["if"]))
        self.assertFalse(self.evaluate(check["if"], **{"host-build": True}))
        valid = {"TEST_VMS": "1", "PACKAGE_CHECK_JOB": "false", "CRAFT_PACKAGE_APP": ""}
        for change, code in (({}, 0), ({"TEST_VMS": "3"}, 1), ({"PACKAGE_CHECK_JOB": "true"}, 1), ({"CRAFT_PACKAGE_APP": "app"}, 1)):
            with self.subTest(change=change):
                result = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, **valid, **change},
                                        capture_output=True, check=False)
                self.assertEqual(result.returncode, code)

    def test_the_guest_builds_or_runs_the_tests_but_never_both(self):
        for host_build in (False, True):
            for name, expected in (("Build and test", not host_build), ("Run the tests built on Linux", host_build),
                                   ("Copy the tests to the guest", host_build), ("Download the tests built on Linux", host_build)):
                with self.subTest(step=name, host_build=host_build):
                    value = self.evaluate(step(GUEST, name)["if"], **{"host-build": host_build, "nightly-app": ""})
                    self.assertEqual(bool(value), expected)

    def test_unsupported_inputs_stop_before_the_build(self):
        check = step(HOST, "Validate the inputs")
        self.assertLess(HOST["steps"].index(check), 2)
        valid = {"ARCH": "x86_64", "ARCHITECTURES": "", "TEST_RUNNER": "nextest", "CUSTOM_TESTS": "false", "NIGHTLY_APP": "", "SKIP_TESTS": "false",
                 "CARGO_BUILD_JOBS": "4", "TEST_VMS": "1", "PACKAGE_CHECK_JOB": "false", "PACKAGE_APP": ""}
        nightly = {"NIGHTLY_APP": "app", "SKIP_TESTS": "true"}
        for change, code in (({}, 0), ({"TEST_VMS": "4", "PACKAGE_CHECK_JOB": "true", "PACKAGE_APP": "craft-app_2"}, 0),
                             ({"TEST_VMS": "0"}, 1), ({"TEST_VMS": "5"}, 1), ({"TEST_VMS": "1.5"}, 1),
                             ({"PACKAGE_APP": " "}, 1), ({"PACKAGE_APP": "--all"}, 1), ({"PACKAGE_APP": "app cli"}, 1),
                             ({**nightly, "TEST_VMS": "2"}, 1), ({**nightly, "PACKAGE_CHECK_JOB": "true"}, 1),
                             ({**nightly, "PACKAGE_APP": "app"}, 1),
({"ARCH": "aarch64"}, 0), ({"ARCH": "riscv64"}, 1), ({"TEST_RUNNER": "cargo-test"}, 1),
                             ({"CUSTOM_TESTS": "true"}, 1), ({"NIGHTLY_APP": "app"}, 1),
                             ({"NIGHTLY_APP": "app", "SKIP_TESTS": "true"}, 0),({"CARGO_BUILD_JOBS": "5"}, 1)):
            with self.subTest(change=change):
                result = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, **valid, **change},
                                        capture_output=True, check=False)
                self.assertEqual(result.returncode, code)
        for architectures, code in (("", 0), ('["x86_64"]', 0), ('["x86_64", "aarch64"]', 0), ('["x86_64","x86_64"]', 1),
                                    ('["x86_64", "aarch64", "\\u007886_64"]', 1)):
            with self.subTest(architectures=architectures):
                listed = Expression.string(self.evaluate(check["env"]["ARCHITECTURES"], architectures=architectures))
                result = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, **valid, "ARCHITECTURES": listed},
                                        capture_output=True, check=False)
                self.assertEqual(result.returncode, code)

    def test_build_arguments_cannot_choose_another_target_or_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            cargo = Path(directory) / "cargo"
            cargo.write_text('#!/bin/sh\necho "$*"\n')
            cargo.chmod(0o755)
            for extra, arguments in (("", ""), ("--features a", " --features a"), ("--target x", None), ("--target-dir=x", None),
                                     ("--manifest-path=x", None)):
                with self.subTest(extra=extra):
                    result = subprocess.run(
                        ["bash", "-e", "-c", step(HOST, "Build the workspace and its tests")["run"]], text=True, capture_output=True,
                        env={**os.environ, "PATH": f"{directory}:{os.environ['PATH']}", "CARGO_BUILD_EXTRA_ARGS": extra,
                             "CARGO_BUILD_TARGET": "x86_64-unknown-freebsd"}, check=False)
                    expected = ("" if arguments is None else
                                f"build --workspace --all-targets --locked --target x86_64-unknown-freebsd{arguments}\n")
                    self.assertEqual((result.returncode, result.stdout), (int(arguments is None), expected), result)

    def test_each_system_runs_the_test_binaries_built_for_it(self):
        self.assertIn('"-E", "platform(host)"', step(HOST, "Run the tests of procedural macros")["run"])
        self.assertIn('"-E", "platform(target)"', step(GUEST, "Run the tests built on Linux")["run"])
        names = [s.get("name") for s in HOST["steps"]]
        self.assertLess(names.index("Upload the tests"), names.index("Run the tests of procedural macros"))

    def test_the_archive_holds_the_folders_build_scripts_wrote(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            out = "x86_64-unknown-freebsd/debug/build/app-1/out"
            (work / "listed").write_text(json.dumps({"rust-build-meta": {"build-script-out-dirs": {"app": out}}}))
            cargo = work / "cargo"
            cargo.write_text('#!/bin/sh\necho "$*" >> "$RUNNER_TEMP/calls"\n[ "$2" = list ] && cat "$RUNNER_TEMP/listed"\nexit 0\n')
            cargo.chmod(0o755)
            result = subprocess.run(["bash", "-e", "-c", step(HOST, "Archive the tests")["run"]], text=True, capture_output=True,
                                    env={**os.environ, "PATH": f"{work}:{os.environ['PATH']}", "RUNNER_TEMP": str(work), "HOME": str(work),
                                         "GITHUB_OUTPUT": str(work / "output"), "CARGO_BUILD_TARGET": "x86_64-unknown-freebsd",
                                         "ARCHIVE_ARGS": '["-p", "app"]', "RUN_ARGS": '["--no-fail-fast"]'}, check=False)
            self.assertEqual(result.returncode, 0, result)
            include = tomllib.loads((work / "nextest-out-dirs.toml").read_text())["profile"]["default"]["archive"]["include"]
            self.assertEqual(include, [{"path": out, "relative-to": "target", "depth": "infinite", "on-missing": "error"}])
            options = "--workspace --locked --target x86_64-unknown-freebsd -p app"
            archive = f"{work}/craft-freebsd-tests/tests.tar.zst"
            self.assertEqual((work / "calls").read_text().splitlines(), [
                f"nextest list --list-type binaries-only --message-format json {options}",
                f"nextest archive --archive-file {archive} --tool-config-file craft-freebsd:{work}/nextest-out-dirs.toml {options}"])
            self.assertEqual(json.loads((work / "craft-freebsd-tests/run-args.json").read_text()), ["--no-fail-fast"])
            self.assertRegex((work / "output").read_text(), r"\Aartifact=freebsd-tests-x86_64-[0-9a-fA-F-]{36}\n\Z")

    def test_only_a_passed_x86_64_build_is_recorded(self):
        record = step(HOST, "Record that the x86_64 build passed")
        for arch, part, expected in (("x86_64", "tests", True), ("x86_64", "programs", False), ("aarch64", "tests", False)):
            for skip in (False, True):
                with self.subTest(arch=arch, part=part, skip=skip):
                    inputs = {"arch": arch, "part": part, "skip-tests": skip}
                    self.assertEqual(bool(self.evaluate(record["if"], **inputs)), expected)
        # A failed step before this one skips it, and no later step can fail the job.
        self.assertNotRegex(record["if"], r"always\(\)|failure\(\)|cancelled\(\)")
        position = HOST["steps"].index(record)
        for index, other in enumerate(HOST["steps"]):
            if index != position:
                with self.subTest(step=other.get("name", other.get("uses"))):
                    self.assertEqual(other.get("continue-on-error", "false"), "true" if index > position else "false")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            subprocess.run(["bash", "-e", "-c", record["run"]], env={**os.environ, "GITHUB_OUTPUT": str(output)}, check=True)
            recorded = dict(line.split("=", 1) for line in output.read_text().splitlines())
        for outputs, expected in ((recorded, "success"), ({}, None)):
            value = Expression({"steps": {record["id"]: {"outputs": outputs}}})(HOST["outputs"]["x86_64-build"])
            self.assertEqual(value, expected)

    def test_a_test_job_fails_only_for_the_linux_work_it_depends_on(self):
        check = step(GUEST, "Check the Linux build")
        package = {"host-build": True, "run-package-check": True, "package-app": "app"}
        passed = {"built": "success", "x86_64": "success", "programs": "artifact"}
        # The result of the whole Linux job is a failure in each of these.
        aarch64 = {**passed, "built": "failure"}
        programs = {**aarch64, "programs": None}
        x86_64 = {**aarch64, "x86_64": None}
        nightly = {"host-build": True, "nightly-app": "app", "skip-tests": True, "programs": None}
        for name, inputs, error in (
                ("all passed, tests only", {**package, **passed, "part": "1/3"}, None),
                ("all passed, tests and package", {**package, **passed, "part": "all"}, None),
                ("programs failed, one of the test VMs", {**package, **programs, "part": "1/3"}, None),
                ("programs failed, the only test VM", {**package, **programs, "part": "tests"}, None),
                ("programs failed, tests and package", {**package, **programs, "part": "all"}, "uploaded no programs"),
                ("programs failed, package only", {**package, **programs, "part": "all", "skip-tests": True}, "uploaded no programs"),
                ("no package check", {**package, **passed, "programs": None, "part": "all", "run-package-check": False}, None),
                ("the VM compiles the package", {**package, **passed, "programs": None, "part": "all", "package-app": ""}, None),
                ("aarch64 failed, tests only", {**package, **aarch64, "part": "3/3"}, None),
                ("aarch64 failed, tests and package", {**package, **aarch64, "part": "all"}, None),
                ("x86_64 failed, tests only", {**package, **x86_64, "part": "1/3"}, "did not pass"),
                ("x86_64 failed, tests and package", {**package, **x86_64, "part": "all"}, "did not pass"),
                # A nightly for aarch64 alone has no x86_64 build.
                ("nightly for aarch64", {**nightly, "arch": "aarch64", "built": "success"}, None),
                ("failed nightly", {**nightly, "built": "failure", "x86_64": "success"}, "did not pass")):
            with self.subTest(name=name):
                self.assertTrue(self.evaluate(check["if"], **inputs))
                env = {key: Expression.string(self.evaluate(value, **inputs)) for key, value in check["env"].items()}
                run = subprocess.run(["bash", "-e", "-c", check["run"]], env={**os.environ, **env},
                                     capture_output=True, text=True, check=False)
                self.assertEqual(run.returncode, int(error is not None), run)
                self.assertIn(error or "", run.stdout)

    def test_the_package_steps_need_a_successful_linux_job(self):
        names = [s.get("name") for s in GUEST["steps"]]
        check = step(GUEST, "Check the Linux build")
        self.assertLess(names.index("Run the tests built on Linux"), names.index("Check the Linux build"))
        self.assertLess(names.index("Check the Linux build"), names.index("Build and validate the FreeBSD package"))
        self.assertTrue(self.evaluate(check["if"], **{"host-build": True}))
        self.assertFalse(self.evaluate(check["if"]))
        # The package steps after the check keep the default condition, so a failed check skips them.
        for name in names[names.index("Check the Linux build") + 1:]:
            if name and ("package" in name or "nightly" in name):
                self.assertNotRegex(str(step(GUEST, name).get("if", "")), r"always\(\)|failure\(\)|cancelled\(\)", name)
        for result, status in (("success", 0), ("", 1), ("failure", 1), ("skipped", 1), ("cancelled", 1)):
            with self.subTest(result=result):
                run = subprocess.run(["bash", "-e", "-c", check["run"]],
                                     env={**os.environ, "RESULT": result, "PROGRAMS_MISSING": "false"},
                                     capture_output=True, text=True, check=False)
                self.assertEqual(run.returncode, status, run)

    def test_the_guest_extracts_the_tests_to_the_folder_they_were_built_in(self):
        target = Path(HOST["env"]["CARGO_TARGET_DIR"])
        self.assertEqual(target.name, "target")
        self.assertIn(f'tests = "{target.parent}"', step(GUEST, "Run the tests built on Linux")["run"])

    def test_the_sysroot_holds_the_libraries_the_guest_installs(self):
        vm = step(GUEST, "Start the FreeBSD VM")["with"]["prepare"]
        installed = set(re.search(r"pkg install -y (.*)", vm)[1].split())
        tools = {"bash", "git", "curl", "pkgconf", "cmake-core", "python3", "dejavu"}
        self.assertEqual(set(step(HOST, "Set up the FreeBSD cross toolchain")["with"]["packages"].split()),
                         installed - tools | {"xorgproto"})

    def check_doc_tests(self, members, listing="", status=0, doc_args="[]", version="1.100.0"):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            packages = [{"id": name, "name": name, "version": "0.1.0", "targets": [{"kind": [kind], "doctest": kind == "lib"}]}
                        for name, kind in members.items()]
            (work / "metadata").write_text(json.dumps({"packages": packages, "workspace_members": list(members)}))
            (work / "listing").write_text(listing)
            cargo = work / "cargo"
            cargo.write_text('#!/bin/sh\n[ "$1" = metadata ] && exec cat "$WORK/metadata"\n'
                             f'[ "$1" = --version ] && echo "cargo {version} (0 2026-01-01)" && exit 0\n'
                             f'echo "$*" > "$WORK/arguments"\ncat "$WORK/listing"\nexit {status}\n')
            cargo.chmod(0o755)
            result = subprocess.run(["bash", "-e", "-c", step(HOST, "Check for doc tests")["run"]], text=True, capture_output=True,
                                    env={**os.environ, "PATH": f"{work}:{os.environ['PATH']}", "WORK": str(work),
                                         "DOC_ARGS": doc_args, "CARGO_BUILD_TARGET": "x86_64-unknown-freebsd"}, check=False)
            arguments = work / "arguments"
            return result, arguments.read_text().split() if arguments.exists() else None

    def test_doc_tests_fail_the_build_instead_of_being_left_out(self):
        result, arguments = self.check_doc_tests({"app": "bin", "core": "lib", "web": "cdylib"}, "0 tests, 0 benchmarks\n")
        self.assertEqual(result.returncode, 0, result)
        doc = ["test", "--workspace", "--locked", "--doc", "--target", "x86_64-unknown-freebsd"]
        self.assertEqual(arguments, [*doc, "--exclude", "web", "--", "--list"])
        result, _ = self.check_doc_tests({"core": "lib"}, "core/src/lib.rs - add (line 3): test\n")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("core/src/lib.rs - add (line 3)", result.stdout)
        result, _ = self.check_doc_tests({"core": "lib"}, status=101)
        self.assertEqual(result.returncode, 1, result)
        result, arguments = self.check_doc_tests({"core": "lib"}, version="1.88.0")
        self.assertEqual((result.returncode, arguments), (1, None), result)
        # A feature can enable doc tests, so the listing gets the caller's Cargo arguments.
        _, arguments = self.check_doc_tests({"core": "lib"}, doc_args='["--features", "core/extra"]')
        self.assertEqual(arguments, [*doc, "--features", "core/extra", "--", "--list"])
        for doc_args in ("null", '["--exclude", "core"]', '["--exclude=c*"]', '["--exclude", "core@0.1"]'):
            result, arguments = self.check_doc_tests({"core": "lib"}, doc_args=doc_args)
            self.assertEqual((result.returncode, arguments), (0, None), result)
        result, arguments = self.check_doc_tests({"app": "bin"})
        self.assertEqual((result.returncode, arguments), (0, None), result)


if __name__ == "__main__":
    unittest.main()

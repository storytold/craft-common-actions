"""Run the FreeBSD runtime library check of freebsd.yml against stand-ins for the guest's tools.

The stand-ins for chroot and ldd resolve each binary's needed libraries the way ld-elf.so.1
does in the clean root: in /lib, /usr/lib and the directories given to ldconfig there. The real
check runs only in a caller's FreeBSD job. Requires PyYAML (python3-yaml on the hosted runner).
"""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
DATA = yaml.load((ROOT / ".github/workflows/freebsd.yml").read_text(), Loader=yaml.BaseLoader)
STEPS = DATA["jobs"]["freebsd"]["steps"]
CHECK = next(step for step in STEPS if step.get("name") == "Check the package's shared libraries on a base system")
VALIDATE = next(step for step in STEPS if step.get("name") == "Validate the runtime library check")

ELF = b"\x7fELF\x02\x01\x01" + bytes(9)

# Each stand-in reads the fixture from $FIXTURE and appends its arguments to $LOG.
SHIMS = {
    "freebsd-version": 'print("15.1-RELEASE-p2")',
    "curl": """
args = sys.argv[1:]
url = args[-1]
destination = args[args.index("-o") + 1]
log("curl", url)
shutil.copy(os.path.join(fixture["downloads"], url.rsplit("/", 1)[1]), destination)
""",
    "sha256": """
print(hashlib.sha256(open(sys.argv[-1], "rb").read()).hexdigest())
""",
    "mount": 'log("mount", *sys.argv[1:])',
    "umount": 'log("umount", *sys.argv[1:])',
    "ldconfig": """
print("/var/run/ld-elf.so.hints:")
print("\\tsearch directories: " + ":".join(fixture["build_libraries"]))
""",
    "pkg": """
args = sys.argv[1:]
log("pkg", *args)
if args[0] == "-r":
    root = args[1]
    for package in args[4:]:
        for path, content in fixture["packages"][package].items():
            target = os.path.join(root, path.lstrip("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w") as f:
                f.write(content)
elif args[:2] == ["which", "-q"]:
    owner = fixture["owners"].get(os.path.basename(args[2]))
    if owner is None:
        sys.exit(1)
    print(owner)
""",
    "chroot": """
root, command, *args = sys.argv[1:]
log("chroot", command, *args)
if command == "/sbin/ldconfig":
    with open(os.path.join(root, ".ldconfig-dirs"), "w") as f:
        json.dump([a for a in args if a.startswith("/")], f)
    sys.exit(0)
assert command == "/usr/bin/ldd", command
path = args[0]
with open(os.path.join(root, path.lstrip("/")), "rb") as f:
    needed = fixture["needed"][f.read()[16:].decode()]
if needed == "static":
    sys.stderr.write(f"ldd: {path}: not a dynamic ELF executable\\n")
    sys.exit(1)
if needed == "unreadable":
    sys.stderr.write(f"ldd: {path}: Exec format error\\n")
    sys.exit(1)
dirs = ["/lib", "/usr/lib"]
hints = os.path.join(root, ".ldconfig-dirs")
if os.path.exists(hints):
    dirs += json.load(open(hints))
print(path + ":")
for library in needed:
    found = [d for d in dirs if os.path.exists(os.path.join(root, d.lstrip("/"), library))]
    print(f"\\t{library} => {found[0] + '/' + library if found else 'not found'} (0)")
""",
}

SHIM_HEADER = """#!{python}
import hashlib, json, os, shutil, sys
fixture = json.load(open(os.environ["FIXTURE"]))
def log(*words):
    with open(os.environ["LOG"], "a") as f:
        f.write(" ".join(words) + "\\n")
"""


def add(tar, name, data, mode):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


class RuntimeLibraryCheckTests(unittest.TestCase):
    def run_check(self, *, needed, packages="", mode="fail", installable=None, owners=None, manifest_matches=True,
                  more_archives=None):
        with tempfile.TemporaryDirectory(prefix="freebsd-runtime-libraries-") as directory:
            work = Path(directory)
            downloads = work / "downloads"
            downloads.mkdir()
            with tarfile.open(downloads / "base.txz", "w:xz") as tar:
                for name in ("dev", "lib", "usr/lib"):
                    info = tarfile.TarInfo(name)
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    tar.addfile(info)
                add(tar, "lib/libc.so.7", ELF, 0o444)
                add(tar, "lib/libthr.so.3", ELF, 0o444)
            digest = hashlib.sha256((downloads / "base.txz").read_bytes()).hexdigest()
            if not manifest_matches:
                digest = "0" * 64
            (downloads / "MANIFEST").write_text(f"base.txz\t{digest}\t1\tbase\tBase system\ton\n")

            release = work / "dist/release"
            release.mkdir(parents=True)
            # Archive name (without .tar.gz) -> {file in the archive: libraries it needs}.
            archives = {"app-1.0-freebsd-x86_64": needed, **(more_archives or {})}
            for archive, files in archives.items():
                with tarfile.open(release / f"{archive}.tar.gz", "w:gz") as tar:
                    for name in files:
                        # The ldd stand-in reads which file this is from its contents, not its path.
                        add(tar, name, ELF + f"{archive}/{name}".encode(), 0o444 if ".so" in name else 0o755)
                    add(tar, "app-1.0/share/README", b"text", 0o644)
                    add(tar, "app-1.0/bin/launch.sh", b"#!/bin/sh\n", 0o755)

            build_libraries = work / "build-guest/usr/local/lib"
            build_libraries.mkdir(parents=True)
            for library in (owners or {}):
                (build_libraries / library).write_bytes(ELF)
            fixture = work / "fixture.json"
            fixture.write_text(json.dumps({
                "downloads": str(downloads),
                "build_libraries": ["/lib", "/usr/lib", str(build_libraries)],
                "packages": installable or {},
                "owners": owners or {},
                "needed": {f"{archive}/{name}": libraries for archive, files in archives.items()
                           for name, libraries in files.items()},
            }))
            tools = work / "tools"
            tools.mkdir()
            for name, body in SHIMS.items():
                shim = tools / name
                shim.write_text(SHIM_HEADER.format(python=sys.executable) + body)
                shim.chmod(0o755)
            python = tools / "python3"
            python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            python.chmod(0o755)

            script = CHECK["run"].replace("/var/tmp/", str(work / "guest") + "/")
            log = work / "log"
            log.touch()
            env = dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}", FIXTURE=str(fixture),
                       LOG=str(log), ARCH="x86_64", CRAFT_RUNTIME_PACKAGES=packages,
                       CRAFT_RUNTIME_LIBRARY_CHECK=mode)
            result = subprocess.run(["sh", "-c", script], cwd=work, env=env, capture_output=True, text=True)
            calls = log.read_text().splitlines()
            root = str(work / "guest/craft-runtime-root")
            return result, [call.replace(root, "<root>") for call in calls]

    APP = {"app-1.0/bin/app": ["libc.so.7", "libasound.so.2"], "app-1.0/bin/app-cli": ["libc.so.7"]}

    def annotations(self, result):
        return [line for line in result.stdout.splitlines() if line.startswith("::")]

    def test_a_library_missing_from_base_fails_with_the_package_that_provides_it(self):
        result, calls = self.run_check(needed=self.APP, owners={"libasound.so.2": "alsa-lib-1.2.14"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertTrue(annotation.startswith("::error "), annotation)
        self.assertIn("libasound.so.2 (package alsa-lib), needed by app-1.0-freebsd-x86_64/app-1.0/bin/app.", annotation)
        self.assertIn("Add to runtime-packages: alsa-lib", annotation)
        self.assertNotIn("app-cli", annotation)
        self.assertFalse([call for call in calls if call.startswith("pkg -r")])

    def test_declared_runtime_packages_are_installed_before_the_check(self):
        result, calls = self.run_check(
            needed=self.APP, packages="alsa-lib\n  gtk3",
            installable={"alsa-lib": {"/usr/local/lib/libasound.so.2": ""}, "gtk3": {"/usr/local/lib/libgtk-3.so.0": ""}},
            owners={"libasound.so.2": "alsa-lib-1.2.14"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.annotations(result), [])
        self.assertIn("pkg -r <root> install -y alsa-lib gtk3", calls)

    def test_libraries_in_a_directory_a_package_registers_with_ldconfig_are_found(self):
        needed = {"app-1.0/bin/app": ["libc.so.7", "libwebkit2gtk-4.1.so.0"]}
        installable = {"webkit2-gtk_41": {"/usr/local/lib/webkit2gtk/libwebkit2gtk-4.1.so.0": "",
                                          "/usr/local/libdata/ldconfig/webkit2-gtk_41": "/usr/local/lib/webkit2gtk\n"}}
        result, _ = self.run_check(needed=needed, packages="webkit2-gtk_41", installable=installable)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.annotations(result), [])

    def test_each_archive_is_checked_even_when_another_holds_the_same_paths(self):
        # The second archive's bin/app needs only base; the first one's must still be checked.
        other = {"app-1.0-gtk-freebsd-x86_64": {"app-1.0/bin/app": ["libc.so.7"]}}
        result, _ = self.run_check(needed=self.APP, more_archives=other, owners={"libasound.so.2": "alsa-lib-1.2.14"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertIn("needed by app-1.0-freebsd-x86_64/app-1.0/bin/app.", annotation)

    def test_warn_reports_the_missing_library_without_failing(self):
        result, _ = self.run_check(needed=self.APP, mode="warn", owners={"libasound.so.2": "alsa-lib-1.2.14"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertTrue(annotation.startswith("::warning "), annotation)
        self.assertIn("libasound.so.2", annotation)

    def test_a_library_no_build_package_holds_is_named_without_a_package(self):
        result, _ = self.run_check(needed={"app-1.0/bin/app": ["libgone.so.1"]})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertIn("libgone.so.1 (no build package holds it)", annotation)
        self.assertNotIn("Add to runtime-packages", annotation)

    def test_static_files_are_skipped_and_an_unreadable_file_stops_the_check(self):
        needed = {"app-1.0/bin/app": "static", "app-1.0/bin/app-cli": "unreadable"}
        result, _ = self.run_check(needed=needed)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertIn("bin/app-cli: ldd:", annotation)
        self.assertNotIn("bin/app:", annotation)

    def test_static_files_alone_pass(self):
        result, _ = self.run_check(needed={"app-1.0/bin/app": "static"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.annotations(result), [])

    def test_a_base_txz_that_does_not_match_its_manifest_is_never_extracted(self):
        result, calls = self.run_check(needed=self.APP, manifest_matches=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not match its MANIFEST", result.stderr)
        self.assertFalse([call for call in calls if call.startswith(("chroot", "mount"))])

    def validate(self, mode="fail", packages=""):
        env = dict(os.environ, CRAFT_RUNTIME_LIBRARY_CHECK=mode, CRAFT_RUNTIME_PACKAGES=packages)
        return subprocess.run(["bash", "-e", "-c", VALIDATE["run"]], env=env, capture_output=True, text=True)

    def test_validation_accepts_package_names_on_several_lines(self):
        result = self.validate(mode="warn", packages="alsa-lib gtk3\nwebkit2-gtk_41 libc++ py311-foo1.2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validation_rejects_an_unknown_mode(self):
        result = self.validate(mode="strict")
        self.assertEqual(result.returncode, 1)
        self.assertIn("runtime-library-check must be fail, warn or off", result.stdout)

    def test_validation_rejects_words_that_are_not_package_names(self):
        for word in ("-y", "alsa-lib;reboot", "gtk*", "$(id)"):
            with self.subTest(word=word):
                result = self.validate(packages=f"alsa-lib {word}")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"runtime-packages holds '{word}'", result.stdout)


if __name__ == "__main__":
    unittest.main()

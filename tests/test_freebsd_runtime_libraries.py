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
import re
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

ET_REL, ET_EXEC, ET_DYN = 1, 2, 3
PT_DYNAMIC, DT_FLAGS_1, DF_1_PIE = 2, 0x6FFFFFFB, 0x08000000
# Where elf_header's dynamic segment ends; the ldd stand-in reads the file's name from there on.
ELF_HEADER_SIZE = 152


def elf_header(e_type, byte_order="little", pie=False, dynamic_size=32):
    """A 64-bit ELF header, one PT_DYNAMIC program header and its DT_FLAGS_1 and DT_NULL entries.

    dynamic_size is the segment size the program header states; any other value than 32 makes it lie.
    """
    def n(value, size):
        return value.to_bytes(size, byte_order)

    ident = b"\x7fELF\x02" + (b"\x01" if byte_order == "little" else b"\x02") + b"\x01" + bytes(9)
    # e_type, e_machine, e_version, e_entry, e_phoff, e_shoff, e_flags, e_ehsize, e_phentsize, e_phnum, e_shentsize,
    # e_shnum, e_shstrndx.
    header = ident + n(e_type, 2) + n(62, 2) + n(1, 4) + n(0, 8) + n(64, 8) + n(0, 8) + n(0, 4) + n(64, 2) + n(56, 2) \
        + n(1, 2) + n(0, 2) + n(0, 2) + n(0, 2)
    # p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align.
    phdr = n(PT_DYNAMIC, 4) + n(6, 4) + n(120, 8) + n(0, 8) + n(0, 8) + n(dynamic_size, 8) + n(dynamic_size, 8) + n(8, 8)
    dynamic = n(DT_FLAGS_1, 8) + n(DF_1_PIE if pie else 0, 8) + n(0, 8) + n(0, 8)
    data = header + phdr + dynamic
    assert len(data) == ELF_HEADER_SIZE
    return data


# A shared object for the base system and the build guest's library directory.
ELF = elf_header(ET_DYN)

# Each stand-in reads the fixture from $FIXTURE and appends its arguments to $LOG.
SHIMS = {
    "freebsd-version": 'print("15.1-RELEASE-p2")',
    "curl": """
args = sys.argv[1:]
url = args[-1]
destination = args[args.index("-o") + 1]
log("curl", url)
max_time = int(args[args.index("--max-time") + 1])
log("max-time", str(max_time))
with open(os.environ["LOG"]) as f:
    attempt = sum(line.startswith("curl ") for line in f)
durations = fixture["curl_durations"]
duration = durations[min(attempt - 1, len(durations) - 1)] if durations else 0
log("elapsed", str(max_time if duration == "max-time" else min(duration, max_time)))
status = fixture["mirror_http_status"] if url.startswith("https://download.freebsd.org/") else "200"
statuses = fixture.get("http_statuses", {}).get(url)
if statuses:
    with open(os.environ["LOG"]) as f:
        attempt = sum(line.rstrip("\\n") == "curl " + url for line in f)
    status = statuses[min(attempt - 1, len(statuses) - 1)]
if "-w" in args:
    sys.stdout.write(status)
if status != "200":
    sys.exit(28 if status == "000" else 22)
shutil.copy(os.path.join(fixture["downloads"], url.rsplit("/", 1)[1]), destination)
""",
    "sleep": 'log("sleep", *sys.argv[1:])',
    "date": """
assert sys.argv[1:] == ["+%s"]
with open(os.environ["LOG"]) as f:
    elapsed = sum(int(line.split()[1]) for line in f if line.startswith(("elapsed ", "sleep ")))
print(1700000000 + elapsed)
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
formats = []
while args[0] == "-f":
    formats.append(args[1])
    args = args[2:]
path = args[0]
# ld-elf.so.1's trace formats: ldd -f sets the first, then the second; unset ones keep rtld's defaults,
# and the second applies to needed names that do not start with "lib".
fmt1 = formats[0] if formats else "\\\\t%o => %p (%x)\\\\n"
fmt2 = formats[1] if len(formats) > 1 else "\\\\t%o (%x)\\\\n"
with open(os.path.join(root, path.lstrip("/")), "rb") as f:
    data = f.read()
needed = fixture["needed"][data[152:].decode()]
# ldd runs an executable (ET_EXEC, or ET_DYN whose DT_FLAGS_1 holds DF_1_PIE) with execve(2), which needs
# execute permission, and loads a shared object with ld-elf.so.1.
order = "little" if data[5] == 1 else "big"
shared_object = int.from_bytes(data[16:18], order) == 3 and not int.from_bytes(data[128:136], order) & 0x08000000
if not shared_object and not os.access(os.path.join(root, path.lstrip("/")), os.X_OK):
    sys.stderr.write(f"{path}: No execute permission\\n")
    sys.exit(1)
if needed == "static":
    sys.stderr.write(f"ldd: {path}: not a dynamic ELF executable\\n")
    sys.exit(1)
if needed == "static_other_path":
    sys.stderr.write("ldd: /other: not a dynamic ELF executable\\n")
    sys.exit(1)
if needed == "static_dependency":
    sys.stdout.write("\\tlibfoo.so.1: not a dynamic ELF executable\\n")
    sys.exit(1)
if needed == "unreadable":
    sys.stderr.write(f"ldd: {path}: Exec format error\\n")
    sys.exit(1)
dirs = ["/lib", "/usr/lib"]
hints = os.path.join(root, ".ldconfig-dirs")
if os.path.exists(hints):
    dirs += json.load(open(hints))
if not formats:
    print(path + ":")
for library in needed:
    found = [d for d in dirs if os.path.exists(os.path.join(root, d.lstrip("/"), library))]
    line = fmt1 if library.startswith("lib") else fmt2
    line = line.replace("%o", library).replace("%p", found[0] + "/" + library if found else "not found")
    line = line.replace("%x", "0x0" if not found else "0x800000000").replace("\\\\n", "\\n").replace("\\\\t", "\\t")
    sys.stdout.write(line)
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
                  more_archives=None, file_kinds=None, mirror_http_status="200", http_statuses=None,
                  curl_durations=()):
        # file_kinds: name in the archive -> (mode, e_type, byte order[, PIE]); by default a name holding
        # ".so" is a mode-0444 shared object and any other name a mode-0755 executable.
        file_kinds = file_kinds or {}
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
                        default = (0o444, ET_DYN, "little") if ".so" in name else (0o755, ET_EXEC, "little")
                        file_mode, e_type, byte_order, *pie = file_kinds.get(name, default)
                        add(tar, name, elf_header(e_type, byte_order, *pie) + f"{archive}/{name}".encode(), file_mode)
                    add(tar, "app-1.0/share/README", b"text", 0o644)
                    add(tar, "app-1.0/bin/launch.sh", b"#!/bin/sh\n", 0o755)

            build_libraries = work / "build-guest/usr/local/lib"
            build_libraries.mkdir(parents=True)
            for library in (owners or {}):
                (build_libraries / library).write_bytes(ELF)
            fixture = work / "fixture.json"
            fixture.write_text(json.dumps({
                "downloads": str(downloads),
                "mirror_http_status": mirror_http_status,
                "http_statuses": http_statuses or {},
                "curl_durations": curl_durations,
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

    def test_check_failures_are_not_tolerated(self):
        self.assertIn(CHECK.get("continue-on-error", False), (False, "false"))

    def test_download_budget_leaves_five_minutes_for_the_remaining_work(self):
        budget = int(re.search(r"^download_budget=(\d+)$", CHECK["run"], re.MULTILINE).group(1))
        self.assertGreater(budget, 0)
        self.assertLessEqual(budget, int(CHECK["timeout-minutes"]) * 60 - 300)

    def test_stalled_downloads_stop_within_the_shared_budget(self):
        budget = int(re.search(r"^download_budget=(\d+)$", CHECK["run"], re.MULTILINE).group(1))
        result, calls = self.run_check(needed=self.APP, mirror_http_status="000",
                                       curl_durations=("max-time",))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"the download time budget of {budget} s is used up", result.stderr)
        max_times = [int(call.split()[1]) for call in calls if call.startswith("max-time ")]
        sleeps = [int(call.split()[1]) for call in calls if call.startswith("sleep ")]
        self.assertTrue(max_times)
        self.assertTrue(all(0 < seconds <= 600 for seconds in max_times))
        self.assertLessEqual(sum(max_times) + sum(sleeps), budget)
        self.assertEqual(len([call for call in calls if call.startswith("curl ")]), 2)
        self.assertFalse([call for call in calls if call.startswith(("chroot", "mount"))])

    def test_retry_sleep_cannot_extend_past_the_download_budget(self):
        budget = int(re.search(r"^download_budget=(\d+)$", CHECK["run"], re.MULTILINE).group(1))
        result, calls = self.run_check(needed=self.APP, mirror_http_status="000",
                                       curl_durations=(600, budget - 600 - 5 - 6))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("download time budget", result.stderr)
        self.assertEqual([call for call in calls if call.startswith("sleep ")], ["sleep 5"])
        self.assertEqual(len([call for call in calls if call.startswith("curl ")]), 2)

    def test_archive_fallback_and_base_download_share_the_budget(self):
        budget = int(re.search(r"^download_budget=(\d+)$", CHECK["run"], re.MULTILINE).group(1))
        base_url = "https://archive.freebsd.org/old-releases/amd64/amd64/15.1-RELEASE/base.txz"
        result, calls = self.run_check(needed=self.APP, mirror_http_status="404",
                                       http_statuses={base_url: ["000"]}, curl_durations=(200, 200, "max-time"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("download time budget", result.stderr)
        max_times = [int(call.split()[1]) for call in calls if call.startswith("max-time ")]
        self.assertEqual(len(max_times), 3)
        self.assertEqual(max_times[-1], budget - 400)
        self.assertFalse([call for call in calls if call.startswith("sleep ")])

    def test_a_missing_release_on_the_mirror_uses_the_archive_for_both_files(self):
        result, calls = self.run_check(needed={"app-1.0/bin/app": ["libc.so.7"]}, mode="warn",
                                       mirror_http_status="404")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.annotations(result), [])
        self.assertEqual([call for call in calls if call.startswith("curl ")], [
            "curl https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/MANIFEST",
            "curl https://archive.freebsd.org/old-releases/amd64/amd64/15.1-RELEASE/MANIFEST",
            "curl https://archive.freebsd.org/old-releases/amd64/amd64/15.1-RELEASE/base.txz",
        ])
        self.assertFalse([call for call in calls if call.startswith("sleep ")])

    def test_other_mirror_failures_retry_and_fail_without_using_the_archive(self):
        for status in ("503", "000"):
            with self.subTest(http_status=status):
                result, calls = self.run_check(needed=self.APP, mode="warn", mirror_http_status=status)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("could not fetch", result.stderr)
                self.assertIn("after 3 attempts", result.stderr)
                self.assertEqual([call for call in calls if call.startswith("curl ")], [
                    "curl https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/MANIFEST",
                ] * 3)
                self.assertEqual([call for call in calls if call.startswith("sleep ")], ["sleep 5", "sleep 10"])
                self.assertFalse([call for call in calls if call.startswith(("chroot", "mount"))])

    def test_a_missing_base_txz_on_the_mirror_is_retried_without_using_the_archive(self):
        base_url = "https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/base.txz"
        result, calls = self.run_check(needed={"app-1.0/bin/app": ["libc.so.7"]},
                                       http_statuses={base_url: ["404", "200"]})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.annotations(result), [])
        self.assertEqual([call for call in calls if call.startswith("curl ")], [
            "curl https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/MANIFEST",
            "curl " + base_url,
            "curl " + base_url,
        ])
        self.assertEqual([call for call in calls if call.startswith("sleep ")], ["sleep 5"])

    def test_a_missing_base_txz_on_the_archive_is_retried(self):
        base_url = "https://archive.freebsd.org/old-releases/amd64/amd64/15.1-RELEASE/base.txz"
        result, calls = self.run_check(needed={"app-1.0/bin/app": ["libc.so.7"]}, mirror_http_status="404",
                                       http_statuses={base_url: ["404", "200"]})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.annotations(result), [])
        self.assertEqual([call for call in calls if call.startswith("curl ")], [
            "curl https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/MANIFEST",
            "curl https://archive.freebsd.org/old-releases/amd64/amd64/15.1-RELEASE/MANIFEST",
            "curl " + base_url,
            "curl " + base_url,
        ])
        self.assertEqual([call for call in calls if call.startswith("sleep ")], ["sleep 5"])

    def test_a_persistently_missing_base_txz_on_the_mirror_fails_without_using_the_archive(self):
        base_url = "https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/base.txz"
        result, calls = self.run_check(needed=self.APP, http_statuses={base_url: ["404"]})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("error: could not fetch " + base_url + " after 3 attempts", result.stderr)
        self.assertEqual([call for call in calls if call.startswith("curl ")], [
            "curl https://download.freebsd.org/releases/amd64/amd64/15.1-RELEASE/MANIFEST",
        ] + ["curl " + base_url] * 3)
        self.assertEqual([call for call in calls if call.startswith("sleep ")], ["sleep 5", "sleep 10"])
        self.assertFalse([call for call in calls if call.startswith(("chroot", "mount"))])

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

    def test_the_default_mode_fails_on_a_missing_library(self):
        mode = DATA["on"]["workflow_call"]["inputs"]["runtime-library-check"]["default"]
        result, _ = self.run_check(needed=self.APP, mode=mode, owners={"libasound.so.2": "alsa-lib-1.2.14"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertTrue(annotation.startswith("::error "), annotation)
        self.assertIn("libasound.so.2", annotation)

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

    def test_a_missing_library_whose_name_does_not_start_with_lib_fails(self):
        # With rtld's default formats, ldd prints such a name without "=> not found".
        for library in ("plugin-helper.so.1", "plugin helper.so.1", "\tplugin.so.1"):
            with self.subTest(library=library):
                result, calls = self.run_check(needed={"app-1.0/bin/app": ["libc.so.7", library]})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                [annotation] = self.annotations(result)
                self.assertIn(f"{library} (no build package holds it), needed by app-1.0-freebsd-x86_64/app-1.0/bin/app", annotation)
                self.assertIn(r"chroot /usr/bin/ldd -f %o => %p\n -f %o => %p\n /craft-app/app-1.0-freebsd-x86_64/app-1.0/bin/app",
                              calls)

    def test_shared_objects_and_executables_are_found_by_their_elf_type(self):
        needed = {
            # A mode-0644 shared object without ".so" in its name.
            "app-1.0/lib/plugins/filter": ["libgone.so.1"],
            # A big-endian executable.
            "app-1.0/bin/tool": ["libmissing.so.2"],
            # An executable without execute permission, which ld-elf.so.1 would not run.
            "app-1.0/share/tool.bin": "unreadable",
            # A relocatable object is never loaded, so ldd is not run on it.
            "app-1.0/lib/stub.o": "unreadable",
            # A PIE executable, which ldd runs only with execute permission.
            "app-1.0/bin/pie": ["libpie.so.1"],
            "app-1.0/share/pie.bin": "unreadable",
            # A shared object whose PT_DYNAMIC size runs past the end of the file.
            "app-1.0/lib/broken.so": ["libbroken.so.1"],
        }
        kinds = {"app-1.0/lib/plugins/filter": (0o644, ET_DYN, "little"),
                 "app-1.0/bin/tool": (0o755, ET_EXEC, "big"),
                 "app-1.0/share/tool.bin": (0o644, ET_EXEC, "little"),
                 "app-1.0/lib/stub.o": (0o644, ET_REL, "little"),
                 "app-1.0/bin/pie": (0o755, ET_DYN, "big", True),
                 "app-1.0/share/pie.bin": (0o644, ET_DYN, "little", True),
                 "app-1.0/lib/broken.so": (0o444, ET_DYN, "little", False, 2**62)}
        result, _ = self.run_check(needed=needed, file_kinds=kinds)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        skipped, annotation = self.annotations(result)
        self.assertTrue(skipped.startswith("::error title=FreeBSD runtime libraries::"), skipped)
        self.assertIn("app-1.0-freebsd-x86_64/app-1.0/share/tool.bin", skipped)
        self.assertIn("app-1.0-freebsd-x86_64/app-1.0/share/pie.bin", skipped)
        self.assertNotIn("stub.o", skipped)
        self.assertIn("libgone.so.1 (no build package holds it), needed by app-1.0-freebsd-x86_64/app-1.0/lib/plugins/filter", annotation)
        self.assertIn("libmissing.so.2 (no build package holds it), needed by app-1.0-freebsd-x86_64/app-1.0/bin/tool", annotation)
        self.assertIn("libpie.so.1 (no build package holds it), needed by app-1.0-freebsd-x86_64/app-1.0/bin/pie", annotation)
        self.assertNotIn("stub.o", annotation)
        self.assertNotIn("tool.bin", annotation)
        self.assertIn("libbroken.so.1 (no build package holds it), needed by app-1.0-freebsd-x86_64/app-1.0/lib/broken.so", annotation)
        self.assertNotIn("pie.bin", annotation)
        self.assertIn("Checked 4 ELF files", result.stdout)

    def test_warn_reports_an_executable_without_execute_permission_and_passes(self):
        path = "app-1.0/share/tool.bin"
        kinds = {path: (0o644, ET_EXEC, "little")}
        needed = {path: "unreadable", "app-1.0/bin/app": ["libc.so.7"]}
        result, _ = self.run_check(needed=needed, mode="warn", file_kinds=kinds)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertTrue(annotation.startswith("::warning title=FreeBSD runtime libraries::"), annotation)
        self.assertIn(f"ldd could not run app-1.0-freebsd-x86_64/{path} due to missing execute permission", annotation)
        self.assertIn("Their libraries were not checked.", annotation)

    def test_warn_fails_when_the_only_elf_file_lacks_execute_permission(self):
        path = "app-1.0/share/tool.bin"
        kinds = {path: (0o644, ET_EXEC, "little")}
        result, _ = self.run_check(needed={path: "unreadable"}, mode="warn", file_kinds=kinds)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertTrue(annotation.startswith("::error title=FreeBSD runtime libraries::"), annotation)
        self.assertIn("No ELF file could be checked.", annotation)
        self.assertIn(f"ldd could not run app-1.0-freebsd-x86_64/{path} due to missing execute permission", annotation)
        self.assertNotIn("holds no ELF", result.stdout)

    def test_fail_reports_an_executable_without_execute_permission_as_the_only_elf_file(self):
        path = "app-1.0/share/tool.bin"
        kinds = {path: (0o644, ET_EXEC, "little")}
        result, _ = self.run_check(needed={path: "unreadable"}, file_kinds=kinds)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        [annotation] = self.annotations(result)
        self.assertTrue(annotation.startswith("::error title=FreeBSD runtime libraries::"), annotation)
        self.assertIn(f"ldd could not run app-1.0-freebsd-x86_64/{path} due to missing execute permission", annotation)
        self.assertNotIn("holds no ELF", result.stdout)

    def test_an_unreadable_file_still_reports_the_libraries_other_files_miss(self):
        needed = {"app-1.0/bin/app": ["libc.so.7", "libasound.so.2"], "app-1.0/bin/app-cli": "unreadable"}
        result, _ = self.run_check(needed=needed, mode="warn", owners={"libasound.so.2": "alsa-lib-1.2.14"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        unreadable, missing = self.annotations(result)
        self.assertTrue(unreadable.startswith("::error ") and "bin/app-cli: ldd:" in unreadable, unreadable)
        self.assertTrue(missing.startswith("::warning ") and "Add to runtime-packages: alsa-lib" in missing, missing)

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

    def test_static_diagnostic_for_another_path_or_dependency_is_unreadable(self):
        path = "app-1.0/bin/app"
        for diagnostic in ("static_other_path", "static_dependency"):
            with self.subTest(diagnostic=diagnostic):
                result, _ = self.run_check(needed={path: diagnostic})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                [annotation] = self.annotations(result)
                self.assertTrue(annotation.startswith("::error title=FreeBSD runtime libraries::"), annotation)
                self.assertIn(f"ldd could not read app-1.0-freebsd-x86_64/{path}:", annotation)

    def test_a_base_txz_that_does_not_match_its_manifest_is_never_extracted(self):
        for status in ("200", "404"):
            with self.subTest(mirror_http_status=status):
                result, calls = self.run_check(needed=self.APP, manifest_matches=False, mirror_http_status=status)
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

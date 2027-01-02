"""actions/freebsd-package with nightly-app: a program compiled in the guest or on a Linux runner."""
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

import yaml

ACTION = Path(__file__).resolve().parents[1] / "actions/freebsd-package"
RUN = yaml.safe_load((ACTION / "action.yml").read_text())["runs"]["steps"][0]["run"]
SHA = "abcdefabcdef" + "0" * 28
VERSION = "1.2.3-nightly.20261214.4.1.gabcdefabcdef"
CARGO = """#!/bin/sh
if [ -n "${CARGO_STATUS:-}" ]; then exit "$CARGO_STATUS"; fi
if [ "$1" = metadata ]; then
  printf '{"packages":[{"id":"cli","name":"photocraft-cli","version":"1.2.3","targets":[{"name":"photocraft-cli","kind":["bin"]}]}],"workspace_members":["cli"],"target_directory":"%s"}\n' "$CARGO_TARGET_DIR"
  exit
fi
echo "$CARGO_PROFILE_RELEASE_CODEGEN_UNITS $PHOTOCRAFT_VERSION $*" >> "$LOG"
out="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release"
mkdir -p "$out"
case "$*" in
  *"--bin photocraft-cli"*) echo "CLI $SYSTEM $PHOTOCRAFT_VERSION" > "$out/photocraft-cli"; chmod 755 "$out/photocraft-cli"; exit ;;
esac
if [ "$1" = run ]; then
  while [ "$1" != -- ]; do shift; done
  test "$2 $3" = "font-folder --packaged" && test -f "$5" && mkdir -p "$4/bundled" && chmod 700 "$4/bundled" || exit 1
  echo "$FOLDER_ID" > "$4/id.txt"
  echo font > "$4/bundled/Face [wght].ttf"
  exit
fi
printf '#!/bin/sh\\necho "PhotoCraft %s (nightly-v1)"\\n# %s\\n' "$PHOTOCRAFT_VERSION" "$SYSTEM" > "$out/photocraft"
printf 'exit\\n\\0photocraft-font-folder-id:%s:photocraft-packaged\\0' "$PROGRAM_ID" >> "$out/photocraft"
"""
FOLDER_ID = "0123456789abcdef"
# Stands in for package.py: a pkg(8) package is a tar archive with absolute paths.
PACK = """import pathlib, subprocess, tarfile
def absolute(member):
    member.name = "/" + member.name
    return member
archive, = pathlib.Path("dist/release").glob("*.tar.gz")
prefix = pathlib.Path("package/usr/local")
prefix.mkdir(parents=True)
subprocess.run(["tar", "-C", prefix, "-xf", archive], check=True)
subprocess.run(["damage", "pkg", prefix], check=True)
with tarfile.open(str(archive).replace(".tar.gz", ".pkg"), "w") as package:
    package.add("package/usr", "usr", filter=absolute)
"""
# damage <place> <folder> runs $DAMAGE in the font folder below <folder> when $DAMAGE_AT names the place.
DAMAGE = """#!/bin/sh
set -eu
[ "$1" = "${DAMAGE_AT:-}" ] || exit 0
cd "$2/libexec/photocraft-nightly/fonts"
font='bundled/Face [wght].ttf'
license=../../../share/doc/photocraft-nightly/OFL-inter.txt
eval "$DAMAGE"
"""
DAMAGES = {
    "missing font": ('rm "$font"', "missing libexec/photocraft-nightly/fonts/bundled/Face [wght].ttf"),
    "empty font": (': > "$font"', "changed libexec/photocraft-nightly/fonts/bundled/Face [wght].ttf"),
    "truncated font": ('printf fo > "$font"', "changed libexec/photocraft-nightly/fonts/bundled/Face [wght].ttf"),
    "changed font": ('echo tnof > "$font"', "changed libexec/photocraft-nightly/fonts/bundled/Face [wght].ttf"),
    "extra font": ("echo font > bundled/Other.ttf", "unexpected libexec/photocraft-nightly/fonts/bundled/Other.ttf"),
    "linked font": ('ln -sf ../id.txt "$font"', "Face [wght].ttf is not a regular file"),
    "missing license": ('rm "$license"', "missing share/doc/photocraft-nightly/OFL-inter.txt"),
    "changed license": ('echo other > "$license"', "changed share/doc/photocraft-nightly/OFL-inter.txt"),
    "extra license": ('cp "$license" "${license%inter.txt}other.txt"', "unexpected share/doc/photocraft-nightly/OFL-other.txt"),
    "other file": ("echo > ../../../share/doc/photocraft-nightly/README.md", "unexpected share/doc/photocraft-nightly/README.md"),
}


class NightlyProgramTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.log = self.root / "cargo.log"
        self.tools = self.root / "tools"
        self.tools.mkdir()
        (self.root / "pack.py").write_text(PACK)
        # The fake guest shares the runner's files, so its copy commands have nothing to move, except
        # for the assets that the action takes back.
        for name, text in (("cargo", CARGO), ("damage", DAMAGE),("rustc", "#!/bin/sh\necho host: test-host\n"), ("git", '#!/bin/sh\n[ "$1" != rev-parse ] || echo "$HEAD"\n'),
                           ("ssh", f'#!/bin/sh\ncase "$2" in *"python3 - "*) cat >/dev/null; exec python3 {self.root}/pack.py ;; '
                                   '*) SYSTEM=guest; export SYSTEM; exec sh -c "$2" ;; esac\n'),
                           ("scp", '#!/bin/sh\n[ "$1" = -rq ] || cp "${2#*:}" "$3"\n')):
            (self.tools / name).write_text(text)
            (self.tools / name).chmod(0o755)

    def action(self, arch="x86_64", **variables):
        """Runs the action's step in a new checkout and returns the result and the checkout."""
        app = Path(tempfile.mkdtemp(dir=self.root))
        family = app / "craft-fonts/fonts/inter"
        family.mkdir(parents=True)
        (family / "OFL.txt").write_text("license\n")
        linux, icons = app / "packaging/linux", app / "assets/app-icon"
        linux.mkdir(parents=True)
        icons.mkdir(parents=True)
        env = {**os.environ, "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}", "HOME": str(app), "LOG": str(self.log),
               "HEAD": SHA, "SYSTEM": "Linux", "GITHUB_ACTION_PATH": str(ACTION), "GITHUB_REPOSITORY": "storytold/photocraft",
               "GITHUB_WORKSPACE": str(app), "GITHUB_SHA": SHA, "GITHUB_REF": "refs/heads/main", "PACKAGE_CHECK": "false",
               "APP": "photocraft", "VERSION": VERSION, "BUILD_DATE": "2026-12-14", "ARCH": arch, "COMPILE": "false", "PROGRAM": "",
               "CARGO_TARGET_DIR": str(self.root / "target"), "FOLDER_ID": FOLDER_ID,
               "PROGRAM_ID": "embedded", **variables}
        # The desktop files have their own suite, and the paths of the VM become folders of the test.
        run = RUN.replace('cp "$GITHUB_ACTION_PATH/nightly-desktop.sh" .craft-nightly/desktop.sh',
                          "echo 'mkdir -p \"$2/share\"' > .craft-nightly/desktop.sh")
        nightly = (ACTION / "nightly.sh").read_text().replace("/var/tmp/", f"{self.root}/")
        # The folder can be damaged after the guest compiled it and after it is staged.
        for line, place, folder, after in (("  sh .craft-nightly/compile.sh -j 2\n", "guest", ".craft-nightly/fonts/files", True),
                                           ('tar -C "$prefix" -czf', "stage", '"$prefix"', False)):
            self.assertEqual(nightly.count(line), 1)
            damage = f"damage {place} {folder}\n"
            nightly = nightly.replace(line, line + damage if after else damage + line)
        (self.root / "nightly.sh").write_text(nightly)
        run = run.replace('"$GITHUB_ACTION_PATH/nightly.sh"', f"'{self.root}/nightly.sh'")
        return subprocess.run(["bash", "-c", run], cwd=app, env=env, capture_output=True, text=True, check=False), app

    def packaged(self, app, arch):
        with tarfile.open(app / f".craft-nightly/output/photocraft-{VERSION}-freebsd-{arch}.tar.gz") as archive:
            member = archive.getmember("libexec/photocraft-nightly/gui")
            self.assertEqual(member.mode & 0o777, 0o755)
            return archive.extractfile(member).read().decode()

    def cross(self, arch):
        shutil.rmtree(self.root / "craft-cross", ignore_errors=True)
        if arch == "aarch64":
            (self.root / "craft-cross").mkdir()
            (self.root / "craft-cross/env").write_text("export CARGO_BUILD_TARGET=aarch64-unknown-freebsd\n")

    def test_the_guest_packages_the_program_that_the_linux_runner_compiled(self):
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch):
                self.log.unlink(missing_ok=True)
                self.cross(arch)
                result, app = self.action(arch, COMPILE="true", CARGO_BUILD_TARGET=f"{arch}-unknown-freebsd")
                self.assertEqual(result.returncode, 0, result.stderr)
                # An artifact has no executable bit.
                program = shutil.copytree(app / ".craft-nightly/output", self.root / arch, copy_function=shutil.copyfile)
                self.assertEqual(self.log.read_text(), f"16 {VERSION} build --locked --release --bin photocraft\n")
                result, app = self.action(arch, PROGRAM=str(program))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("# Linux", self.packaged(app, arch))
                self.assertEqual(len(self.log.read_text().splitlines()), 1, "the guest compiled the program again")

    def test_the_optional_cli_is_compiled_with_the_program_and_handed_to_the_guest(self):
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch):
                self.log.unlink(missing_ok=True)
                self.cross(arch)
                result, app = self.action(arch, COMPILE="true", NIGHTLY_CLI="true", CARGO_BUILD_TARGET=f"{arch}-unknown-freebsd")
                self.assertEqual(result.returncode, 0, result.stderr)
                program = shutil.copytree(app / ".craft-nightly/output", self.root / arch, copy_function=shutil.copyfile)
                self.assertEqual(len(self.log.read_text().splitlines()), 2)
                result, app = self.action(arch, PROGRAM=str(program), NIGHTLY_CLI="true")
                self.assertEqual(result.returncode, 0, result.stderr)
                with tarfile.open(app / f".craft-nightly/output/photocraft-{VERSION}-freebsd-{arch}.tar.gz") as archive:
                    cli = archive.getmember("bin/photocraft-nightly-cli")
                    self.assertTrue(cli.mode & 0o111)
                    self.assertIn(f"CLI Linux {VERSION}".encode(), archive.extractfile(cli).read())
                self.assertEqual(len(self.log.read_text().splitlines()), 2, "the guest rebuilt the CLI")

    def test_without_a_program_the_guest_compiles_it(self):
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch):
                self.log.unlink(missing_ok=True)
                self.cross(arch)
                result, app = self.action(arch)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("# guest", self.packaged(app, arch))
                self.assertEqual(self.log.read_text(), f"16 {VERSION} build --locked --release --bin photocraft -j 2\n")

    def assert_font_folder(self, app, arch):
        with tarfile.open(app / f".craft-nightly/output/photocraft-{VERSION}-freebsd-{arch}.tar.gz") as archive:
            folder = "libexec/photocraft-nightly/fonts"
            self.assertEqual(archive.extractfile(f"{folder}/id.txt").read().decode(), f"{FOLDER_ID}\n")
            self.assertEqual(archive.getmember(f"{folder}/bundled").mode & 0o777, 0o755)
            self.assertEqual(archive.getmember(f"{folder}/bundled/Face [wght].ttf").mode & 0o777, 0o644)
            self.assertEqual(archive.extractfile("share/doc/photocraft-nightly/OFL-inter.txt").read(), b"license\n")

    def test_the_package_holds_the_font_folder_of_a_program_compiled_on_linux(self):
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch):
                self.log.unlink(missing_ok=True)
                self.cross(arch)
                result, app = self.action(arch, PROGRAM_ID=FOLDER_ID, COMPILE="true", CARGO_BUILD_TARGET=f"{arch}-unknown-freebsd")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(" run --locked -p xtask --target test-host -- font-folder --packaged ", self.log.read_text())
                output = app / ".craft-nightly/output"
                result, app = self.action(arch, PROGRAM=str(output))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_font_folder(app, arch)
                archive = next(output.glob("*-fonts.tar"))
                archive.write_text("not an archive")
                result, app = self.action(arch, PROGRAM=str(output))
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((app / "dist").exists(), "the guest packaged the program")
                archive.unlink()
                result, app = self.action(arch, PROGRAM=str(output))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"reads font folder {FOLDER_ID}", result.stderr)

    def test_the_package_holds_the_font_folder_of_a_program_compiled_in_the_guest(self):
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch):
                self.log.unlink(missing_ok=True)
                self.cross(arch)
                result, app = self.action(arch, PROGRAM_ID=FOLDER_ID)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(" run --locked -p xtask --target test-host -j 2 -- font-folder ", self.log.read_text())
                self.assert_font_folder(app, arch)

    def refused(self, result, app, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertFalse((app / ".craft-nightly/output").exists(), "the action took the package back")

    def test_refuses_a_damaged_font_folder_with_the_id_of_a_program_compiled_on_linux(self):
        for arch in ("x86_64", "aarch64"):
            self.cross(arch)
            result, app = self.action(arch, PROGRAM_ID=FOLDER_ID, COMPILE="true", CARGO_BUILD_TARGET=f"{arch}-unknown-freebsd")
            self.assertEqual(result.returncode, 0, result.stderr)
            output = app / ".craft-nightly/output"
            archive = output / f"photocraft-{VERSION}-freebsd-{arch}-fonts.tar"
            original = archive.read_bytes()
            no_list = ("rm ../../../../files.sha256", "the build wrote no list of its font files")
            for name, (command, message) in {**DAMAGES, "no list": no_list}.items():
                with self.subTest(name, arch=arch):
                    archive.write_bytes(original)
                    folder = Path(tempfile.mkdtemp(dir=self.root))
                    subprocess.run(["tar", "-C", folder, "-xf", archive], check=True)
                    subprocess.run([self.tools / "damage", "handoff", folder / "files"], check=True,
                                   env={**os.environ, "DAMAGE_AT": "handoff", "DAMAGE": command})
                    subprocess.run(["tar", "-C", folder, "-cf", archive, *sorted(path.name for path in folder.iterdir())], check=True)
                    result, app = self.action(arch, PROGRAM=str(output))
                    self.refused(result, app, message)
                    self.assertEqual(list((app / "dist/release").iterdir()), [], "the guest packaged the program")

    def test_refuses_a_damaged_font_folder_with_the_id_of_a_program_compiled_in_the_guest(self):
        for arch in ("x86_64", "aarch64"):
            self.cross(arch)
            for name, (command, message) in DAMAGES.items():
                with self.subTest(name, arch=arch):
                    result, app = self.action(arch, PROGRAM_ID=FOLDER_ID, DAMAGE_AT="guest", DAMAGE=command)
                    self.refused(result, app, message)
                    self.assertEqual(list((app / "dist/release").iterdir()), [], "the guest packaged the program")

    def test_refuses_a_finished_package_whose_font_files_differ(self):
        damages = {name: DAMAGES[name] for name in ("missing font", "changed font", "extra font", "missing license")}
        damages["other program"] = (f"printf 'photocraft-font-folder-id:{'f' * 16}' > ../gui", f"the program reads font folder {'f' * 16}, not {FOLDER_ID}")
        damages["linked folder"] = ("mv ../fonts ../moved && ln -s moved ../fonts", "libexec/photocraft-nightly/fonts is not a regular file")
        damages["program without a folder"] = ("echo embedded > ../gui", f"the program reads font folder none, not {FOLDER_ID}")
        for arch in ("x86_64", "aarch64"):
            self.cross(arch)
            for place, extension in (("stage", "tar.gz"), ("pkg", "pkg")):
                for name, (command, message) in damages.items():
                    with self.subTest(name, arch=arch, package=extension):
                        result, app = self.action(arch, PROGRAM_ID=FOLDER_ID, DAMAGE_AT=place, DAMAGE=command)
                        self.refused(result, app, message)
                        self.assertIn(f"::error::photocraft-{VERSION}-freebsd-{arch}.{extension}: ", result.stderr)

    def test_a_compile_that_writes_no_fonts_or_an_empty_one_is_not_handed_over(self):
        for name, old, new, message in (
                ("empty font", 'echo font > "$4/bundled/Face [wght].ttf"', ': > "$4/bundled/Face [wght].ttf"', "empty font files: "),
                ("no font", 'echo font > "$4/bundled/Face [wght].ttf"', ":", "the font folder holds no fonts")):
            with self.subTest(name):
                self.assertIn(old, CARGO)
                (self.tools / "cargo").write_text(CARGO.replace(old, new))
                result, app = self.action(PROGRAM_ID=FOLDER_ID, COMPILE="true", CARGO_BUILD_TARGET="x86_64-unknown-freebsd")
                self.refused(result, app, message)

    def test_refuses_a_program_built_for_another_font_folder(self):
        self.cross("x86_64")
        result, app = self.action(PROGRAM_ID="f" * 16)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"reads font folder {'f' * 16}", result.stderr)
        self.assertFalse((app / ".craft-nightly/output").exists())

    def test_a_program_whose_font_folder_cannot_be_written_is_not_handed_over(self):
        for name, tool, text in (("no host target", "rustc", "#!/bin/sh\n"),
                                 ("failing command", "cargo", CARGO.replace("while [", "exit 1; while [", 1))):
            with self.subTest(name):
                original = (self.tools / tool).read_text()
                (self.tools / tool).write_text(text)
                result, app = self.action(PROGRAM_ID=FOLDER_ID, COMPILE="true", CARGO_BUILD_TARGET="x86_64-unknown-freebsd")
                (self.tools / tool).write_text(original)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(list(app.glob(".craft-nightly/output/*")), [])

    def test_a_program_without_a_font_folder_gets_none(self):
        self.cross("x86_64")
        result, app = self.action(COMPILE="true", CARGO_BUILD_TARGET="x86_64-unknown-freebsd")
        output = app / ".craft-nightly/output"
        self.assertEqual([path.name for path in output.iterdir()], [f"photocraft-{VERSION}-freebsd-x86_64"])
        with tarfile.open(output / f"photocraft-{VERSION}-freebsd-x86_64-fonts.tar", "w") as archive:
            archive.add(ACTION / "package.py", "id.txt")
        result, app = self.action(PROGRAM=str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        with tarfile.open(app / f".craft-nightly/output/photocraft-{VERSION}-freebsd-x86_64.tar.gz") as archive:
            self.assertEqual([name for name in archive.getnames() if "fonts" in name or "OFL" in name], [])

    def test_a_compile_without_a_program_fails(self):
        release = self.root / "target/x86_64-unknown-freebsd/release"
        for name, status, stale in (("failed build with an earlier program", "101", True), ("no program at the path", "0", False)):
            with self.subTest(name):
                shutil.rmtree(release, ignore_errors=True)
                release.mkdir(parents=True)
                if stale:
                    (release / "photocraft").touch()
                result, app = self.action(COMPILE="true", CARGO_BUILD_TARGET="x86_64-unknown-freebsd", CARGO_STATUS=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(list(app.glob(".craft-nightly/output/*")), [])

    def test_refuses_the_wrong_program_target_or_commit_and_conflicting_modes(self):
        programs = self.root / "programs"
        programs.mkdir()
        for arch in ("x86_64", "aarch64"):
            (programs / f"photocraft-{VERSION}-freebsd-{arch}").write_text("#!/bin/sh\necho PhotoCraft 1.2.3\n")
        other = {"PROGRAM": str(programs), "VERSION": VERSION.replace(".4.1.", ".5.1.")}
        given = {"PROGRAM": str(programs)}
        compiled = {"COMPILE": "true", "CARGO_BUILD_TARGET": "x86_64-unknown-freebsd"}
        self.cross("aarch64")
        result, app = self.action("aarch64", **other)
        self.assertNotEqual(result.returncode, 0, "no version check runs in the guest for aarch64")
        self.assertFalse((app / ".craft-nightly/output").exists())
        self.cross("x86_64")
        for name, variables in (("another version", other), ("version it reports", given),
                                ("target", {**compiled, "CARGO_BUILD_TARGET": "aarch64-unknown-freebsd"}),
                                ("commit", {**compiled, "HEAD": "0" * 40}), ("both modes", {**compiled, **given}),
                                ("mode", {"COMPILE": "yes"}), ("stable package", {**given, "APP": ""}),
                                ("stable compile", {**compiled, "APP": ""})):
            with self.subTest(name):
                result, app = self.action(**variables)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((app / ".craft-nightly/output").exists())
                self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()

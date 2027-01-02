"""Execute the cache action's Bash using a fixture guest and real local rsync.

SSH and remote rsync paths are mapped to temporary directories. This checks the
actual transfer scripts without needing a FreeBSD host or the Actions service.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
ACTION = yaml.load((ROOT / "actions/freebsd-cargo-cache/action.yml").read_text(), Loader=yaml.BaseLoader)
IDENTITY = next(step["run"] for step in ACTION["runs"]["steps"] if step.get("id") == "identity")
TRANSFER = next(step["run"] for step in ACTION["runs"]["steps"] if step.get("name") == "Transfer Cargo data across the VM boundary")


CONDITION_TOKEN = re.compile(r"\s*(?:('[^']*')|(==|!=|&&|\|\||!|\(|\)|,)|([A-Za-z_][A-Za-z0-9_.-]*))")


def github_condition(expression, context):
    """Evaluates a step condition built from ==, !=, !, &&, ||, parentheses, quoted strings,
    startsWith and the identifiers in context. Anything else raises."""
    tokens, position = [], 0
    while expression[position:].strip():
        match = CONDITION_TOKEN.match(expression, position)
        if match is None:
            raise AssertionError(f"unsupported syntax: {expression[position:]!r}")
        tokens.append(next(group for group in match.groups() if group is not None))
        position = match.end()
    tokens.append(None)
    index = 0

    def take(expected=None):
        nonlocal index
        found = tokens[index]
        if found is None or (expected is not None and found != expected):
            raise AssertionError(f"expected {expected!r}, found {found!r}")
        index += 1
        return found

    def disjunction():
        value = conjunction()
        while tokens[index] == "||":
            take()
            value = conjunction() or value
        return value

    def conjunction():
        value = unary()
        while tokens[index] == "&&":
            take()
            value = unary() and value
        return value

    def unary():
        if tokens[index] == "!":
            take()
            return not unary()
        left = operand()
        if tokens[index] in ("==", "!="):
            operator = take()
            return (left == operand()) == (operator == "==")
        return left

    def operand():
        found = take()
        if found == "(":
            value = disjunction()
            take(")")
            return value
        if found == "startsWith":
            take("(")
            text = operand()
            take(",")
            prefix = operand()
            take(")")
            return text.lower().startswith(prefix.lower())
        if found.startswith("'"):
            return found[1:-1]
        if found not in context:
            raise AssertionError(f"unknown identifier {found!r}")
        return context[found]

    value = disjunction()
    if tokens[index] is not None:
        raise AssertionError(f"unexpected {tokens[index]!r}")
    return bool(value)


@unittest.skipUnless(shutil.which("rsync") and shutil.which("sha256sum"), "rsync and sha256sum required")
class CargoCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="freebsd-cache-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.guest = self.root / "guest"
        self.cache = self.root / "home/.cache/craft-freebsd-cargo"
        self.tools = self.root / "tools"
        self.tools.mkdir()
        (self.root / "home").mkdir()
        self.env = dict(os.environ, PATH=str(self.tools) + os.pathsep + os.environ["PATH"],
                        HOME=str(self.root / "home"), RUNNER_TEMP=str(self.root / "host"),
                        FIXTURE_GUEST=str(self.guest), REAL_RSYNC=shutil.which("rsync"),
                        CACHE_PHASE="restore", CACHE_PROFILE="debug", CACHE_TARGET="", CACHE_CAN_SAVE="true",
                        CACHE_PACKAGE_FALLBACK="false", CACHE_MATCHED_KEY="freebsd-cargo-v3-fixture",
                        CACHE_TARGET_PACKAGES="/var/tmp/craft-cross/cache",
                        CACHE_CONFIGURATION='{"features":"heif","fonts":"abc"}',
                        CACHE_SOURCE_HASH="lock-and-build-config", GITHUB_SHA="commit1",
                        GITHUB_WORKSPACE=str(self.root),
                        GITHUB_OUTPUT=str(self.root / "outputs"), FIXTURE_COMPILER="rustc 1.99.1",
                        FIXTURE_ARCH="amd64", FIXTURE_PACKAGES="gtk3-1\nrust-1\n",
                        FIXTURE_FREEBSD="15.1-RELEASE")
        self.tool("ssh", """import os, subprocess, sys
assert os.getcwd() == os.path.dirname(os.environ['FIXTURE_GUEST'])
command = sys.argv[2].replace('/var/tmp/', os.environ['FIXTURE_GUEST'] + '/var/tmp/')
login = os.environ.get('FIXTURE_LOGIN_SHELL', '/bin/sh')
flags = ['-f'] if login.endswith('csh') else []
script = sys.stdin.read().replace('/var/tmp/', os.environ['FIXTURE_GUEST'] + '/var/tmp/') if command == 'sh -eu' else None
sys.exit(subprocess.run([login, *flags, '-c', command], input=script, text=True).returncode)
""")
        self.tool("rsync", """import os, subprocess, sys
with open(os.path.join(os.environ["HOME"], "rsync.log"), "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
args = []
items = iter(sys.argv[1:])
for arg in items:
    if arg == '-e':
        next(items)
    elif arg.startswith('--rsync-path='):
        continue
    elif arg.startswith('freebsd:'):
        args.append(os.environ['FIXTURE_GUEST'] + arg[len('freebsd:'):])
    else:
        args.append(arg)
sys.exit(subprocess.run([os.environ['REAL_RSYNC'], *args]).returncode)
""")
        for name, variable in (("rustc", "FIXTURE_COMPILER"), ("uname", "FIXTURE_ARCH"),
                               ("pkg", "FIXTURE_PACKAGES"), ("freebsd-version", "FIXTURE_FREEBSD")):
            check_cwd = "assert os.getcwd() == os.environ['GITHUB_WORKSPACE']\n" if name == "rustc" else ""
            self.tool(name, f"import os\n{check_cwd}print(os.environ[{variable!r}])\n")
        # FreeBSD's sha256(1): -q prints only the digest.
        self.tool("sha256", "import hashlib, sys\nassert sys.argv[1] == '-q'\n"
                            "print(hashlib.sha256(open(sys.argv[2], 'rb').read()).hexdigest())\n")

    def tool(self, name, script):
        path = self.tools / name
        path.write_text(f"#!{sys.executable}\n" + script)
        path.chmod(0o755)

    def run_script(self, script, **env):
        return subprocess.run(["bash", "-c", script], cwd=self.root, env=dict(self.env, **env),
                              text=True, capture_output=True, timeout=20)

    def transfer(self, phase, **env):
        result = self.run_script(TRANSFER, CACHE_PHASE=phase, **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def write(self, root, path, value):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(value)

    def identity(self, **env):
        (self.root / "outputs").write_text("")
        result = self.run_script(IDENTITY, **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())

    def test_key_separates_toolchain_arch_native_packages_features_fonts_lock_and_profile(self):
        first = self.identity()
        self.assertEqual(first, self.identity())
        for env in ({"FIXTURE_COMPILER": "rustc 1.98.1"}, {"FIXTURE_ARCH": "aarch64"},
                    {"FIXTURE_PACKAGES": "gtk3-2\nrust-1\n"}, {"FIXTURE_FREEBSD": "15.0-RELEASE"},
                    {"CACHE_CONFIGURATION": '{"features":"","fonts":"abc"}'},
                    {"CACHE_CONFIGURATION": '{"features":"heif","fonts":"def"}'},
                    {"CACHE_SOURCE_HASH": "different-lock-or-build-script"}, {"CACHE_PROFILE": "release"}, {"CACHE_TARGET": "aarch64-unknown-freebsd"}):
            with self.subTest(env=env):
                self.assertNotEqual(first["prefix"], self.identity(**env)["prefix"])
        updated = self.identity(GITHUB_SHA="commit2")
        self.assertEqual(first["prefix"], updated["prefix"])
        self.assertNotEqual(first["key"], updated["key"])

    def test_only_the_source_hash_pins_an_exact_revision(self):
        first = self.identity()
        self.assertTrue(first["key"].startswith(first["prefix"]))
        self.assertTrue(first["prefix"].startswith(first["fallback-prefix"]))
        # A revision whose manifests moved (every release bumps a version) still
        # falls back to the previous revision's compiled dependencies.
        changed = self.identity(CACHE_SOURCE_HASH="different-lock-or-build-script")
        self.assertEqual(first["fallback-prefix"], changed["fallback-prefix"])
        self.assertNotEqual(first["key"], changed["key"])
        # Anything that changes artifact compatibility must not fall back.
        for env in ({"FIXTURE_COMPILER": "rustc 1.98.1"}, {"FIXTURE_ARCH": "aarch64"},
                    {"FIXTURE_PACKAGES": "gtk3-2\nrust-1\n"}, {"FIXTURE_FREEBSD": "15.0-RELEASE"},
                    {"CACHE_CONFIGURATION": '{"features":"heif","fonts":"def"}'},
                    {"CACHE_PROFILE": "release"}, {"CACHE_TARGET": "aarch64-unknown-freebsd"}):
            with self.subTest(env=env):
                self.assertNotEqual(first["fallback-prefix"], self.identity(**env)["fallback-prefix"])

    def test_package_fallback_restores_across_a_package_update(self):
        # freebsd.yml fetches the cross build's target packages before the restore.
        self.write(self.guest, "var/tmp/craft-cross/cache/gtk3-1.pkg", "link")
        first = self.identity(CACHE_PACKAGE_FALLBACK="true")
        self.assertTrue(first["prefix"].startswith(first["fallback-prefix"]))
        updated = self.identity(CACHE_PACKAGE_FALLBACK="true", FIXTURE_PACKAGES="gtk3-2\nrust-1\n")
        # The run after the repository updated a package pins the new versions exactly and still
        # restores the earlier entry through the fallback prefix.
        self.assertEqual(first["fallback-prefix"], updated["fallback-prefix"])
        self.assertNotEqual(first["package-prefix"], updated["package-prefix"])
        self.assertNotEqual(first["prefix"], updated["prefix"])
        # A revision whose manifests moved restores an entry for the same packages before one
        # from before a package update.
        moved = self.identity(CACHE_PACKAGE_FALLBACK="true", CACHE_SOURCE_HASH="different-lock-or-build-script")
        self.assertEqual(first["package-prefix"], moved["package-prefix"])
        self.assertNotEqual(first["prefix"], moved["prefix"])
        for identity in (first, updated, moved):
            self.assertTrue(identity["prefix"].startswith(identity["package-prefix"]))
            self.assertTrue(identity["package-prefix"].startswith(identity["fallback-prefix"]))
            self.assertNotEqual(identity["package-prefix"], identity["fallback-prefix"])
        for env in ({"FIXTURE_COMPILER": "rustc 1.98.1"}, {"FIXTURE_ARCH": "aarch64"},
                    {"FIXTURE_FREEBSD": "15.0-RELEASE"},
                    {"CACHE_CONFIGURATION": '{"features":"heif","fonts":"def"}'},
                    {"CACHE_PROFILE": "release"}, {"CACHE_TARGET": "aarch64-unknown-freebsd"}):
            with self.subTest(env=env):
                self.assertNotEqual(first["fallback-prefix"],
                                    self.identity(CACHE_PACKAGE_FALLBACK="true", **env)["fallback-prefix"])
        # Neither mode can restore the other's entries.
        self.assertNotEqual(first["fallback-prefix"], self.identity()["fallback-prefix"])

    def test_strict_keys_match_the_entries_saved_before_the_package_fallback(self):
        sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
        config = self.env["CACHE_CONFIGURATION"]
        guest = "rustc 1.99.1\n15.1-RELEASE\namd64\ngtk3-1\nrust-1"
        compatible = sha(f"{guest}\n{config}\ndebug\n")
        fingerprint = sha(f"{compatible}\nlock-and-build-config\n")
        # One combined read of rustc -vV, freebsd-version, uname -m and the sorted package list.
        identity = self.identity(FIXTURE_PACKAGES="gtk3-1\nrust-1")
        self.assertEqual(identity["fallback-prefix"], f"freebsd-cargo-v3-{compatible}-")
        self.assertEqual(identity["prefix"], f"freebsd-cargo-v3-{compatible}-{fingerprint}-")
        self.assertEqual(identity["package-prefix"], identity["fallback-prefix"])
        self.assertEqual(identity["legacy-prefix"], identity["fallback-prefix"])
        # With package-fallback, an entry saved in the package-keyed layout for the same packages
        # is still restored, before any entry from before a package update.
        fallback = self.identity(CACHE_PACKAGE_FALLBACK="true", FIXTURE_PACKAGES="gtk3-1\nrust-1")
        self.assertEqual(fallback["legacy-prefix"], f"freebsd-cargo-v3-{compatible}-")
        self.assertNotEqual(fallback["fallback-prefix"], fallback["legacy-prefix"])
        updated = self.identity(CACHE_PACKAGE_FALLBACK="true", FIXTURE_PACKAGES="gtk3-2\nrust-1")
        self.assertNotEqual(fallback["legacy-prefix"], updated["legacy-prefix"])

    def test_package_fallback_must_be_true_or_false(self):
        (self.root / "outputs").write_text("")
        result = self.run_script(IDENTITY, CACHE_PACKAGE_FALLBACK="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("package-fallback must be true or false", result.stderr)
        self.assertEqual((self.root / "outputs").read_text(), "")

    def test_a_cross_build_keys_its_target_packages(self):
        cache = self.guest / "var/tmp/craft-cross/cache"
        self.write(cache, "gtk3-3.24.51.pkg", "link")
        triple = "aarch64-unknown-freebsd"
        cross = self.identity(CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple)
        native = self.identity(CACHE_PACKAGE_FALLBACK="true")
        strict = self.identity(CACHE_TARGET=triple)
        (cache / "gtk3-3.24.51.pkg").rename(cache / "gtk3-3.24.52.pkg")
        updated = self.identity(CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple)
        # The guest's packages are the same, so only the target's packages moved the key.
        self.assertEqual(cross["fallback-prefix"], updated["fallback-prefix"])
        self.assertNotEqual(cross["package-prefix"], updated["package-prefix"])
        # An archive replaced under the same name moves the key too.
        self.write(cache, "gtk3-3.24.52.pkg", "rebuilt")
        rebuilt = self.identity(CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple)
        self.assertNotEqual(updated["package-prefix"], rebuilt["package-prefix"])
        self.write(cache, "gtk3-3.24.52.pkg", "link")
        # freebsd.yml does not extract rust-* archives into the sysroot.
        # Nor does it extract anything but *.pkg entries, or a link whose file is missing.
        self.write(cache, "rust-1.99.1.pkg", "toolchain")
        self.write(cache, "packagesite.yaml", "index")
        (cache / "gone-1.pkg").symlink_to(cache / "gone-1~0123.pkg")
        self.assertEqual(updated["prefix"], self.identity(CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple)["prefix"])
        (cache / "gtk3-3.24.52.pkg").rename(self.root / "gtk3-3.24.52.pkg")
        (self.root / "outputs").write_text("")
        result = self.run_script(IDENTITY, CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no target packages", result.stderr)
        (self.root / "gtk3-3.24.52.pkg").rename(cache / "gtk3-3.24.52.pkg")
        for name in ("rust-1.99.1.pkg", "packagesite.yaml", "gone-1.pkg"):
            (cache / name).unlink()
        for path, message in (("var/tmp/craft-cross/cache", "must be an absolute guest path"),
                              ("/var/tmp/$(id)", "may hold only letters, digits"),
                              ("/var/tmp/cross packages", "may hold only letters, digits")):
            with self.subTest(target_packages=path):
                (self.root / "outputs").write_text("")
                result = self.run_script(IDENTITY, CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple,
                                         CACHE_TARGET_PACKAGES=path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"target-packages {message}", result.stderr)
        # A caller without target-packages still gets a key; its restores always invalidate.
        unlisted = self.identity(CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple, CACHE_TARGET_PACKAGES="")
        self.assertEqual(unlisted["fallback-prefix"], cross["fallback-prefix"])
        step = next(s for s in ACTION["runs"]["steps"]
                    if s.get("name") == "Run linking build scripts again after a package update")
        for target, packages, matched, runs in (
                ("", "", "P-1", False), ("", "", "L-1", False), ("", "", "F-1", True),
                (triple, "/var/tmp/craft-cross/cache", "P-1", False),
                (triple, "/var/tmp/craft-cross/cache", "L-1", True),
                (triple, "/var/tmp/craft-cross/cache", "F-1", True),
                (triple, "", "P-1", True), (triple, "", "L-1", True), (triple, "", "F-1", True)):
            for fallback, phase in (("true", "restore"), ("false", "restore"), ("true", "save")):
                with self.subTest(target=target, packages=packages, matched=matched, fallback=fallback, phase=phase):
                    self.assertEqual(github_condition(step["if"], {
                        "inputs.phase": phase, "inputs.package-fallback": fallback, "inputs.target": target,
                        "inputs.target-packages": packages, "steps.restore.outputs.cache-matched-key": matched,
                        "steps.identity.outputs.package-prefix": "P-", "steps.identity.outputs.legacy-prefix": "L-",
                    }), runs and fallback == "true" and phase == "restore")
        self.assertFalse(github_condition(step["if"], {
            "inputs.phase": "restore", "inputs.package-fallback": "true", "inputs.target": "",
            "inputs.target-packages": "", "steps.restore.outputs.cache-matched-key": "",
            "steps.identity.outputs.package-prefix": "P-", "steps.identity.outputs.legacy-prefix": "L-"}))
        workflow = yaml.load((ROOT / ".github/workflows/freebsd.yml").read_text(), Loader=yaml.BaseLoader)
        restore = next(s for s in workflow["jobs"]["freebsd"]["steps"] if s.get("id") == "cargo-cache")
        self.assertEqual(restore["with"]["target-packages"],
                         "${{ matrix.arch == 'aarch64' && '/var/tmp/craft-cross/cache' || '' }}")
        self.assertEqual(native["package-prefix"], self.identity(CACHE_PACKAGE_FALLBACK="true")["package-prefix"])
        self.assertEqual(strict["prefix"], self.identity(CACHE_TARGET=triple)["prefix"])
        # A native build's key hashes the guest's packages alone.
        sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
        compatible = sha(f"rustc 1.99.1\n15.1-RELEASE\namd64\n{self.env['CACHE_CONFIGURATION']}\ndebug\n")
        installed = sha(f"{compatible}\ngtk3-1\nrust-1\n")
        plain = self.identity(CACHE_PACKAGE_FALLBACK="true", FIXTURE_PACKAGES="gtk3-1\nrust-1")
        self.assertEqual(plain["package-prefix"], f"freebsd-cargo-v3-{compatible}-{installed}-")
        # A cross build whose target packages cannot be listed has no key.
        for broken in (lambda: (cache / "gtk3-3.24.52.pkg").unlink(), lambda: cache.rmdir()):
            broken()
            (self.root / "outputs").write_text("")
            result = self.run_script(IDENTITY, CACHE_PACKAGE_FALLBACK="true", CACHE_TARGET=triple)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((self.root / "outputs").read_text(), "")

    def test_a_restore_from_before_a_package_update_reruns_build_scripts_that_link_packages(self):
        step = next(s for s in ACTION["runs"]["steps"]
                    if s.get("name") == "Run linking build scripts again after a package update")
        # test_a_cross_build_keys_its_target_packages evaluates the step's condition.
        names =[s.get("name") for s in ACTION["runs"]["steps"]]
        # The host copy is cleaned before the restore or the package checkpoint copies a profile.
        self.assertLess(names.index(step["name"]), names.index("Transfer Cargo data across the VM boundary"))
        outputs = {
            "gtk-sys-0123456789abcdef": "cargo:rustc-link-search=native=/usr/local/lib\ncargo:rustc-link-lib=gtk-3\n",
            "glib-sys-1111111111111111": "cargo::rustc-link-lib=dylib=glib-2.0\n",
            "fontconfig-sys-2222222222222222": "cargo:rustc-link-search=/usr/local/lib\n",
            "zstd-sys-5555555555555555": ("cargo:rustc-link-search=native=/var/tmp/craft-cross/sysroot/usr/local/lib\n"
                                          "cargo:rustc-link-lib=static=zstd\n"),
            "bindings-6666666666666666": "cargo:rerun-if-changed=/usr/local/include/foo.h\n",
            "flags-7777777777777777": "cargo::rustc-flags=-L native=lib -lfoo\n",
            "ring-3333333333333333": "cargo:rustc-link-search=native=/var/tmp/out\ncargo:rustc-link-lib=static=ring_core\n",
            "serde-4444444444444444": "cargo:rerun-if-changed=build.rs\n",
            "libc-8888888888888888": "cargo:rustc-cfg=freebsd14\ncargo::rustc-check-cfg=cfg(freebsd14)\n",
            "rpath-9999999999999999": "cargo:rustc-link-arg=-Wl,-rpath,/opt/lib\n",
            "linker-aaaaaaaaaaaaaaaa": "cargo::rustc-link-arg-bins=-lfoo\n",
            "harness-bbbbbbbbbbbbbbbb": "cargo:rustc-link-arg-bin=app=-Wl,--as-needed\ncargo:rustc-link-arg-tests=-lbar\n",
            "plugin-cccccccccccccccc": "cargo:rustc-cdylib-link-arg=-lbaz\n",
            # A pkg-config probe that only selects an API with a cfg flag.
            "probe-dddddddddddddddd": ("cargo:rerun-if-env-changed=LIBFOO_NO_PKG_CONFIG\n"
                                       "cargo:rerun-if-env-changed=PKG_CONFIG_PATH\ncargo:rustc-cfg=foo_2_0\n"),
            "docs-eeeeeeeeeeeeeeee": "cargo:rerun-if-env-changed=DOCS_RS\ncargo:rustc-cfg=docsrs\n",
        }
        profiles = ["target/debug", "target/release", "target/aarch64-unknown-freebsd/debug"]
        for profile in profiles:
            for unit, text in outputs.items():
                self.write(self.cache, f"{profile}/build/{unit}/output", text)
                self.write(self.cache, f"{profile}/.fingerprint/{unit}/run-build-script", "fingerprint")
            self.write(self.cache, f"{profile}/deps/libgtk_sys-0123456789abcdef.rlib", "rlib")
        result = self.run_script(step["run"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("build script runs to repeat after a package update: 36", result.stdout)
        for profile in profiles:
            for unit in outputs:
                kept = unit.startswith(("serde-", "libc-", "docs-"))
                self.assertEqual((self.cache / profile / "build" / unit).exists(), kept, unit)
                self.assertEqual((self.cache / profile / ".fingerprint" / unit).exists(), kept, unit)
            self.assertTrue((self.cache / profile / "deps/libgtk_sys-0123456789abcdef.rlib").exists())

    def test_cross_target_keys_cannot_restore_native_or_other_targets(self):
        native = self.identity()
        arm = self.identity(CACHE_TARGET="aarch64-unknown-freebsd")
        other = self.identity(CACHE_TARGET="riscv64-unknown-freebsd")
        self.assertEqual(len({item["fallback-prefix"] for item in (native, arm, other)}), 3)
        identity_step = next(step for step in ACTION["runs"]["steps"] if step.get("id") == "identity")
        self.assertEqual(identity_step["env"]["CACHE_TARGET"], "${{ inputs.target }}")
        # Empty target retains the exact pre-change native compatibility bytes.
        legacy = IDENTITY.replace('"$profile_identity" | sha256sum', '"$CACHE_PROFILE" | sha256sum')
        result = self.run_script(legacy)
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())
        self.assertEqual(outputs, native)

    def test_the_key_carries_the_day_before_the_revision(self):
        key = self.identity()["key"]
        prefix = self.identity()["prefix"]
        day, revision = key[len(prefix):].split("-", 1)
        self.assertRegex(day, r"^\d{8}$")
        self.assertEqual(revision, "commit1")

    def test_the_save_looks_up_todays_entry_for_the_same_fingerprint(self):
        step = next(s for s in ACTION["runs"]["steps"] if s.get("id") == "day")
        for key, expected in (("freebsd-cargo-v3-c-f-20261115-commit1", "freebsd-cargo-v3-c-f-20261115-"),
                              # A key from before the day was added: any entry for its fingerprint.
                              ("freebsd-cargo-v3-c-f-commit1", "freebsd-cargo-v3-c-f-")):
            with self.subTest(key=key):
                (self.root / "outputs").write_text("")
                result = self.run_script(step["run"], KEY=key)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.root / "outputs").read_text(), f"prefix={expected}\n")

    def test_cache_save_input_does_not_change_the_key(self):
        # The configuration as the workflow's jq step writes it: two-space indent, inputs in declared
        # order, non-ASCII text literal and U+007F escaped as \u007f.
        before = ('{\n  "architectures": "",\n  "build-jobs": 4,\n  "skip-tests": false,\n'
                  '  "custom-test-command": "export A=0\\nrun \\"$x\\" /tmp \u00e9\\u007f"\n}')
        with_input = before[:-2] + ',\n  "cache-save": %s\n}'
        key = self.identity(CACHE_CONFIGURATION=before)["key"]
        for value in ("true", "false"):
            with self.subTest(value=value):
                self.assertEqual(self.identity(CACHE_CONFIGURATION=with_input % value)["key"], key)
        changed = before.replace('"build-jobs": 4', '"build-jobs": 2') [:-2] + ',\n  "cache-save": false\n}'
        self.assertNotEqual(self.identity(CACHE_CONFIGURATION=changed)["key"], key)

    def test_save_off_restores_but_never_saves(self):
        steps = ACTION["runs"]["steps"]
        self.assertEqual(ACTION["inputs"]["save"]["default"], "true")
        transfer = next(s for s in steps if s.get("name") == "Transfer Cargo data across the VM boundary")
        self.assertIn("inputs.save == 'true'", transfer["env"]["CACHE_CAN_SAVE"])
        for step in steps:
            if step.get("id") == "day" or step.get("uses", "").startswith("actions/cache/save@"):
                self.assertIn("inputs.save == 'true'", step["if"])
        restore = next(s for s in steps if s.get("id") == "restore")
        self.assertNotIn("inputs.save", restore.get("if", ""))
        self.transfer("restore")
        self.write(self.guest, "var/tmp/craft-target/debug/deps/libdependency.rlib", "built")
        self.transfer("package", CACHE_CAN_SAVE="false")
        self.transfer("save", CACHE_CAN_SAVE="false")
        self.assertFalse((self.cache / "target/debug/deps/libdependency.rlib").exists())
        workflow = yaml.load((ROOT / ".github/workflows/freebsd.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["on"]["workflow_call"]["inputs"]["cache-save"]["default"], "true")
        cache_steps = [s for s in workflow["jobs"]["freebsd"]["steps"] if "/freebsd-cargo-cache@" in s.get("uses", "")]
        for step in cache_steps:
            if step["with"].get("phase") in ("package", "save"):
                self.assertEqual(step["with"]["save"], "${{ inputs.cache-save }}")
            if step["with"].get("phase") == "save":
                self.assertIn("&& inputs.cache-save &&", step["if"])

    def test_cold_restore_is_valid_and_warm_restore_loads_only_selected_profile(self):
        self.transfer("restore")
        self.write(self.cache, "registry/src/dependency/lib.rs", "source")
        self.write(self.cache, "git/db/repository/objects/pack/data", "git-object")
        self.write(self.cache, "target/debug/deps/libdependency.rlib", "dev-artifact")
        self.write(self.cache, "target/release/deps/libdependency.rlib", "release-artifact")
        self.transfer("restore")
        self.assertEqual((self.guest / "var/tmp/craft-cargo/registry/src/dependency/lib.rs").read_text(), "source")
        self.assertEqual((self.guest / "var/tmp/craft-target/debug/deps/libdependency.rlib").read_text(), "dev-artifact")
        self.assertFalse((self.guest / "var/tmp/craft-target/release/deps/libdependency.rlib").exists())

    def test_package_checkpoint_and_save_keep_both_profiles_without_credentials(self):
        self.transfer("restore")
        self.write(self.guest, "var/tmp/craft-target/debug/deps/test-app", "test-binary")
        self.write(self.guest, "var/tmp/craft-target/debug/incremental/state", "discard")
        self.write(self.guest, "var/tmp/craft-cargo/credentials.toml", "do-not-cache")
        self.write(self.guest, "var/tmp/craft-cargo/config.toml", "do-not-cache")
        self.write(self.guest, "var/tmp/craft-cargo/registry/cache/dependency.crate", "crate")
        self.write(self.cache, "target/release/deps/libdependency.rlib", "cached-release")
        self.transfer("package")
        self.assertFalse((self.guest / "var/tmp/craft-target/debug").exists())
        self.assertEqual((self.cache / "target/debug/deps/test-app").read_text(), "test-binary")
        self.assertFalse((self.cache / "target/debug/incremental").exists())
        self.assertEqual((self.guest / "var/tmp/craft-target/release/deps/libdependency.rlib").read_text(), "cached-release")
        self.write(self.guest, "var/tmp/craft-target/release/app", "new-release")
        self.transfer("save")
        self.assertEqual((self.cache / "target/debug/deps/test-app").read_text(), "test-binary")
        self.assertEqual((self.cache / "target/release/app").read_text(), "new-release")
        self.assertEqual((self.cache / "registry/cache/dependency.crate").read_text(), "crate")
        self.assertFalse(any("credentials" in str(f) or f.name == "config.toml" for f in self.cache.rglob("*")))

    def test_release_profile_round_trip_preserves_compiled_output(self):
        self.write(self.cache, "target/release/deps/libdependency.rlib", "cached-release")
        self.transfer("restore", CACHE_PROFILE="release")
        self.assertEqual((self.guest / "var/tmp/craft-target/release/deps/libdependency.rlib").read_text(), "cached-release")
        self.write(self.guest, "var/tmp/craft-target/release/app", "release")
        self.transfer("save", CACHE_PROFILE="release")
        self.assertEqual((self.cache / "target/release/app").read_text(), "release")

    def test_pr_never_copies_guest_content_back_to_the_cache(self):
        self.transfer("restore")
        self.write(self.guest, "var/tmp/craft-target/debug/deps/untrusted", "PR-content")
        self.transfer("package", CACHE_CAN_SAVE="false")
        self.transfer("save", CACHE_CAN_SAVE="false")
        self.assertFalse((self.cache / "target/debug/deps/untrusted").exists())
        save = next(step for step in ACTION["runs"]["steps"] if step.get("uses", "").startswith("actions/cache/save@"))
        self.assertIn("github.event_name != 'pull_request'", save["if"])
        self.assertIn("github.event_name != 'pull_request_target'", save["if"])

    def test_reported_large_profiles_are_saved_and_restored_without_pruning(self):
        # Represent profiles >2 GiB without allocating gigabytes in a unit test.
        # A local size-pruning implementation would discard these components.
        self.tool("du", "print('3145728\\tfixture')\n")
        self.transfer("restore")
        for profile in ("debug", "release"):
            self.write(self.guest, f"var/tmp/craft-target/{profile}/deps/app", profile * 16384)
        self.write(self.guest, "var/tmp/craft-cargo/registry/src/dependency/lib.rs", "source")
        self.transfer("save", CACHE_MAX_KIB="2097152")
        for profile in ("debug", "release"):
            self.assertEqual((self.cache / f"target/{profile}/deps/app").read_text(), profile * 16384)
        self.assertEqual((self.cache / "registry/src/dependency/lib.rs").read_text(), "source")
        # Restore both profiles in separate invocations, as the real VM does.
        shutil.rmtree(self.guest / "var/tmp/craft-target")
        self.transfer("restore", CACHE_MAX_KIB="2097152")
        self.assertTrue((self.guest / "var/tmp/craft-target/debug/deps/app").is_file())
        self.transfer("restore", CACHE_PROFILE="release", CACHE_MAX_KIB="2097152")
        self.assertTrue((self.guest / "var/tmp/craft-target/release/deps/app").is_file())
        self.assertTrue((self.cache / "target/debug/deps/app").is_file())

    def test_failed_export_discards_partial_host_profile(self):
        self.transfer("restore")
        self.write(self.guest, "var/tmp/craft-target/debug/deps/app", "built")
        self.tool("rsync", "import pathlib, sys\np = pathlib.Path(sys.argv[-1])\np.mkdir(parents=True, exist_ok=True)\n(p / 'partial').write_text('incomplete')\nsys.exit(23)\n")
        result = self.run_script(TRANSFER, CACHE_PHASE="package")
        self.assertEqual(result.returncode, 23, result)
        self.assertFalse((self.cache / "target/debug").exists())

    def test_save_without_registry_or_git_still_exports_compiled_profile(self):
        self.write(self.guest, "var/tmp/craft-target/release/app", "built")
        self.transfer("save", CACHE_PROFILE="release")
        self.assertEqual((self.cache / "target/release/app").read_text(), "built")

    @unittest.skipUnless(shutil.which("csh") or shutil.which("tcsh"), "csh/tcsh required")
    def test_csh_login_shell_supports_identity_checkpoint_and_save(self):
        self.env["FIXTURE_LOGIN_SHELL"] = shutil.which("csh") or shutil.which("tcsh")
        self.assertTrue(self.identity()["key"])
        self.test_package_checkpoint_and_save_keep_both_profiles_without_credentials()

    def test_incremental_dependency_sources_survive_but_profile_state_is_excluded(self):
        self.transfer("restore")
        paths = ("registry/src/crate/incremental/lib.rs", "git/checkouts/repo/incremental/lib.rs")
        for path in paths:
            self.write(self.guest, "var/tmp/craft-cargo/" + path, "source")
        self.write(self.guest, "var/tmp/craft-target/debug/incremental/state", "discard")
        self.write(self.guest, "var/tmp/craft-target/debug/build/dependency/incremental/lib.rs", "keep")
        self.transfer("save")
        for path in paths:
            self.assertEqual((self.cache / path).read_text(), "source")
        self.assertFalse((self.cache / "target/debug/incremental").exists())
        self.assertEqual((self.cache / "target/debug/build/dependency/incremental/lib.rs").read_text(), "keep")

    def test_save_leaves_out_workspace_artifacts_and_keeps_dependencies(self):
        metadata = ('{"workspace_members":["a","b","c"],"packages":['
                    '{"id":"a","name":"my-app","targets":[{"name":"my-app"},{"name":"import_fuzz"},'
                    '{"name":"libfoo"},{"name":"bar"},{"name":"dev_only"}]},'
                    '{"id":"b","name":"build","targets":[{"name":"build"}]},'
                    '{"id":"c","name":"shared-geom","targets":[{"name":"shared-geom"}]}]}')
        self.tool("cargo", "import os, sys\nassert os.getcwd() == os.environ['GITHUB_WORKSPACE']\n"
                  "assert sys.argv[1] == 'metadata', sys.argv\n"
                  "if '--no-deps' not in sys.argv:\n"
                  "    sys.exit('dev-only dependency sources have not been downloaded')\n"
                  f"print({metadata!r})\n")
        self.write(self.root, "Cargo.lock", '\n'.join([
            'version = 4',
            '[[package]]', 'name = "my-app"', 'version = "0.1.0"',
            '[[package]]', 'name = "shared-geom"', 'version = "0.1.0"',
            'source = "git+https://example.com/shared-geom#abcdef"',
            '[[package]]', 'name = "serde"', 'version = "1.0.0"',
            'source = "registry+https://github.com/rust-lang/crates.io-index"',
            '[[package]]', 'name = "foo"', 'version = "1.0.0"',
            'source = "registry+https://github.com/rust-lang/crates.io-index"',
            '[[package]]', 'name = "libbar"', 'version = "1.0.0"',
            'source = "registry+https://github.com/rust-lang/crates.io-index"',
            '[[package]]', 'name = "dev-only"', 'version = "1.0.0"',
            'source = "registry+https://github.com/rust-lang/crates.io-index"',
        ]))
        self.transfer("restore", CACHE_PROFILE="release")
        profile = "var/tmp/craft-target/release/"
        h = "0123456789abcdef"
        workspace = (f"deps/my_app-{h}", f"deps/my_app-{h}.d", f"deps/libmy_app-{h}.rlib", f"deps/import_fuzz-{h}",
                     f".fingerprint/my-app-{h}/lib", f"build/my-app-{h}/output", "my-app", "my-app.d",
                     "examples/demo", f"deps/build-{h}", f"deps/liblibfoo-{h}.rlib",
                     f"deps/bar-{h}", "liblibfoo.rlib", "bar")
        dependencies = (f"deps/libserde-{h}.rlib", f"deps/serde-{h}.d", f".fingerprint/serde-{h}/lib",
                        f"build/serde-{h}/output", f"deps/libmy_app_sys-{h}.rlib",
                        f".fingerprint/my-app-sys-{h}/lib", f"build/my-app-sys-{h}/output",
                        f"deps/libshared_geom-{h}.rlib", f".fingerprint/shared-geom-{h}/lib",
                        f"build/shared-geom-{h}/output", f"deps/libfoo-{h}.rlib", f"deps/libfoo-{h}.d",
                        f"deps/libfoo-{h}", f"deps/libbar-{h}.rlib", f"deps/libbar-{h}",
                        f"deps/liblibbar-{h}.rlib", "libbar.rlib", f"deps/libdev_only-{h}.rlib",
                        f".fingerprint/dev-only-{h}/lib", f"build/dev-only-{h}/output",
                        f"deps/my_app-{h}0.d", f"deps/my_app-{h[:-1]}.d")
        for path in workspace:
            self.write(self.guest, profile + path, "workspace")
        for path in dependencies:
            self.write(self.guest, profile + path, "dependency")
        self.transfer("save", CACHE_PROFILE="release")
        saved = self.cache / "target/release"
        for path in workspace:
            self.assertFalse((saved / path).exists(), path)
        for path in dependencies:
            self.assertEqual((saved / path).read_text(), "dependency", path)

    def test_save_copies_only_what_changed_since_the_restore(self):
        for path, value in (("target/release/deps/libsame.rlib", "same"), ("target/release/deps/libchanged.rlib", "old"),
                            ("target/release/build/dependency/out/generated.rs", "old"), ("target/release/libbundled.so", "old"),
                            ("target/release/deps/libremoved.rlib", "gone"), ("target/release/incremental/state", "stale"),
                            ("registry/src/dependency/lib.rs", "source"), ("git/db/repository/objects/pack/data", "object")):
            self.write(self.cache, path, value)
        self.transfer("restore", CACHE_PROFILE="release")
        guest_target = self.guest / "var/tmp/craft-target/release"
        self.write(guest_target, "deps/libchanged.rlib", "new")
        later = (guest_target / "deps/libchanged.rlib").stat().st_mtime + 100
        os.utime(guest_target / "deps/libchanged.rlib", (later, later))
        # Build and packaging scripts that extract files with the archive's fixed mtime.
        for path in ("build/dependency/out/generated.rs", "libbundled.so"):
            extracted = (guest_target / path).stat().st_mtime_ns
            (guest_target / path).write_text("new")
            os.utime(guest_target / path, ns=(extracted, extracted))
        (guest_target / "deps/libremoved.rlib").unlink()
        self.write(guest_target, "deps/libadded.rlib", "added")
        # Same size and mtime as the guest's files, different content: only a full copy rewrites them.
        untouched = {"target/release/deps/libsame.rlib": "SAME", "registry/src/dependency/lib.rs": "SOURCE",
                     "git/db/repository/objects/pack/data": "OBJECT"}
        for path, value in untouched.items():
            host = self.cache / path
            stat = host.stat()
            host.write_text(value)
            os.utime(host, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.transfer("save", CACHE_PROFILE="release")
        for path, value in untouched.items():
            self.assertEqual((self.cache / path).read_text(), value, path)
        saved = self.cache / "target/release"
        self.assertEqual((saved / "deps/libchanged.rlib").read_text(), "new")
        self.assertEqual((saved / "build/dependency/out/generated.rs").read_text(), "new")
        self.assertEqual((saved / "libbundled.so").read_text(), "new")
        self.assertEqual((saved / "deps/libadded.rlib").read_text(), "added")
        self.assertFalse((saved / "deps/libremoved.rlib").exists())
        self.assertFalse((saved / "incremental").exists())

    def test_save_copies_a_rewrite_with_the_same_size_within_the_same_second(self):
        # openrsync, the rsync of macOS, accepts --modify-window=-1 and still compares whole seconds.
        version = subprocess.run(["rsync", "--version"], capture_output=True, text=True).stdout
        if "openrsync" in version:
            self.fail("an rsync that compares the nanoseconds of file times is needed; openrsync does not")
        self.write(self.cache, "target/release/deps/libsubsecond.rlib", "old")
        self.transfer("restore", CACHE_PROFILE="release")
        file = self.guest / "var/tmp/craft-target/release/deps/libsubsecond.rlib"
        self.assertEqual(file.read_text(), "old")
        restored = file.stat().st_mtime_ns
        file.write_text("new")
        rewritten = restored - 1 if restored % 10**9 else restored + 1
        os.utime(file, ns=(rewritten, rewritten))
        self.transfer("save", CACHE_PROFILE="release")
        self.assertEqual((self.cache / "target/release/deps/libsubsecond.rlib").read_text(), "new")

    def test_untouched_empty_guest_profile_preserves_host_artifacts(self):
        self.write(self.cache, "target/release/app", "cached-release")
        self.transfer("restore")
        self.assertFalse(any((self.guest / "var/tmp/craft-target/release").iterdir()))
        self.transfer("save")
        self.assertEqual((self.cache / "target/release/app").read_text(), "cached-release")

    def forget_verified_profiles(self):
        step = next(s for s in ACTION["runs"]["steps"] if s.get("name") == "Forget the profiles an earlier restore verified")
        self.assertEqual(step["if"], "inputs.phase == 'restore'")
        result = self.run_script(step["run"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def interrupted_fallback_restore(self):
        # actions/cache restored an entry from before a package update, and the restore timed out
        # before the invalidation step finished, so the transfer never ran.
        self.forget_verified_profiles()
        self.write(self.cache, "target/debug/build/gtk-sys-0123456789abcdef/output", "cargo:rustc-link-lib=gtk-3\n")
        self.write(self.cache, "target/release/build/gtk-sys-0123456789abcdef/output", "cargo:rustc-link-lib=gtk-3\n")
        self.write(self.cache, "target/release/deps/libgtk_sys-0123456789abcdef.rlib", "stale-release")
        self.write(self.cache, "registry/src/dependency/lib.rs", "source")
        # The build step empties the guest after a failed restore and compiles the debug profile again.
        self.write(self.guest, "var/tmp/craft-target/debug/deps/libdependency.rlib", "fresh-debug")

    def test_interrupted_restore_keeps_the_host_release_profile_out_of_package_and_save(self):
        self.interrupted_fallback_restore()
        self.transfer("package")
        self.assertEqual((self.cache / "target/debug/deps/libdependency.rlib").read_text(), "fresh-debug")
        self.assertFalse((self.cache / "target/debug/build/gtk-sys-0123456789abcdef").exists())
        self.assertEqual(list((self.cache / "target/release").rglob("*")), [])
        self.assertEqual(list((self.guest / "var/tmp/craft-target/release").iterdir()), [])
        # The package step builds a new release profile; the save keeps it and the fresh debug export.
        self.write(self.guest, "var/tmp/craft-target/release/deps/librelease.rlib", "fresh-release")
        self.transfer("save")
        self.assertEqual((self.cache / "target/debug/deps/libdependency.rlib").read_text(), "fresh-debug")
        self.assertEqual(sorted(p.name for p in (self.cache / "target/release/deps").iterdir()), ["librelease.rlib"])
        self.assertEqual((self.cache / "registry/src/dependency/lib.rs").read_text(), "source")

    def test_interrupted_restore_saves_no_host_profile_the_guest_did_not_replace(self):
        self.interrupted_fallback_restore()
        # No package check, and the build step removed every guest profile but debug.
        self.transfer("save")
        self.assertEqual((self.cache / "target/debug/deps/libdependency.rlib").read_text(), "fresh-debug")
        self.assertFalse((self.cache / "target/release").exists())

    def test_interrupted_restore_with_an_empty_guest_profile_saves_nothing_for_it(self):
        self.interrupted_fallback_restore()
        shutil.rmtree(self.guest / "var/tmp/craft-target/debug")
        (self.guest / "var/tmp/craft-target/debug").mkdir()
        (self.guest / "var/tmp/craft-target/release").mkdir()
        self.transfer("save")
        self.assertFalse((self.cache / "target/debug").exists())
        self.assertFalse((self.cache / "target/release").exists())

    def test_a_checkpoint_killed_during_its_copy_saves_no_partial_debug_profile(self):
        self.write(self.cache, "target/debug/deps/libold.rlib", "cached-debug")
        self.write(self.cache, "target/release/deps/libdependency.rlib", "cached-release")
        self.transfer("restore")
        self.write(self.guest, "var/tmp/craft-target/debug/deps/libnew.rlib", "fresh-debug")
        rsync = (self.tools / "rsync").read_text()
        # The step's timeout kills the transfer while the copy into the host profile runs.
        self.tool("rsync", "import os, pathlib, signal, sys\np = pathlib.Path(sys.argv[-1])\n"
                           "p.mkdir(parents=True, exist_ok=True)\n(p / 'partial').write_text('incomplete')\n"
                           "os.kill(os.getppid(), signal.SIGKILL)\n")
        result = self.run_script(TRANSFER, CACHE_PHASE="package")
        self.assertEqual(result.returncode, -signal.SIGKILL, result)
        self.assertTrue((self.cache / "target/debug/partial").exists())
        (self.tools / "rsync").write_text(rsync)
        # The package build removes the guest's debug profile.
        shutil.rmtree(self.guest / "var/tmp/craft-target/debug")
        self.transfer("save")
        self.assertFalse((self.cache / "target/debug").exists())
        self.assertEqual((self.cache / "target/release/deps/libdependency.rlib").read_text(), "cached-release")

    def test_failed_transfer_into_the_guest_leaves_the_restore_unverified(self):
        self.forget_verified_profiles()
        self.write(self.cache, "target/release/deps/libdependency.rlib", "cached-release")
        self.write(self.cache, "target/debug/deps/libdependency.rlib", "cached-debug")
        real = self.tools / "rsync"
        failing = self.tools / "rsync-failing"
        failing.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(30)\n")
        failing.chmod(0o755)
        real.rename(self.tools / "rsync-real")
        failing.rename(real)
        result = self.run_script(TRANSFER, CACHE_PHASE="restore")
        self.assertEqual(result.returncode, 30, result.stdout + result.stderr)
        real.unlink()
        (self.tools / "rsync-real").rename(real)
        shutil.rmtree(self.guest / "var/tmp/craft-target")
        self.transfer("save")
        self.assertFalse((self.cache / "target/release").exists())
        self.assertFalse((self.cache / "target/debug").exists())

    def test_a_restore_that_matched_nothing_starts_from_an_empty_host_copy(self):
        # Part of an entry whose download or extraction failed.
        self.write(self.cache, "target/debug/deps/libpartial.rlib", "partial")
        self.write(self.cache, "registry/src/partial/lib.rs", "partial")
        self.transfer("restore", CACHE_MATCHED_KEY="")
        self.assertEqual(list((self.guest / "var/tmp/craft-target/debug").iterdir()), [])
        self.assertFalse((self.guest / "var/tmp/craft-cargo/registry/src").exists())
        self.assertFalse((self.cache / "target/debug/deps").exists())

    def test_the_verified_record_is_cleared_first_and_never_cached(self):
        self.transfer("restore")
        for profile in ("debug", "release"):
            self.assertTrue((self.root / f"home/.cache/craft-freebsd-cargo-verified/target_{profile}").exists())
        self.forget_verified_profiles()
        self.assertFalse((self.root / "home/.cache/craft-freebsd-cargo-verified").exists())
        names = [s.get("name") for s in ACTION["runs"]["steps"]]
        self.assertLess(names.index("Forget the profiles an earlier restore verified"),
                        names.index("Restore guest Cargo data on the host"))
        for step in ACTION["runs"]["steps"]:
            if step.get("uses", "").startswith("actions/cache/"):
                self.assertNotIn("verified", step["with"]["path"])
        transfer = next(s for s in ACTION["runs"]["steps"] if s.get("name") == "Transfer Cargo data across the VM boundary")
        self.assertEqual(transfer["env"]["CACHE_MATCHED_KEY"], "${{ steps.restore.outputs.cache-matched-key }}")

    def test_cross_target_round_trip_keeps_the_triple_directory(self):
        triple = "aarch64-unknown-freebsd"
        self.write(self.cache, "target/release/build/dependency/output", "host-build-script")
        self.write(self.cache, f"target/{triple}/release/deps/libdependency.rlib", "cached-cross")
        self.transfer("restore", CACHE_PROFILE="release", CACHE_TARGET=triple)
        self.assertEqual((self.guest / "var/tmp/craft-target/release/build/dependency/output").read_text(), "host-build-script")
        self.assertEqual((self.guest / f"var/tmp/craft-target/{triple}/release/deps/libdependency.rlib").read_text(), "cached-cross")
        self.write(self.guest, f"var/tmp/craft-target/{triple}/release/app", "cross-release")
        self.write(self.guest, f"var/tmp/craft-target/{triple}/release/incremental/state", "discard")
        self.transfer("save", CACHE_PROFILE="release", CACHE_TARGET=triple)
        self.assertEqual((self.cache / f"target/{triple}/release/app").read_text(), "cross-release")
        self.assertEqual((self.cache / f"target/{triple}/release/deps/libdependency.rlib").read_text(), "cached-cross")
        self.assertFalse((self.cache / f"target/{triple}/release/incremental").exists())
        self.assertEqual((self.cache / "target/release/build/dependency/output").read_text(), "host-build-script")

    def test_native_build_leaves_cross_directories_alone(self):
        self.write(self.cache, "target/aarch64-unknown-freebsd/release/app", "other-arch")
        self.transfer("restore", CACHE_PROFILE="release")
        self.assertFalse((self.guest / "var/tmp/craft-target/aarch64-unknown-freebsd").exists())

    def test_target_must_be_a_plain_triple(self):
        for target in ("../../etc", "aarch64 unknown", "a;rm -rf /", "Aarch64/x"):
            with self.subTest(target=target):
                result = self.run_script(TRANSFER, CACHE_PROFILE="release", CACHE_TARGET=target)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("invalid cache target", result.stderr)

    def test_transport_failure_is_visible(self):
        self.tool("rsync", "import sys\nsys.exit(23)\n")
        result = self.run_script(TRANSFER)
        self.assertEqual(result.returncode, 23, result)


class WorkflowCacheIntegrationTests(unittest.TestCase):
    # Release inputs that do not change what the FreeBSD job compiles, so they stay out of the
    # cache key. contributors-artifact names the run itself, and a key that held it could never
    # be restored by a later run; dry-run must share the release's entry so a dry run warms it;
    # publish only decides whether the finished draft is published.
    RELEASE_INPUTS_OUTSIDE_THE_KEY = {
        "app-title", "web-craft-fonts", "web-defer-wasm-opt", "version", "tag-commit", "contributors-artifact", "has-web",
        "has-riscv64", "has-freebsd", "has-arch", "wix-version", "nfpm-version", "trunk-version",
        "freebsd-host-build",  # The job then restores and saves no cache.
        "freebsd-architectures", "has-server", "dry-run", "publish", "allow-fewer-assets",
        "macos-runner", "macos-architectures", "macos-split-build", "macos-cargo-features", "macos-regression-manifest",
        "macos-regression-runner-class", "macos-regression-baseline", "save-cargo-cache", "stage-flatpak-oci",
        "egress-policy", "allowed-endpoints",  # Harden-Runner's network policy; a build that passes is the same build.
    }

    def test_release_cache_key_names_every_input_that_changes_the_freebsd_build(self):
        data = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        inputs = set(data["on"]["workflow_call"]["inputs"])
        steps = data["jobs"]["freebsd"]["steps"]
        cache_steps = [step for step in steps if "/freebsd-cargo-cache@" in step.get("uses", "")]
        self.assertEqual(len(cache_steps), 2)
        for step in cache_steps:
            configuration = step["with"]["configuration"]
            self.assertNotIn("toJSON(inputs)", configuration)
            self.assertIn("matrix.arch", configuration)
            keyed = {name for name in inputs if f"inputs.{name})" in configuration}
            # A new input must be put in the key or listed above as not affecting the build.
            self.assertEqual(keyed | self.RELEASE_INPUTS_OUTSIDE_THE_KEY, inputs)
            self.assertFalse(keyed & self.RELEASE_INPUTS_OUTSIDE_THE_KEY)
            self.assertEqual(step["with"]["target"],
                             "${{ matrix.arch == 'aarch64' && 'aarch64-unknown-freebsd' || '' }}")

    def test_restore_tries_the_exact_revision_then_a_compatible_one(self):
        restore = next(step for step in ACTION["runs"]["steps"]
                       if step.get("uses", "").startswith("actions/cache/restore@"))
        keys = [line.strip() for line in restore["with"]["restore-keys"].splitlines() if line.strip()]
        self.assertEqual(keys, ["${{ steps.identity.outputs.prefix }}",
                                "${{ steps.identity.outputs.package-prefix }}",
                                "${{ steps.identity.outputs.legacy-prefix }}",
                                "${{ steps.identity.outputs.fallback-prefix }}"])
        save = next(step for step in ACTION["runs"]["steps"]
                    if step.get("uses", "").startswith("actions/cache/save@"))
        # Saving always writes the exact-revision entry the caller passed back in, unless
        # today already has an entry for the same fingerprint.
        self.assertEqual(save["with"]["key"], "${{ inputs.key }}")
        lookup = next(step for step in ACTION["runs"]["steps"] if step.get("id") == "today")
        self.assertEqual(lookup["with"]["lookup-only"], "true")
        self.assertEqual(lookup["with"]["restore-keys"], "${{ steps.day.outputs.prefix }}")
        self.assertIn("steps.today.outputs.cache-matched-key == ''", save["if"])
        transfer = next(step for step in ACTION["runs"]["steps"]
                        if step.get("name") == "Transfer Cargo data across the VM boundary")
        self.assertEqual(transfer["if"], "inputs.phase != 'save' || steps.today.outputs.cache-matched-key == ''")

    def test_host_cache_stays_outside_the_vm_shells_synced_work_tree(self):
        # vmactions syncs ~/work, not just GITHUB_WORKSPACE; RUNNER_TEMP lives
        # inside it, so placing a cache there would double-copy the artifacts.
        for step in ACTION["runs"]["steps"]:
            if step.get("uses", "").startswith("actions/cache/"):
                self.assertEqual(step["with"]["path"], "~/.cache/craft-freebsd-cargo")
        self.assertIn('cache="$HOME/.cache/craft-freebsd-cargo"', TRANSFER)

    def test_rustup_installs_outside_the_forwarded_cargo_data_directory(self):
        for filename in ("freebsd.yml", "release.yml"):
            with self.subTest(workflow=filename):
                data = yaml.load((ROOT / ".github/workflows" / filename).read_text(), Loader=yaml.BaseLoader)
                vm = next(step["with"] for step in data["jobs"]["freebsd"]["steps"] if "prepare" in step.get("with", {}))
                before_install = vm["prepare"].replace("${{ matrix.arch }}", "x86_64").split("pkg install", 1)[0]
                result = subprocess.run(["sh", "-eu", "-c", before_install + '\ntest "${CARGO_HOME+x}" != x\ntest "${CARGO_TARGET_DIR+x}" != x'],
                                        env=dict(os.environ, CARGO_HOME="/var/tmp/craft-cargo", CARGO_TARGET_DIR="/var/tmp/craft-target"),
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_freebsd_cache_configuration_excludes_only_network_and_host_build_inputs(self):
        data = yaml.load((ROOT / ".github/workflows/freebsd.yml").read_text(), Loader=yaml.BaseLoader)
        steps = data["jobs"]["freebsd"]["steps"]
        prepare = next(step for step in steps if step.get("id") == "cache-config")
        self.assertEqual(prepare["env"]["BUILD_INPUTS"], "${{ toJSON(inputs) }}")
        inputs = {key: value.get("default") for key, value in data["on"]["workflow_call"]["inputs"].items()}
        inputs.update({"skip-tests": True, "custom-test-command": "cargo test\necho 'done'"})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            for policy, hosts, git_cli, vms in [("audit", "", False, 1), ("block", "example.org:443\nexample.net:443", True, 3)]:
                inputs.update({"egress-policy": policy, "allowed-endpoints": hosts, "cargo-git-fetch-with-cli": git_cli,
                               "test-vms": vms, "package-check-job": git_cli, "package-app": "app" * (vms - 1)})
                output.write_text("")
                subprocess.run(["bash", "-eo", "pipefail", "-c", prepare["run"]], check=True,
                               env=dict(os.environ, BUILD_INPUTS=json.dumps(inputs), GITHUB_OUTPUT=str(output)))
                lines = output.read_text().splitlines()
                self.assertEqual(lines[0], "configuration<<EOF")
                self.assertEqual(lines[-1], "EOF")
                expected = {k: v for k, v in inputs.items()
                            if k not in ("egress-policy", "allowed-endpoints", "cargo-git-fetch-with-cli",
                                         "test-vms", "package-check-job", "package-app")}
                self.assertEqual("\n".join(lines[1:-1]), json.dumps(expected, indent=2))
        cache = [step for step in steps if "/freebsd-cargo-cache@" in step.get("uses", "")]
        self.assertEqual(len(cache), 3)
        for step in cache:
            self.assertEqual(step["with"]["configuration"], "${{ steps.cache-config.outputs.configuration }}")

    def test_both_workflows_restore_before_build_save_after_and_keep_release_coverage(self):
        for filename in ("freebsd.yml", "release.yml"):
            with self.subTest(workflow=filename):
                data = yaml.load((ROOT / ".github/workflows" / filename).read_text(), Loader=yaml.BaseLoader)
                job = data["jobs"]["freebsd"]
                steps = job["steps"]
                index = lambda name: next(i for i, step in enumerate(steps) if step.get("name") == name)
                vm = next(step for step in steps if step.get("uses", "").startswith("step-security/freebsd-vm@"))
                self.assertEqual(vm["with"]["copyback"], "false")
                exclusions = "github.event_name == 'pull_request' || github.event_name == 'pull_request_target'"
                if filename == "freebsd.yml":
                    exclusions = "inputs.nightly-app != '' || " + exclusions
                self.assertEqual(vm["with"]["disable-cache"], "${{ " + exclusions + " }}")
                for variable in ("CARGO_HOME", "CARGO_TARGET_DIR", "CARGO_INCREMENTAL", "CARGO_BUILD_JOBS"):
                    self.assertIn(variable, vm["with"]["envs"].split())
                cache_steps = [step for step in steps if "/freebsd-cargo-cache@" in step.get("uses", "")]
                restore = next(step for step in cache_steps if step.get("id") == "cargo-cache")
                save = next(step for step in cache_steps if step["with"].get("phase") == "save")
                build = next(step for step in steps if step.get("shell") == "freebsd {0}" and ".cargo/env" in step["run"])
                self.assertLess(steps.index(vm), steps.index(restore))
                self.assertLess(steps.index(restore), steps.index(build))
                self.assertLess(steps.index(build), steps.index(save))
                self.assertNotIn("always()", save["if"])
                for cache_step in cache_steps:
                    self.assertEqual(cache_step["with"]["target"],
                                     "${{ matrix.arch == 'aarch64' && 'aarch64-unknown-freebsd' || '' }}")
                    self.assertEqual(cache_step.get("continue-on-error"), "true")
                    expected = "10"
                    if filename == "freebsd.yml" and cache_step is save:
                        expected = "25"
                    elif filename == "freebsd.yml" and cache_step is restore:
                        # A restored debug profile takes more than 10 minutes to copy into the guest.
                        expected = "20"
                    self.assertEqual(cache_step.get("timeout-minutes"), expected)
                # Release packages never restore artifacts from before a package update.
                self.assertEqual(restore["with"].get("package-fallback"),
                                 "true" if filename == "freebsd.yml" else None)
                self.assertIn("steps.cargo-cache.outputs.key != ''", save["if"])
                self.assertIn("steps.cargo-cache.outcome", build["run"])
                self.assertTrue(save["if"].startswith(
                    "github.event_name != 'pull_request' && github.event_name != 'pull_request_target' && "), save["if"])
                self.assertNotIn("||", save["if"])
                if filename == "freebsd.yml":
                    self.assertEqual(restore["with"]["configuration"], "${{ steps.cache-config.outputs.configuration }}")
                else:
                    self.assertEqual(restore["with"]["configuration"], save["with"]["configuration"])
                    self.assertEqual(restore["with"]["target"], save["with"]["target"])
                if filename == "release.yml":
                    self.assertEqual(job["strategy"]["matrix"]["arch"], "${{ fromJSON(inputs.freebsd-architectures) }}")
                    self.assertEqual(restore["with"]["profile"], "release")
                    self.assertNotIn('rm -rf "dist/release/$name" /var/tmp/craft-target', build["run"])
                    self.assertLess(index("Build and package"), index("Copy release archives from the VM"))
                    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
                    self.assertLess(index("Copy release archives from the VM"), steps.index(upload))
                    self.assertLess(steps.index(upload), steps.index(save))
                    self.assertTrue(any(step.get("uses", "").startswith("actions/upload-artifact@") for step in steps))


if __name__ == "__main__":
    unittest.main()

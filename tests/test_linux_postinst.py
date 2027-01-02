"""Run the shared deb/rpm postinst against a stand-in root and check the key it embeds."""

import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Thread
import sys
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import gnu_tools  # noqa: E402


SCRIPT = ROOT / "scripts/linux-postinst.sh"
FINGERPRINT = "2B76741B414AAD6CD33E631213A005C0B9D7C3ED"
TOOLS = ("sh", "cat", "sed", "base64", "mktemp", "grep", "chmod", "mv", "rm", "install", "cmp", "sleep", "timeout", "ln", "date", "mkdir", "rmdir", "stat", "flock")


def fingerprints(key):
    """Primary-key fingerprints gpg reads from KEY, without touching a keyring."""
    out = subprocess.run(["gpg", "--show-keys", "--with-colons"], input=key,
                         capture_output=True, check=True).stdout.decode()
    lines = out.splitlines()
    return [lines[i + 1].split(":")[9] for i, line in enumerate(lines)
            if line.startswith("pub:") and lines[i + 1].startswith("fpr:")]


@unittest.skipUnless(shutil.which("gpg"), "gpg is not installed")
class EmbeddedKey(unittest.TestCase):
    def test_the_embedded_key_is_the_artcraft_release_key(self):
        armour = re.search(r"-----BEGIN PGP PUBLIC KEY BLOCK-----.*?-----END PGP PUBLIC KEY BLOCK-----\n",
                           SCRIPT.read_text(), re.S).group(0).encode()
        self.assertEqual(fingerprints(armour), [FINGERPRINT])


class StandInRoot(unittest.TestCase):
    """The script with a temporary directory for /, a PATH of only the tools it needs and an
    rpm that records any call."""

    def setUp(self):
        # The script adds nothing below folders that other users cannot read.
        self.addCleanup(os.umask, os.umask(0o022))
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            self.add_tool(tool)
        # A full scan includes siblings. An exact query only returns the requested build.
        self.rpm_calls = self.tmp / "rpm-calls"
        self.installed = self.tmp / "rpm-installed"
        self.installed.write_text("")
        rpm = self.bin / "rpm"
        rpm.write_text(f'#!/bin/sh\necho "$@" >>{self.rpm_calls}\n'
                       f'case "$1" in -q) grep -F -- "$4 " {self.installed};; '
                       f'-qa) cat {self.installed};; esac\n')
        rpm.chmod(0o755)

    def add_tool(self, name):
        """Put the real tool on the PATH of the script, or a stand-in where the computer has none."""
        if name in gnu_tools.PROBES:
            gnu_tools.add_missing(self.bin, name)
        if not (self.bin / name).exists():
            real = shutil.which(name)
            self.assertIsNotNone(real, f"{name} is needed")
            (self.bin / name).symlink_to(real)

    def fake(self, name):
        tool = self.bin / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)

    STABLE = "texturecraft-1.2.3-1.x86_64"

    def run_script(self, *args, package="texturecraft", stamp=STABLE):
        env = {"PATH": str(self.bin), "ARTCRAFT_POSTINST_TEST_ROOT": str(self.root)}
        if args[0] == "configure" or not args[0].isdigit():
            env["DPKG_MAINTSCRIPT_PACKAGE"] = package
        hook = self.tmp / "hook"
        hook.write_text(SCRIPT.read_text().replace("@ARTCRAFT_PACKAGE@", stamp))
        result = subprocess.run(["sh", str(hook), *args], env=env, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        return result

    def tree(self):
        """Every file under the stand-in root, with its mode and content."""
        return {str(p.relative_to(self.root)): (p.stat().st_mode & 0o7777, p.read_bytes())
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    def make(self, *dirs):
        for d in dirs:
            (self.root / d).mkdir(parents=True)

    def test_deb_configure_adds_a_signed_source_once(self):
        self.make("etc/apt/sources.list.d")
        self.run_script("configure", "")
        first = self.tree()
        self.assertEqual(set(first), {"etc/apt/keyrings/artcraft.gpg",
                                      "etc/apt/sources.list.d/artcraft.sources"})
        self.assertTrue(all(mode == 0o644 for mode, _ in first.values()))
        self.assertEqual((self.root / "etc/apt/keyrings").stat().st_mode & 0o777, 0o755)
        sources = first["etc/apt/sources.list.d/artcraft.sources"][1].decode()
        self.assertIn("Signed-By: /etc/apt/keyrings/artcraft.gpg", sources)
        if shutil.which("gpg"):
            self.assertEqual(fingerprints(first["etc/apt/keyrings/artcraft.gpg"][1]), [FINGERPRINT])
        self.run_script("configure", "0.1.0")
        self.assertEqual(self.tree(), first)

    def test_a_source_the_user_already_has_under_any_name_or_disabled_is_kept(self):
        for name, text in (("sources.list.d/mine.list", "# deb https://getartcraft.com/apt stable main\n"),
                           ("sources.list.d/mine.sources", "Enabled: no\nURIs: https://getartcraft.com/apt\n"),
                           ("sources.list", "deb [signed-by=/k.gpg] https://getartcraft.com/apt stable main\n")):
            with self.subTest(name=name):
                shutil.rmtree(self.root, ignore_errors=True)
                self.make("etc/apt/sources.list.d")
                (self.root / "etc/apt" / name).write_text(text)
                before = self.tree()
                self.run_script("configure", "")
                self.assertEqual(self.tree(), before)
                self.assertFalse((self.root / "etc/apt/keyrings").exists())

    def test_a_keyring_of_that_name_that_is_not_the_artcraft_key_gets_no_source(self):
        for content in (b"", b"some other key"):
            with self.subTest(content=content):
                shutil.rmtree(self.root, ignore_errors=True)
                self.make("etc/apt/sources.list.d", "etc/apt/keyrings")
                (self.root / "etc/apt/keyrings/artcraft.gpg").write_bytes(content)
                before = self.tree()
                self.run_script("configure", "")
                self.assertEqual(self.tree(), before)

    def test_existing_keyring_must_be_accessible_to_apt(self):
        self.make("etc/apt/sources.list.d")
        self.run_script("configure", "")
        key = self.root / "etc/apt/keyrings/artcraft.gpg"
        source = self.root / "etc/apt/sources.list.d/artcraft.sources"
        source.unlink()
        for path, mode in ((key, 0o600), (key.parent, 0o700)):
            with self.subTest(path=path):
                old = path.stat().st_mode
                path.chmod(mode)
                self.run_script("configure", "")
                self.assertFalse(source.exists())
                self.assertEqual(path.stat().st_mode & 0o777, mode)
                path.chmod(old)
        self.run_script("configure", "")
        self.assertTrue(source.exists())

    def test_existing_apt_source_must_match_the_whole_url(self):
        for uri, added in (("https://getartcraft.com/apt-beta", True),
                           ("https://othergetartcraft.com/apt", True),
                           ("https://getartcraft.com/apt/", False),
                           ("HTTPS://GetArtCraft.com:443/apt", False),
                           ("http://getartcraft.com:80/apt", False),
                           ('"https://getartcraft.com/apt"', False),
                           ("https://getartcraft.com:80/apt", True),
                           ("http://getartcraft.com:443/apt", True),
                           ("https://getartcraft.com/APT", True)):
            with self.subTest(uri=uri):
                shutil.rmtree(self.root, ignore_errors=True)
                self.make("etc/apt/sources.list.d")
                folder = self.root / "etc/apt/sources.list.d"
                existing = folder / "artcraft.sources"
                content = f"URIs: {uri}\nEnabled: no\n"
                existing.write_text(content)
                self.run_script("configure", "")
                self.assertEqual(existing.read_text(), content)
                self.assertEqual((folder / "artcraft-stable.sources").exists(), added)
                before = self.tree()
                self.run_script("configure", "")
                self.assertEqual(self.tree(), before)

    SIGNED = "EdDSA/SHA512, Mon Dec 14 08:10:42 2026, Key ID 006daf6bb0ef334e (none)\n"

    def rpm_imports(self):
        calls = self.rpm_calls.read_text().splitlines() if self.rpm_calls.exists() else []
        return [c for c in calls if c.startswith("--import")]

    def test_rpm_adds_the_repository_once_a_stable_artcraft_package_is_installed(self):
        (self.bin / "cmp").unlink()  # minimal Fedora and openSUSE have no diffutils
        for zypper, repos in ((False, "etc/yum.repos.d"), (True, "etc/zypp/repos.d")):
            with self.subTest(repos=repos):
                shutil.rmtree(self.root, ignore_errors=True)
                self.rpm_calls.unlink(missing_ok=True)
                (self.bin / "zypper").unlink(missing_ok=True)
                if zypper:
                    self.fake("zypper")
                self.make("etc/yum.repos.d", "etc/zypp/repos.d", "run")
                self.installed.write_text(self.STABLE + " " + self.SIGNED)
                self.run_script("1")
                tree = self.tree()
                self.assertEqual(set(tree), {"etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft",
                                             f"{repos}/artcraft.repo", "run/artcraft-rpm-setup.lock"})
                self.assertEqual(b"autorefresh=1\n" in tree[f"{repos}/artcraft.repo"][1], zypper)
                self.assertTrue(all(mode == 0o644 for mode, _ in tree.values()))
                self.assertIn(b"baseurl=https://getartcraft.com/rpm\n", tree[f"{repos}/artcraft.repo"][1])
                self.assertIn(b"gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft\n",
                              tree[f"{repos}/artcraft.repo"][1])
                self.assertNotIn(b"gpgkey=https://", tree[f"{repos}/artcraft.repo"][1])
                if shutil.which("gpg"):
                    self.assertEqual(fingerprints(tree["etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft"][1]), [FINGERPRINT])
                self.assertEqual(self.rpm_imports(),
                                 [f"--import {self.root}/etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft"])
                self.run_script("2")
                self.assertEqual(self.tree(), tree)
                self.assertEqual(len(self.rpm_imports()), 1)

    def test_rpm_adds_nothing_for_a_nightly_or_unsigned_package_or_a_repo_already_there(self):
        for installed, existing in (("texturecraft-nightly-1.2.3-1.x86_64 " + self.SIGNED, None),
                                    (self.STABLE + " (none) (none)\n", None),
                                    (self.STABLE + " " + self.SIGNED, "[mine]\nenabled=0\nbaseurl=https://getartcraft.com/rpm\n")):
            with self.subTest(installed=installed, existing=existing):
                shutil.rmtree(self.root, ignore_errors=True)
                self.rpm_calls.unlink(missing_ok=True)
                self.make("etc/yum.repos.d", "run")
                if existing:
                    (self.root / "etc/yum.repos.d/mine.repo").write_text(existing)
                self.installed.write_text(installed)
                before = self.tree()
                self.run_script("1")
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.rpm_imports(), [])

    def test_mixed_installation_requires_the_invoking_stable_signed_package(self):
        self.make("etc/yum.repos.d", "run")
        nightly = "texturecraft-nightly-1.2.3-1.x86_64"
        unsigned = "texturecraft-2.0.0-1.x86_64"
        self.installed.write_text(self.STABLE + " " + self.SIGNED + nightly + " " + self.SIGNED
                                  + unsigned + " (none) (none)\n")
        for stamp in ("skip", nightly, "@ARTCRAFT_PACKAGE@", unsigned):
            with self.subTest(stamp=stamp):
                self.run_script("1", stamp=stamp)
                self.assertEqual(self.tree(), {})
                self.assertEqual(self.rpm_imports(), [])
        self.run_script("2")
        self.assertEqual(len(self.rpm_imports()), 1)

    def test_delayed_job_rechecks_the_package_and_disabled_repo(self):
        self.make("etc/yum.repos.d", "run")
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        self.replace_tool("flock", f'real "$@" || exit 1; : >{self.installed}')
        self.run_script("1")
        self.assertEqual(self.rpm_imports(), [])
        self.assertFalse((self.root / "etc/pki").exists())
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        (self.bin / "flock").unlink()
        self.add_tool("flock")
        disabled = self.root / "etc/yum.repos.d/admin.repo"
        self.replace_tool("rpm", f'if [ "$1" = --import ]; then echo "[artcraft]" >{disabled}; '
                                 f'echo "enabled=0" >>{disabled}; fi; real "$@"')
        self.run_script("1")
        self.assertEqual(len(self.rpm_imports()), 1)
        self.assertFalse((self.root / "etc/yum.repos.d/artcraft.repo").exists())
        self.run_script("1")
        self.assertEqual(len(self.rpm_imports()), 1)

    def test_rpm_refuses_a_replaced_or_altered_key_file(self):
        dnf_calls = self.tmp / "dnf-calls"
        dnf = self.bin / "dnf"
        dnf.write_text(f'#!/bin/sh\necho "$@" >>{dnf_calls}\n')
        dnf.chmod(0o755)
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        # An existing file holding another key is neither imported nor trusted.
        self.make("etc/yum.repos.d", "etc/pki/rpm-gpg", "run")
        key = self.root / "etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft"
        key.write_text("not the artcraft key\n")
        self.run_script("1")
        self.assertEqual(key.read_text(), "not the artcraft key\n")
        self.assertFalse((self.root / "etc/yum.repos.d/artcraft.repo").exists())
        self.assertEqual(self.rpm_imports(), [])
        self.assertFalse(dnf_calls.exists())
        # A key file modified during rpm --import stops publication and dnf -y makecache.
        shutil.rmtree(self.root, ignore_errors=True)
        self.make("etc/yum.repos.d", "run")
        self.replace_tool("rpm", f'if [ "$1" = --import ]; then echo tampered >"{key}"; fi; real "$@"')
        self.run_script("1")
        self.assertFalse((self.root / "etc/yum.repos.d/artcraft.repo").exists())
        self.assertFalse(dnf_calls.exists())

    def test_rpm_respects_quoted_disabled_source_with_default_port(self):
        self.make("etc/yum.repos.d", "run")
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        repo = self.root / "etc/yum.repos.d/admin.repo"
        repo.write_text("[local]\nbaseurl='https://GetArtCraft.com:443/rpm/'\nenabled=0\n")
        before = self.tree()
        self.run_script("1")
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.rpm_imports(), [])

    def test_rpm_replacement_waits_for_the_prior_worker(self):
        self.make("etc/yum.repos.d", "run")
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        started = self.tmp / "waiting"
        self.replace_tool("flock", f': >{started}; real "$@"')
        with (self.root / "run/artcraft-rpm-setup.lock").open("w") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            def release():
                for _ in range(200):
                    if started.exists():
                        break
                    time.sleep(0.01)
                time.sleep(0.1)
                fcntl.flock(fd, fcntl.LOCK_UN)
            worker = Thread(target=release)
            worker.start()
            self.run_script("2")
            worker.join()
        self.assertTrue(started.exists())
        self.assertEqual(len(self.rpm_imports()), 1)
        self.assertTrue((self.root / "etc/yum.repos.d/artcraft.repo").exists())

    def test_rpm_leaves_another_artcraft_repo_and_a_running_job_alone(self):
        dnf_calls = self.tmp / "dnf-calls"
        dnf = self.bin / "dnf"
        dnf.write_text(f'#!/bin/sh\necho "$@" >>{dnf_calls}\n')
        dnf.chmod(0o755)
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        for case in ("another artcraft.repo", "a job already running"):
            with self.subTest(case=case):
                shutil.rmtree(self.root, ignore_errors=True)
                self.rpm_calls.unlink(missing_ok=True)
                self.make("etc/yum.repos.d", "run")
                if case == "another artcraft.repo":
                    (self.root / "etc/yum.repos.d/artcraft.repo").write_text("[artcraft]\nbaseurl=https://mirror.example/\n")
                else:
                    fd = (self.root / "run/artcraft-rpm-setup.lock").open("w")
                    self.addCleanup(fd.close)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    self.replace_tool("flock", 'real -w 0.1 9')
                before = self.tree()
                self.run_script("1")
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.rpm_imports(), [])
                self.assertFalse(dnf_calls.exists())
        # And with neither, dnf is asked once to trust the key, and the lock is gone again.
        shutil.rmtree(self.root, ignore_errors=True)
        self.make("etc/yum.repos.d", "run")
        self.run_script("1")
        self.assertEqual(dnf_calls.read_text(), "-y -q makecache --repo artcraft\n")
        with (self.root / "run/artcraft-rpm-setup.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_job_that_is_stopped_leaves_no_lock(self):
        self.make("etc/yum.repos.d", "run")
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        killed = self.tmp / "killed"
        # The import's parent is timeout; its parent is the job's shell, which gets SIGKILL.
        self.replace_tool("rpm", 'case "$1" in --import) if [ -r /proc/$PPID/stat ]; '
                                 'then read -r _ _ _ job _ </proc/$PPID/stat; else job=$(/bin/ps -o ppid= -p $PPID); fi; '
                                 f'kill -KILL $job && : >{killed}; exit 1;; *) real "$@";; esac')
        self.run_script("1")
        # The killed shell can exit before timeout and rpm close their
        # inherited descriptors. Require release within a bounded wait.
        with (self.root / "run/artcraft-rpm-setup.lock").open("r") as lock:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
        self.assertTrue(killed.exists(), "the job was not stopped")
        self.assertNotIn("etc/yum.repos.d/artcraft.repo", self.tree())
        (self.bin / "rpm").unlink()
        (self.tmp / "real-rpm").rename(self.bin / "rpm")
        self.run_script("1")
        self.assertIn("etc/yum.repos.d/artcraft.repo", self.tree())

    def test_a_nightly_deb_and_an_rpm_erase_add_no_repository(self):
        self.make("etc/apt/sources.list.d", "etc/yum.repos.d", "run")
        self.installed.write_text(self.STABLE + " " + self.SIGNED)
        for args, package in ((("configure", ""), "texturecraft-nightly"), (("0",), "")):
            with self.subTest(args=args, package=package):
                self.run_script(*args, package=package)
                self.assertEqual(self.tree(), {})
        self.assertEqual(self.rpm_imports(), [])

    def test_removing_the_package_changes_no_repository(self):
        self.make("etc/apt/sources.list.d", "etc/yum.repos.d", "etc/zypp/repos.d")
        for args in (("remove",), ("purge",), ("upgrade", "0.1.0"), ("abort-upgrade", "0.1.0"), ("0",)):
            with self.subTest(args=args):
                self.run_script(*args)
                self.assertEqual(self.tree(), {})

    def replace_tool(self, name, script):
        """Put a shell script in place of NAME; `real` in it runs the real tool."""
        real = self.tmp / f"real-{name}"
        (self.bin / name).rename(real)
        (self.bin / name).write_text(f"#!/bin/sh\nreal() {{ {real} \"$@\"; }}\n{script}\n")
        (self.bin / name).chmod(0o755)

    def test_a_failed_decode_writes_nothing_and_a_later_configure_still_works(self):
        for decoder in ("exit 1",                                   # missing or failing, no bytes
                        f"real \"$@\" | {shutil.which('head')} -c 100; exit 1",  # stops part way
                        ):
            for empty_keyring in (False, True):
                with self.subTest(decoder=decoder, empty_keyring=empty_keyring):
                    shutil.rmtree(self.root, ignore_errors=True)
                    (self.bin / "base64").unlink()
                    (self.bin / "base64").symlink_to(shutil.which("base64"))
                    self.make("etc/apt/sources.list.d")
                    if empty_keyring:
                        self.make("etc/apt/keyrings")
                        (self.root / "etc/apt/keyrings/artcraft.gpg").write_bytes(b"")
                    before = self.tree()
                    self.replace_tool("base64", decoder)
                    self.run_script("configure", "")
                    self.assertEqual(self.tree(), before)
                    if not empty_keyring:
                        (self.bin / "base64").unlink()
                        (self.bin / "base64").symlink_to(shutil.which("base64"))
                        self.run_script("configure", "")
                        self.assertEqual(set(self.tree()), {"etc/apt/keyrings/artcraft.gpg",
                                                            "etc/apt/sources.list.d/artcraft.sources"})

    def test_an_existing_entry_is_kept_even_a_dangling_link(self):
        for kind in ("file", "dangling link"):
            with self.subTest(kind=kind):
                shutil.rmtree(self.root, ignore_errors=True)
                self.make("etc/apt/sources.list.d", "etc/apt/keyrings")
                source = self.root / "etc/apt/sources.list.d/artcraft.sources"
                if kind == "file":
                    source.write_text("Types: deb\nURIs: https://example.invalid/\n")
                else:
                    source.symlink_to(self.root / "nowhere")
                self.run_script("configure", "")
                if kind == "file":
                    self.assertEqual(source.read_text(), "Types: deb\nURIs: https://example.invalid/\n")
                else:
                    self.assertTrue(source.is_symlink())
                    self.assertFalse((self.root / "nowhere").exists())

    def test_a_dangling_keyring_link_gets_no_source(self):
        self.make("etc/apt/sources.list.d", "etc/apt/keyrings")
        key = self.root / "etc/apt/keyrings/artcraft.gpg"
        key.symlink_to(self.root / "missing")
        self.run_script("configure", "")
        self.assertTrue(key.is_symlink())
        self.assertFalse((self.root / "missing").exists())
        self.assertEqual(self.tree(), {})

    def test_a_file_created_while_it_is_written_is_kept(self):
        # ln first creates the destination itself, as another process would between the
        # existence check and the publication.
        self.make("etc/apt/sources.list.d")
        self.replace_tool("ln", 'for last; do :; done; printf mine >"$last"; real "$@"')
        self.run_script("configure", "")
        tree = self.tree()
        self.assertEqual(tree["etc/apt/keyrings/artcraft.gpg"][1], b"mine")
        self.assertNotIn("etc/apt/sources.list.d/artcraft.sources", tree)
        self.assertEqual([p for p in tree if ".artcraft." in p], [])

if __name__ == "__main__":
    unittest.main()

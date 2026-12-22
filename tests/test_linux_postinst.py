"""Run the shared deb/rpm postinst against a stand-in root and check the key it embeds."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/linux-postinst.sh"
FINGERPRINT = "2B76741B414AAD6CD33E631213A005C0B9D7C3ED"
TOOLS = ("sh", "cat", "sed", "base64", "mktemp", "grep", "chmod", "mv", "rm", "install", "cmp")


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
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.rpm_calls = self.tmp / "rpm-calls"
        rpm = self.bin / "rpm"
        rpm.write_text(f'#!/bin/sh\necho "$@" >>{self.rpm_calls}\n')
        rpm.chmod(0o755)

    def run_script(self, *args, package="texturecraft"):
        env = {"PATH": str(self.bin), "ARTCRAFT_POSTINST_TEST_ROOT": str(self.root)}
        if args[0] == "configure" or not args[0].isdigit():
            env["DPKG_MAINTSCRIPT_PACKAGE"] = package
        result = subprocess.run(["sh", str(SCRIPT), *args], env=env, capture_output=True, check=False)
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

    def test_rpm_installs_and_nightly_packages_add_no_repository(self):
        # rpm runs the script as %post and %postun with a count; dnf and zypper are set up by
        # ArtCraft Launcher outside the rpm transaction.
        self.make("etc/apt/sources.list.d", "etc/yum.repos.d", "etc/zypp/repos.d")
        for args, package in ((("1",), ""), (("2",), ""), (("configure", ""), "texturecraft-nightly")):
            with self.subTest(args=args, package=package):
                self.run_script(*args, package=package)
                self.assertEqual(self.tree(), {})
        self.assertFalse(self.rpm_calls.exists())

    def test_removing_the_package_changes_no_repository(self):
        self.make("etc/apt/sources.list.d", "etc/yum.repos.d", "etc/zypp/repos.d")
        for args in (("remove",), ("purge",), ("upgrade", "0.1.0"), ("abort-upgrade", "0.1.0"), ("0",)):
            with self.subTest(args=args):
                self.run_script(*args)
                self.assertEqual(self.tree(), {})

    def test_a_failure_leaves_no_partial_file_and_still_succeeds(self):
        self.make("etc/apt/sources.list.d")
        (self.bin / "base64").unlink()
        self.run_script("configure", "")
        self.assertEqual(self.tree(), {})


if __name__ == "__main__":
    unittest.main()

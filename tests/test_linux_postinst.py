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
TOOLS = ("sh", "cat", "sed", "base64", "mktemp", "grep", "chmod", "mv", "rm", "install")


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
    rpm that records what it is asked to import."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.imports = self.tmp / "imports"
        rpm = self.bin / "rpm"
        rpm.write_text(f'#!/bin/sh\n[ "$1" = --import ] && cat "$2" >>{self.imports}\n')
        rpm.chmod(0o755)

    def run_script(self, *args):
        env = {"PATH": str(self.bin), "ARTCRAFT_POSTINST_TEST_ROOT": str(self.root)}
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

    def test_rpm_install_adds_the_repository_and_its_key_once(self):
        for zypper, repos in ((False, "etc/yum.repos.d"), (True, "etc/zypp/repos.d")):
            with self.subTest(repos=repos):
                shutil.rmtree(self.root, ignore_errors=True)
                self.imports.unlink(missing_ok=True)
                (self.bin / "zypper").unlink(missing_ok=True)
                if zypper:
                    (self.bin / "zypper").symlink_to(shutil.which("true"))
                # Both directories exist where dnf is installed on openSUSE: zypper's wins.
                self.make("etc/yum.repos.d", "etc/zypp/repos.d")
                self.run_script("1")
                first = self.tree()
                self.assertEqual(set(first), {f"{repos}/artcraft.repo", "etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft"})
                self.assertIn(b"baseurl=https://getartcraft.com/rpm", first[f"{repos}/artcraft.repo"][1])
                key = first["etc/pki/rpm-gpg/RPM-GPG-KEY-artcraft"][1]
                self.assertEqual(self.imports.read_bytes(), key)
                if shutil.which("gpg"):
                    self.assertEqual(fingerprints(key), [FINGERPRINT])
                self.run_script("2")
                self.assertEqual(self.tree(), first)

    def test_a_repository_the_user_already_has_is_kept_and_its_key_left_alone(self):
        self.make("etc/yum.repos.d")
        (self.root / "etc/yum.repos.d/mine.repo").write_text(
            "[mine]\nenabled=0\nbaseurl=https://getartcraft.com/rpm\n")
        before = self.tree()
        self.run_script("1")
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.imports.exists())

    def test_removing_the_package_changes_no_repository(self):
        self.make("etc/apt/sources.list.d", "etc/yum.repos.d", "etc/zypp/repos.d")
        for args in (("remove",), ("purge",), ("upgrade", "0.1.0"), ("abort-upgrade", "0.1.0"), ("0",)):
            with self.subTest(args=args):
                self.run_script(*args)
                self.assertEqual(self.tree(), {})
        self.assertFalse(self.imports.exists())

    def test_a_failure_leaves_no_partial_file_and_still_succeeds(self):
        self.make("etc/apt/sources.list.d")
        (self.bin / "base64").unlink()
        self.run_script("configure", "")
        self.assertEqual(self.tree(), {})


if __name__ == "__main__":
    unittest.main()

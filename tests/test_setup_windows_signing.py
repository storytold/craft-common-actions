"""The shared Windows signing script and its setup action, run with stand-ins for the tools."""
from pathlib import Path
import base64
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SIGN_DIR = ROOT / "actions/setup-windows-signing"
SIGN_PS1 = SIGN_DIR / "sign.ps1"
POSIX = os.name != "nt"
BASH = shutil.which("bash")
PWSH = shutil.which("pwsh")

# A stand-in for signtool.exe that records its arguments, one call per line.
FAKE_SIGNTOOL = "#!/usr/bin/env bash\necho \"$*\" >>\"$FAKE_LOG\"\nexit \"${FAKE_SIGNTOOL_EXIT:-0}\"\n"


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@unittest.skipUnless(PWSH, "needs PowerShell")
class WindowsSigningScriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.file = self.root / "app.exe"
        self.file.write_bytes(b"MZ")
        self.log = self.root / "signtool.log"
        self.log.touch()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("AZURE_", "WINDOWS_", "CRAFT_SIGN"))}
        self.env.update(FAKE_LOG=str(self.log), CRAFT_SIGN_PRODUCT="Demo", CRAFT_SIGN_URL="https://github.com/storytold/demo")

    def tearDown(self):
        self.temp.cleanup()

    def sign(self, *args, **extra):
        env = {**self.env, **extra}
        return subprocess.run([PWSH, "-NoProfile", "-File", str(SIGN_PS1), *args, str(self.file)],
                              env=env, capture_output=True, text=True)

    def test_without_secrets_the_files_are_left_unsigned_with_a_warning(self):
        result = self.sign(GITHUB_ACTIONS="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::warning::Windows signing secrets not set", result.stdout)
        self.assertNotIn("::notice::", result.stdout)

    def test_unsigned_output_the_caller_allows_prints_a_notice_instead_of_a_warning(self):
        result = self.sign(GITHUB_ACTIONS="true", CRAFT_ALLOW_UNSIGNED="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::notice::Windows signing secrets not set", result.stdout)
        self.assertNotIn("::warning::", result.stdout)

    def test_an_allow_unsigned_value_other_than_1_is_refused(self):
        for value in ("true", "0", "yes"):
            with self.subTest(value=value):
                result = self.sign(GITHUB_ACTIONS="true", CRAFT_ALLOW_UNSIGNED=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CRAFT_ALLOW_UNSIGNED must be 1 or unset", result.stdout + result.stderr)
                self.assertNotIn("leaving unsigned", result.stdout)

    def test_a_missing_product_name_is_refused(self):
        env = {key: value for key, value in self.env.items() if key != "CRAFT_SIGN_PRODUCT"}
        result = subprocess.run([PWSH, "-NoProfile", "-File", str(SIGN_PS1), str(self.file)],
                                env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No product name", result.stdout + result.stderr)

    @unittest.skipUnless(POSIX and BASH, "the stand-in signtool is a bash script")
    def test_a_certificate_signs_with_the_product_name_and_url_then_verifies(self):
        signtool = self.root / "signtool"
        executable(signtool, FAKE_SIGNTOOL)
        result = self.sign(SIGNTOOL=str(signtool), WINDOWS_CERTIFICATE=base64.b64encode(b"pfx").decode(),
                           WINDOWS_CERTIFICATE_PASSWORD="pfx-password")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        sign_call, verify_call = self.log.read_text().splitlines()
        self.assertIn("/d Demo /du https://github.com/storytold/demo", sign_call)
        self.assertIn("/tr http://timestamp.digicert.com", sign_call)
        self.assertIn("/p pfx-password", sign_call)
        self.assertTrue(sign_call.endswith(str(self.file)))
        self.assertTrue(verify_call.startswith("verify /pa /v"))
        self.assertNotIn("pfx-password", result.stdout + result.stderr)

    @unittest.skipUnless(POSIX and BASH, "the stand-in signtool is a bash script")
    def test_the_arguments_override_the_environment(self):
        signtool = self.root / "signtool"
        executable(signtool, FAKE_SIGNTOOL)
        result = self.sign("-ProductName", "Other", "-ProductUrl", "https://example.com/other",
                           SIGNTOOL=str(signtool), WINDOWS_CERTIFICATE=base64.b64encode(b"pfx").decode())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("/d Other /du https://example.com/other", self.log.read_text().splitlines()[0])

    @unittest.skipUnless(POSIX and BASH, "the stand-in signtool is a bash script")
    def test_a_file_name_with_wildcard_characters_is_signed_as_written(self):
        signtool = self.root / "signtool"
        executable(signtool, FAKE_SIGNTOOL)
        odd = self.root / "App [x64].exe"
        odd.write_bytes(b"MZ")
        result = subprocess.run([PWSH, "-NoProfile", "-File", str(SIGN_PS1), str(odd)],
                                env={**self.env, "SIGNTOOL": str(signtool),
                                     "WINDOWS_CERTIFICATE": base64.b64encode(b"pfx").decode()},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.log.read_text().splitlines()[0].endswith(str(odd)))

    @unittest.skipUnless(POSIX and BASH, "the stand-in signtool is a bash script")
    def test_a_signtool_failure_fails_the_script_and_removes_the_certificate(self):
        signtool = self.root / "signtool"
        executable(signtool, FAKE_SIGNTOOL)
        tmp = self.root / "tmp"
        tmp.mkdir()
        result = self.sign(SIGNTOOL=str(signtool), FAKE_SIGNTOOL_EXIT="1", TMPDIR=str(tmp),
                           WINDOWS_CERTIFICATE=base64.b64encode(b"pfx").decode())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("signtool sign failed", result.stdout + result.stderr)
        self.assertEqual(list(tmp.iterdir()), [], "the decoded certificate must not outlive the script")

    @unittest.skipUnless(POSIX and BASH, "the stand-in signtool is a bash script")
    def test_the_certificate_is_removed_from_a_temporary_directory_with_wildcard_characters(self):
        signtool = self.root / "signtool"
        executable(signtool, FAKE_SIGNTOOL)
        tmp = self.root / "temp[1]"
        tmp.mkdir()
        result = self.sign(SIGNTOOL=str(signtool), TMPDIR=str(tmp),
                           WINDOWS_CERTIFICATE=base64.b64encode(b"pfx").decode())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(tmp.iterdir()), [], "the decoded certificate must not outlive the script")

    def test_azure_signing_refuses_a_signtool_that_is_not_x64(self):
        # The x64 dlib cannot load into an x86 or ARM64 signtool; the script must say so before
        # downloading the client, not leave signtool to fail obscurely.
        azure = {name: "x" for name in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET",
                                        "AZURE_SIGNING_ENDPOINT", "AZURE_SIGNING_ACCOUNT", "AZURE_CERT_PROFILE")}
        for machine, label in ((0x014C, "014C"), (0xAA64, "AA64")):
            with self.subTest(machine=label):
                signtool = self.root / f"signtool-{label}.exe"
                header = bytearray(0x200)
                header[0:2] = b"MZ"
                header[0x3C:0x40] = (0x80).to_bytes(4, "little")
                header[0x80:0x84] = b"PE\0\0"
                header[0x84:0x86] = machine.to_bytes(2, "little")
                signtool.write_bytes(bytes(header))
                result = self.sign(SIGNTOOL=str(signtool), **azure)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("needs an x64 signtool.exe", output)
                self.assertIn(f"0x{label}", output)
                self.assertEqual(self.log.read_text(), "", "signtool must not be run")

    def run_script(self, *args, **extra):
        return subprocess.run([PWSH, "-NoProfile", "-File", str(SIGN_PS1), *args],
                              env={**self.env, **extra}, capture_output=True, text=True)

    def test_a_build_environment_with_any_signing_credential_is_refused(self):
        clean = self.run_script("-CheckBuildEnvironment")
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for name in ("WINDOWS_CERTIFICATE", "WINDOWS_CERTIFICATE_PASSWORD", "AZURE_CLIENT_SECRET"):
            with self.subTest(name=name):
                result = self.run_script("-CheckBuildEnvironment", **{name: "fixture"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Compilation must not receive signing credentials", result.stdout + result.stderr)
        mixed = self.run_script("-CheckBuildEnvironment", str(self.file))
        self.assertNotEqual(mixed.returncode, 0)
        self.assertIn("separate from signing", mixed.stdout + mixed.stderr)

    def test_required_signing_refuses_missing_and_partial_configuration(self):
        for extra in ({}, {"AZURE_CLIENT_SECRET": "fixture"}, {"CRAFT_ALLOW_UNSIGNED": "1"}):
            for args in (("-Required", "-CheckOnly"), ("-Required", str(self.file))):
                with self.subTest(extra=extra, args=args[1]):
                    before = self.file.read_bytes()
                    result = self.run_script(*args, **extra)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Nightly signing is required", result.stdout + result.stderr)
                    self.assertNotIn("leaving unsigned", result.stdout)
                    self.assertEqual(self.file.read_bytes(), before)

    def test_the_required_check_accepts_either_complete_configuration_and_signs_nothing(self):
        azure = {name: "x" for name in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET",
                                        "AZURE_SIGNING_ENDPOINT", "AZURE_SIGNING_ACCOUNT", "AZURE_CERT_PROFILE")}
        for extra in ({"WINDOWS_CERTIFICATE": "fixture"}, azure):
            with self.subTest(extra=sorted(extra)):
                # No product name: the check needs none, so a signer can run it before anything else.
                env = {key: value for key, value in self.env.items() if not key.startswith("CRAFT_SIGN")}
                result = subprocess.run([PWSH, "-NoProfile", "-File", str(SIGN_PS1), "-Required", "-CheckOnly"],
                                        env={**env, **extra}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.log.read_text(), "", "signtool must not be run")
        files = self.run_script("-Required", "-CheckOnly", str(self.file), WINDOWS_CERTIFICATE="fixture")
        self.assertNotEqual(files.returncode, 0)
        self.assertIn("-CheckOnly does not sign files", files.stdout + files.stderr)

    def test_signing_without_a_file_is_refused(self):
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("At least one file is required", result.stdout + result.stderr)

    def test_a_required_signature_must_be_valid_and_name_its_signer(self):
        # Dot-sourcing with -CheckOnly loads the policy function without signing. The objects stand
        # in for Get-AuthenticodeSignature results; they are not signatures.
        script = f"""
$ErrorActionPreference = 'Stop'
. '{SIGN_PS1}' -CheckOnly
$refused = 0
foreach ($value in @($null, [pscustomobject]@{{Status='NotSigned';SignerCertificate='x'}},
    [pscustomobject]@{{Status='HashMismatch';SignerCertificate='x'}}, [pscustomobject]@{{Status='Valid';SignerCertificate=$null}})) {{
  try {{ Assert-AuthenticodeSignature $value }} catch {{ $refused++ }}
}}
Assert-AuthenticodeSignature ([pscustomobject]@{{Status='Valid';SignerCertificate='x'}})
Write-Output "refused=$refused"
"""
        result = subprocess.run([PWSH, "-NoProfile", "-Command", script], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("refused=4", result.stdout)

    def test_the_trusted_signing_client_is_pinned_by_version_and_hash(self):
        text = SIGN_PS1.read_text()
        self.assertRegex(text, r"Version = '\d+\.\d+\.\d+'")
        self.assertRegex(text, r"Sha256\s+= '[0-9A-F]{64}'")
        self.assertIn("refusing to load it", text)


@unittest.skipUnless(PWSH, "needs PowerShell")
class SetupWindowsSigningActionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        action = yaml.load((SIGN_DIR / "action.yml").read_text(), Loader=yaml.BaseLoader)
        self.step = action["runs"]["steps"][0]
        self.script = self.root / "step.ps1"
        self.script.write_text(self.step["run"])
        self.github_env = self.root / "github_env"
        self.github_output = self.root / "github_output"

    def tearDown(self):
        self.temp.cleanup()

    def run_step(self, name="Demo", url="", repository="storytold/demo"):
        env = dict(os.environ, PRODUCT_NAME=name, PRODUCT_URL=url, REPOSITORY=repository, ACTION_PATH=str(SIGN_DIR),
                   GITHUB_ENV=str(self.github_env), GITHUB_OUTPUT=str(self.github_output))
        return subprocess.run([PWSH, "-NoProfile", "-File", str(self.script)], env=env, capture_output=True, text=True)

    def test_it_exports_the_script_and_the_product(self):
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        exported = dict(line.split("=", 1) for line in self.github_env.read_text().splitlines())
        self.assertTrue(exported["CRAFT_SIGN_SCRIPT"].replace(chr(92), "/").endswith("actions/setup-windows-signing/sign.ps1"))
        self.assertTrue(Path(exported["CRAFT_SIGN_SCRIPT"]).is_absolute())
        self.assertEqual(exported["CRAFT_SIGN_PRODUCT"], "Demo")
        self.assertEqual(exported["CRAFT_SIGN_URL"], "https://github.com/storytold/demo")
        self.assertIn("script=", self.github_output.read_text())

    def test_an_explicit_url_wins_over_the_repository(self):
        self.assertEqual(self.run_step(url="https://example.com/demo").returncode, 0)
        self.assertIn("CRAFT_SIGN_URL=https://example.com/demo", self.github_env.read_text().splitlines())

    def test_a_line_break_cannot_add_an_environment_variable(self):
        for name, url in (("Demo\nEVIL=1", ""), ("Demo", "https://example.com/\nEVIL=1")):
            with self.subTest(name=name, url=url):
                result = self.run_step(name=name, url=url)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("single line", result.stdout + result.stderr)
                self.assertFalse(self.github_env.exists())

    def test_an_unset_name_is_refused_with_a_clear_message(self):
        # An empty input reaches the step as a variable that is not there at all, not as an empty string.
        env = {key: value for key, value in os.environ.items() if key != "PRODUCT_NAME"}
        env.update(PRODUCT_URL="", REPOSITORY="storytold/demo", ACTION_PATH=str(SIGN_DIR),
                   GITHUB_ENV=str(self.github_env), GITHUB_OUTPUT=str(self.github_output))
        result = subprocess.run([PWSH, "-NoProfile", "-File", str(self.script)], env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        output = result.stdout + result.stderr
        self.assertIn("product-name is required", output)
        # PowerShell echoes the failing source line, so the message alone proves nothing: the old
        # code failed earlier, calling .Trim() on a missing variable.
        self.assertNotIn("null-valued", output)
        self.assertFalse(self.github_env.exists())

    def test_a_blank_name_and_a_non_https_url_are_refused(self):
        self.assertNotEqual(self.run_step(name="  ").returncode, 0)
        result = self.run_step(url="http://example.com/demo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("https", result.stdout + result.stderr)


class UnsignedCallerTests(unittest.TestCase):
    def test_the_arm64_package_job_allows_unsigned_output(self):
        workflow = yaml.load((ROOT / ".github/workflows/windows-arm64.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(step for step in workflow["jobs"]["package"]["steps"]
                    if "package.ps1" in step.get("run", ""))
        self.assertEqual(step["env"]["CRAFT_ALLOW_UNSIGNED"], "1")


if __name__ == "__main__":
    unittest.main()

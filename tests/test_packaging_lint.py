"""Exercise the packaging tool downloads with real curl and a local HTTP fixture."""

from collections import Counter
from functools import partial
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import tarfile
import tempfile
from threading import Thread
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "actions/packaging-lint/action.yml"
DOWNLOAD = ROOT / "actions/verified-tool-download/download.sh"


def install_script():
    """Read the current install step so tests exercise the shipped shell code."""
    action = yaml.load(ACTION.read_text(), Loader=yaml.BaseLoader)
    return next(step["run"] for step in action["runs"]["steps"]
                if step.get("name") == "Install tools")


def loopback_install_script(work):
    """Keep the production curl flags except for the loopback HTTP protocol."""
    helper = work / "download.sh"
    helper.write_text(DOWNLOAD.read_text().replace("=https", "=http"), encoding="utf-8")
    return install_script().replace(
        '"$GITHUB_ACTION_PATH/../verified-tool-download/download.sh"',
        '"$FIXTURE_DOWNLOAD"',
    )


class DownloadHandler(BaseHTTPRequestHandler):
    """Serve release fixtures after any configured sequence of HTTP errors."""

    def __init__(self, *args, files, failures, requests, **kwargs):
        """Share fixture payloads and request counters between connections."""
        self.files = files
        self.failures = failures
        self.requests = requests
        super().__init__(*args, **kwargs)

    def do_GET(self):
        """Record an attempt and return the next configured status or payload."""
        name = self.path.rsplit("/", 1)[-1]
        self.requests[name] += 1
        failures = self.failures.get(name, [])
        status = failures.pop(0) if failures else 200
        body = self.files[name] if status == 200 else b"download unavailable"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Suppress fixture access logs while preserving subprocess diagnostics."""
        pass


@unittest.skipUnless(shutil.which("curl"), "curl is required")
class PackagingDownloadTests(unittest.TestCase):
    """Verify retry bounds and verification failures without external downloads."""

    archive_name = "actionlint_0.0.1_linux_amd64.tar.gz"
    checksum_name = "actionlint_0.0.1_checksums.txt"

    def run_install(self, failures=None, bad_checksum=False, checksum_entry=None):
        """Run the install step against a disposable server and return its outcome."""
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            data = b"fixture actionlint binary\n"
            entry = tarfile.TarInfo("actionlint")
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        payload = archive.getvalue()
        digest = "0" * 64 if bad_checksum else hashlib.sha256(payload).hexdigest()
        entry_name = self.archive_name if checksum_entry is None else checksum_entry
        files = {self.archive_name: payload,
                 self.checksum_name: f"{digest}  {entry_name}\n".encode()}
        requests = Counter()
        handler = partial(DownloadHandler, files=files, failures=failures or {}, requests=requests)
        with HTTPServer(("127.0.0.1", 0), handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory(prefix="packaging-download-") as directory:
                    work = Path(directory)
                    bin_dir = work / "bin"
                    bin_dir.mkdir()
                    # Do not install system packages in a test. The download, digest check,
                    # and extraction still execute the action's real shell commands.
                    sudo = bin_dir / "sudo"
                    sudo.write_text("#!/bin/sh\nexit 0\n")
                    sudo.chmod(0o755)
                    script = loopback_install_script(work)
                    # The fixture is loopback HTTP, not a release download. Test HTTPS
                    # restrictions separately; preserve curl's actual retry/failure flags.
                    script = script.replace("https://github.com/rhysd/actionlint/releases/download",
                                            f"http://127.0.0.1:{server.server_port}")
                    result = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
                        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                             "RUNNER_TEMP": str(work), "ACTIONLINT_VERSION": "0.0.1",
                             "GITHUB_ACTION_PATH": str(ACTION.parent),
                             "FIXTURE_DOWNLOAD": str(work / "download.sh"),
                             "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
                        text=True, capture_output=True, timeout=30,
                    )
                    extracted = (work / "actionlint").exists()
            finally:
                server.shutdown()
                thread.join(timeout=5)
        return result, requests, extracted

    def test_transient_archive_failure_is_retried(self):
        """A successful retry replaces the failed archive response before extraction."""
        result, requests, extracted = self.run_install({self.archive_name: [503]})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(requests[self.archive_name], 2)
        self.assertEqual(requests[self.checksum_name], 1)
        self.assertTrue(extracted)

    def test_transient_checksum_failure_is_retried(self):
        """The optional checksum download recovers from a transient HTTP failure."""
        result, requests, extracted = self.run_install({self.checksum_name: [503]})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(requests[self.checksum_name], 2)
        self.assertTrue(extracted)

    def test_persistent_failure_stops_after_three_retries(self):
        """Four failed attempts stop setup before fetching checksums or extracting."""
        result, requests, extracted = self.run_install({self.archive_name: [503] * 4})
        self.assertEqual(result.returncode, 22)
        self.assertEqual(requests[self.archive_name], 4)
        self.assertEqual(requests[self.checksum_name], 0)
        self.assertFalse(extracted)

    def test_missing_release_is_not_retried(self):
        """A permanent HTTP 404 still fails immediately."""
        result, requests, extracted = self.run_install({self.archive_name: [404]})
        self.assertEqual(result.returncode, 22)
        self.assertEqual(requests[self.archive_name], 1)
        self.assertFalse(extracted)

    def test_checksum_mismatch_still_blocks_extraction(self):
        """Retry support must not permit extraction of an unverified archive."""
        result, requests, extracted = self.run_install(bad_checksum=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout)
        self.assertFalse(extracted)

    def test_missing_checksum_entry_is_reported(self):
        """Name the missing archive when the checksum file has no matching entry."""
        result, requests, extracted = self.run_install(checksum_entry="other.tar.gz")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"::error::missing checksum for {self.archive_name}", result.stdout)
        self.assertFalse(extracted)

    def test_checksum_entry_must_match_the_exact_archive_name(self):
        """A similarly named file cannot supply the archive's checksum."""
        result, requests, extracted = self.run_install(checksum_entry=self.archive_name + ".sig")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"::error::missing checksum for {self.archive_name}", result.stdout)
        self.assertFalse(extracted)

    def test_refused_connection_is_retried(self):
        """The port of a connected client socket produces four refused attempts."""
        with socket.create_server(("127.0.0.1", 0)) as server, socket.socket() as client, \
                tempfile.TemporaryDirectory() as directory:
            # The open connection keeps the port from other processes. macOS refuses a second connection to
            # it, but drops one to a port that is only bound.
            client.bind(("127.0.0.1", 0))
            client.connect(server.getsockname())
            port = client.getsockname()[1]
            script = loopback_install_script(Path(directory))
            source_helper = next(line for line in script.splitlines() if line.startswith("source "))
            download = next(
                line for line in script.splitlines()
                if line.strip().startswith("download_tool_file ")
            )
            result = subprocess.run(
                ["bash", "-e", "-c", "\n".join([source_helper, download])],
                env={**os.environ, "RUNNER_TEMP": directory,
                     "ARCHIVE": str(Path(directory) / "archive.tar.gz"),
                     "FIXTURE_DOWNLOAD": str(Path(directory) / "download.sh"),
                     "tar_url": f"http://127.0.0.1:{port}/archive.tar.gz",
                     "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
                text=True, capture_output=True, timeout=30,
            )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stderr.count("curl: (7)"), 4, result.stderr)

    def test_both_downloads_retain_https_and_finite_limits(self):
        """Both release requests retain HTTPS restrictions and bounded retries."""
        script = install_script()
        curl = next(line for line in DOWNLOAD.read_text().splitlines()
                    if line.strip().startswith("curl "))
        retry = next(line for line in DOWNLOAD.read_text().splitlines()
                     if line.startswith("tool_download_retry_options="))
        args = shlex.split(curl) + shlex.split(retry.removeprefix("tool_download_retry_options=(")[:-1])
        expected = {"--proto": "=https", "--proto-redir": "=https", "--retry": "3",
                    "--retry-max-time": "120", "--connect-timeout": "15", "--max-time": "60"}
        for option, value in expected.items():
            with self.subTest(option=option):
                self.assertIn(option, args)
                self.assertEqual(args[args.index(option) + 1], value)
        self.assertIn("-fsSL", args)
        self.assertIn("--retry-connrefused", args)
        transfers = [line for line in script.splitlines()
                     if line.strip().startswith("download_tool_file ")]
        self.assertEqual(len(transfers), 2)
        self.assertTrue(all('"${tool_download_retry_options[@]}"' in line for line in transfers))


PACKAGING_ACTION = yaml.safe_load(ACTION.read_text())
POWERSHELL = next(step for step in PACKAGING_ACTION["runs"]["steps"]
                  if step.get("name") == "PowerShell")
SCRIPT = POWERSHELL["run"]


class PackagingLintTests(unittest.TestCase):
    def run_windows_step(self, cwd):
        # GitHub Actions runs pwsh with ErrorActionPreference=Stop. A bare listing
        # of a missing directory otherwise only writes a non-terminating error and
        # exits 0, so the test must reproduce the runner's preference.
        script = "$ErrorActionPreference = 'Stop'\n" + SCRIPT
        return subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_windows_step_checks_the_directory_before_listing_it(self):
        guard = "if (Test-Path ./packaging/windows)"
        listing = "Get-ChildItem packaging/windows/*.ps1"
        self.assertIn(guard, SCRIPT)
        self.assertLess(SCRIPT.index(guard), SCRIPT.index(listing))

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is not installed")
    def test_windows_step_runs_without_a_windows_packaging_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_windows_step(tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::notice::packaging/windows is absent", result.stdout)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is not installed")
    def test_windows_step_accepts_a_valid_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            windows = Path(tmp) / "packaging" / "windows"
            windows.mkdir(parents=True)
            (windows / "good.ps1").write_text('Write-Output "ok"\n', encoding="utf-8")
            result = self.run_windows_step(tmp)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok good.ps1", result.stdout)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is not installed")
    def test_windows_step_still_checks_scripts_when_the_directory_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            windows = Path(tmp) / "packaging" / "windows"
            windows.mkdir(parents=True)
            (windows / "bad.ps1").write_text("if (", encoding="utf-8")
            result = self.run_windows_step(tmp)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("::error file=bad.ps1::", result.stdout)


if __name__ == "__main__":
    unittest.main()

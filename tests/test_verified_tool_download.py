"""Offline behavior checks for the verified public release archive cache."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

HELPER = Path(__file__).resolve().parents[1] / "actions/verified-tool-download/download.sh"
ACTION = HELPER.with_name("action.yml")
ARCHIVE = b"verified fixture archive\n"
DIGEST = hashlib.sha256(ARCHIVE).hexdigest()
URL = "https://example.invalid/releases/v1.2.3/archive.tar.gz"

FAKE_CURL = r"""
curl() {
  local destination="" report_status=false
  echo attempt >> curl-attempts
  while (( $# )); do
    printf '%s\n' "$1" >> curl-arguments
    case "$1" in
      --write-out)
        report_status=true
        shift
        ;;
      -o|--output)
        printf '%s\n' "$2" >> curl-arguments
        destination="$2"
        shift
        ;;
    esac
    shift
  done
  [[ -n "$destination" && "$destination" != "$ARCHIVE_PATH" ]] || return 1
  [[ ! -e "$ARCHIVE_PATH" && ! -L "$ARCHIVE_PATH" ]] || return 1
  if [[ "${FAIL_FIRST_WITH_618:-false}" == 'true' && $(wc -l < curl-attempts) -eq 1 ]]; then
    printf partial > "$destination"
    if [[ "$report_status" == 'true' ]]; then printf 618; fi
    return 22
  fi
  cp -- response "$destination"
}
"""


def action_script(name):
    action = yaml.load(ACTION.read_text(), Loader=yaml.BaseLoader)
    return next(step["run"] for step in action["runs"]["steps"] if step["name"] == name)


class VerifiedToolDownloadTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.relative_archive = "cache path/archive.tar.gz"
        self.archive = self.workspace / self.relative_archive
        self.archive.parent.mkdir()

    def run_helper(self, script, **env):
        return subprocess.run(
            [shutil.which("bash") or "bash", "--noprofile", "--norc", "-euo", "pipefail", "-s"],
            cwd=self.workspace,
            env={**os.environ, "GITHUB_ACTION_PATH": HELPER.parent.as_posix(), **env},
            input=script,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def fetch(self, response, *, retry_download=True, retry_http_618=False):
        (self.workspace / "response").write_bytes(response)
        return self.run_helper(
            FAKE_CURL + action_script("Verify or fetch the archive") + "\nprintf 'verified\\n' > ready\n",
            ARCHIVE=self.relative_archive,
            ARCHIVE_PATH=self.relative_archive,
            DIGEST=DIGEST,
            URL=URL,
            RETRY_DOWNLOAD=str(retry_download).lower(),
            RETRY_HTTP_618=str(retry_http_618).lower(),
            FAIL_FIRST_WITH_618=str(retry_http_618).lower(),
        )

    def assert_fetched_once(self):
        arguments = (self.workspace / "curl-arguments").read_text().splitlines()
        self.assertEqual(arguments.count(URL), 1)
        self.assert_download_retry_options(arguments)

    def assert_download_retry_options(self, arguments):
        for option, value in (
            ("--proto", "=https"),
            ("--proto-redir", "=https"),
            ("--connect-timeout", "15"),
            ("--max-time", "60"),
            ("--retry", "3"),
            ("--retry-max-time", "120"),
        ):
            self.assertIn(option, arguments)
            self.assertEqual([arguments[index + 1] for index, arg in enumerate(arguments) if arg == option][-1], value)
        self.assertIn("--retry-connrefused", arguments)

    def assert_archive_ready(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.archive.read_bytes(), ARCHIVE)
        self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])
        self.assertTrue((self.workspace / "ready").is_file())

    def test_cold_archive_is_downloaded_and_verified(self):
        self.assert_archive_ready(self.fetch(ARCHIVE))
        self.assert_fetched_once()

    def test_warm_verified_archive_does_not_contact_the_release(self):
        self.archive.write_bytes(ARCHIVE)
        self.assert_archive_ready(self.fetch(b"unexpected network response"))
        self.assertFalse((self.workspace / "curl-arguments").exists())

    def test_corrupt_restore_is_replaced_by_verified_download(self):
        self.archive.write_bytes(b"corrupt restored archive")
        self.assert_archive_ready(self.fetch(ARCHIVE))
        self.assert_fetched_once()

    def test_trunk_cache_miss_retries_618_and_checks_replacement(self):
        action = yaml.load((HELPER.parent.parent / "install-trunk/action.yml").read_text(), Loader=yaml.BaseLoader)
        pinned = next(step for step in action["runs"]["steps"] if step.get("id") == "archive")
        self.assertEqual(pinned["uses"], "$/actions/verified-tool-download")
        self.assertEqual(pinned["with"]["retry-http-618"], "true")

        self.assert_archive_ready(self.fetch(ARCHIVE, retry_download=False, retry_http_618=True))
        arguments = (self.workspace / "curl-arguments").read_text().splitlines()
        self.assertEqual(arguments.count(URL), 2)
        self.assertEqual(arguments[arguments.index("--max-time") + 1], "120")

    def test_combined_retry_options_survive_618_recovery(self):
        self.assert_archive_ready(self.fetch(ARCHIVE, retry_http_618=True))
        arguments = (self.workspace / "curl-arguments").read_text().splitlines()
        self.assertEqual(arguments.count(URL), 2)
        first_end = arguments.index(URL)
        self.assert_download_retry_options(arguments[:first_end])
        self.assert_download_retry_options(arguments[first_end + 1:])

    def test_trunk_cache_miss_refuses_bad_checksum_after_618(self):
        result = self.fetch(b"corrupt release response", retry_download=False, retry_http_618=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.workspace / "curl-arguments").read_text().splitlines().count(URL), 2)
        self.assertEqual(list(self.archive.parent.iterdir()), [])
        self.assertFalse((self.workspace / "ready").exists())

    def test_directory_at_archive_path_does_not_block_download(self):
        self.archive.mkdir()
        (self.archive / "unexpected").write_bytes(b"unusable restored contents")
        result = self.fetch(ARCHIVE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.archive.is_file())
        self.assertEqual(self.archive.read_bytes(), ARCHIVE)
        self.assert_fetched_once()

    def test_corrupt_download_leaves_no_archive_or_ready_marker(self):
        self.archive.write_bytes(b"corrupt restored archive")
        result = self.fetch(b"corrupt release response")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_fetched_once()
        self.assertEqual(list(self.archive.parent.iterdir()), [])
        self.assertFalse((self.workspace / "ready").exists())

    def test_symlink_to_matching_bytes_is_replaced_without_touching_target(self):
        target = self.workspace / "outside-cache"
        target.write_bytes(ARCHIVE)
        try:
            self.archive.symlink_to(target)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                self.skipTest("The Windows test process cannot create symlinks")
            raise
        self.assert_archive_ready(self.fetch(ARCHIVE))
        self.assert_fetched_once()
        self.assertFalse(self.archive.is_symlink())
        self.assertEqual(target.read_bytes(), ARCHIVE)

    def test_an_http_error_fails_also_when_curl_ends_with_status_0(self):
        for codes, status in (("404", 22), ("503503404", 22), ("618", 22), ("200", 0), ("503200", 0), ("", 0)):
            with self.subTest(codes=codes):
                result = self.run_helper(
                    f'source "$GITHUB_ACTION_PATH/download.sh"\ncurl() {{ printf "{codes}"; }}\n'
                    f'download_tool_file --retry 3 -o archive "{URL}"\n')
                self.assertEqual((result.returncode, result.stdout), (status, ""), result.stderr)

    def test_an_archive_path_that_becomes_a_folder_is_an_error(self):
        script = action_script("Verify or fetch the archive")
        # Another process makes the folder while the archive is downloaded.
        racing = FAKE_CURL.replace('  cp -- response "$destination"', '  cp -- response "$destination"; mkdir "$ARCHIVE_PATH"')
        self.assertNotEqual(racing, FAKE_CURL)
        (self.workspace / "response").write_bytes(ARCHIVE)
        result = self.run_helper(racing + script, ARCHIVE=self.relative_archive, ARCHIVE_PATH=self.relative_archive,
                                 DIGEST=DIGEST, URL=URL, RETRY_DOWNLOAD="true", RETRY_HTTP_618="false")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.archive.iterdir()), [])
        self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])

        # The folder appears just before the archive is put in place.
        self.archive.rmdir()
        racing = FAKE_CURL + 'python3() { mkdir "$ARCHIVE_PATH"; command python3 "$@"; }\n'
        result = self.run_helper(racing + script, ARCHIVE=self.relative_archive, ARCHIVE_PATH=self.relative_archive,
                                 DIGEST=DIGEST, URL=URL, RETRY_DOWNLOAD="true", RETRY_HTTP_618="false")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::Cannot put the tool archive in place", result.stderr)
        self.assertEqual(list(self.archive.iterdir()), [])
        self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])

    def test_only_the_verified_file_is_accepted_at_the_archive_path(self):
        script = action_script("Verify or fetch the archive") + "\nprintf 'verified\\n' > ready\n"
        (self.workspace / "folder").mkdir()
        (self.workspace / "response").write_bytes(ARCHIVE)
        # Another job writes to the archive path just before or just after the archive is put in place.
        for before, after, accepted in (
            ('printf other > "$ARCHIVE_PATH"', ":", True),
            ('ln -s ../folder "$ARCHIVE_PATH"', ":", True),
            (":", 'printf other > "$ARCHIVE_PATH"', False),
            (":", 'ln -sf ../response "$ARCHIVE_PATH"', False),
        ):
            with self.subTest(before=before, after=after):
                self.archive.unlink(missing_ok=True)
                (self.workspace / "ready").unlink(missing_ok=True)
                racing = FAKE_CURL + f'python3() {{ {before}; command python3 "$@" || return; {after}; }}\n'
                result = self.run_helper(racing + script, ARCHIVE=self.relative_archive,
                                         ARCHIVE_PATH=self.relative_archive, DIGEST=DIGEST, URL=URL,
                                         RETRY_DOWNLOAD="true", RETRY_HTTP_618="false")
                if accepted:
                    self.assert_archive_ready(result)
                    self.assertFalse(self.archive.is_symlink())
                else:
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertFalse((self.workspace / "ready").exists())
                self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])
                self.assertEqual(list((self.workspace / "folder").iterdir()), [])

    def test_a_file_that_replaces_an_invalid_folder_stays_and_is_used_when_it_is_the_archive(self):
        script = action_script("Verify or fetch the archive")
        # Another job puts a file in the place of the folder just before the move.
        racing = FAKE_CURL + 'mv() { rmdir "$ARCHIVE_PATH"; cp response "$ARCHIVE_PATH"; command mv "$@"; }\n'
        for content, status in ((ARCHIVE, 0), (b"another file", 1)):
            with self.subTest(content=content):
                (self.workspace / "response").write_bytes(content)
                self.archive.unlink(missing_ok=True)
                self.archive.mkdir(parents=True)
                result = self.run_helper(racing + script, ARCHIVE=self.relative_archive,
                                         ARCHIVE_PATH=self.relative_archive, DIGEST=DIGEST, URL=URL,
                                         RETRY_DOWNLOAD="true", RETRY_HTTP_618="false")
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(self.archive.read_bytes(), content)
                self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])

    def test_version_digest_platform_and_relative_layout_separate_cache_keys(self):
        def prepare(version, digest, home, workspace, arch="X64", before=""):
            output = self.workspace / "output"
            output.unlink(missing_ok=True)
            result = self.run_helper(
                'export HOME="$TEST_HOME"\n' + before + action_script("Prepare the archive request"),
                GITHUB_OUTPUT="output",
                RUNNER_OS="Linux",
                RUNNER_ARCH=arch,
                TOOL="fixture",
                VERSION=version,
                ASSET="archive.tar.gz",
                URL=URL,
                SHA256=digest,
                TEST_HOME=home,
                GITHUB_WORKSPACE=workspace,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

        arc_workspace = "/arc-home/_work/fixture/fixture"
        hosted_workspace = "/hosted-home/work/fixture/fixture"
        original = prepare("1.2.3", DIGEST, "/arc-home", arc_workspace)
        hosted = prepare("1.2.3", DIGEST, "/hosted-home", hosted_workspace)
        self.assertEqual(original["key"], hosted["key"])
        self.assertEqual(original["path"], hosted["path"])
        self.assertTrue(original["path"].startswith("~/"))
        self.assertNotEqual(original["archive"], hosted["archive"])
        arm = prepare("1.2.3", DIGEST, "/hosted-home", hosted_workspace, arch="ARM64")
        self.assertNotEqual(original["key"], arm["key"])
        nested = prepare("1.2.3", DIGEST, "/arc-home", "/arc-home/_work/nested/fixture/fixture")
        self.assertNotEqual(original["key"], nested["key"])
        self.assertEqual(prepare("1.2.3", DIGEST.upper(), "/arc-home", arc_workspace), original)
        # The realpath of macOS refuses the options; the key is the same without it.
        refused = "realpath() { echo 'realpath: illegal option' >&2; return 1; }\n"
        self.assertEqual(prepare("1.2.3", DIGEST, "/arc-home", arc_workspace, before=refused), original)
        layout = "../../../.cache/craft-tool-archives"
        identity = hashlib.sha256("\n".join(["fixture", "1.2.3", "archive.tar.gz", DIGEST, layout, ""]).encode())
        self.assertEqual(original["key"], f"craft-tool-archive-v1-Linux-X64-{identity.hexdigest()}")

        changed_digest = hashlib.sha256(b"next release contents").hexdigest()
        for version, digest in (("1.2.4", DIGEST), ("1.2.3", changed_digest)):
            with self.subTest(version=version, digest=digest):
                changed = prepare(version, digest, "/arc-home", arc_workspace)
                self.assertEqual(changed["digest"], digest)
                self.assertNotEqual(original["key"], changed["key"])
                self.assertNotEqual(original["path"], changed["path"])


if __name__ == "__main__":
    unittest.main()

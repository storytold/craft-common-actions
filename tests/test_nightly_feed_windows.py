"""bounded_bytes/bounded_json on the real platform, with real files and no simulation.

The signer's Windows validate job reads files under the workspace (the D: drive on GitHub's Windows
runners): git-checked-out sources, JSON written by an earlier step's process, and artifacts
extracted by actions/download-artifact. These tests read exactly those shapes. In CI the job root is
a directory inside the checkout (NIGHTLY_FEED_TEST_ROOT), so files sit on the workspace volume.
NIGHTLY_FEED_MODULE can point at another copy of nightly_feed.py.
"""
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE = Path(os.environ.get("NIGHTLY_FEED_MODULE") or ROOT / "scripts/nightly_feed.py")
spec = importlib.util.spec_from_file_location("nightly_feed", MODULE)
n = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n)


def job_root():
    """A private job root on the same volume as the job's files.

    The signer's Windows job reads files on the workspace drive, which is not the same volume as
    %TEMP%, so the fixtures live where the real files do. NIGHTLY_FEED_TEST_ROOT names a directory
    inside the checkout; GITHUB_WORKSPACE is the fallback; temp is only for a local run outside CI.
    """
    for base in (os.environ.get("NIGHTLY_FEED_TEST_ROOT"), os.environ.get("GITHUB_WORKSPACE")):
        if base:
            Path(base).mkdir(parents=True, exist_ok=True)
            return Path(tempfile.mkdtemp(dir=base)).resolve()
    return Path(tempfile.mkdtemp()).resolve()  # Resolved: Windows temp paths can be 8.3 short names.


class RealFileReadTests(unittest.TestCase):
    def setUp(self):
        self.root = job_root()
        self.addCleanup(shutil.rmtree, self.root, True)
        ownership = patch.dict(os.environ, {"GITHUB_WORKSPACE": str(self.root), "RUNNER_TEMP": str(self.root)})
        ownership.start(); self.addCleanup(ownership.stop)

    def test_untouched_json_file_reads(self):
        path = self.root / "state.json"
        path.write_text('{"app": "gridcraft", "ok": true}', encoding="utf-8")
        self.assertEqual(n.bounded_json(path), {"app": "gridcraft", "ok": True})

    def test_untouched_bytes_read_exactly(self):
        path = self.root / "version.txt"
        path.write_bytes(b"1.2.3\r\n")
        self.assertEqual(n.bounded_bytes(path, 7, "version output"), b"1.2.3\r\n")

    def test_json_written_by_another_process_reads(self):
        # As the admit step writes .admission/*.json and a later step reads it.
        path = self.root / "admission.json"
        subprocess.run([sys.executable, "-I", "-c", "import sys; open(sys.argv[1], 'w', encoding='utf-8').write('{\"admitted\": true}')", str(path)], check=True)
        self.assertEqual(n.bounded_json(path), {"admitted": True})

    def test_staged_checksums_have_canonical_lf_bytes(self):
        # The publication contract compares the raw manifest to LF-terminated records.
        # Exercise both staging writers with Windows' default text newline translation,
        # even when this fixture runs on a POSIX host.
        registry = {"schema": "craft-nightly-registry/v1", "apps": {"photocraft": {
            "repository": "storytold/photocraft", "default_branch": "main", "note": "synthetic test fixture only",
            "targets": [{"target": {"os": "windows", "arch": "x86_64", "format": "portable_zip"},
                         "asset_pattern": "photocraft-{version}-windows-x86_64-nightly.zip",
                         "isolation": {"package_identity": "photocraft.nightly", "profile_contract": "fixture",
                                       "profile_version": 1, "associations": "none"}}]}}}
        ident, version = n.identity(registry, "photocraft", "storytold/photocraft", "a" * 40, "1.2.3", 123, 1, 1795190400)
        assets = self.root / "assets"
        assets.mkdir()
        name = registry["apps"]["photocraft"]["targets"][0]["asset_pattern"].replace("{version}", version)
        with zipfile.ZipFile(assets / name, "w") as archive:
            archive.writestr("NOTICE", "synthetic fixture only")
        real_open = open

        def windows_open(file, mode="r", **kwargs):
            if Path(file).name == "SHA256SUMS.txt" and "b" not in mode and kwargs.get("newline") is None:
                kwargs["newline"] = "\r\n"
            return real_open(file, mode, **kwargs)

        for versioned in ("v1", "v2"):
            with self.subTest(staging=versioned), patch.object(n, "open", side_effect=windows_open, create=True):
                output = self.root / versioned
                if versioned == "v1":
                    feed = n.build_feed(registry, ident, version, assets)
                    n.stage_feed(feed, assets, output)
                else:
                    feed = n.build_feed_v2(registry, ident, version, assets)
                    n.stage_feed_v2(registry, ident, version, feed, assets, output)
                expected = "".join(f"{hashlib.sha256((output / asset).read_bytes()).hexdigest()}  {asset}\n"
                                   for asset in sorted((name, "NIGHTLY.json"))).encode("utf-8")
                self.assertEqual((output / "SHA256SUMS.txt").read_bytes(), expected)

    def test_growth_during_read_refuses(self):
        path = self.root / "state.json"
        path.write_text('{"ok": 1}', encoding="utf-8")
        real_fstat = os.fstat; calls = [0]
        def grow_before_final_fstat(descriptor):
            calls[0] += 1
            if calls[0] == 2:
                with open(path, "ab") as stream:
                    stream.write(b" ")
            return real_fstat(descriptor)
        with patch.object(n.os, "fstat", side_effect=grow_before_final_fstat), \
                self.assertRaisesRegex(n.InvalidNightly, "JSON changed"):
            n.bounded_json(path)


class JustWrittenJsonTests(unittest.TestCase):
    """A JSON written or extracted moments earlier must read: that is what the signer's validate step does."""

    def setUp(self):
        self.root = job_root()
        self.addCleanup(shutil.rmtree, self.root, True)
        ownership = patch.dict(os.environ, {"GITHUB_WORKSPACE": str(self.root), "RUNNER_TEMP": str(self.root)})
        ownership.start(); self.addCleanup(ownership.stop)
        self.archive = self.root / "artifact.zip"
        with zipfile.ZipFile(self.archive, "w") as bundle:
            bundle.writestr("unsigned.json", '{"admitted": true}')

    def fresh(self, attempt):
        """A JSON as it arrives: half plain writes, half extracted the way download-artifact extracts."""
        path = self.root / f"fresh-{attempt}.json"
        if attempt % 2:
            with zipfile.ZipFile(self.archive) as bundle:
                bundle.extract("unsigned.json", self.root)
            (self.root / "unsigned.json").rename(path)
        else:
            path.write_text('{"admitted": true}', encoding="utf-8")
        return path

    def test_a_just_written_or_extracted_json_reads(self):
        # Read first, probe afterwards: probing first would settle the directory entry and hide the case.
        for attempt in range(50):
            path = self.fresh(attempt)
            try:
                self.assertEqual(n.bounded_json(path), {"admitted": True})
            except n.InvalidNightly as error:
                self.fail(f"attempt {attempt} refused a just-arrived file: {error}")

    @unittest.skipUnless(os.name == "nt", "the directory-entry ctime lag is a Windows behaviour")
    def test_the_strict_comparison_must_refuse_a_just_arrived_json(self):
        # The pre-fix rule compares every field between the path and the handle. Read first and probe
        # afterwards on a separate fresh file: probing the file that is about to be read would settle
        # its directory entry and hide the case.
        with patch.object(n, "path_handle_identity", return_value=n.IDENTITY):
            for attempt in range(200):
                path = self.fresh(attempt)
                try:
                    n.bounded_json(path)
                except n.InvalidNightly as error:
                    probe = self.fresh(attempt + 1000)
                    entry = os.lstat(probe)
                    with open(probe, "rb") as stream:
                        handle = os.fstat(stream.fileno())
                    delta = {k: (getattr(entry, k), getattr(handle, k)) for k in n.IDENTITY if getattr(entry, k) != getattr(handle, k)}
                    print(f"strict comparison refused at attempt {attempt}: {error}; path/handle delta on a fresh file: {delta}")
                    return
        # The strict-module step is the gate for this; here it's a loud skip rather than a spurious red.
        raise unittest.SkipTest("the strict comparison accepted every just-arrived file on this run")


class CheckedOutAndDownloadedTests(unittest.TestCase):
    """Files the runner itself put on the workspace volume: the git checkout and an extracted artifact."""

    def test_git_checked_out_registry_reads(self):
        with patch.dict(os.environ, {"GITHUB_WORKSPACE": str(ROOT.resolve())}):
            os.environ.pop("RUNNER_TEMP", None)
            self.assertIn("photocraft", n.bounded_json(ROOT / "nightly-apps.json")["apps"])

    @unittest.skipUnless(os.environ.get("NIGHTLY_FEED_DOWNLOADED"), "needs a file extracted from a zip by the job (NIGHTLY_FEED_DOWNLOADED)")
    def test_downloaded_artifact_json_reads(self):
        path = Path(os.environ["NIGHTLY_FEED_DOWNLOADED"]).resolve()
        with patch.dict(os.environ, {"GITHUB_WORKSPACE": str(path.parent), "RUNNER_TEMP": str(path.parent)}):
            self.assertEqual(n.bounded_json(path), {"artifact": "downloaded"})


if __name__ == "__main__":
    unittest.main()

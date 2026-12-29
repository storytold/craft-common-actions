"""The main sync refreshes existing contributor data without blocking the release on a lookup failure."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "scripts/cut_release.py"
spec = importlib.util.spec_from_file_location("cut_release", SOURCE)
cut_release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cut_release)


class ReleaseSyncCredits(unittest.TestCase):
    def test_app_without_a_fallback_skips_the_refresh(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(subprocess, "run") as run:
            self.assertFalse(cut_release.sync_contributor_credits(Path(folder), "owner/app"))
            run.assert_not_called()

    def test_failed_generator_keeps_the_fallback_and_reports_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            snapshot = root / "contributors/contributors.json"
            snapshot.parent.mkdir()
            snapshot.write_text("previous")
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
                note = cut_release.sync_contributor_credits(root, "owner/app")
            self.assertIn("failed", note)
            self.assertEqual(snapshot.read_text(), "previous")

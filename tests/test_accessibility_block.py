"""The craft-accessibility block in ACCESSIBILITY.md, against a tiny craft-contrib history."""

from pathlib import Path
import contextlib
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "actions" / "house-rules" / "accessibility_block.py"
ACTION = ROOT / "actions" / "house-rules" / "action.yml"


def load():
    spec = importlib.util.spec_from_file_location("accessibility_block", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


block = load()


def git(path: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
    result = subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True, env=env)
    return result.stdout.strip()


class AccessibilityBlockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "craft-contrib"
        self.source.mkdir()
        git(self.source, "init", "-b", "main")
        self.commit_statement("# Accessibility\n\nFirst statement.\n")
        self.first = git(self.source, "rev-parse", "HEAD")
        self.commit_statement("# Accessibility\n\nSecond statement.\n")
        self.second = git(self.source, "rev-parse", "HEAD")
        self.app = self.root / "app"
        self.app.mkdir()
        self.target = self.app / "ACCESSIBILITY.md"

    def tearDown(self):
        self.temp.cleanup()

    def commit_statement(self, text: str) -> None:
        standards = self.source / "standards"
        standards.mkdir(exist_ok=True)
        (standards / "app-accessibility.md").write_text(text)
        git(self.source, "add", "standards")
        git(self.source, "commit", "-m", "statement")

    def write(self, revision=None) -> None:
        block.write_block(str(self.app), str(self.source), revision)

    def check(self):
        return block.check_text(self.target.read_text(encoding="utf-8"), str(self.source))

    def test_write_then_check_passes_and_keeps_the_application_section(self):
        self.target.write_text("# Accessibility\n\n## This application\n\nLocal links.\n", encoding="utf-8")
        self.write()
        self.assertEqual(self.check(), ([], []))
        text = self.target.read_text(encoding="utf-8")
        self.assertIn(self.second, text)
        self.assertIn("Second statement.", text)
        self.assertTrue(text.endswith("## This application\n\nLocal links.\n"))
        self.write()
        self.assertEqual(self.target.read_text(encoding="utf-8"), text)

    def test_a_pinned_older_revision_is_written_and_still_checks(self):
        self.write(self.first)
        self.assertIn("First statement.", self.target.read_text(encoding="utf-8"))
        failures, _ = self.check()
        self.assertEqual(failures, [])

    def test_an_edited_block_fails_even_when_its_digest_is_rewritten(self):
        # The digest is recomputed for the edited bytes, so only the comparison with the source can catch it.
        self.target.write_text(block.render(self.second, "# Accessibility\n\nEdited statement.\n"), encoding="utf-8")
        failures, _ = self.check()
        self.assertEqual(len(failures), 1)
        self.assertIn("does not match", failures[0])

    def test_a_digest_that_does_not_match_the_bytes_fails(self):
        self.write()
        self.target.write_text(self.target.read_text(encoding="utf-8").replace("Second", "Other"), encoding="utf-8")
        failures, _ = self.check()
        self.assertTrue(any("sha256" in item for item in failures))

    def test_an_intact_older_revision_warns_when_the_statement_changed_on_main(self):
        self.write(self.first)
        failures, warnings = self.check()
        self.assertEqual(failures, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("behind main", warnings[0])

    def test_an_intact_older_revision_is_quiet_when_main_still_has_the_same_text(self):
        self.write(self.first)
        self.commit_statement("# Accessibility\n\nFirst statement.\n")
        self.assertEqual(self.check(), ([], []))

    def test_a_revision_that_is_not_on_main_fails(self):
        git(self.source, "checkout", "-b", "side", self.first)
        (self.source / "standards" / "app-accessibility.md").write_text("Side.\n")
        git(self.source, "commit", "-am", "side")
        side = git(self.source, "rev-parse", "HEAD")
        git(self.source, "checkout", "main")
        self.target.write_text(block.render(side, "Side.\n"), encoding="utf-8")
        failures, _ = self.check()
        self.assertTrue(any("is not on main" in item for item in failures))
        with self.assertRaises(RuntimeError):
            self.write(side)

    def test_a_source_commit_that_cannot_be_read_could_not_be_checked(self):
        # Well-formed SHA that names no commit in this craft-contrib checkout.
        self.target.write_text(block.render("1" * 40, "Unknown.\n"), encoding="utf-8")
        failures, _ = self.check()
        self.assertTrue(any("could not check" in item for item in failures))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(block.main(["check", "--directory", str(self.app), "--source", str(self.source)]), 2)

    def test_a_file_without_the_block_fails(self):
        self.target.write_text("# Local only\n", encoding="utf-8")
        failures, _ = self.check()
        self.assertEqual(len(failures), 1)
        self.assertIn("missing", failures[0])

    def test_a_second_block_fails(self):
        self.write()
        self.target.write_text(self.target.read_text(encoding="utf-8") * 2, encoding="utf-8")
        failures, _ = self.check()
        self.assertEqual(len(failures), 1)

    def test_a_block_inside_a_fenced_example_is_local_text(self):
        example = "```text\n" + block.END + "\n```\n"
        self.target.write_text(example, encoding="utf-8")
        self.write()
        self.assertTrue(self.target.read_text(encoding="utf-8").endswith(example))
        self.assertEqual(self.check(), ([], []))

    def test_a_fenced_example_after_a_bom_is_local_text_and_the_bom_is_kept(self):
        example = "\ufeff```text\n" + block.END + "\n```\n"
        self.target.write_text(example, encoding="utf-8")
        self.write()
        written = self.target.read_text(encoding="utf-8")
        self.assertTrue(written.startswith("\ufeff<!-- craft-accessibility:start"), written[:60])
        self.assertTrue(written.endswith(example[1:]))
        self.assertEqual(self.check(), ([], []))

    def test_write_refuses_a_symlinked_accessibility_file(self):
        outside = self.app.parent / "outside.md"
        outside.write_text("keep me\n", encoding="utf-8")
        self.target.symlink_to(outside)
        with self.assertRaises(RuntimeError):
            self.write()
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep me\n")

    def test_a_file_that_cannot_be_read_could_not_be_checked_or_written(self):
        # Exit 2 ("could not check"), not a traceback, so a caller can tell it from a failed check.
        def run(mode):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = block.main([mode, "--directory", str(self.app), "--source", str(self.source)])
            return code, out.getvalue()

        self.target.write_bytes(b"\xff\xfe not UTF-8\n")
        for mode in ("check", "write"):
            with self.subTest(case="not UTF-8", mode=mode):
                code, out = run(mode)
                self.assertEqual(code, 2)
                self.assertIn("ACCESSIBILITY.md", out)
        self.assertEqual(self.target.read_bytes(), b"\xff\xfe not UTF-8\n")
        self.target.unlink()
        self.target.mkdir()
        for mode in ("check", "write"):
            with self.subTest(case="directory", mode=mode):
                code, _ = run(mode)
                # check: a directory is not an ACCESSIBILITY.md file, so there is nothing to check.
                self.assertEqual(code, 0 if mode == "check" else 2)

    def test_a_repository_without_the_file_has_nothing_to_check(self):
        self.assertEqual(block.main(["check", "--directory", str(self.app), "--source", str(self.source)]), 0)

    def test_the_action_runs_the_accessibility_check_after_house_rules(self):
        steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
        names = [step["name"] for step in steps]
        self.assertLess(names.index("House rules match craft-contrib"), names.index("Accessibility block matches craft-contrib"))
        checks = [
            step for step in steps
            if str(step.get("env", {}).get("CHECK_PATH", "")).endswith("accessibility_block.py")
        ]
        self.assertEqual(len(checks), 1)
        self.assertIn("check", checks[0]["run"])


if __name__ == "__main__":
    unittest.main()

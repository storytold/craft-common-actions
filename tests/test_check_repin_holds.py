"""The craft-libs repin hold check, run on small checkouts with a stand-in GitHub API."""
from contextlib import redirect_stdout
from pathlib import Path
import base64
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "actions/check-repin-holds"))
import check_repin_holds  # noqa: E402
from check_pins import GitHub  # noqa: E402

BEFORE, HELD, UNKNOWN = "a" * 40, "b" * 40, "c" * 40
HOLDS = """
[[hold]]
id = "theme-id"
pr = 9481
apps = ["photocraft"]
reason = "The grey moved."
"""
LIFT = '[workspace.metadata.craft-libs.lifted-holds]\ntheme-id = "a_saved_grey_stays_grey"\n'
TEST = "#[cfg(test)]\nmod tests {\n    #[test]\n    fn a_saved_grey_stays_grey() {}\n}\n"


def source(rev, repo="storytold/craft-libs"):
    return f"git+https://github.com/{repo}?rev={rev}#{rev}"


class CheckRepinHoldsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.requests = []
        self.holds = HOLDS
        self.failure = None
        self.write("Cargo.toml", "[workspace]\n")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def pin(self, *sources):
        self.write("Cargo.lock", "version = 4\n" + "".join(
            f'\n[[package]]\nname = "dep{i}"\nversion = "0.1.0"\nsource = "{each}"\n' for i, each in enumerate(sources)))

    def answer(self, path):
        """craft-libs as GitHub shows it: BEFORE has no hold file, HELD has self.holds, no other commit exists."""
        self.requests.append(path)
        if self.failure:
            raise self.failure
        place, _, rev = path.partition("?ref=")
        if place.endswith("/contents") and rev in (BEFORE, HELD):
            return [{"name": "Cargo.toml"}] + ([{"name": "repin-holds.toml"}] if rev == HELD else [])
        if place.endswith("/contents/repin-holds.toml") and rev == HELD:
            return {"content": base64.encodebytes(self.holds.encode()).decode()}
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))

    def run_check(self, app="photocraft", **env):
        output = io.StringIO()
        api = GitHub(opener=self.answer, sleep=lambda seconds: None)
        with redirect_stdout(output), patch.dict(os.environ, {"GITHUB_ACTIONS": "", "GITHUB_REPOSITORY": f"storytold/{app}", **env}):
            code = check_repin_holds.main(["--directory", str(self.root)], api=api)
        return code, output.getvalue()

    def test_a_revision_from_before_the_hold_passes(self):
        self.pin(source(BEFORE))
        self.assertEqual(self.run_check()[0], 0)

    def test_a_held_app_fails_and_is_told_how_to_lift_the_hold(self):
        self.pin(source(HELD))
        code, output = self.run_check()
        self.assertEqual(code, 1)
        for part in ("photocraft", HELD[:10], "theme-id", "craft-libs/pull/9481", "The grey moved.", "lifted-holds"):
            self.assertIn(part, output)

    def test_an_app_the_hold_does_not_name_passes(self):
        self.pin(source(HELD))
        self.assertEqual(self.run_check("boxcraft")[0], 0)

    def test_one_held_revision_among_several_fails(self):
        self.pin(source(BEFORE), source(HELD))
        self.assertEqual(self.run_check()[0], 1)

    def test_a_fork_of_craft_libs_is_read_too(self):
        self.pin(source(HELD, "someone/craft-libs"))
        self.assertEqual(self.run_check()[0], 1)
        self.assertTrue(all(path.startswith("/repos/someone/craft-libs/") for path in self.requests))

    def test_a_running_test_lifts_the_hold(self):
        self.pin(source(HELD))
        self.write("Cargo.toml", LIFT)
        self.write("crates/ui/src/theme.rs", TEST)
        self.assertEqual(self.run_check()[0], 0)

    def test_only_a_test_that_runs_lifts_the_hold(self):
        self.pin(source(HELD))
        self.write("Cargo.toml", LIFT)
        for name, code in {
            "no such function": "fn other() {}\n",
            "not a test": TEST.replace("    #[test]\n", ""),
            "a helper of the test build": TEST.replace("#[test]", "#[cfg(test)]"),
            "commented out": TEST.replace("    #[test]\n    fn", "    // #[test]\n    // fn"),
            "ignored": TEST.replace("#[test]\n", "#[test]\n    // slow\n    #[ignore = \"slow\"]\n"),
            "ignored on one system": TEST.replace("#[test]\n", "#[test]\n    #[cfg_attr(windows, ignore)]\n"),
        }.items():
            with self.subTest(name):
                self.write("crates/ui/src/theme.rs", code)
                self.assertEqual(self.run_check()[0], 1)

    def assert_lifts(self, expected, sources):
        """Each source, the only Rust file of the app, lifts the hold or does not."""
        self.pin(source(HELD))
        self.write("Cargo.toml", LIFT)
        for name, code in sources.items():
            with self.subTest(name):
                self.write("crates/ui/src/theme.rs", code)
                self.assertEqual(self.run_check()[0], 0 if expected else 1)

    def test_the_layout_of_a_test_does_not_matter(self):
        self.assert_lifts(True, {
            "on one line": TEST.replace("#[test]\n    fn", "#[test] fn"),
            "a blank line between": TEST.replace("#[test]\n", "#[test]\n\n"),
            "a comment between": TEST.replace("#[test]\n", "#[test]\n    /* why: ] */\n"),
            "an attribute over several lines": TEST.replace(
                "#[test]\n", "#[test]\n    #[should_panic(\n        expected = \"]\"\n    )]\n"),
            "an attribute of another crate": TEST.replace(
                "#[test]\n    fn", "#[tokio::test(\n        flavor = \"multi_thread\"\n    )]\n    pub(crate) async fn"),
            "after a brace in a character": TEST.replace("mod tests {\n", "mod tests {\n    const OPEN: char = '{';\n"),
        })

    def test_a_test_that_is_not_compiled_lifts_nothing(self):
        off = {
            "in a block comment": f"/*\n/* nested */\n{TEST}*/\n",
            "in a raw string": f'const CODE: &str = r#"\n{TEST}"#;\n',
            "in a module that is off": TEST.replace("#[cfg(test)]", "#[cfg(any())]"),
            "in a module inside one that is off": f"#[cfg(windows)]\nmod windows {{\n{TEST}}}\n",
            "in a file that is off": f"#![cfg(windows)]\n{TEST}",
            "a condition over several lines": TEST.replace("#[test]\n", "#[test]\n    #[cfg(\n        windows\n    )]\n"),
            "in a function": f"fn outer() {{\n{TEST}}}\n",
            "in a function of a module": TEST.replace("#[test]", "fn outer() { #[test]").replace("() {}\n", "() {} }\n"),
            "in a macro": f"macro_rules! tests {{\n    () => {{\n{TEST}}};\n}}\n",
            "a condition that cfg_attr adds": TEST.replace("#[test]\n", "#[test]\n    #[cfg_attr(unix, cfg(windows))]\n"),
        }
        for condition in ("any()", "windows", "not(test)", "not()", "not(windows, test)",
                          "any(test, not())", "any(test, not(,))", "any(test, not(windows, unix))",
                          'target_os = "macos"', "all(test, windows)", "not(any(unix, windows))",
                          'feature = "slow"', 'not(feature = "slow")', 'target_os = r"linux"', 'not(target_os = r"linux")',
                          'not(target_os = r#"linux"#)', 'not(target_os = "lin\\x75x")', 'not(all(target_os = r"linux"))'):
            off[condition] = TEST.replace("#[test]\n", f"#[test]\n    #[cfg({condition})]\n")
        for each in ("windows, test", 'feature = "slow", test', "windows, cfg_attr(unix, test)", "unix, cfg_attr(windows, test)",
                     "unix, test, ignore", "unix, test, cfg(windows)", "unix, must_use", "test"):
            off[f"cfg_attr({each})"] = TEST.replace("#[test]", f"#[cfg_attr({each})]")
        self.assert_lifts(False, off)

    def test_a_condition_that_holds_in_the_linux_test_build_lifts_the_hold(self):
        conditions = ("all()", "unix", "not(windows,)", 'target_os = "linux"', 'all(test, not(target_arch = "wasm32"))',
                      "any(windows, test)", 'any(test, feature = "slow")')
        lifted = {each: TEST.replace("#[cfg(test)]", f"#[cfg({each})]") for each in conditions}
        for condition in ('not(target_arch = "wasm32")', "all(unix, test)"):
            for added in ("test", "tokio::test", "must_use, test", "cfg_attr(unix, test)"):
                lifted[f"cfg_attr({condition}, {added})"] = TEST.replace("#[test]", f"#[cfg_attr({condition}, {added})]")
        lifted["cfg_attr with another runner on wasm32"] = TEST.replace(
            "#[test]", '#[cfg_attr(target_arch = "wasm32", other::other_test)]\n    #[cfg_attr(not(target_arch = "wasm32"), test)]')
        lifted["in modules inside each other"] = f"pub(crate) mod outer {{\nfn before() {{}}\npub mod r#inner\n{{\n{TEST}}}\n}}\n"
        lifted["in a module with a combining mark in its name"] = TEST.replace("mod tests", "mod cafe\u0301")
        lifted["after an item that is off"] = f"#[cfg(windows)]\nmod windows {{}}\n#[cfg(windows)]\nuse a::b;\n{TEST}"
        self.assert_lifts(True, lifted)

    def test_the_word_ignore_in_a_text_ignores_nothing(self):
        self.assert_lifts(True, {
            "the text of a panic": TEST.replace("#[test]\n", '#[test]\n    #[should_panic(expected = "ignore")]\n'),
            "a comment in an attribute": TEST.replace("#[test]\n", "#[test]\n    #[should_panic /* ignore */]\n"),
        })

    def test_a_file_that_is_not_the_apps_own_lifts_nothing(self):
        self.pin(source(HELD))
        self.write("Cargo.toml", LIFT)
        with tempfile.TemporaryDirectory() as elsewhere:
            target = Path(elsewhere, "theme.rs")
            target.write_text(TEST, encoding="utf-8")
            link = self.root / "theme.rs"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("this system lets the user make no symbolic link")
            self.assertEqual(self.run_check()[0], 1)

    def test_a_file_that_cannot_be_read_is_passed_over(self):
        self.pin(source(HELD))
        self.write("Cargo.toml", LIFT)
        self.write("a_large.rs", TEST + "//" + "x" * 4096)
        (self.root / "b_latin.rs").write_bytes(TEST.encode() + b"// \xe9\n")
        with patch("check_pins.MAX_FILE_BYTES", 4096):
            self.assertEqual(self.run_check()[0], 1)
            self.write("c_theme.rs", TEST)
            self.assertEqual(self.run_check()[0], 0)

    def test_lifting_another_hold_lifts_nothing(self):
        self.pin(source(HELD))
        self.write("Cargo.toml", LIFT.replace("theme-id", "other-hold"))
        self.write("crates/ui/src/theme.rs", TEST)
        self.assertEqual(self.run_check()[0], 1)

    def test_a_lift_that_names_no_test_function_fails(self):
        self.pin(source(HELD))
        self.write("crates/ui/src/theme.rs", TEST)
        for value in ('""', "true", '".*"'):
            with self.subTest(value):
                self.write("Cargo.toml", LIFT.replace('"a_saved_grey_stays_grey"', value))
                self.assertEqual(self.run_check()[0], 1)

    def test_a_revision_github_does_not_know_fails(self):
        self.pin(source(UNKNOWN))
        code, output = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("does not know", output)

    def test_no_answer_from_github_fails(self):
        self.pin(source(HELD))
        self.failure = urllib.error.URLError("no route")
        self.assertEqual(self.run_check()[0], 1)

    def test_a_hold_file_that_could_be_misread_fails(self):
        self.pin(source(HELD))
        for name, holds in {
            "not TOML": "[[hold",
            "a misspelled table": HOLDS.replace("[[hold]]", "[[holds]]"),
            "a misspelled key": HOLDS.replace("apps", "app"),
            "an app in capitals": HOLDS.replace("photocraft", "PhotoCraft"),
            "an app with a space": HOLDS.replace("photocraft", "photocraft "),
            "an app with its owner": HOLDS.replace("photocraft", "storytold/photocraft"),
            "two holds with one id": HOLDS + HOLDS.replace("9481", "9482"),
            "apps as text": HOLDS.replace('["photocraft"]', '"photocraft"'),
        }.items():
            with self.subTest(name):
                self.holds = holds
                self.assertEqual(self.run_check()[0], 1)

    def test_a_broken_lock_file_fails(self):
        self.write("Cargo.lock", "[[package")
        self.assertEqual(self.run_check()[0], 1)

    def test_a_cargo_file_over_the_size_limit_fails(self):
        self.write("src/lib.rs", TEST)
        for name in ("Cargo.lock", "Cargo.toml"):
            with self.subTest(name):
                self.pin(source(HELD))
                self.write("Cargo.toml", f"[workspace]\n{LIFT}")
                self.assertEqual(self.run_check()[0], 0)
                with (self.root / name).open("a", encoding="utf-8") as file:
                    file.write("#" * check_repin_holds.MAX_FILE_BYTES)
                code, output = self.run_check()
                self.assertEqual(code, 1)
                self.assertIn(f"cannot read {name}", output)

    def test_a_cargo_file_from_outside_the_checkout_fails(self):
        with tempfile.TemporaryDirectory() as elsewhere:
            for name, text in {"Cargo.lock": "version = 4\n", "Cargo.toml": f"[workspace]\n{LIFT}"}.items():
                with self.subTest(name):
                    self.write("src/lib.rs", TEST)
                    self.pin(source(HELD))
                    self.write("Cargo.toml", f"[workspace]\n{LIFT}")
                    target = Path(elsewhere, name)
                    target.write_text(text, encoding="utf-8")
                    (self.root / name).unlink()
                    try:
                        (self.root / name).symlink_to(target)
                    except OSError:
                        self.skipTest("this account may not make links")
                    self.assertEqual(self.run_check()[0], 1)
                    target.unlink()  # Now the link leads nowhere, which is not the same as no file.
                    self.assertEqual(self.run_check()[0], 1)
                    (self.root / name).unlink()

    def test_a_craft_libs_source_that_names_no_known_commit_fails(self):
        for name, broken in {
            "another host name": source(HELD).replace("github.com", "www.github.com"),
            "another host name and .git": source(HELD, "storytold/craft-libs.git").replace("github.com", "www.github.com"),
            "a short commit": source(HELD[:10]),
            "an owner of the same name": source(HELD, "craft-libs/craft-libs").replace("github.com", "www.github.com"),
            "a slash at the end": source(HELD, "storytold/craft-libs/").replace("github.com", "www.github.com"),
        }.items():
            with self.subTest(name):
                self.pin(broken)
                code, output = self.run_check()
                self.assertEqual(code, 1)
                self.assertIn("Cargo.lock", output)

    def test_a_source_of_another_library_that_cannot_be_read_passes(self):
        self.pin(f"git+https://example.org/someone/other?rev={HELD}#{HELD}", f"git+https://example.org/someone/craft-libs-old#{HELD}",
                 f"git+https://example.org/craft-libs/other?rev={HELD}#{HELD}", f"git+https://example.org/craft-libs/deep/other.git#{HELD}")
        self.assertEqual(self.run_check()[0], 0)

    def test_a_checkout_without_craft_libs_asks_github_nothing(self):
        self.assertEqual(self.run_check()[0], 0)
        self.pin("registry+https://github.com/rust-lang/crates.io-index", source(HELD, "storytold/egui"))
        self.assertEqual(self.run_check()[0], 0)
        self.assertEqual(self.requests, [])

    def test_a_hold_text_starts_no_workflow_command(self):
        self.pin(source(HELD))
        self.holds = HOLDS.replace("The grey moved.", "One.\\n::error::Two")
        output = self.run_check(GITHUB_ACTIONS="true")[1]
        self.assertEqual([line[:7] for line in output.splitlines()], ["::error"])


@unittest.skipUnless(os.name == "posix", "the step runs on Linux")
class GateRunStepTests(unittest.TestCase):
    """The step of actions/gate-run that runs the check."""
    STEPS = yaml.load((ROOT / "actions/gate-run/action.yml").read_text(), Loader=yaml.BaseLoader)["runs"]["steps"]

    def run_step(self, check, python=None):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder, "check.py")
            script.write_text(check)
            path = os.environ["PATH"]
            if python:
                stand_in = Path(folder, "python3")
                stand_in.write_text(python)
                stand_in.chmod(0o755)
                path = f"{folder}:{path}"
            return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.STEPS[0]["run"]], cwd=folder,
                                  env={**os.environ, "PATH": path, "CHECK_PATH": str(script)}, capture_output=True, text=True, timeout=60)

    def test_a_hold_stops_the_gate_before_its_command(self):
        self.assertEqual([step["name"] for step in self.STEPS], ["craft-libs repin holds", "Gate"])
        self.assertEqual(self.run_step("raise SystemExit(1)").returncode, 1)
        self.assertEqual(self.run_step("").returncode, 0)

    def test_a_python_without_tomllib_warns_and_goes_on(self):
        result = self.run_step("raise SystemExit(1)", python="#!/bin/sh\nexit 1\n")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning", result.stdout)


if __name__ == "__main__":
    unittest.main()

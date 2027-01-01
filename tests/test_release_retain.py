"""Retaining a draft protects assets uploaded by other platform workflows."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class ReleaseRetainTests(unittest.TestCase):
    def test_existing_draft_assets(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        self.assertEqual(action["inputs"]["retain"]["default"], "false")
        self.assertEqual(step["env"]["RETAIN"], "${{ inputs.retain }}")
        for retain in ("false", "true"):
            with self.subTest(retain=retain), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                gh = root / "gh"
                gh.write_text('''#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path("calls").open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]:
    print("Windows.exe\\nmacOS.dmg")
elif sys.argv[1:3] == ["api", "graphql"]:
    print("true")
''')
                gh.chmod(0o755)
                (root / "SHA256SUMS.txt").write_text("checksum  Linux.deb\n")
                subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True,
                               capture_output=True, env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                               TAG_PREFIX="artcraft-v", RETAIN=retain, VERSION="0.42.0", APP_TITLE="ArtCraft",
                               PRERELEASE="false", GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(root / "summary")))
                calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
                deleted = [c[3] for c in calls if c[:2] == ["release", "delete-asset"]]
                self.assertEqual(deleted, [] if retain == "true" else ["Windows.exe", "macOS.dmg"])
                upload = next(c for c in calls if c[:2] == ["release", "upload"])
                self.assertIn("--clobber", upload)
                self.assertEqual(upload[2], "artcraft-v0.42.0")

    def test_published_release_rejected_by_default(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        self.assertEqual(action["inputs"]["allow-published"]["default"], "false")
        self.assertEqual(step["env"]["ALLOW_PUBLISHED"], "${{ inputs.allow-published }}")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gh = root / "gh"
            gh.write_text('''#!/usr/bin/env python3
import sys
if sys.argv[1:3] == ["release", "view"]:
    print("Windows.exe\\nmacOS.dmg")
elif sys.argv[1:3] == ["api", "graphql"]:
    print("false")
''')
            gh.chmod(0o755)
            (root / "SHA256SUMS.txt").write_text("checksum  Linux.deb\n")
            res = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root,
                                 capture_output=True, text=True,
                                 env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                                          TAG_PREFIX="artcraft-v", ALLOW_PUBLISHED="false", RETAIN="true",
                                          VERSION="0.41.0", APP_TITLE="ArtCraft", PRERELEASE="false",
                                          GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(root / "summary")))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("already published", res.stdout + res.stderr)

    def test_published_release_allowed_when_configured(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gh = root / "gh"
            gh.write_text('''#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path("calls").open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]:
    print("Windows.exe\\nmacOS.dmg")
elif sys.argv[1:3] == ["api", "graphql"]:
    print("false")
''')
            gh.chmod(0o755)
            (root / "SHA256SUMS.txt").write_text("checksum  Linux.deb\n")
            subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True,
                           capture_output=True, env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                           TAG_PREFIX="artcraft-v", ALLOW_PUBLISHED="true", RETAIN="true",
                           VERSION="0.41.0", APP_TITLE="ArtCraft", PRERELEASE="false",
                           GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(root / "summary")))
            calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
            # ensure gh release edit --draft was NOT called
            edits = [c for c in calls if c[:2] == ["release", "edit"]]
            self.assertEqual(edits, [])
            deleted = [c[3] for c in calls if c[:2] == ["release", "delete-asset"]]
            self.assertEqual(deleted, [])
            upload = next(c for c in calls if c[:2] == ["release", "upload"])
            self.assertIn("--clobber", upload)
            self.assertEqual(upload[2], "artcraft-v0.41.0")

    def test_checksums_false_skips_sha256sums_and_preserves_draft_checksums(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        checksum_step = next(s for s in action["runs"]["steps"] if s["name"] == "Compute checksums")
        release_step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        self.assertEqual(action["inputs"]["checksums"]["default"], "true")
        self.assertEqual(checksum_step["env"]["CHECKSUMS"], "${{ inputs.checksums }}")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            artifacts = root / "artifacts"
            bindir.mkdir()
            artifacts.mkdir()
            calls_log = root / "calls"
            summary = root / "summary"
            gh = bindir / "gh"
            gh.write_text(f'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path({str(calls_log)!r}).open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]:
    print("Linux.deb\\nSHA256SUMS.txt\\nSHA256SUMS.txt.asc")
elif sys.argv[1:3] == ["api", "graphql"]:
    print("true")
''')
            gh.chmod(0o755)
            (artifacts / "ArtCraft_0.43.0_aarch64.dmg").write_bytes(b"arm64")
            (artifacts / "ArtCraft_0.43.0_x64.dmg").write_bytes(b"x64")
            env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
                       CHECKSUMS="false", SIGNING_ENABLED="false", TESTED_CANDIDATE="",
                       TAG_PREFIX="artcraft-v", RETAIN="true", ALLOW_PUBLISHED="false",
                       GH_REPO="o/r", VERSION="0.43.0", APP_TITLE="ArtCraft", PRERELEASE="false",
                       GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(summary))
            subprocess.run(["bash", "-euo", "pipefail", "-c", checksum_step["run"]],
                           cwd=artifacts, check=True, capture_output=True, text=True, env=env)
            self.assertFalse((artifacts / "SHA256SUMS.txt").exists())
            self.assertFalse((artifacts / "SHA256SUMS.txt.asc").exists())
            subprocess.run(["bash", "-euo", "pipefail", "-c", release_step["run"]],
                           cwd=artifacts, check=True, capture_output=True, text=True, env=env)
            calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
            deleted = [c[3] for c in calls if c[:2] == ["release", "delete-asset"]]
            self.assertEqual(deleted, [])
            upload = next(c for c in calls if c[:2] == ["release", "upload"])
            self.assertEqual(upload[2], "artcraft-v0.43.0")
            self.assertIn("--clobber", upload)
            uploaded_files = upload[upload.index("--") + 1:]
            self.assertEqual(uploaded_files, ["ArtCraft_0.43.0_aarch64.dmg", "ArtCraft_0.43.0_x64.dmg"])
            self.assertNotIn("SHA256SUMS.txt", uploaded_files)
            self.assertNotIn("SHA256SUMS.txt.asc", uploaded_files)
            summary_text = summary.read_text()
            self.assertIn("ArtCraft_0.43.0_aarch64.dmg", summary_text)
            self.assertIn("ArtCraft_0.43.0_x64.dmg", summary_text)

    def test_checksums_true_generates_and_uploads_sha256sums(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        checksum_step = next(s for s in action["runs"]["steps"] if s["name"] == "Compute checksums")
        release_step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            artifacts = root / "artifacts"
            bindir.mkdir()
            artifacts.mkdir()
            calls_log = root / "calls"
            summary = root / "summary"
            gh = bindir / "gh"
            gh.write_text(f'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path({str(calls_log)!r}).open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]:
    print("Linux.deb")
elif sys.argv[1:3] == ["api", "graphql"]:
    print("true")
''')
            gh.chmod(0o755)
            (artifacts / "ArtCraft_0.43.0_aarch64.dmg").write_bytes(b"arm64")
            env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                   "CHECKSUMS": "true", "SIGNING_ENABLED": "false", "TESTED_CANDIDATE": "",
                   "TAG_PREFIX": "artcraft-v", "RETAIN": "true", "ALLOW_PUBLISHED": "false",
                   "GH_REPO": "o/r", "VERSION": "0.43.0", "APP_TITLE": "ArtCraft", "PRERELEASE": "false",
                   "GITHUB_SHA": "a" * 40, "GITHUB_STEP_SUMMARY": str(summary)}
            subprocess.run(["bash", "-euo", "pipefail", "-c", checksum_step["run"]],
                           cwd=artifacts, check=True, capture_output=True, text=True, env=env)
            self.assertTrue((artifacts / "SHA256SUMS.txt").exists())
            subprocess.run(["bash", "-euo", "pipefail", "-c", release_step["run"]],
                           cwd=artifacts, check=True, capture_output=True, text=True, env=env)
            calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
            upload = next(c for c in calls if c[:2] == ["release", "upload"])
            uploaded_files = upload[upload.index("--") + 1:]
            self.assertIn("SHA256SUMS.txt", uploaded_files)
            self.assertIn("ArtCraft_0.43.0_aarch64.dmg", uploaded_files)

    def test_checksums_validation_and_guards(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        checksum_step = next(s for s in action["runs"]["steps"] if s["name"] == "Compute checksums")
        for label, extra_env, staged_files, expected_err in [
            ("invalid value", {"CHECKSUMS": "no"}, ["app.dmg"], "Invalid checksums input"),
            ("empty value", {"CHECKSUMS": ""}, ["app.dmg"], "Invalid checksums input"),
            ("tested-candidate conflict", {"CHECKSUMS": "false", "TESTED_CANDIDATE": "{}"}, ["app.dmg"],
             "tested-candidate requires checksums=true"),
            ("staged SHA256SUMS.txt", {"CHECKSUMS": "false"}, ["app.dmg", "SHA256SUMS.txt"],
             "while checksums=false"),
            ("staged SHA256SUMS.txt.asc", {"CHECKSUMS": "false"}, ["app.dmg", "SHA256SUMS.txt.asc"],
             "while checksums=false"),
        ]:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                artifacts = Path(tmp)
                for name in staged_files:
                    (artifacts / name).write_bytes(b"data")
                env = {**os.environ, "SIGNING_ENABLED": "false", "TESTED_CANDIDATE": "", **extra_env}
                res = subprocess.run(["bash", "-euo", "pipefail", "-c", checksum_step["run"]],
                                     cwd=artifacts, capture_output=True, text=True, env=env)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn(expected_err, res.stdout + res.stderr)

    def _checksum_and_release_steps(self):
        action = yaml.load((Path(__file__).resolve().parents[1] /
                            "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        steps = {s["name"]: s for s in action["runs"]["steps"]}
        return steps["Compute checksums"], steps["Create or update draft release"]

    def test_updating_a_published_release_without_retain_deletes_nothing(self):
        _, release_step = self._checksum_and_release_steps()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls_log = root / "calls"
            gh = root / "gh"
            gh.write_text(f'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path({str(calls_log)!r}).open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]:
    print("Windows.exe\\nmacOS.dmg")
elif sys.argv[1:3] == ["api", "graphql"]:
    print("false")
''')
            gh.chmod(0o755)
            res = subprocess.run(["bash", "-e", "-c", release_step["run"]], cwd=root,
                                 capture_output=True, text=True,
                                 env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                                          TAG_PREFIX="artcraft-v", ALLOW_PUBLISHED="true", RETAIN="false",
                                          VERSION="0.41.0", APP_TITLE="ArtCraft", PRERELEASE="false",
                                          GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(root / "summary")))
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("retain", res.stdout + res.stderr)
            calls = [json.loads(line) for line in calls_log.read_text().splitlines()] if calls_log.exists() else []
            self.assertEqual([c for c in calls if c[:2] == ["release", "delete-asset"]], [])
            self.assertEqual([c for c in calls if c[:2] in (["release", "upload"], ["release", "edit"])], [])

    def test_checksums_true_refuses_staged_sums_with_no_tested_candidate(self):
        checksum_step, _ = self._checksum_and_release_steps()
        for label, staged in [
            ("file", lambda d: (d / "SHA256SUMS.txt").write_bytes(b"stale  app.dmg\n")),
            ("file signature", lambda d: (d / "SHA256SUMS.txt.asc").write_bytes(b"stale")),
            ("symlink", lambda d: (d / "SHA256SUMS.txt").symlink_to(d / "elsewhere")),
            ("signature symlink", lambda d: (d / "SHA256SUMS.txt.asc").symlink_to(d / "elsewhere")),
        ]:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                artifacts = Path(tmp)
                (artifacts / "app.dmg").write_bytes(b"data")
                staged(artifacts)
                res = subprocess.run(["bash", "-euo", "pipefail", "-c", checksum_step["run"]],
                                     cwd=artifacts, capture_output=True, text=True,
                                     env={**os.environ, "CHECKSUMS": "true", "SIGNING_ENABLED": "false",
                                          "TESTED_CANDIDATE": ""})
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("generates both", res.stdout + res.stderr)
                self.assertFalse((artifacts / "elsewhere").exists())

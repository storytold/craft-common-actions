"""Exercise draft release tag selection without contacting GitHub."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class ReleaseTagPrefixTests(unittest.TestCase):
    def test_default_and_custom_tags(self):
        action = yaml.load(
            (Path(__file__).resolve().parents[1] / "actions/draft-release/action.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        self.assertEqual(step["env"]["TAG_PREFIX"], "${{ inputs.tag-prefix }}")
        for prefix in (action["inputs"]["tag-prefix"]["default"], "artcraft-linux-v"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                gh = root / "gh"
                gh.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\nwith Path("calls").open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\nsys.exit(1 if sys.argv[1:3] == ["release", "view"] else 0)\n')
                gh.chmod(0o755)
                (root / "SHA256SUMS.txt").write_text("checksum  package.deb\n")
                subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True,
                               capture_output=True, env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                               TAG_PREFIX=prefix, VERSION="0.42.0", APP_TITLE="Studio", PRERELEASE="false",
                               GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(root / "summary"), RUNNER_TEMP=tmp))
                calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
                self.assertEqual(calls[0][:3], ["release", "view", prefix + "0.42.0"])
                self.assertEqual(calls[1][:2], ["api", "repos//releases/generate-notes"])
                self.assertEqual(calls[2][:3], ["release", "create", prefix + "0.42.0"])

    def test_the_draft_targets_the_tag_commit_or_the_commit_of_the_run(self):
        root = Path(__file__).resolve().parents[1]
        action = yaml.load((root / "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        self.assertEqual(step["env"]["TAG_COMMIT"], "${{ inputs.tag-commit }}")
        workflow = yaml.load((root / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        draft = next(s for s in workflow["jobs"]["release"]["steps"] if s.get("uses") == "$/actions/draft-release")
        self.assertEqual(draft["with"]["tag-commit"], "${{ inputs.tag-commit }}")
        built, tagged = "a" * 40, "b" * 40
        patch = '@@ -1 +1 @@\n-version = "0.42.0-dev"\n+version = "0.42.0"'
        spaced = '@@ -1 +1 @@\n-  version="0.42.0-dev" # next\n+\tversion  =\t"0.42.0"# release'
        dependency = patch + '\n-serde = "1"\n+serde = "2"'
        other_table = '@@ -9 +9 @@ [dependencies.helper]\n-version = "0.41.0"\n+version = "0.42.0"'
        workspace_only = patch.replace("@@ -1 +1 @@", "@@ -5 +5 @@ [workspace.package]")
        cargo = {"Cargo.toml": patch, "Cargo.lock": patch}
        not_the_package = "does not set the package version in Cargo.toml to 0.42.0"
        invalid = f"must be a child of {built} that only sets version 0.42.0"
        # Each case lists the input, existing tag commit, parents, patches, and expected target or error.
        # An empty existing tag commit means the tag lookup fails.
        cases = (("", None, (), {}, built), (built, None, (), {}, built),
                 (tagged, None, (built,), cargo, tagged), (tagged, tagged, (built,), cargo, tagged),
                 (tagged, None, (built,), {**cargo, "Cargo.toml": spaced}, tagged),
                 (tagged, built, (built,), cargo, "The tag v0.42.0 is on"), (tagged, "", (built,), cargo, ""),
                 (tagged, None, ("c" * 40,), cargo, invalid), (tagged, None, (built, "c" * 40), cargo, invalid),
                 (tagged, None, (built,), {**cargo, "src/main.rs": patch}, invalid),
                 (tagged, None, (built,), {**cargo, "Cargo.toml": dependency}, invalid),
                 (tagged, None, (built,), {**cargo, "Cargo.toml": patch.replace('"0.42.0"', '"0.43.0"')}, invalid),
                 (tagged, None, (built,), {**cargo, "Cargo.lock": None}, invalid),
                 (tagged, None, (built,), {"Cargo.toml": other_table}, not_the_package),
                 (tagged, None, (built,), {"Cargo.toml": workspace_only}, not_the_package),
                 (tagged, None, None, {}, invalid),
                 ("release", None, (), {}, "is not a full commit SHA"), (tagged[:9], None, (), {}, "is not a full commit SHA"))
        for exists in (False, True):
            for tag_commit, tag, parents, files, target in cases:
                # Without parents (None) the answer has no commit, and the lookup of the commit fails.
                commit = {} if parents is None else {"sha": tag_commit, "parents": [{"sha": sha} for sha in parents],
                          "files": [{"filename": name, "patch": patch} if patch is not None else {"filename": name}
                                    for name, patch in files.items()]}
                own = "0.42.0-dev" if files.get("Cargo.toml") == other_table else "0.42.0"
                table = "[ workspace . package ] # shared" if files.get("Cargo.toml") == spaced else "[workspace.package]"
                manifest = f'{table}\nedition = "2024"\nversion = "{own}"\n\n[dependencies.helper]\nversion = "0.42.0"\n'
                if files.get("Cargo.toml") == workspace_only:
                    manifest = '[package]\nversion = "0.41.0"\n\n' + manifest
                with self.subTest(exists=exists, tag_commit=tag_commit, tag=tag, parents=parents, files=files), \
                        tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp)
                    gh = work / "gh"
                    gh.write_text('#!/usr/bin/env python3\nimport json,subprocess,sys\nfrom pathlib import Path\n'
                                  'with Path("calls").open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n'
                                  f'exists, tag, commit = {exists!r}, {tag!r}, {json.dumps(commit)!r}\n'
                                  'url = next((a for a in sys.argv if a.startswith("repos/")), "")\n'
                                  'if sys.argv[1:3] == ["release", "view"]:\n'
                                  '    if not exists: sys.exit(1)\n'
                                  '    if "isDraft" in sys.argv: print("true")\n'
                                  'elif "/git/matching-refs/" in url:\n'
                                  '    if tag == "": sys.exit(1)\n'
                                  '    print("refs/tags/v0.42.0-rc.1" + ("\\nrefs/tags/v0.42.0" if tag else ""))\n'
                                  'elif "/contents/Cargo.toml?ref=" in url:\n'
                                  f'    print({manifest!r}, end="")\n'
                                  'elif "/commits/tags/" in url:\n'
                                  '    print(tag)\n'
                                  'elif "/commits/" in url:\n'
                                  '    subprocess.run(["jq", "-r", sys.argv[sys.argv.index("--jq") + 1]], input=commit, text=True, check=True)\n')
                    gh.chmod(0o755)
                    (work / "SHA256SUMS.txt").write_text("checksum  package.deb\n")
                    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=work, capture_output=True, text=True,
                                            env=dict(os.environ, PATH=f"{work}:{os.environ['PATH']}", TAG_PREFIX="v",
                                                     VERSION="0.42.0", APP_TITLE="Studio", PRERELEASE="false",
                                                     TAG_COMMIT=tag_commit, GITHUB_SHA=built, RUNNER_TEMP=tmp,
                                                     GITHUB_STEP_SUMMARY=str(work / "summary")))
                    record = work / "calls"
                    calls = [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []
                    if target not in (built, tagged):
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(target, result.stdout)
                        if target == invalid:
                            self.assertEqual(result.stdout.count("::error::"), 1)
                        self.assertFalse([c for c in calls if c[0] == "release"], "nothing was changed")
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    call = next(c for c in calls if c[:2] == ["release", "edit" if exists else "create"])
                    self.assertEqual(call[call.index("--target") + 1], target)
                    self.assertIn(f"v0.42.0** at `{target[:9]}`:", (work / "summary").read_text())

    def test_long_notes_are_cut_between_line_items(self):
        action = yaml.load(
            (Path(__file__).resolve().parents[1] / "actions/draft-release/action.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        items = "".join(f"* Change {i} by @someone in https://github.com/o/r/pull/{i}\n" for i in range(3000))
        body = f"## What's Changed\n{items}\n## New Contributors\n{items}\n**Full Changelog**: https://github.com/o/r/compare/v1...v2\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "body").write_text(body)
            gh = root / "gh"
            gh.write_text('#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n'
                          'if sys.argv[1:3] == ["release", "view"]: sys.exit(1)\n'
                          'if sys.argv[1] == "api": print(Path("body").read_text(), end="")\n')
            gh.chmod(0o755)
            (root / "SHA256SUMS.txt").write_text("checksum  package.deb\n")
            subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True, capture_output=True,
                           env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", TAG_PREFIX="v", VERSION="2",
                                    APP_TITLE="Studio", PRERELEASE="false", GITHUB_SHA="a" * 40,
                                    GITHUB_STEP_SUMMARY=str(root / "summary"), RUNNER_TEMP=tmp))
            notes = (root / "release-notes.md").read_text()
        self.assertLessEqual(len(notes), 125000)
        lines = notes.splitlines()
        self.assertEqual(lines[-1], "**Full Changelog**: https://github.com/o/r/compare/v1...v2")
        self.assertRegex(lines[-5], r"^\* Change \d+ by @someone in https://github.com/o/r/pull/\d+$")
        self.assertIn(lines[-5] + "\n", body)

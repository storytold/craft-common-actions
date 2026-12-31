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
                gh.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\nwith Path("calls").open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\nif sys.argv[1:3] == ["api", "graphql"]: print("none")\n')
                gh.chmod(0o755)
                (root / "SHA256SUMS.txt").write_text("checksum  package.deb\n")
                subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True,
                               capture_output=True, env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                               TAG_PREFIX=prefix, VERSION="0.42.0", APP_TITLE="Studio", PRERELEASE="false",
                               GITHUB_SHA="a" * 40, GITHUB_STEP_SUMMARY=str(root / "summary"), RUNNER_TEMP=tmp))
                calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
                self.assertEqual(calls[0][:2], ["api", "graphql"])
                self.assertIn(f"tag={prefix}0.42.0", calls[0])
                self.assertIn(f"repos//git/matching-refs/tags/{prefix}0.42.0", calls[1])
                self.assertEqual(calls[2][:2], ["api", "repos//releases/generate-notes"])
                self.assertEqual(calls[3][:3], ["release", "create", prefix + "0.42.0"])

    def test_the_draft_targets_the_tag_commit_or_the_commit_of_the_run(self):
        root = Path(__file__).resolve().parents[1]
        action = yaml.load((root / "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        self.assertEqual(step["env"]["TAG_COMMIT"], "${{ inputs.tag-commit }}")
        workflow = yaml.load((root / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        draft = next(s for s in workflow["jobs"]["release"]["steps"] if s.get("uses") == "$/actions/draft-release")
        self.assertEqual(draft["with"]["tag-commit"], "${{ inputs.tag-commit }}")
        built, tagged = "a" * 40, "b" * 40
        before = {"Cargo.toml": "[package]\nname = 'app'\nversion = '0.42.0-dev'\n\n"
                                '[ workspace . package ] # shared\nversion = "0.42.0-dev" # next\n\n'
                                '[dependencies]\ngeom = { path = "geom", version = "0.42.0-dev" }\nserde = "1"\n\n'
                                '[dependencies.helper]\nversion = "0.41.0"\n',
                  "Cargo.lock": 'version = 4\n\n[[package]]\nname = "app"\nversion = "0.42.0-dev"\n'}
        cargo = {name: text.replace("0.42.0-dev", "0.42.0") for name, text in before.items()}

        def manifest(old, new):
            self.assertEqual(cargo["Cargo.toml"].count(old), 1, old)
            return {**cargo, "Cargo.toml": cargo["Cargo.toml"].replace(old, new)}

        invalid = f"must be a child of {built} that only sets version 0.42.0"
        # Each case lists the input, existing tag commit, parents, files of the tag commit, and expected target or error.
        # An empty existing tag commit means the tag lookup fails.
        cases = (("", None, (), {}, built), (built, None, (), {}, built), ("", built, (), {}, built),
                 ("", tagged, (), {}, "The tag v0.42.0 is on"), (built, tagged, (), {}, "The tag v0.42.0 is on"),
                 ("", "", (), {}, ""),
                 (tagged, None, (built,), cargo, tagged), (tagged, tagged, (built,), cargo, tagged),
                 (tagged, None, (built,), manifest('version = "0.42.0" # next', "\tversion  =\t'0.42.0'# release"), tagged),
                 (tagged, built, (built,), cargo, "The tag v0.42.0 is on"), (tagged, "", (built,), cargo, ""),
                 (tagged, None, ("c" * 40,), cargo, invalid), (tagged, None, (built, "c" * 40), cargo, invalid),
                 (tagged, None, (built,), {**cargo, "src/main.rs": ""}, invalid),
                 (tagged, None, (built,), manifest('serde = "1"', 'serde = "2"'), invalid),
                 (tagged, None, (built,), manifest('version = "0.41.0"', 'version = "0.42.0"'), invalid),
                 # The lock file still has the earlier version.
                 (tagged, None, (built,), {**cargo, "Cargo.lock": before["Cargo.lock"]}, invalid),
                 # Each of the two package versions is another one than the release's.
                 (tagged, None, (built,), manifest("version = '0.42.0'", "version = '0.42.0-dev'"), invalid),
                 (tagged, None, (built,), manifest('version = "0.42.0" # next', 'version = "0.43.0"'), invalid),
                 (tagged, None, None, {}, invalid),
                 ("release", None, (), {}, "is not a full commit SHA"), (tagged[:9], None, (), {}, "is not a full commit SHA"))
        for exists in (False, True):
            for tag_commit, tag, parents, files, target in cases:
                # Without parents (None) the answer has no commit, and the lookup of the commit fails.
                commit = {} if parents is None else {"sha": tag_commit, "parents": [{"sha": sha} for sha in parents],
                          "files": [{"filename": name, "status": "modified" if name in before else "added"}
                                    for name, text in files.items() if before.get(name) != text]}
                contents = {f"{name}?ref={sha}": text for sha, side in ((built, before), (tagged, files)) for name, text in side.items()}
                contents[f"?ref={tagged}"] = "\n".join(files)
                with self.subTest(exists=exists, tag_commit=tag_commit, tag=tag, parents=parents, files=files), \
                        tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp)
                    gh = work / "gh"
                    gh.write_text('#!/usr/bin/env python3\nimport json,subprocess,sys\nfrom pathlib import Path\n'
                                  'with Path("calls").open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n'
                                  f'exists, tag, commit = {exists!r}, {tag!r}, {json.dumps(commit)!r}\n'
                                  'url = next((a for a in sys.argv if a.startswith("repos/")), "")\n'
                                  'if sys.argv[1:3] == ["api", "graphql"]:\n'
                                  '    print("true" if exists else "none")\n'
                                  'elif "/git/matching-refs/" in url:\n'
                                  '    if tag == "": sys.exit(1)\n'
                                  '    print("refs/tags/v0.42.0-rc.1" + ("\\nrefs/tags/v0.42.0" if tag else ""))\n'
                                  'elif "/contents/" in url:\n'
                                  f'    print({contents!r}[url.split("/contents/")[1]], end="")\n'
                                  'elif "/commits/refs/tags/" in url:\n'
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

    def release_step(self, gh_script, **env):
        """Run the step in a bash like the one of the runner, and return its result and its calls of `gh`."""
        action = yaml.load(
            (Path(__file__).resolve().parents[1] / "actions/draft-release/action.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gh = root / "gh"
            gh.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\n'
                          'with Path("calls").open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n' + gh_script)
            gh.chmod(0o755)
            (root / "SHA256SUMS.txt").write_text("checksum  package.deb\n")
            result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], cwd=root, capture_output=True, text=True,
                                    env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "GH_REPO": "o/r", "TAG_PREFIX": "v",
                                         "VERSION": "0.42.0", "APP_TITLE": "Studio", "PRERELEASE": "false", "GITHUB_SHA": "a" * 40,
                                         "GITHUB_STEP_SUMMARY": str(root / "summary"), "RUNNER_TEMP": tmp, **env})
            return result, [json.loads(line) for line in (root / "calls").read_text().splitlines()]

    def test_a_failed_lookup_of_the_release_stops_the_step(self):
        for name, answer in (("network", 'print("error connecting to api.github.com", file=sys.stderr)\n    sys.exit(1)'),
                             ("error with a body", 'print(\'{"data":{"repository":null},"errors":[{}]}\')\n    sys.exit(1)'),
                             ("empty answer", "pass")):
            with self.subTest(name=name):
                result, calls = self.release_step(f'if sys.argv[1:3] == ["api", "graphql"]:\n    {answer}\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::Could not look up release v0.42.0", result.stdout)
                self.assertEqual([c[:2] for c in calls], [["api", "graphql"]], "nothing was changed")

    def test_the_answer_to_the_lookup_of_the_release(self):
        for answer, error, change in (({"release": None}, None, "create"), ({"release": {"isDraft": True}}, None, "edit"),
                                      ({"release": {"isDraft": False}}, "already published", None),
                                      ({"release": {"isDraft": "none"}}, "Could not look up release", None),
                                      ({"release": False}, "Could not look up release", None),
                                      ({}, "Could not look up release", None), (None, "Could not look up release", None)):
            with self.subTest(answer=answer):
                result, calls = self.release_step(
                    'import subprocess\nif sys.argv[1:3] == ["api", "graphql"]:\n'
                    '    sys.exit(subprocess.run(["jq", "-r", sys.argv[sys.argv.index("--jq") + 1]], text=True,\n'
                    f'                            input={json.dumps({"data": {"repository": answer}})!r}).returncode)\n')
                changes = [c[1] for c in calls if c[0] == "release"]
                if error:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(error, result.stdout)
                    self.assertEqual(changes, [], "nothing was changed")
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(change, changes)

    def test_a_failed_lookup_of_the_commit_of_the_tag_stops_the_step(self):
        result, calls = self.release_step(
            'if sys.argv[1:3] == ["api", "graphql"]: print("none")\n'
            'elif "/git/matching-refs/" in "".join(sys.argv): print("refs/tags/v0.42.0")\n'
            'elif "/commits/refs/tags/" in sys.argv[2]: sys.exit(1)\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("repos/o/r/commits/refs/tags/v0.42.0", calls[-1])
        self.assertFalse([c for c in calls if c[0] == "release"], "nothing was changed")

    def test_the_tag_of_a_published_release_is_only_compared_with_tag_commit(self):
        built, tagged, tag_commit = "a" * 40, "b" * 40, "c" * 40
        commit = json.dumps({"sha": tag_commit, "parents": [built], "files": [{"filename": "Cargo.toml", "status": "modified"}]})
        gh = ('url = "".join(a for a in sys.argv if a.startswith("repos/"))\n'
              'if sys.argv[1:3] == ["api", "graphql"]: print("false")\n'
              'elif "/git/matching-refs/" in url: print("refs/tags/v0.42.0")\n'
              f'elif "/commits/refs/tags/" in url: print({tagged!r})\n'
              f'elif "/commits/" in url: print({commit!r})\n'
              'elif "/contents/?ref=" in url: print("Cargo.toml")\n'
              f'elif "/contents/" in url: print("[package]\\nname = \\"app\\"\\nversion =\\"0.42.0" + ("-dev" if {built!r} in url else "") + "\\"")\n')
        # Without tag-commit, a later run adds assets to the release.
        result, calls = self.release_step(gh, ALLOW_PUBLISHED="true", RETAIN="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([c[:3] for c in calls if c[0] == "release"], [["release", "upload", "v0.42.0"]])
        result, calls = self.release_step(gh, ALLOW_PUBLISHED="true", RETAIN="true", TAG_COMMIT=tag_commit)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"::error::The tag v0.42.0 is on {tagged}, not on {tag_commit}", result.stdout)
        self.assertFalse([c for c in calls if c[0] == "release"], "nothing was changed")

    def test_the_lookup_of_the_tag_encodes_the_prefix(self):
        result, calls = self.release_step(
            'if sys.argv[1:3] == ["api", "graphql"]: print("none")\n'
            'elif "/git/matching-refs/" in "".join(sys.argv): print("refs/tags/linux/a#%{owner}0.42.0")\n'
            f'elif "/commits/refs/tags/" in sys.argv[2]: print({"b" * 40!r})\n',
            TAG_PREFIX="linux/a#%{owner}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::The tag linux/a#%{owner}0.42.0 is on", result.stdout)
        self.assertIn("repos/o/r/git/matching-refs/tags/linux/a%23%25%7Bowner}0.42.0", calls[1])
        self.assertIn("repos/o/r/commits/refs/tags/linux/a%23%25%7Bowner}0.42.0", calls[2])
        self.assertFalse([c for c in calls if c[0] == "release"], "nothing was changed")

    def test_long_notes_are_cut_between_line_items(self):
        action = yaml.load(
            (Path(__file__).resolve().parents[1] / "actions/draft-release/action.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        step = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        items = "".join(f"* Change {i} by @someone in https://github.com/o/r/pull/{i}\n" for i in range(3000))
        compare = "**Full Changelog**: https://github.com/o/r/compare/v1...v2"
        # Notes without a compare link get a link to the commits of the tag, also when a branch has the tag's name.
        commits = "**Full Changelog**: https://github.com/o/r/commits/refs/tags/a%232"
        for end, link in ((compare, compare), ("", commits)):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as tmp:
                body = f"## What's Changed\n{items}\n## New Contributors\n{items}\n{end}\n"
                root = Path(tmp)
                (root / "body").write_text(body)
                gh = root / "gh"
                gh.write_text('#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n'
                              'if sys.argv[1:3] == ["api", "graphql"]: print("none")\n'
                              'elif sys.argv[2].endswith("/releases/generate-notes"): print(Path("body").read_text(), end="")\n')
                gh.chmod(0o755)
                (root / "SHA256SUMS.txt").write_text("checksum  package.deb\n")
                subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True, capture_output=True,
                               env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", TAG_PREFIX="a#", VERSION="2",
                                        APP_TITLE="Studio", PRERELEASE="false", GITHUB_SHA="a" * 40, GH_REPO="o/r",
                                        GITHUB_SERVER_URL="https://github.com",
                                        GITHUB_STEP_SUMMARY=str(root / "summary"), RUNNER_TEMP=tmp))
                notes = (root / "release-notes.md").read_text()
                self.assertLessEqual(len(notes), 125000)
                lines = notes.splitlines()
                self.assertEqual(lines[-1], link)
                self.assertRegex(lines[-5], r"^\* Change \d+ by @someone in https://github.com/o/r/pull/\d+$")
                self.assertIn(lines[-5] + "\n", body)

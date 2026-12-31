"""publish-flatpak-oci.yml: pushes a staged Flatpak OCI layout only for a published release."""
from pathlib import Path
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import textwrap
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.load((ROOT / ".github/workflows/publish-flatpak-oci.yml").read_text(), Loader=yaml.BaseLoader)
LOCATE = next(s for s in WORKFLOW["jobs"]["locate"]["steps"] if s.get("id") == "find")
PUSH = next(s for s in WORKFLOW["jobs"]["push"]["steps"] if s.get("name") == "Push the layout the release signed")
BASH = shutil.which("bash")
SHA = "a" * 40
PARENT = "c" * 40
# A commit that sets the version 1.2.0, as GitHub's API gives its changes.
VERSION_PATCH = '@@ -1,3 +1,3 @@\n [workspace.package]\n-version = "1.2.0-dev"\n+version = "1.2.0"\n edition = "2024"'
VERSION_FILES = {"Cargo.toml": VERSION_PATCH, "Cargo.lock": VERSION_PATCH}
MANIFEST = '{"schemaVersion":2,"config":{}}'

# Answers the calls the locate step makes, after its --jq, from FAKE_* variables.
GH = """#!/usr/bin/env bash
echo "gh $*" >>"$FAKE_LOG"
case "$1 $2" in
  "release view") printf '%s' "$FAKE_RELEASE" ;;
  "api "*)
    url="$2"
    [[ "$url" == --paginate ]] && url="$3"
    case "$url" in
      */commits/refs/tags/"$TAG") [[ -n "${FAKE_TAG_FAIL:-}" ]] && exit 1; jq -r "$4" <<<"$FAKE_TAG_COMMIT" ;;
      # A branch with the tag's name is on another commit.
      */commits/"$TAG") jq -r "$4" <<<'{"sha":"dddddddddddddddddddddddddddddddddddddddd","parents":[],"files":[]}' ;;
      */workflows/*)
        if [[ -n "${FAKE_RUNS_FAIL_AT:-}" && "$url" == *"&head_sha=$FAKE_RUNS_FAIL_AT&"*status=* ]]; then
          exit 1
        elif [[ "$url" != *"&head_sha=${FAKE_BUILT_SHA:+$FAKE_BUILT_SHA&}"* ]]; then
          :
        elif [[ "$url" != *status=* ]]; then
          printf '%s\\n' ${FAKE_ACTIVE_RUN_IDS:-}
        elif [[ "$url" == *status=success* ]]; then
          # FAKE_SUCCESS_AFTER: how many lookups find no successful run yet (one still building).
          n="$(cat "$FAKE_LOG.successes" 2>/dev/null || echo 0)"
          echo $((n + 1)) >"$FAKE_LOG.successes"
          if [ "$n" -ge "${FAKE_SUCCESS_AFTER:-0}" ]; then printf '%s\n' $FAKE_RUN_IDS; fi
        else
          printf '%s\n' ${FAKE_ACTIVE_RUN_IDS:-}
        fi ;;
      */artifacts*) [[ -n "${FAKE_ARTIFACTS_FAIL:-}" ]] && exit 1; id="${url%/artifacts*}"; id="${id##*/}"; name="${url##*name=}"
        # FAKE_RUN_ARTIFACTS: "id=artifact-name" pairs; a staged run without one staged under every name.
        want=""
        for pair in ${FAKE_RUN_ARTIFACTS:-}; do [[ "${pair%%=*}" == "$id" ]] && want="${pair#*=}"; done
        if [[ " $FAKE_STAGED_RUNS " == *" $id "* ]] && [[ -z "$want" || "$want" == "$name" ]]; then echo 1; else echo 0; fi ;;
      */releases/latest) [[ -n "${FAKE_LATEST_FAIL:-}" ]] && exit 1; echo "${FAKE_LATEST-$TAG}" ;;
      */actions/runs/*) printf '%s' "$FAKE_RUN" ;;
    esac ;;
esac
"""
SKOPEO = """#!/usr/bin/env bash
echo "skopeo $*" >>"$FAKE_LOG"
if [[ "$1" == inspect ]]; then
  case "${@: -1}" in
    oci:*) printf '%s' "$FAKE_LAYOUT_MANIFEST" ;;
    docker://*) printf '%s' "${FAKE_REMOTE_MANIFEST-$FAKE_LAYOUT_MANIFEST}" ;;
  esac
fi
"""


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@unittest.skipUnless(BASH and shutil.which("jq"), "needs bash and jq")
class PublishFlatpakOciTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.work = self.dir / "work"
        self.work.mkdir()
        self.log = self.dir / "calls.log"
        self.log.touch()
        executable(self.dir / "bin/gh", GH)
        executable(self.dir / "bin/skopeo", SKOPEO)

    def tearDown(self):
        self.temp.cleanup()

    def run_step(self, step, **env):
        out = self.dir / "output"
        out.write_text("")
        full = dict(os.environ, PATH=f"{self.dir / 'bin'}{os.pathsep}{os.environ['PATH']}", FAKE_LOG=str(self.log),
                    GITHUB_OUTPUT=str(out), GITHUB_STEP_SUMMARY=str(self.dir / "summary"), GH_REPO="storytold/democraft",
                    **env)
        result = subprocess.run([BASH, "-e", "-c", step["run"]], cwd=self.work, env=full, capture_output=True, text=True)
        outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
        return result, outputs

    def locate(self, tag="v1.2.0", draft=False, prerelease=False, run=None, run_id="", runs="42", staged_runs="42",
               files=VERSION_FILES, parents=(PARENT,), built=SHA, **fake):
        run = run or {"sha": built, "branch": "release", "conclusion": "success", "path": ".github/workflows/release.yml"}
        commit = {"sha": SHA, "parents": [{"sha": sha} for sha in parents],
                  "files": [{"filename": name, "patch": patch} for name, patch in files.items()]}
        return self.run_step(LOCATE, TAG=tag, RUN_ID=run_id, RELEASE_WORKFLOW="release.yml",
                             FAKE_TAG_COMMIT=json.dumps(commit), FAKE_BUILT_SHA=built,
                             FAKE_RUN_IDS=runs, FAKE_STAGED_RUNS=staged_runs, FAKE_RUN=json.dumps(run),
                             FAKE_RELEASE=json.dumps({"isDraft": draft, "isPrerelease": prerelease}),
                             PRODUCER_POLL_SECONDS="0", **fake)

    def test_a_draft_is_refused(self):
        result, outputs = self.locate(draft=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("still a draft", result.stdout)
        self.assertNotIn("run-id", outputs)

    def test_a_published_stable_release_finds_its_release_branch_run(self):
        result, outputs = self.locate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs, {"run-id": "42", "artifact": "staged-flatpak-oci-1.2.0", "version": "1.2.0",
                                   "stable": "true", "skip": "false"})
        self.assertIn(f"head_sha={SHA}", self.log.read_text())
        self.assertIn("api --paginate", self.log.read_text())

    def test_a_tag_commit_that_only_sets_the_version_uses_the_run_at_its_parent(self):
        for run_id in ("", "42"):
            with self.subTest(run_id=run_id):
                result, outputs = self.locate(built=PARENT, run_id=run_id)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(outputs["run-id"], "42")

    def test_both_version_lines_can_have_other_spaces_and_comments(self):
        patch = VERSION_PATCH.replace('-version = "1.2.0-dev"', '-  version="1.2.0-dev"  # next')
        patch = patch.replace('+version = "1.2.0"', '+\tversion  =\t"1.2.0"# release')
        result, outputs = self.locate(built=PARENT, files={**VERSION_FILES, "Cargo.toml": patch})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["run-id"], "42")

    def test_the_draft_and_flatpak_checks_use_the_same_version_filter(self):
        action = yaml.load((ROOT / "actions/draft-release/action.yml").read_text(), Loader=yaml.BaseLoader)
        draft = next(s for s in action["runs"]["steps"] if s["name"] == "Create or update draft release")
        definitions = []
        for step in (draft, LOCATE):
            match = re.search(r"^ +def sets_version\(\$version\):.*?== \[\$version\]\)\);$", step["run"], re.MULTILINE | re.DOTALL)
            self.assertIsNotNone(match)
            definitions.append(textwrap.dedent(match[0]))
        self.assertEqual(*definitions)

    def test_the_newest_run_of_both_commits_is_used(self):
        # FAKE_BUILT_SHA="" stands for runs at both commits: 41 and 43 are listed for each.
        result, outputs = self.locate(built="", runs="41 43", staged_runs="41 43",
                                      run={"sha": PARENT, "branch": "release", "conclusion": "success", "path": ".github/workflows/release.yml"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["run-id"], "43")

    def test_a_failed_lookup_of_the_commit_of_the_tag_stops_the_step(self):
        for run_id in ("", "42"):
            with self.subTest(run_id=run_id):
                result, outputs = self.locate(run_id=run_id, FAKE_TAG_FAIL="1")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("run-id", outputs)

    def test_a_failed_list_of_the_runs_at_one_commit_stops_the_step(self):
        for commit in (SHA, PARENT):
            with self.subTest(commit=commit):
                result, outputs = self.locate(built="", FAKE_RUNS_FAIL_AT=commit)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("run-id", outputs)

    def test_a_release_run_still_building_the_parent_is_waited_for(self):
        result, outputs = self.locate(built=PARENT, FAKE_SUCCESS_AFTER="1", FAKE_ACTIVE_RUN_IDS="42")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["run-id"], "42")
        self.assertIn("Waiting for the active release.yml run", result.stdout)

    def test_a_run_at_the_parent_of_any_other_tag_commit_is_refused(self):
        dependency = VERSION_PATCH + '\n-serde = "1"\n+serde = "2"'
        for kwargs in ({"files": {**VERSION_FILES, "src/main.rs": VERSION_PATCH}}, {"files": {}},
                       {"files": {**VERSION_FILES, "Cargo.toml": dependency}}, {"files": {**VERSION_FILES, "Cargo.lock": None}},
                       {"files": {"Cargo.lock": VERSION_PATCH}},
                       {"files": {**VERSION_FILES, "Cargo.toml": VERSION_PATCH.replace('+version = "1.2.0"\n', "")}},
                       {"files": {"Cargo.toml": VERSION_PATCH.replace('"1.2.0"', '"1.3.0"')}},
                       {"files": {"Cargo.toml": VERSION_PATCH.replace('"1.2.0"', '"1x2x0"')}},
                       {"parents": (PARENT, "d" * 40)}):
            for run_id in ("", "42"):
                with self.subTest(run_id=run_id, **kwargs):
                    result, outputs = self.locate(built=PARENT, run_id=run_id, **kwargs)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"on the release branch at {SHA}", result.stdout)
                    self.assertNotIn("run-id", outputs)

    def test_a_build_of_another_version_at_the_same_commit_is_passed_over(self):
        result, outputs = self.locate(runs="50 42", staged_runs="50 42",
                                      FAKE_RUN_ARTIFACTS="50=staged-flatpak-oci-1.2.1-rc.1-x86_64 42=staged-flatpak-oci-1.2.0-x86_64")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["run-id"], "42")

    def test_a_layout_staged_before_artifacts_were_named_by_version_is_still_found(self):
        result, outputs = self.locate(FAKE_RUN_ARTIFACTS="42=staged-flatpak-oci-x86_64")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["artifact"], "staged-flatpak-oci")

    def test_a_release_run_still_building_the_commit_is_waited_for(self):
        result, outputs = self.locate(FAKE_SUCCESS_AFTER="1", FAKE_ACTIVE_RUN_IDS="42")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["run-id"], "42")
        self.assertIn("Waiting for the active release.yml run", result.stdout)

    def test_a_failed_latest_release_lookup_fails_instead_of_skipping_stable(self):
        result, outputs = self.locate(FAKE_LATEST_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not look up the latest release", result.stdout)
        self.assertNotIn("stable", outputs)

    def test_a_retry_of_an_older_release_leaves_stable_alone(self):
        result, outputs = self.locate(FAKE_LATEST="v1.3.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["stable"], "false")

    def test_a_newer_run_that_staged_nothing_is_passed_over(self):
        result, outputs = self.locate(runs="50 42", staged_runs="42")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["run-id"], "42")

    def test_no_run_with_staged_layouts_or_a_given_run_without_them_is_refused(self):
        for kwargs in ({"runs": "50", "staged_runs": ""}, {"run_id": "50", "staged_runs": "42"}):
            with self.subTest(**kwargs):
                result, outputs = self.locate(**kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("staged", result.stdout)
                self.assertNotIn("run-id", outputs)

    def test_a_failed_artifact_lookup_is_an_error_not_a_staged_run(self):
        for kwargs in ({}, {"run_id": "42"}):
            with self.subTest(**kwargs):
                os.environ["FAKE_ARTIFACTS_FAIL"] = "1"
                try:
                    result, outputs = self.locate(**kwargs)
                finally:
                    del os.environ["FAKE_ARTIFACTS_FAIL"]
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not list the artifacts", result.stdout)
                self.assertNotIn("run-id", outputs)

    def test_a_prerelease_does_not_count_as_stable(self):
        for tag, prerelease in (("v1.2.0-rc.1", True), ("v1.2.0-rc.1", False), ("v1.2.0", True)):
            with self.subTest(tag=tag, prerelease=prerelease):
                result, outputs = self.locate(tag=tag, prerelease=prerelease)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(outputs["stable"], "false")

    def test_a_nightly_is_skipped_without_looking_it_up(self):
        result, outputs = self.locate(tag="v1.2.0-nightly.20261210.1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs, {"skip": "true"})
        self.assertEqual(self.log.read_text(), "")

    def test_a_run_from_another_commit_branch_or_workflow_is_refused(self):
        good = {"sha": SHA, "branch": "release", "conclusion": "success", "path": ".github/workflows/release.yml"}
        for key, value in (("sha", "b" * 40), ("branch", "main"), ("conclusion", "failure"),
                           ("path", ".github/workflows/ci.yml")):
            with self.subTest(key=key):
                result, outputs = self.locate(run=dict(good, **{key: value}), run_id="7", staged_runs="7")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("run-id", outputs)

    def stage(self, version="1.2.0", signed=MANIFEST):
        base = f"democraft-{version}-linux-x86_64"
        layout = self.dir / "layout" / f"{base}-oci"
        layout.mkdir(parents=True)
        (layout / "index.json").write_text("{}")
        (self.work / "staged").mkdir()
        with tarfile.open(self.work / "staged" / f"{base}.oci-layout.tar", "w") as tar:
            tar.add(layout, arcname=f"{base}-oci")
        (self.work / "signed").mkdir()
        (self.work / "signed" / f"{base}.oci-manifest.json").write_text(signed)

    def push(self, version="1.2.0", stable="true", hub_user="", hub_token="", **env):
        return self.run_step(PUSH, RELEASE_VERSION=version, STABLE=stable, ARCH="x86_64",
                             REGISTRY="ghcr.io/storytold/DemoCraft", GITHUB_TOKEN="token", GITHUB_ACTOR="bot",
                             DOCKERHUB_USERNAME=hub_user, DOCKERHUB_TOKEN=hub_token,
                             FAKE_LAYOUT_MANIFEST=MANIFEST, **env)[0]

    def pushed(self):
        return [line.split()[-1] for line in self.log.read_text().splitlines() if line.startswith("skopeo copy")]

    def test_a_stable_release_pushes_its_version_then_moves_stable_keeping_the_digest(self):
        self.stage()
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pushed(), ["docker://ghcr.io/storytold/democraft:1.2.0-x86_64",
                                         "docker://ghcr.io/storytold/democraft:stable-x86_64"])
        self.assertIn("--preserve-digests", self.log.read_text())

    def test_a_prerelease_leaves_stable_alone(self):
        self.stage(version="1.2.0-rc.1")
        result = self.push(version="1.2.0-rc.1", stable="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pushed(), ["docker://ghcr.io/storytold/democraft:1.2.0-rc.1-x86_64"])

    def test_docker_hub_gets_the_same_tags_when_configured(self):
        self.stage()
        result = self.push(hub_user="user", hub_token="hub")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pushed()[2:], ["docker://docker.io/storytold/democraft:1.2.0-x86_64",
                                             "docker://docker.io/storytold/democraft:stable-x86_64"])

    def test_a_layout_that_is_not_the_signed_image_is_never_pushed(self):
        self.stage(signed='{"schemaVersion":2,"config":{"other":1}}')
        result = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not the image the release signed", result.stdout)
        self.assertEqual(self.pushed(), [])

    def test_a_registry_that_changed_the_digest_stops_before_stable_moves(self):
        self.stage()
        result = self.push(FAKE_REMOTE_MANIFEST='{"rewritten":true}')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.pushed(), ["docker://ghcr.io/storytold/democraft:1.2.0-x86_64"])

    def test_a_missing_staged_layout_fails_before_pushing(self):
        (self.work / "staged").mkdir()
        result = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected one staged layout", result.stdout)
        self.assertEqual(self.pushed(), [])


if __name__ == "__main__":
    unittest.main()

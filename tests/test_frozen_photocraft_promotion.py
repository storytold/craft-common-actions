"""Frozen PhotoCraft promotion may use only the existing stable Flatpak job."""
from pathlib import Path
import json
import re
import os
import subprocess
import unittest

import yaml


class FrozenPhotoCraftPromotion(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
        self.workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.jobs = self.workflow["jobs"]

    def test_promotion_cannot_start_builds_or_publish_a_github_release(self):
        inputs = self.workflow[True]["workflow_call"]["inputs"]
        self.assertEqual(inputs["photocraft-024-draft-id"]["default"], "")
        self.assertIs(inputs["photocraft-024-publish"]["default"], False)
        for name, job in self.jobs.items():
            if name not in ("git-sources", "version", "flatpak"):
                with self.subTest(job=name):
                    self.assertIn("inputs.photocraft-024-draft-id == ''", job["if"])

    def test_promotion_uses_existing_environment_and_only_one_matrix_leg(self):
        job = self.jobs["flatpak"]
        self.assertEqual(job["needs"], ["version", "linux"])
        self.assertIn("needs.version.result == 'success'", job["if"])
        self.assertIn("!contains(needs.*.result, 'failure')", job["if"])
        matrix = job["strategy"]["matrix"]
        branch = re.fullmatch(
            r"\$\{\{ fromJSON\(inputs\.photocraft-024-draft-id (==|!=) '' "
            r"&& '([^']+)' \|\| '([^']+)'\) \}\}", matrix)
        self.assertIsNotNone(branch)
        operator, yes, no = branch.groups()
        for draft_id, expected in (("", ["x86_64", "aarch64"]), ("470496413", ["x86_64"])):
            with self.subTest(draft_id=draft_id):
                selected = (not draft_id) if operator == "==" else bool(draft_id)
                legs = json.loads(yes if selected else no)["include"]
                self.assertEqual([leg["arch"] for leg in legs], expected)
        steps = job["steps"]
        guard = next(i for i, step in enumerate(steps) if step.get("run") == "python3 packaging/linux/promote-024-oci.py")
        self.assertEqual(job["permissions"], {"contents": "read", "packages": "write"})
        relay = next(step for step in steps if step.get("name") == "Load frozen OCI inputs staged in this run")
        self.assertLess(steps.index(relay), guard)
        self.assertEqual(relay["if"], "inputs.photocraft-024-draft-id != ''")
        self.assertEqual(relay["with"], {"name": "photocraft-024-frozen-oci-input", "path": "frozen-oci"})
        self.assertEqual(steps[guard]["if"], "inputs.photocraft-024-draft-id != ''")
        self.assertEqual(steps[guard]["env"]["PUBLISH"], "${{ !inputs.dry-run && inputs.photocraft-024-publish }}")
        for step in steps[guard+1:]:
            self.assertIn("inputs.photocraft-024-draft-id == ''", step["if"])

    def test_guard_rejects_other_callers_before_any_environment_job(self):
        version = self.jobs["version"]["steps"]
        step = next(s for s in version if s.get("name", "").startswith("Validate frozen PhotoCraft"))
        self.assertLess(version.index(step), next(i for i,s in enumerate(version) if s.get("id") == "v"))
        env = dict(PATH=os.environ["PATH"], DRAFT_ID="123",
                   REQUEST_REPOSITORY="storytold/photocraft", REQUEST_REF="refs/heads/release",
                   REQUEST_EVENT="workflow_dispatch", REQUEST_ACTOR="FredApps",
                   REQUEST_TRIGGER="FredApps",
                   REQUEST_WORKFLOW="storytold/photocraft/.github/workflows/release.yml@refs/heads/release")
        cases = ({}, {"DRAFT_ID":""}, {"DRAFT_ID":"../1"}, {"REQUEST_REF":"refs/heads/Release"},
                 {"REQUEST_REF":"refs/heads/nightly-signer"}, {"REQUEST_EVENT":"push"},
                 {"REQUEST_REPOSITORY":"fork/photocraft"}, {"REQUEST_WORKFLOW":"another-workflow"},
                 {"REQUEST_ACTOR":"other"}, {"REQUEST_TRIGGER":"other"})
        bash = os.environ.get("TEST_BASH", "bash")
        for overrides in cases:
            with self.subTest(overrides=overrides):
                result = subprocess.run([bash,"--noprofile","--norc","-c",step["run"]],
                                        env={**os.environ, **env, **overrides}, capture_output=True)
                self.assertEqual(result.returncode == 0, not overrides, result.stderr)

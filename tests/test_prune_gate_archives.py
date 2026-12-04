"""actions/prune-gate-archives: delete matching non-expired gate artifacts for a run."""

from pathlib import Path
import contextlib
import importlib.util
import io
import tempfile
import unittest
import unittest.mock
import urllib.error

import yaml

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "prune_gate_archives", ROOT / "actions/prune-gate-archives/prune.py"
)
prune = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(prune)


def artifact(id_, name, size=1024, expired=False):
    return {
        "id": id_,
        "name": name,
        "size_in_bytes": size,
        "expired": expired,
    }


class FakeApi:
    def __init__(self, pages, delete_404=()):
        self.pages = list(pages)
        self.delete_404 = set(delete_404)
        self.deleted = []
        self.listed_runs = []

    def list_artifacts(self, run_id):
        self.listed_runs.append(run_id)
        items = []
        for page in self.pages:
            items.extend(page)
        return items

    def delete_artifact(self, artifact_id):
        if artifact_id in self.delete_404:
            return False
        self.deleted.append(artifact_id)
        return True


class SelectArtifactsTests(unittest.TestCase):
    def test_filters_by_prefix_and_skips_expired(self):
        items = [
            artifact(1, "gate-archive-ubuntu-24.04", size=5000),
            artifact(2, "gate-shard-ubuntu-24.04-1", size=1200),
            artifact(3, "gate-build-windows-latest", size=800),
            artifact(4, "coverage-report", size=9000),
            artifact(5, "gate-archive-macos-15", size=4000, expired=True),
        ]
        selected = prune.select_artifacts(items, prune.DEFAULT_PREFIXES)
        self.assertEqual([a["id"] for a in selected], [1, 2, 3])

    def test_empty_prefixes_selects_nothing(self):
        items = [artifact(1, "gate-archive-ubuntu-24.04")]
        self.assertEqual(prune.select_artifacts(items, ()), [])
        self.assertEqual(prune.parse_prefixes(" , , "), ())


class PruneRunArtifactsTests(unittest.TestCase):
    def test_deletes_matching_and_counts_bytes(self):
        api = FakeApi([[
            artifact(10, "gate-archive-linux", size=2_000_000),
            artifact(11, "gate-shard-linux-1", size=500),
            artifact(12, "other-artifact", size=999_999),
            artifact(13, "gate-build-linux", size=100, expired=True),
            artifact(14, "gate-archive-gone", size=300),
        ]], delete_404={14})

        with contextlib.redirect_stdout(io.StringIO()) as out:
            count, freed = prune.prune_run_artifacts(api, "12345", prune.DEFAULT_PREFIXES, dry_run=False)

        self.assertEqual(api.deleted, [10, 11])
        self.assertEqual(count, 2)
        self.assertEqual(freed, 2_000_500)
        self.assertIn("deleted gate-archive-linux", out.getvalue())
        self.assertIn("already gone gate-archive-gone", out.getvalue())

    def test_dry_run_deletes_nothing(self):
        api = FakeApi([[
            artifact(1, "gate-archive-linux", size=4096),
            artifact(2, "gate-build-linux", size=1024),
        ]])

        with contextlib.redirect_stdout(io.StringIO()) as out:
            count, freed = prune.prune_run_artifacts(api, "99", prune.DEFAULT_PREFIXES, dry_run=True)

        self.assertEqual(api.deleted, [])
        self.assertEqual(count, 0)
        self.assertEqual(freed, 0)
        self.assertIn("would delete gate-archive-linux", out.getvalue())
        self.assertIn("dry-run: 2 artifact(s) would be deleted", out.getvalue())


class ApiPaginationTests(unittest.TestCase):
    def test_list_artifacts_paginates_until_short_page(self):
        page1 = [artifact(i, f"gate-shard-linux-{i}") for i in range(100)]
        page2 = [artifact(100, "gate-archive-linux"), artifact(101, "gate-build-linux")]
        calls = []

        def fake_request(method, path):
            calls.append((method, path))
            if path.endswith("page=1"):
                return {"total_count": 102, "artifacts": page1}
            if path.endswith("page=2"):
                return {"total_count": 102, "artifacts": page2}
            raise AssertionError(f"unexpected page request: {path}")

        api = prune.Api("storytold/photocraft", "tok")
        with unittest.mock.patch.object(api, "request", side_effect=fake_request):
            items = api.list_artifacts("777")

        self.assertEqual(len(items), 102)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ("GET", "/repos/storytold/photocraft/actions/runs/777/artifacts?per_page=100&page=1"))
        self.assertEqual(calls[1], ("GET", "/repos/storytold/photocraft/actions/runs/777/artifacts?per_page=100&page=2"))


class MainTests(unittest.TestCase):
    def test_invalid_dry_run_exits_before_artifact_operations(self):
        for value in (None, "", "treu", "0", "yes", "FALSE", " false "):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                out_file = Path(tmp) / "github_output"
                env = {
                    "GH_TOKEN": "dummy-token",
                    "PRUNE_REPO": "example/repo",
                    "PRUNE_RUN_ID": "42",
                    "GITHUB_OUTPUT": str(out_file),
                }
                if value is not None:
                    env["PRUNE_DRY_RUN"] = value
                with unittest.mock.patch.dict(prune.os.environ, env, clear=True), \
                     unittest.mock.patch.object(prune, "Api") as api, \
                     contextlib.redirect_stdout(io.StringIO()) as stdout:
                    rc = prune.main()

                self.assertEqual(rc, 1)
                api.assert_not_called()
                self.assertIn("dry-run must be 'true' or 'false'", stdout.getvalue())
                self.assertEqual(out_file.read_text(encoding="utf-8"), "deleted-count=0\nfreed-bytes=0\n")

    def test_main_dry_run_lists_without_deleting(self):
        env = {
            "GH_TOKEN": "dummy-token",
            "PRUNE_REPO": "example/repo",
            "PRUNE_RUN_ID": "42",
            "PRUNE_DRY_RUN": "true",
        }
        with unittest.mock.patch.dict(prune.os.environ, env, clear=True), \
             unittest.mock.patch.object(prune, "Api") as api, \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            api.return_value.list_artifacts.return_value = [artifact(1, "gate-archive-linux")]
            rc = prune.main()

        self.assertEqual(rc, 0)
        api.return_value.list_artifacts.assert_called_once_with("42")
        api.return_value.delete_artifact.assert_not_called()
        self.assertIn("would delete gate-archive-linux", stdout.getvalue())

    def test_403_and_401_exit_zero_with_notice(self):
        for code in (403, 401):
            with self.subTest(code=code):
                with tempfile.TemporaryDirectory() as tmp:
                    out_file = Path(tmp) / "github_output"
                    env = {
                        "GH_TOKEN": "tok",
                        "PRUNE_REPO": "storytold/photocraft",
                        "PRUNE_RUN_ID": "42",
                        "PRUNE_PREFIXES": "gate-archive-",
                        "PRUNE_DRY_RUN": "false",
                        "GITHUB_OUTPUT": str(out_file),
                    }
                    err = urllib.error.HTTPError("https://api.github.com", code, "Forbidden", None, None)
                    try:
                        with unittest.mock.patch.dict(prune.os.environ, env, clear=False), \
                             unittest.mock.patch.object(prune.Api, "list_artifacts", side_effect=err), \
                             contextlib.redirect_stdout(io.StringIO()) as stdout:
                            rc = prune.main()
                    finally:
                        err.close()

                    self.assertEqual(rc, 0)
                    self.assertIn(f"::notice::prune-gate-archives: skipping artifact cleanup (HTTP {code}", stdout.getvalue())
                    self.assertEqual(out_file.read_text(encoding="utf-8"), "deleted-count=0\nfreed-bytes=0\n")

    def test_main_writes_outputs_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "github_output"
            env = {
                "GH_TOKEN": "tok",
                "PRUNE_REPO": "storytold/photocraft",
                "PRUNE_RUN_ID": "42",
                "PRUNE_PREFIXES": "gate-archive-,gate-build-",
                "PRUNE_DRY_RUN": "false",
                "GITHUB_OUTPUT": str(out_file),
            }
            artifacts = [
                artifact(1, "gate-archive-ubuntu", size=1500),
                artifact(2, "gate-build-ubuntu", size=500),
                artifact(3, "gate-shard-ubuntu-1", size=900),
            ]
            with unittest.mock.patch.dict(prune.os.environ, env, clear=False), \
                 unittest.mock.patch.object(prune.Api, "list_artifacts", return_value=artifacts), \
                 unittest.mock.patch.object(prune.Api, "delete_artifact", return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = prune.main()

            self.assertEqual(rc, 0)
            self.assertEqual(out_file.read_text(encoding="utf-8"), "deleted-count=2\nfreed-bytes=2000\n")

    def test_preserves_partial_totals_when_later_delete_fails(self):
        for code, expected_rc in ((403, 0), (500, 1)):
            with self.subTest(code=code):
                with tempfile.TemporaryDirectory() as tmp:
                    out_file = Path(tmp) / "github_output"
                    env = {
                        "GH_TOKEN": "tok",
                        "PRUNE_REPO": "storytold/photocraft",
                        "PRUNE_RUN_ID": "42",
                        "PRUNE_PREFIXES": "gate-archive-,gate-build-",
                        "PRUNE_DRY_RUN": "false",
                        "GITHUB_OUTPUT": str(out_file),
                    }
                    artifacts = [
                        artifact(1, "gate-archive-ubuntu", size=1500),
                        artifact(2, "gate-build-ubuntu", size=500),
                    ]
                    err = urllib.error.HTTPError("https://api.github.com", code, "Error", None, None)
                    try:
                        with unittest.mock.patch.dict(prune.os.environ, env, clear=False), \
                             unittest.mock.patch.object(prune.Api, "list_artifacts", return_value=artifacts), \
                             unittest.mock.patch.object(prune.Api, "delete_artifact", side_effect=[True, err]), \
                             contextlib.redirect_stdout(io.StringIO()):
                            rc = prune.main()
                    finally:
                        err.close()

                    self.assertEqual(rc, expected_rc)
                    self.assertEqual(out_file.read_text(encoding="utf-8"), "deleted-count=1\nfreed-bytes=1500\n")


class DefinitionTests(unittest.TestCase):
    def test_action_definition_hardening_and_contract(self):
        action = yaml.load((ROOT / "actions/prune-gate-archives/action.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        inputs = action["inputs"]
        self.assertEqual(inputs["run-id"]["default"], "${{ github.event.workflow_run.id || github.run_id }}")
        self.assertEqual(inputs["repository"]["default"], "${{ github.repository }}")
        self.assertEqual(inputs["prefixes"]["default"], "gate-archive-,gate-shard-,gate-build-")
        self.assertEqual(inputs["github-token"]["default"], "${{ github.token }}")
        self.assertEqual(inputs["dry-run"]["default"], "false")

        outputs = action["outputs"]
        self.assertEqual(outputs["deleted-count"]["value"], "${{ steps.prune.outputs.deleted-count }}")
        self.assertEqual(outputs["freed-bytes"]["value"], "${{ steps.prune.outputs.freed-bytes }}")

        step = action["runs"]["steps"][0]
        self.assertNotIn("${{", step["run"])
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ inputs.github-token }}")
        self.assertEqual(step["env"]["PRUNE_REPO"], "${{ inputs.repository }}")
        self.assertEqual(step["env"]["PRUNE_RUN_ID"], "${{ inputs.run-id }}")
        self.assertEqual(step["env"]["PRUNE_PREFIXES"], "${{ inputs.prefixes }}")
        self.assertEqual(step["env"]["PRUNE_DRY_RUN"], "${{ inputs.dry-run }}")


if __name__ == "__main__":
    unittest.main()

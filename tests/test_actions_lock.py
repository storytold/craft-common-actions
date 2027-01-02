"""Verify the actions.lock resolution helper used by pin-check tests."""
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from actions_lock import resolve_pinned_commit, resolve_pinned_ref


class ActionsLockHelperTests(unittest.TestCase):
    def test_accepts_inline_commit_sha_and_locked_tags(self):
        sha = '3d3c42e5aac5ba805825da76410c181273ba90b1'
        self.assertEqual(resolve_pinned_commit(f'actions/checkout@{sha}'), sha)
        self.assertEqual(
            resolve_pinned_commit('actions/checkout@v7.0.1', workflow='.github/workflows/ast-grep.yml'),
            sha,
        )
        self.assertEqual(
            resolve_pinned_ref('actions/cache/restore@v6.1.0', workflow='.github/workflows/nix.yml'),
            'actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9',
        )
        self.assertEqual(
            resolve_pinned_ref('Actions/cache@v6.1.0', workflow='.github/workflows/nix.yml'),
            'Actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9',
        )

    def test_composite_steps_cannot_borrow_a_workflow_pin(self):
        # The same action can be locked in a workflow and unprotected in a composite.
        action = 'actions/checkout@v7.0.1'
        sha = resolve_pinned_commit(action, workflow='.github/workflows/ast-grep.yml')
        self.assertIsNotNone(sha)
        self.assertIsNone(resolve_pinned_commit(action, workflow=None))
        self.assertIsNone(resolve_pinned_ref(action, workflow='actions/example/action.yml'))
        self.assertEqual(resolve_pinned_commit(f'actions/checkout@{sha}', workflow=None), sha)

    def test_rejects_unpinned_branch_floating_or_unlisted_refs(self):
        for bad in (
            'actions/checkout@main',
            'actions/checkout@v7',
            'actions/checkout@v999.0.0',
            'actions/checkout',
            'not-an-action@v1.0.0',
        ):
            with self.subTest(uses=bad):
                self.assertIsNone(resolve_pinned_commit(bad))
        self.assertIsNone(
            resolve_pinned_commit(
                'determinatesystems/nix-installer-action@v23',
                workflow='.github/workflows/ast-grep.yml',
            )
        )


ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / '.github/workflows/lockfile.yml'
GH_ACTIONS_LOCK_RELEASE = re.compile(
    r'^https://github\.com/github/gh-actions-lock/releases/download/(v[0-9.]+)/linux-amd64$'
)


def _verifier():
    return yaml.load(VERIFIER.read_text(), Loader=yaml.BaseLoader)


class ReusableLockfileVerifierTests(unittest.TestCase):
    """App repositories call lockfile.yml to verify their own lockfile."""

    def test_callable_from_app_repositories_and_still_checks_this_repository(self):
        triggers = _verifier()['on']
        self.assertIn('workflow_call', triggers)
        self.assertIn('pull_request', triggers)
        self.assertIn('push', triggers)
        # The documented caller snippet passes nothing, so the call must not require anything.
        call = triggers['workflow_call'] or {}
        self.assertFalse(call.get('secrets'))
        for name, spec in (call.get('inputs') or {}).items():
            with self.subTest(input=name):
                self.assertNotEqual(spec.get('required'), 'true')

    def test_is_read_only_and_verifies_the_callers_checkout(self):
        workflow = _verifier()
        self.assertEqual(workflow['permissions'], {'contents': 'read'})
        for name, job in workflow['jobs'].items():
            with self.subTest(job=name):
                self.assertIn(job.get('permissions', {'contents': 'read'}), ({'contents': 'read'}, {}))
                steps = job['steps']
                checkout = next(s for s in steps if s.get('uses', '').startswith('actions/checkout@'))
                # No repository or ref: a called workflow then checks out the caller's commit.
                self.assertNotIn('repository', checkout.get('with', {}))
                self.assertNotIn('ref', checkout.get('with', {}))
                self.assertEqual(checkout['with'].get('persist-credentials'), 'false')
                runs = '\n'.join(s.get('run', '') for s in steps)
                self.assertIn('--verify', runs)
                for writing in ('--relock', '--accept-moved', '--migrate-local-actions', 'git push'):
                    self.assertNotIn(writing, runs)

    def test_unlocked_shared_step_checks_quoted_keys_and_nested_actions(self):
        steps = _verifier()['jobs']['lockfile']['steps']
        run = next(step['run'] for step in steps if step.get('name') == 'Verify the lockfile')
        # Exercise the same parser as CI on an app with only an unlocked workflow.
        # No downloader, network or third-party code is needed.
        parser = run.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / '.github/workflows'
            folder.mkdir(parents=True)
            (folder / 'actions.lock').write_text('dependencies: {}\nworkflows: {}\n')
            wf = folder / 'ci.yaml'
            shared = 'storytold/craft-common-actions/actions/cache-prune@main'
            yaml_text = f"""jobs:
  test:
    steps:
      - 'uses': "{shared}"
      - uses: ./local
"""
            wf.write_text(yaml_text)
            local = Path(tmp) / 'local'
            local.mkdir()
            spec = local / 'action.yml'

            def verify():
                return subprocess.run([sys.executable, '-c', parser, 'unused'], cwd=tmp,
                                      capture_output=True, text=True)

            sha = 'a' * 40
            spec.write_text(f'runs:\n  using: composite\n  steps:\n    - uses: actions/checkout@{sha}\n')
            result = verify()
            self.assertEqual(result.returncode, 0, result.stderr)
            spec.write_text(f'runs:\n  using: composite\n  steps:\n    - "uses": actions/checkout@v7 # @{sha}\n')
            self.assertIn('inline commit SHAs', verify().stderr)
            wf.write_text(yaml_text.replace('@main', '@' + sha))
            self.assertIn('craft-common-actions at main', verify().stderr)
            wf.write_text(yaml_text + '  other:\n    uses: vendor/repo/.github/workflows/ci.yml@v1\n')
            self.assertIn('external workflow calls', verify().stderr)
            wf.write_text(f'jobs:\n  test:\n    steps:\n      - parallel:\n'
                          f'          - uses: {shared}\n          - uses: actions/checkout@{sha}\n')
            self.assertEqual(verify().returncode, 0)
            wf.write_text(wf.read_text().replace(sha, 'v7'))
            self.assertIn('inline commit SHAs', verify().stderr)

    def test_workflow_with_a_transitive_shared_step_stays_unlocked(self):
        steps = _verifier()['jobs']['lockfile']['steps']
        run = next(step['run'] for step in steps if step.get('name') == 'Verify the lockfile')
        parser = run.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / '.github/workflows'
            folder.mkdir(parents=True)
            lock = folder / 'actions.lock'
            lock.write_text('dependencies: {}\nworkflows: {}\n')
            wf = folder / 'ci.yml'
            sha = 'a' * 40
            main = 'storytold/craft-common-actions/actions/install-nfpm@main'
            yaml_text = (f'jobs:\n  test:\n    steps:\n'
                         f'      - uses: actions/checkout@{sha}\n'
                         f'      - uses: ./outer\n')
            wf.write_text(yaml_text)
            outer, inner = root / 'outer', root / 'inner'
            outer.mkdir()
            inner.mkdir()
            (outer / 'action.yml').write_text('runs:\n  using: composite\n  steps:\n    - uses: $/inner\n')
            spec = inner / 'action.yaml'
            inner_text = (f'runs:\n  using: composite\n  steps:\n'
                          f'    - uses: {main}\n'
                          f'    - uses: vendor/action@{sha}\n')
            spec.write_text(inner_text)

            def verify():
                return subprocess.run([sys.executable, '-c', parser, 'unused'], cwd=root,
                                      capture_output=True, text=True)

            # No direct live shared step in the workflow. The local composites reach one.
            result = verify()
            self.assertEqual(result.returncode, 0, result.stderr)
            # An onboarded workflow would pin its live shared step.
            lock.write_text('dependencies: {}\nworkflows:\n  .github/workflows/ci.yml: []\n')
            self.assertIn('Regenerate actions.lock', verify().stderr)
            lock.write_text('dependencies: {}\nworkflows: {}\n')
            wf.write_text(yaml_text.replace(sha, 'v7'))
            self.assertIn('inline commit SHAs', verify().stderr)
            wf.write_text(yaml_text)
            spec.write_text(inner_text.replace(sha, 'v1'))
            self.assertIn('inline commit SHAs', verify().stderr)
            spec.write_text(inner_text.replace('@main', '@' + sha))
            self.assertIn('craft-common-actions at main', verify().stderr)

    def test_tool_is_pinned_by_version_and_checksum(self):
        steps = [s for job in _verifier()['jobs'].values() for s in job['steps']]
        downloads = [s for s in steps if s.get('uses', '').endswith('/actions/verified-tool-download')]
        self.assertEqual(len(downloads), 1)
        pin = downloads[0]['with']
        self.assertRegex(pin['sha256'], r'^[0-9a-f]{64}$')
        release = GH_ACTIONS_LOCK_RELEASE.fullmatch(pin['url'])
        self.assertIsNotNone(release, pin['url'])
        self.assertEqual(release.group(1), pin['version'])
        # Nothing else installs the extension unpinned.
        runs = '\n'.join(s.get('run', '') for s in steps)
        self.assertNotIn('gh extension install', runs)
        # The local command in the docs installs the same release CI verifies with.
        docs = (ROOT / 'docs/actions-lock.md').read_text()
        self.assertIn(f'gh extension install github/gh-actions-lock --pin {pin["version"]}', docs)

    def test_documented_caller_snippet_names_this_workflow(self):
        docs = (ROOT / 'docs/actions-lock.md').read_text()
        self.assertIn(
            f'uses: storytold/craft-common-actions/.github/workflows/{VERIFIER.name}@main', docs
        )


LOCAL_WORKFLOW = re.compile(r'^(?:\$|\.)/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$')
PINNED_REMOTE_WORKFLOW = re.compile(
    r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml@[0-9a-f]{40}$'
)


class ReusableWorkflowCallPinTests(unittest.TestCase):
    """sonar-project.properties ignores githubactions:S7637 for all of .github/workflows/, because
    Sonar flags step tags that actions.lock pins. The lockfile does not pin reusable workflow calls
    (jobs.<id>.uses), so this test keeps those calls checked in Sonar's place."""

    def test_reusable_workflow_calls_are_local_or_pinned_to_a_commit(self):
        workflows = sorted((ROOT / '.github/workflows').glob('*.y*ml'))
        self.assertTrue(workflows)
        for path in workflows:
            workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader) or {}
            for name, job in (workflow.get('jobs') or {}).items():
                uses = job.get('uses') if isinstance(job, dict) else None
                if uses is None:
                    continue
                with self.subTest(workflow=path.name, job=name, uses=uses):
                    self.assertTrue(
                        LOCAL_WORKFLOW.fullmatch(uses) or PINNED_REMOTE_WORKFLOW.fullmatch(uses),
                        'a reusable workflow from another repository must be pinned to a commit SHA',
                    )


if __name__ == '__main__':
    unittest.main()

"""Verify the actions.lock resolution helper used by pin-check tests."""
from pathlib import Path
import re
import sys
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

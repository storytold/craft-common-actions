"""Exercise the secretless SonarCloud scanner entry point's trust, binding and input boundaries."""

import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/sonarcloud-scan.yml'
LEGACY = ROOT / '.github/workflows/sonarcloud.yml'
SCAN_PIN = 'step-security/sonarqube-scan-action@c2312f8888f2bff4220bd815febb9d4a7cb32433'
AUTH_PIN = 'SonarSource/sonarqube-auth-action@b372e2c2930aadfcc4f4399446da1e12772709ad'


class SonarCloudScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text()
        cls.document = yaml.load(cls.text, Loader=yaml.BaseLoader)
        cls.job = cls.document['jobs']['scan']
        cls.steps = cls.job['steps']

    def step(self, step_id=None, uses_prefix=None, name=None):
        for step in self.steps:
            if step_id is not None and step.get('id') == step_id:
                return step
            if uses_prefix is not None and step.get('uses', '').startswith(uses_prefix):
                return step
            if name is not None and step.get('name') == name:
                return step
        self.fail(f'no step matching {step_id or uses_prefix or name}')

    def index(self, step):
        return self.steps.index(step)

    def run_step(self, step, **env):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'output'
            summary = Path(temp) / 'summary'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', step['run']],
                cwd=temp,
                env={
                    **os.environ,
                    **{key: value for key, value in step.get('env', {}).items()},
                    **env,
                    'GITHUB_OUTPUT': str(output),
                    'GITHUB_STEP_SUMMARY': str(summary),
                },
                capture_output=True,
                text=True,
            )
            return (result,
                    output.read_text() if output.exists() else '',
                    summary.read_text() if summary.exists() else '')

    # Contract: the job holds the only grants, and the workflow accepts no secrets.

    def test_only_the_scanner_job_requests_permissions_and_they_are_exact(self):
        self.assertEqual(self.document['permissions'], {})
        self.assertEqual(self.job['permissions'], {'contents': 'read', 'id-token': 'write'})
        self.assertEqual(list(self.document['jobs']), ['scan'])

    def test_no_secrets_are_declared_or_referenced(self):
        self.assertNotIn('secrets', self.document['on']['workflow_call'])
        for line in self.text.splitlines():
            if line.strip().startswith('#'):
                continue
            with self.subTest(line=line):
                self.assertNotRegex(line, r'\bsecrets\b')
                self.assertNotIn('SONAR_CLOUD_PAT', line)

    def test_every_action_is_pinned_to_a_full_commit(self):
        uses = [step['uses'] for step in self.steps if 'uses' in step]
        self.assertGreaterEqual(len(uses), 5)
        for reference in uses:
            with self.subTest(reference=reference):
                self.assertRegex(reference, r'@[0-9a-f]{40}( |$)')

    def test_scan_action_matches_the_legacy_workflow_pin(self):
        self.assertIn(SCAN_PIN, LEGACY.read_text())
        self.assertIn(SCAN_PIN, self.step(uses_prefix='step-security/sonarqube-scan-action@')['uses'])

    # Authentication: exported to nothing, bound, and immediately before the scan.

    def test_authentication_is_pinned_and_does_not_export_the_token(self):
        auth = self.step(step_id='sonar-auth')
        self.assertEqual(auth['uses'].split(' #')[0], AUTH_PIN)
        self.assertEqual(auth['with']['export-env'], 'false')

    def test_authentication_is_immediately_followed_by_binding_then_scan(self):
        auth_at = self.index(self.step(step_id='sonar-auth'))
        self.assertEqual(self.index(self.step(step_id='binding')), auth_at + 1)
        self.assertEqual(self.index(self.step(uses_prefix='step-security/sonarqube-scan-action@')),
                         auth_at + 2)

    def test_the_token_reaches_only_the_scan_step_environment(self):
        for step in self.steps:
            if step.get('uses', '').startswith(SCAN_PIN):
                self.assertEqual(step['env']['SONAR_TOKEN'],
                                 '${{ steps.sonar-auth.outputs.sonar-token }}')
                continue
            for key, value in step.get('env', {}).items():
                if 'sonar-token' not in value:
                    continue
                # The binding step asks only whether a token exists, and never sees its value.
                with self.subTest(step=step.get('name'), key=key):
                    self.assertEqual(value, "${{ steps.sonar-auth.outputs.sonar-token != '' }}")

    def test_the_scanner_is_skipped_unless_the_run_is_trusted(self):
        for name in ('sonar-auth', 'binding'):
            with self.subTest(step=name):
                self.assertIn("steps.scope.outputs.available == 'true'",
                              self.step(step_id=name)['if'])
        scan = self.step(uses_prefix='step-security/sonarqube-scan-action@')
        self.assertIn("steps.scope.outputs.available == 'true'", scan['if'])
        self.assertIn('success()', scan['if'])

    def test_qualitygate_wait_is_passed_explicitly_either_way(self):
        self.assertEqual(self.document['on']['workflow_call']['inputs']['qualitygate-wait']['default'],
                         'false')
        args = self.step(uses_prefix='step-security/sonarqube-scan-action@')['with']['args']
        self.assertIn("-Dsonar.qualitygate.wait=${{ inputs.qualitygate-wait }}", args)
        self.assertEqual(args.count('sonar.qualitygate.wait'), 1)

    def test_coverage_directory_guard_rejects_existing_paths(self):
        guard = self.step(name='Refuse a pre-existing coverage directory')
        cases = {
            'fresh': lambda root: None,
            'existing directory': lambda root: (root / 'coverage-reports').mkdir(),
            'existing file': lambda root: (root / 'coverage-reports').write_text('x'),
            'symlink to directory': lambda root: ((root / 'elsewhere').mkdir(),
                                                  (root / 'coverage-reports').symlink_to(root / 'elsewhere')),
            'dangling symlink': lambda root: (root / 'coverage-reports').symlink_to(root / 'missing'),
        }
        for label, setup in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                setup(root)
                result = subprocess.run(
                    ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', guard['run']],
                    cwd=temp, capture_output=True, text=True)
                if label == 'fresh':
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('coverage-reports already exists', result.stdout)

    # Behaviour of the trust decision.

    def decide(self, event, head='storytold/craft-common-actions', base='storytold/craft-common-actions',
               actor='someone'):
        return self.run_step(self.step(step_id='scope'), EVENT_NAME=event, HEAD_REPOSITORY=head,
                             BASE_REPOSITORY=base, ACTOR=actor)

    def test_trusted_events_may_authenticate(self):
        cases = [
            ('push', ''), ('workflow_dispatch', ''), ('workflow_run', ''), ('merge_group', ''),
            ('schedule', ''), ('pull_request', 'storytold/craft-common-actions'),
        ]
        for event, head in cases:
            with self.subTest(event=event, head=head):
                result, output, _ = self.decide(event, head=head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'available=true\n')

    def test_untrusted_origins_are_summary_only_and_never_authenticate(self):
        cases = [
            ('pull_request', 'someone-else/craft-common-actions', 'fork pull request'),
            ('pull_request', '', 'pull request without a head repository'),
            ('issue_comment', '', 'unrecognised event'),
        ]
        for event, head, label in cases:
            with self.subTest(label):
                result, output, summary = self.decide(event, head=head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'available=false\n')
                self.assertIn('This check is not evidence of a scan', summary)

    def test_dependabot_never_authenticates_even_on_a_trusted_event(self):
        for event, head in (('push', ''), ('pull_request', 'storytold/craft-common-actions')):
            with self.subTest(event=event):
                result, output, summary = self.decide(event, head=head, actor='dependabot[bot]')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'available=false\n')
                self.assertIn('This check is not evidence of a scan', summary)

    # Behaviour of input validation.

    def validate(self, **overrides):
        values = {
            'PROJECT_KEY': 'storytold_pdfcraft', 'ORGANIZATION': 'storytold',
            'COVERAGE_ARTIFACT': '', 'LCOV_PATH': 'lcov.info', 'CPD_EXCLUSIONS': '**/i18n/**',
        }
        values.update(overrides)
        return self.run_step(self.step(step_id='inputs'), **values)

    def test_valid_project_keys_and_organizations_pass(self):
        for key, organization in (('storytold_pdfcraft', 'storytold'), ('Org:app_1.2-3', 'my-org')):
            with self.subTest(key=key):
                result, _, _ = self.validate(PROJECT_KEY=key, ORGANIZATION=organization)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_keys_that_could_inject_scanner_arguments_are_refused(self):
        for key in (
            '', '-Dsonar.host.url=https://attacker.invalid', 'key -Dsonar.host.url=x',
            'key"-Dsonar.host.url=x', '$(touch injected)', 'a' * 401,
        ):
            with self.subTest(key=key):
                result, _, _ = self.validate(PROJECT_KEY=key)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)

    def test_a_coverage_artifact_requires_a_report_path_inside_it(self):
        for path in ('../lcov.info', '/etc/lcov.info', 'a b.info', 'x/../../y.info', ''):
            with self.subTest(path=path):
                result, _, _ = self.validate(COVERAGE_ARTIFACT='coverage', LCOV_PATH=path)
                self.assertNotEqual(result.returncode, 0)
        result, _, _ = self.validate(COVERAGE_ARTIFACT='coverage', LCOV_PATH='rust/lcov.info')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_report_path_is_ignored_when_no_artifact_is_named(self):
        result, _, _ = self.validate(COVERAGE_ARTIFACT='', LCOV_PATH='../not-checked')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cpd_exclusions_cannot_be_empty_or_carry_arguments(self):
        for value in ('', '**/i18n/** -Dsonar.host.url=x'):
            with self.subTest(value=value):
                result, _, _ = self.validate(CPD_EXCLUSIONS=value)
                self.assertNotEqual(result.returncode, 0)

    # Behaviour of the coverage report check, before any authentication.

    def check_report(self, setup, path='lcov.info'):
        """Run the report check in a fresh directory that `setup` has populated."""
        step = self.step(name='Check the coverage report')
        with tempfile.TemporaryDirectory() as temp:
            setup(Path(temp))
            return subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', step['run']],
                cwd=temp,
                env={**os.environ, 'LCOV_PATH': path},
                capture_output=True,
                text=True,
            )

    def test_a_missing_report_fails_before_authentication(self):
        result = self.check_report(lambda root: None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('::error::', result.stdout)

    def test_a_present_report_passes(self):
        def setup(root):
            (root / 'coverage-reports').mkdir()
            (root / 'coverage-reports/lcov.info').write_text('TN:\nend_of_record\n')

        result = self.check_report(setup)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_symlinked_report_is_refused(self):
        def setup(root):
            (root / 'coverage-reports').mkdir()
            (root / 'secret.txt').write_text('not coverage')
            os.symlink(root / 'secret.txt', root / 'coverage-reports/lcov.info')

        result = self.check_report(setup)
        self.assertNotEqual(result.returncode, 0)

    # Behaviour of the binding check: nothing is scanned unless the token is bound as asked.

    def bind(self, **overrides):
        values = {
            'EXPECTED_KEY': 'storytold_pdfcraft', 'EXPECTED_ORGANIZATION': 'storytold',
            'BOUND_KEY': 'storytold_pdfcraft', 'BOUND_ORGANIZATION': 'storytold',
            'BOUND_REGION': '', 'TOKEN_PRESENT': 'true',
        }
        values.update(overrides)
        return self.run_step(self.step(step_id='binding'), **values)

    def test_a_token_bound_as_requested_passes(self):
        result, _, _ = self.bind()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_each_binding_mismatch_fails_the_job(self):
        cases = {
            'empty token': dict(TOKEN_PRESENT='false'),
            'other project': dict(BOUND_KEY='storytold_other'),
            'other organization': dict(BOUND_ORGANIZATION='someone-else'),
            'other region': dict(BOUND_REGION='us'),
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                result, _, _ = self.bind(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)

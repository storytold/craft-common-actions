"""The ast-grep action and workflow: a pinned, checksummed tool and caller input that reaches the
shell only through the environment."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from actions_lock import resolve_pinned_commit

ROOT = Path(__file__).resolve().parents[1]
ACTION = yaml.load((ROOT / 'actions/ast-grep/action.yml').read_text(), Loader=yaml.BaseLoader)
WORKFLOW = yaml.load((ROOT / '.github/workflows/ast-grep.yml').read_text(), Loader=yaml.BaseLoader)
SAME_REPO = re.compile(r'^\$/actions/[a-z0-9-]+$')

# The real downloader sees a partial HTTP 618 transfer, then a local release ZIP.
CURL_FIXTURE = r'''
curl() {
    local destination
    while (($#)); do
        if [[ $1 == -o || $1 == --output ]]; then destination=$2; shift; fi
        shift
    done
    [[ -n ${destination:-} ]] || return 1
    if [[ ! -e first-attempt ]]; then
        touch first-attempt
        printf 'partial' > "$destination"
        printf '618'
        return 22
    fi
    cp -- release.zip "$destination"
}
'''


class AstGrepTests(unittest.TestCase):
    def test_inputs_reach_scripts_only_through_env(self):
        for s in ACTION['runs']['steps'] + WORKFLOW['jobs']['scan']['steps']:
            if 'run' in s:
                with self.subTest(step=s.get('name')):
                    self.assertNotIn('${{', s['run'])

    def test_third_party_actions_are_pinned_to_a_commit(self):
        for s in WORKFLOW['jobs']['scan']['steps']:
            if 'uses' in s and not SAME_REPO.match(s['uses']):
                self.assertIsNotNone(
                    resolve_pinned_commit(s['uses'], workflow='.github/workflows/ast-grep.yml'),
                    s['uses'],
                )

    def test_the_default_version_has_a_checksum(self):
        version = ACTION['inputs']['version']['default']
        self.assertIn(f'"{version}") expected="', ACTION['runs']['steps'][0]['run'])
        self.assertEqual(version, WORKFLOW['on']['workflow_call']['inputs']['version']['default'])

    def test_the_workflow_runs_the_action_from_its_own_commit(self):
        uses = [s['uses'] for s in WORKFLOW['jobs']['scan']['steps'] if 'ast-grep' in s.get('uses', '')]
        self.assertEqual(uses, ['$/actions/ast-grep'])

    def test_the_workflow_passes_every_action_input(self):
        step = next(s for s in WORKFLOW['jobs']['scan']['steps'] if s.get('uses') == '$/actions/ast-grep')
        self.assertEqual(set(step['with']), set(ACTION['inputs']))
        self.assertEqual(set(WORKFLOW['on']['workflow_call']['inputs']), set(ACTION['inputs']))

    def install_after_http_618(self, workspace, *, valid_checksum):
        archive = workspace / 'release.zip'
        member = zipfile.ZipInfo('ast-grep')
        member.create_system = 3  # Unix executable permissions in the release archive.
        member.external_attr = 0o100755 << 16
        with zipfile.ZipFile(archive, 'w') as release:
            release.writestr(member, "#!/usr/bin/env bash\nprintf 'ast-grep fixture\\n'\n")
        checksum_bytes = archive.read_bytes() if valid_checksum else b'different release archive'
        path_file = workspace / 'github-path'
        path_file.touch()
        return subprocess.run(
            [shutil.which('bash') or 'bash', '--noprofile', '--norc', '-s'],
            cwd=workspace,
            env={
                **os.environ,
                'GITHUB_ACTION_PATH': (ROOT / 'actions/ast-grep').as_posix(),
                'GITHUB_PATH': path_file.name,
                'RUNNER_TEMP': '.',
                'VERSION': '0.0.0',
                'SHA256': hashlib.sha256(checksum_bytes).hexdigest(),
            },
            input=(CURL_FIXTURE + ACTION['runs']['steps'][0]['run']).encode(),
            capture_output=True,
            timeout=15,
        )

    def test_install_recovers_after_http_618(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            result = self.install_after_http_618(workspace, valid_checksum=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((workspace / 'first-attempt').is_file())
            self.assertIn(b'ast-grep fixture', result.stdout)
            [bin_path] = (workspace / 'github-path').read_text().splitlines()
            self.assertTrue((workspace / bin_path / 'ast-grep').is_file())

    def test_install_rejects_checksum_mismatch_after_http_618(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            result = self.install_after_http_618(workspace, valid_checksum=False)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                (workspace / 'ast-grep.zip').read_bytes(), (workspace / 'release.zip').read_bytes(),
            )
            self.assertFalse((workspace / 'ast-grep-bin').exists())
            self.assertEqual((workspace / 'github-path').read_text(), '')

    def test_scan_paths_follow_the_end_of_options_marker(self):
        # A path the action checked must reach ast-grep as a path, never as an option.
        run = ACTION['runs']['steps'][1]['run']
        scans = [line for line in run.splitlines() if 'ast-grep scan' in line]
        self.assertEqual(len(scans), 2)
        for line in scans:
            with self.subTest(line=line.strip()):
                self.assertIn(' -- "${paths[@]}"', line)

    def test_every_shared_rule_set_has_its_tests_and_the_workflow_names_it(self):
        shared = ROOT / 'actions/ast-grep/shared'
        sets = sorted(d.name for d in shared.iterdir() if d.is_dir())
        self.assertEqual(sets, ['rfc-0018', 'rfc-0018-string-error'])
        description = WORKFLOW['on']['workflow_call']['inputs']['shared-rules']['description']
        for name in sets:
            with self.subTest(set=name):
                self.assertIn(name, description)
                self.assertIn(name, ACTION['inputs']['shared-rules']['description'])
                for rule in (shared / name / 'rules').glob('*.yml'):
                    body = yaml.load(rule.read_text(), Loader=yaml.BaseLoader)
                    self.assertEqual(body['id'], rule.stem)
                    self.assertEqual(body['language'], 'rust')
                    self.assertTrue((shared / name / 'rule-tests' / f'{rule.stem}-test.yml').exists())

    def test_string_error_is_not_in_the_default_set(self):
        shared = ROOT / 'actions/ast-grep/shared'
        self.assertFalse((shared / 'rfc-0018/rules/string-error.yml').exists())
        self.assertTrue((shared / 'rfc-0018-string-error/rules/string-error.yml').exists())

    def test_the_shared_step_reads_inputs_only_through_env_and_checks_the_set_name(self):
        step = next(s for s in ACTION['runs']['steps'] if s.get('name') == 'Shared rules')
        self.assertNotIn('${{', step['run'])
        self.assertIn('[a-z0-9][a-z0-9-]*', step['run'])
        self.assertEqual(step['if'], "steps.app.outcome == 'success' && inputs.shared-rules != ''")

    def test_the_action_path_comes_from_the_environment_not_a_workflow_expression(self):
        for s in ACTION['runs']['steps']:
            with self.subTest(step=s.get('name')):
                self.assertNotIn('github.action_path', s.get('run', ''))
                for value in s.get('env', {}).values():
                    self.assertNotIn('github.action_path', value)
        shared = next(s for s in ACTION['runs']['steps'] if s.get('name') == 'Shared rules')
        self.assertIn('$GITHUB_ACTION_PATH/shared', shared['run'])

    def test_the_result_step_runs_after_both_scans_and_fails_on_either(self):
        result = next(s for s in ACTION['runs']['steps'] if s.get('name') == 'Result')
        self.assertEqual(result['if'], "always() && steps.app.outcome != 'skipped'")
        self.assertEqual(result['env']['APP_STATUS'], '${{ steps.app.outputs.status }}')
        self.assertEqual(result['env']['SHARED_STATUS'], '${{ steps.shared.outputs.status }}')


# Stands in for ast-grep: each call is logged, and a scan reports a finding when its scope (app or
# shared) is named in FAKE_FINDINGS. Only the calls the action makes are answered.
FAKE_AST_GREP = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
case "$1" in
    --version) echo "ast-grep 0.0.0"; exit 0 ;;
    test) exit 0 ;;
    scan)
        config=""
        while (($#)); do
            if [[ $1 == --config ]]; then config=$2; shift; fi
            shift
        done
        scope=app
        [[ $config == *shared-sgconfig.yml ]] && scope=shared
        if [[ " $FAKE_FINDINGS " == *" $scope "* ]]; then
            echo "finding in $scope rules"
            exit 1
        fi
        exit 0 ;;
esac
exit 2
'''


class AstGrepScanTests(unittest.TestCase):
    """Runs the action's step scripts in the order the job runs them, with the expressions in each
    step's env resolved from the inputs and from earlier steps' outcomes and outputs."""

    def run_action(self, *, config, shared, findings=''):
        steps = {s['name']: s for s in ACTION['runs']['steps']}
        inputs = {'config': config, 'shared-rules': shared, 'paths': '.'}
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / 'bin').mkdir()
            fake = workspace / 'bin/ast-grep'
            fake.write_text(FAKE_AST_GREP)
            fake.chmod(0o755)
            repo = workspace / 'repo'
            (repo / 'src').mkdir(parents=True)
            (repo / 'sgconfig.yml').write_text('ruleDirs:\n  - src\n')
            (repo / 'src/main.rs').write_text('fn main() {}\n')
            log = workspace / 'calls.log'
            outcomes, outputs, text, final = {}, {}, '', None
            for step_id, name in (('app', 'Rule tests and scan'), ('shared', 'Shared rules'), ('result', 'Result')):
                # Each step's `if:` as the action states it.
                runs = {
                    'app': True,
                    'shared': outcomes.get('app') == 'success' and shared != '',
                    'result': 'app' in outcomes,
                }[step_id]
                if not runs:
                    outcomes[step_id] = 'skipped'
                    continue
                context = {'inputs': inputs, 'steps': {
                    sid: {'outcome': outcomes.get(sid, 'skipped'), 'outputs': outputs.get(sid, {})}
                    for sid in ('app', 'shared')
                }}
                step = steps[name]
                env = {
                    **os.environ,
                    'PATH': f"{workspace / 'bin'}{os.pathsep}{os.environ['PATH']}",
                    'RUNNER_TEMP': str(workspace),
                    'GITHUB_ACTION_PATH': (ROOT / 'actions/ast-grep').as_posix(),
                    'GITHUB_OUTPUT': str(workspace / f'output-{step_id}'),
                    'FAKE_LOG': str(log),
                    'FAKE_FINDINGS': findings,
                    **{k: resolve(v, context) for k, v in step.get('env', {}).items()},
                }
                result = subprocess.run(
                    [shutil.which('bash') or 'bash', '--noprofile', '--norc', '-s'],
                    cwd=repo, env=env, input=step['run'].encode(), capture_output=True, timeout=30,
                )
                text += result.stdout.decode() + result.stderr.decode()
                outcomes[step_id] = 'success' if result.returncode == 0 else 'failure'
                output_file = workspace / f'output-{step_id}'
                outputs[step_id] = dict(
                    line.split('=', 1) for line in output_file.read_text().splitlines()
                ) if output_file.exists() else {}
                if step_id == 'result':
                    final = result.returncode
            calls = log.read_text().splitlines() if log.exists() else []
            return final, text, calls

    def test_a_finding_in_the_repository_scan_still_runs_the_shared_scan(self):
        final, out, calls = self.run_action(config='sgconfig.yml', shared='rfc-0018', findings='app')
        self.assertNotEqual(final, 0, out)
        self.assertIn('finding in app rules', out)
        self.assertTrue(any(c.startswith('scan --config') and 'shared-sgconfig.yml' in c for c in calls), calls)

    def test_findings_from_both_scans_are_reported_and_fail_the_job(self):
        final, out, calls = self.run_action(config='sgconfig.yml', shared='rfc-0018', findings='app shared')
        self.assertNotEqual(final, 0, out)
        self.assertIn('finding in app rules', out)
        self.assertIn('finding in shared rules', out)
        app_scans = [c for c in calls if c.startswith('scan --config sgconfig.yml ')]
        shared_scans = [c for c in calls if c.startswith('scan --config') and 'shared-sgconfig.yml' in c]
        self.assertEqual(len(app_scans), 2, calls)
        self.assertEqual(len(shared_scans), 2, calls)

    def test_clean_repository_and_shared_rules_pass(self):
        final, out, _ = self.run_action(config='sgconfig.yml', shared='rfc-0018 rfc-0018-string-error')
        self.assertEqual(final, 0, out)

    def test_a_finding_only_in_the_shared_rules_fails_the_job(self):
        final, out, _ = self.run_action(config='sgconfig.yml', shared='rfc-0018', findings='shared')
        self.assertNotEqual(final, 0, out)
        self.assertIn('finding in shared rules', out)

    def test_shared_rules_alone_run_without_a_repository_config(self):
        final, out, calls = self.run_action(config='', shared='rfc-0018', findings='shared')
        self.assertNotEqual(final, 0, out)
        self.assertFalse([c for c in calls if c.startswith('scan --config sgconfig.yml ')], calls)
        self.assertIn('finding in shared rules', out)

    def test_a_blank_shared_rules_value_names_no_set_and_is_refused(self):
        for config in ('sgconfig.yml', ''):
            with self.subTest(config=config):
                final, out, calls = self.run_action(config=config, shared='   ')
                self.assertNotEqual(final, 0, out)
                self.assertIn('names no rule set', out)
                self.assertEqual(calls, [])


def resolve(value, context):
    """The value of a `${{ inputs.x }}` or `${{ steps.x.outputs.y }}` expression; others as written."""
    match = re.fullmatch(r'\$\{\{\s*(.+?)\s*\}\}', value)
    if not match:
        return value
    node = context
    for part in match.group(1).split('.'):
        node = node.get(part, '') if isinstance(node, dict) else ''
    return node


if __name__ == '__main__':
    unittest.main()

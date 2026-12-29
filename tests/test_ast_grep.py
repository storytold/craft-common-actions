"""The ast-grep action and workflow: a pinned, checksummed tool and caller input that reaches the
shell only through the environment."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile

import yaml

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
                self.assertRegex(s['uses'], r'@[0-9a-f]{40}$')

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
        self.assertEqual(step['if'], "inputs.shared-rules != ''")


if __name__ == '__main__':
    unittest.main()

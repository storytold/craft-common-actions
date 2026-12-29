"""Exercise the release workflow's app-name and codegen-units inputs with fixture commands."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/release.yml'
DATA = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
EXPRESSION = '${{ inputs.app-name }}'
# `${{ inputs.<name> }}` and `${{ inputs.<name> || <fallback> }}`, as GitHub evaluates them in env:
# an empty input gives the fallback.
INPUT_EXPRESSION = re.compile(r'\$\{\{\s*inputs\.([\w-]+)\s*(?:\|\|\s*([^\s}]+)\s*)?\}\}')
CODEGEN = 'CARGO_PROFILE_RELEASE_CODEGEN_UNITS'


def resolve_inputs(value, inputs):
    return INPUT_EXPRESSION.sub(lambda m: inputs.get(m[1], '') or (m[2] or ''), value)


class ReleaseInputTests(unittest.TestCase):
    def run_step(self, job_name, step_name, app_name, cli=False, codegen_units=''):
        job = DATA['jobs'][job_name]
        step = next(step for step in job['steps'] if step.get('name') == step_name)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / 'tools'
            tools.mkdir()
            for name, source in {
                'git': 'import sys\nsys.exit(0)\n',
                'cargo': '''import json, os, sys
from pathlib import Path
if sys.argv[1] == 'metadata':
    names = [os.environ['TEST_APP_NAME']]
    if os.environ['TEST_CLI'] == 'true':
        names.append(os.environ['TEST_APP_NAME'] + '-cli')
    print(json.dumps({'packages': [{'name': name} for name in names]}))
else:
    Path('args.json').write_text(json.dumps(sys.argv[1:]))
    Path('codegen.json').write_text(json.dumps(os.environ.get('CARGO_PROFILE_RELEASE_CODEGEN_UNITS')))
    sys.exit(31)  # Stop before packaging; real archives are covered separately.
''',
                'tar': '''import json, sys
from pathlib import Path
Path('args.json').write_text(json.dumps(sys.argv[1:]))
''',
            }.items():
                tool = tools / name
                tool.write_text(f'#!{sys.executable}\n' + source)
                tool.chmod(0o755)
            env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'],
                       HOME=str(root), TEST_APP_NAME=app_name, TEST_CLI=str(cli).lower())
            env.pop(CODEGEN, None)
            configured = {**job.get('env', {}), **step.get('env', {})}
            if job_name == 'freebsd':
                vm = next(item for item in job['steps']
                          if item.get('uses', '').startswith('step-security/freebsd-vm@'))
                forwarded = vm['with']['envs'].split()
                configured = {key: value for key, value in configured.items() if key in forwarded}
            env.update({key: resolve_inputs(value.replace(EXPRESSION, app_name), {'codegen-units': codegen_units})
                        for key, value in configured.items()})
            env.update(VERSION='1.2.3', INPUT_VERSION='', HOST_BUILD='false')
            # Model GitHub expression replacement in source as well as env so a
            # regression to interpolation executes the payload in this fixture.
            script = step['run'].replace(EXPRESSION, app_name)
            script = script.replace('${{ matrix.arch }}', 'x86_64')
            script = script.replace('${{ steps.cargo-cache.outcome }}', 'success')
            script = script.replace('/var/tmp/', str(root) + '/')
            shell = 'sh' if job_name == 'freebsd' else 'bash'
            result = subprocess.run([shell, '-eu', '-c', script], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=10)
            log = root / 'args.json'
            codegen = root / 'codegen.json'
            self.codegen_seen = json.loads(codegen.read_text()) if codegen.exists() else 'not run'
            return result, json.loads(log.read_text()) if log.exists() else None, (root / 'injected').exists()

    def test_freebsd_package_arguments(self):
        for app_name in ('pdfcraft', 'craft-launcher', 'Craft_2'):
            for cli in (False, True):
                with self.subTest(app_name=app_name, cli=cli):
                    result, args, injected = self.run_step('freebsd', 'Build and package', app_name, cli)
                    self.assertEqual(result.returncode, 31, result.stderr)
                    expected = ['build', '--release', '--locked', '-p', app_name]
                    if cli:
                        expected.extend(['-p', app_name + '-cli'])
                    self.assertEqual(args, expected)
                    self.assertFalse(injected)

    def test_app_name_is_literal_at_both_shell_sinks(self):
        for app_name in (
            'fixture$(touch injected)', 'fixture`touch injected`',
            'fixture; touch injected; #', 'fixture"; touch injected; #',
            "fixture'; touch injected; #", 'fixture\ntouch injected\n#',
            'fixture --features injected', 'fixture*',
        ):
            for job, step in (('freebsd', 'Build and package'), ('server', 'Check the archive')):
                with self.subTest(app_name=app_name, job=job):
                    result, args, injected = self.run_step(job, step, app_name)
                    self.assertFalse(injected, result.stderr)
                    if job == 'freebsd':
                        self.assertEqual(result.returncode, 31, result.stderr)
                        self.assertEqual(args, ['build', '--release', '--locked', '-p', app_name])
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(args, ['-tzf', f'dist/release/{app_name}-server-1.2.3-linux-x86_64.tar.gz'])

    def test_freebsd_guest_build_uses_the_codegen_units_input_or_16(self):
        # The guest only sees the variables the VM step forwards, so this also covers its envs list.
        for given, expected in (('', '16'), ('4', '4'), ('256', '256')):
            with self.subTest(codegen_units=given):
                result, args, _ = self.run_step('freebsd', 'Build and package', 'pdfcraft', codegen_units=given)
                self.assertEqual(result.returncode, 31, result.stderr)
                self.assertEqual(args[:2], ['build', '--release'])
                self.assertEqual(self.codegen_seen, expected)

    def test_server_archive_name_is_preserved(self):
        result, args, injected = self.run_step('server', 'Check the archive', 'pdfcraft')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(args, ['-tzf', 'dist/release/pdfcraft-server-1.2.3-linux-x86_64.tar.gz'])
        self.assertFalse(injected)


    def test_server_version_override_failure_fails_the_job(self):
        # The fallback runs when the first command fails; when both fail, the step must fail too.
        result, args, _ = self.run_step('server', 'Apply version override', 'pdfcraft')
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(args, ['run', '--locked', '-q', '-p', 'xtask', '--', 'version', 'set', '1.2.3'])

    def test_server_archive_check_fails_on_a_missing_or_bad_archive(self):
        step = next(s for s in DATA['jobs']['server']['steps'] if s.get('name') == 'Check the archive')
        script = step['run'].replace('${{ matrix.arch }}', 'x86_64')
        for case in ('missing', 'bad'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                if case == 'bad':
                    (root / 'dist/release').mkdir(parents=True)
                    (root / 'dist/release/pdfcraft-server-1.2.3-linux-x86_64.tar.gz').write_text('not a tarball')
                result = subprocess.run(['bash', '-eu', '-c', script], cwd=root,
                                        env=dict(os.environ, APP_NAME='pdfcraft', VERSION='1.2.3'),
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_server_uploads_exactly_its_archive(self):
        job = DATA['jobs']['server']
        upload = next(s for s in job['steps'] if s.get('uses', '').startswith('actions/upload-artifact@'))
        self.assertEqual(upload['with']['path'],
                         'dist/release/${{ inputs.app-name }}-server-${{ needs.version.outputs.version }}'
                         '-linux-${{ matrix.arch }}.tar.gz')
        self.assertEqual(upload['with']['if-no-files-found'], 'error')


class PlatformSwitchTests(unittest.TestCase):
    """`has-macos`, `has-linux` and `has-flatpak` skip a platform, and a skipped platform does not
    block the draft release. The Windows-only caller in #256 has no packaging scripts for the three."""

    def test_each_platform_has_an_opt_out_that_defaults_to_on(self):
        declared = DATA['on']['workflow_call']['inputs']
        for name in ('has-macos', 'has-linux', 'has-flatpak'):
            self.assertIn(name, declared)
            self.assertEqual(declared[name]['type'], 'boolean')
            self.assertEqual(declared[name]['default'], 'true')

    def test_the_jobs_read_their_own_switch(self):
        jobs = DATA['jobs']
        self.assertIn('inputs.has-macos', jobs['macos']['if'])
        self.assertIn('inputs.has-linux', jobs['linux']['if'])
        self.assertIn('inputs.has-linux', jobs['flatpak']['if'])
        self.assertIn('inputs.has-flatpak', jobs['flatpak']['if'])

    def test_a_switched_off_platform_does_not_block_the_draft(self):
        # The draft job keeps running when a platform job was skipped: `!cancelled()` replaces the
        # implicit `success()` that would skip it, and a skipped macOS job satisfies the regression
        # evidence gate only when macOS is switched off.
        draft = DATA['jobs']['release']['if']
        self.assertIn('!cancelled()', draft)
        self.assertIn("!contains(needs.*.result, 'failure')", draft)
        self.assertIn('!inputs.has-macos', draft)


if __name__ == '__main__':
    unittest.main()

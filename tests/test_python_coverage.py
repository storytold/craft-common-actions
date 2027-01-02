"""Exercise the optional coverage step's shell and failure propagation."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class PythonCoverageTests(unittest.TestCase):
    def setUp(self):
        workflow = yaml.load((ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        self.inputs = workflow['on']['workflow_call']['inputs']
        self.steps = workflow['jobs']['sonarcloud']['steps']
        self.step = next(s for s in self.steps if s.get('name') == 'Generate Python coverage')

    def run_coverage(self, *, test_status=0, report_status=0, missing=False, nonexistent=False, outside=False,
                     subprocesses=False, combine_status=0, missing_data=False, report_kind='valid'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'source with spaces'
            source.mkdir()
            script = source / 'test tools.py'
            script.write_text('')
            binary = root / 'bin'
            binary.mkdir()
            stub = binary / 'python3'
            stub.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
args = sys.argv[1:]
with open(os.environ['CALL_LOG'], 'a') as handle:
    handle.write(json.dumps(args) + '\\n')
if args[:2] == ['-m', 'venv']:
    target = pathlib.Path(args[2]) / 'bin' / 'python'
    target.parent.mkdir(parents=True)
    shutil.copyfile(__file__, target)
    target.chmod(0o700)
else:
    if args[:3] == ['-m', 'coverage', 'run']:
        config = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--rcfile='))
        pathlib.Path(os.environ['CONFIG_LOG']).write_text(pathlib.Path(config).read_text())
        sys.exit(int(os.environ['TEST_STATUS']))
    if args[:3] == ['-m', 'coverage', 'combine']:
        if os.environ['COMBINE_STATUS'] == '0' and os.environ['MISSING_DATA'] == 'false':
            pathlib.Path(os.environ['COVERAGE_FILE']).write_text('combined fixture')
        sys.exit(int(os.environ['COMBINE_STATUS']))
    if args[:3] == ['-m', 'coverage', 'xml']:
        if os.environ['REPORT_STATUS'] == '0':
            kind = os.environ['REPORT_KIND']
            if kind != 'missing':
                report = {
                    'valid': ('<coverage lines-valid="2" lines-covered="1"><packages><package><classes>'
                              '<class filename="tool.py"><lines><line number="1" hits="1"/>'
                              '<line number="2" hits="0"/></lines></class></classes></package></packages></coverage>'),
                    'header-only': '<coverage lines-valid="2" lines-covered="1"/>',
                    'zero': '<coverage lines-valid="2" lines-covered="0"/>',
                    'empty': '',
                    'malformed': '<coverage',
                }[kind]
                pathlib.Path(args[-1]).write_text(report)
        sys.exit(int(os.environ['REPORT_STATUS']))
    if args[:1] == ['-']:
        os.execv(sys.executable, [sys.executable, *args])
'''.replace('#!/usr/bin/env python3', '#!' + os.sys.executable, 1))
            stub.chmod(0o700)
            log = root / 'calls.jsonl'
            output = root / 'github-output'
            config_log = root / 'coverage-config'
            # A stale report must never satisfy the subprocess report checks.
            (root / 'python-coverage.xml').write_text('<coverage lines-valid="1" lines-covered="1"/>')
            environment = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ['PATH'],
                               RUNNER_TEMP=str(root), CALL_LOG=str(log), GITHUB_OUTPUT=str(output),
                               CONFIG_LOG=str(config_log), COMBINE_STATUS=str(combine_status),
                               MISSING_DATA=str(missing_data).lower(), REPORT_KIND=report_kind,
                               TEST_STATUS=str(test_status), REPORT_STATUS=str(report_status),
                               PYTHON_COVERAGE_SUBPROCESSES=str(subprocesses).lower(),
                               PYTHON_COVERAGE_SOURCE=str(root.parent if outside else source),
                               PYTHON_COVERAGE_SCRIPT='' if missing else str(source / 'absent.py' if nonexistent else script))
            result = subprocess.run(['bash', '-c', self.step['run']], cwd=root,
                                    env=environment, text=True, capture_output=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            self.output = output.read_text() if output.exists() else ''
            self.config = config_log.read_text() if config_log.exists() else ''
            return result, calls, str(script)

    def test_paths_with_spaces_remain_single_arguments(self):
        result, calls, script = self.run_coverage()
        self.assertEqual(result.returncode, 0, result.stderr)
        run = next(args for args in calls if args[:3] == ['-m', 'coverage', 'run'])
        self.assertEqual(run[-1], script)
        self.assertEqual(len([arg for arg in run if arg.startswith('--rcfile=')]), 1)

    def test_failed_tests_still_generate_report_and_record_status_for_after_the_scan(self):
        result, calls, _ = self.run_coverage(test_status=7)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output, 'status=7\n')
        self.assertTrue(any(args[:3] == ['-m', 'coverage', 'xml'] for args in calls))

    def test_passing_tests_record_success(self):
        result, _, _ = self.run_coverage()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output, 'status=0\n')

    def test_failed_report_fails_job(self):
        result, _, _ = self.run_coverage(report_status=9)
        self.assertEqual(result.returncode, 9, result.stderr)

    def test_partial_configuration_fails_before_installing(self):
        result, calls, _ = self.run_coverage(missing=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('requires both', result.stdout)
        self.assertEqual(calls, [])

    def test_invalid_paths_fail_before_running_tools(self):
        for options in ({'nonexistent': True}, {'outside': True}):
            with self.subTest(options=options):
                result, calls, _ = self.run_coverage(**options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)
                self.assertEqual(calls, [])

    def test_opt_in_wiring_and_report_contract(self):
        for suffix in ('source', 'script'):
            self.assertEqual(self.inputs['python-coverage-' + suffix]['default'], '')
            self.assertEqual(self.step['env']['PYTHON_COVERAGE_' + suffix.upper()], '${{ inputs.python-coverage-' + suffix + ' }}')
        self.assertEqual(self.inputs['python-coverage-subprocesses']['default'], 'false')
        self.assertEqual(self.step['env']['PYTHON_COVERAGE_SUBPROCESSES'], '${{ inputs.python-coverage-subprocesses }}')
        self.assertEqual(self.step['if'], "steps.token.outputs.available == 'true' && (inputs.python-coverage-source != '' || inputs.python-coverage-script != '' || inputs.python-coverage-subprocesses)")
        result, calls, script = self.run_coverage()
        self.assertEqual(result.returncode, 0, result.stderr)
        run = next(args for args in calls if args[:3] == ['-m', 'coverage', 'run'])
        report = next(args for args in calls if args[:3] == ['-m', 'coverage', 'xml'])
        config = next(arg for arg in run if arg.startswith('--rcfile='))
        self.assertNotEqual(config, '--rcfile=/dev/null')
        self.assertEqual(report, ['-m', 'coverage', 'xml', config, '-o', 'python-coverage.xml'])
        self.assertIn('source = ${PYTHON_COVERAGE_SOURCE_REAL}', self.step['run'])
        self.assertIn('omit = ${PYTHON_COVERAGE_SCRIPT_REAL}', self.step['run'])

    def test_subprocess_opt_in_combines_before_reporting_even_if_tests_fail(self):
        result, calls, _ = self.run_coverage(subprocesses=True, test_status=7)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output, 'status=7\n')
        commands = [args[2] for args in calls if args[:2] == ['-m', 'coverage']]
        self.assertEqual(commands, ['run', 'combine', 'xml'])
        self.assertIn('patch = subprocess', self.config)
        self.assertIn('parallel = true', self.config)
        result, calls, _ = self.run_coverage()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('patch = subprocess', self.config)
        self.assertFalse(any(args[:3] == ['-m', 'coverage', 'combine'] for args in calls))

    def test_subprocess_missing_data_or_combine_failure_prevents_report(self):
        for options in ({'combine_status': 9}, {'missing_data': True}):
            with self.subTest(options=options):
                result, calls, _ = self.run_coverage(subprocesses=True, **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.output, '')
                self.assertFalse(any(args[:3] == ['-m', 'coverage', 'xml'] for args in calls))

    def test_subprocess_rejects_missing_malformed_or_zero_hit_report(self):
        for kind in ('missing', 'empty', 'malformed', 'zero', 'header-only'):
            with self.subTest(kind=kind):
                result, _, _ = self.run_coverage(subprocesses=True, report_kind=kind)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Invalid Python coverage report', result.stderr)
                self.assertEqual(self.output, '')

    def test_subprocess_opt_in_still_requires_both_paths(self):
        result, calls, _ = self.run_coverage(subprocesses=True, missing=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_failure_is_not_suppressed_and_step_precedes_scan(self):
        self.assertNotIn('continue-on-error', self.step)
        scan = next(s for s in self.steps if s.get('name') == 'SonarCloud Scan')
        self.assertLess(self.steps.index(self.step), self.steps.index(scan))


if __name__ == '__main__':
    unittest.main()

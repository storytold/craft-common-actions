"""actions/release-codegen-units and the release jobs that run it."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = yaml.load((ROOT / 'actions/release-codegen-units/action.yml').read_text(), Loader=yaml.BaseLoader)
SCRIPT = ACTION['runs']['steps'][0]['run']
RELEASE = yaml.load((ROOT / '.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
USES = 'storytold/craft-common-actions/actions/release-codegen-units@main'
# A step that compiles the app: cargo itself, or the app's packaging script, which runs cargo.
# A packaging script run with --skip-build packages what another job compiled.
COMPILES = re.compile(r'\bcargo build\b|packaging/[a-z]+/package\.(?:sh|ps1)\b(?! --skip-build)')


def run_action(units):
    with tempfile.TemporaryDirectory() as directory:
        github_env = Path(directory) / 'github_env'
        github_env.write_text('')
        env = dict(os.environ, UNITS=units, GITHUB_ENV=str(github_env))
        result = subprocess.run(['bash', '-c', SCRIPT], env=env, capture_output=True, text=True, timeout=10)
        return result, github_env.read_text().splitlines()


class ReleaseCodegenUnitsActionTests(unittest.TestCase):
    def test_a_value_is_exported_for_the_rest_of_the_job(self):
        result, lines = run_action('16')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ['CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16'])

    def test_the_largest_value_cargo_reads_is_accepted(self):
        result, lines = run_action('4294967295')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, ['CARGO_PROFILE_RELEASE_CODEGEN_UNITS=4294967295'])

    def test_empty_exports_nothing(self):
        result, lines = run_action('')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines, [])

    def test_a_value_cargo_would_refuse_or_misread_fails_without_exporting(self):
        for units in ('0', '016', '-4', '+4', '1.5', 'abc', ' 16', '16\n', '4294967296', '99999999999'):
            with self.subTest(units=units):
                result, lines = run_action(units)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('codegen-units', result.stdout)
                self.assertEqual(lines, [])


class ReleaseJobTests(unittest.TestCase):
    def compile_jobs(self):
        return {name: job for name, job in RELEASE['jobs'].items()
                if any(COMPILES.search(step.get('run', '')) for step in job.get('steps', []))}

    def test_every_compiling_job_runs_the_check_before_its_cache_and_build(self):
        jobs = self.compile_jobs()
        # Guards the detector itself: these jobs compile, so it must find them.
        self.assertLessEqual({'macos-build', 'windows', 'freebsd', 'web'}, set(jobs))
        for name, job in jobs.items():
            with self.subTest(job=name):
                steps = job['steps']
                checks = [i for i, step in enumerate(steps) if step.get('uses') == USES]
                self.assertEqual(len(checks), 1)
                self.assertEqual(steps[checks[0]]['with']['codegen-units'], '${{ inputs.codegen-units }}')
                builds = [i for i, step in enumerate(steps) if COMPILES.search(step.get('run', ''))]
                caches = [i for i, step in enumerate(steps) if 'rust-cache' in step.get('uses', '')]
                self.assertLess(checks[0], min(builds + caches))


if __name__ == '__main__':
    unittest.main()

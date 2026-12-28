"""Run both Rust coverage steps and check the case budget passed to Cargo."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class CoverageSamplingTests(unittest.TestCase):
    def test_only_opt_in_coverage_uses_the_workspace_budget(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        option = workflow['on']['workflow_call']['inputs']['sampled-rust-tests']
        self.assertEqual((option['type'], option['default']), ('boolean', 'false'))
        for job, name in (('coverage', "Run this shard's tests"), ('sonarcloud', 'Generate Rust coverage')):
            step = next(step for step in workflow['jobs'][job]['steps'] if step.get('name') == name)
            self.assertEqual(step['env']['SAMPLED_RUST_TESTS'], '${{ inputs.sampled-rust-tests }}')
            # The seed of the property tests is the same with and without sampling.
            for sampled, expected in (('false', 'unset unset 1592629887'), ('true', '8 64 1592629887')):
                with self.subTest(job=job, sampled=sampled), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    cargo = root / 'cargo'
                    cargo.write_text(
                        '#!/bin/sh\n'
                        'printf "%s %s %s\\n" "${CRAFT_HOSTILE_DIVISOR-unset}" "${PROPTEST_CASES-unset}" "${PROPTEST_RNG_SEED-unset}"\n'
                        'if [ "$1" = nextest ]; then touch profraw/test.profraw; fi\n', encoding='utf-8')
                    cargo.chmod(0o755)
                    env = os.environ.copy()
                    env.pop('CRAFT_HOSTILE_DIVISOR', None)
                    env.pop('PROPTEST_CASES', None)
                    env.pop('PROPTEST_RNG_SEED', None)
                    result = subprocess.run(
                        ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', step['run']],
                        cwd=root, capture_output=True, text=True, encoding='utf-8',
                        env={**env, 'PATH': f'{tmp}{os.pathsep}{env["PATH"]}', 'SAMPLED_RUST_TESTS': sampled,
                             'GITHUB_STEP_SUMMARY': str(root / 'summary'), 'SHARD': '1', 'TOTAL_SHARDS': '4',
                             'GITHUB_OUTPUT': str(root / 'output'), 'CARGO_FEATURES': '',
                             'NEXTEST_EXTRACT_DIR': str(root / 'nextest-archive'),
                             'SQLX_OFFLINE_INPUT': 'false', 'RUST_TEST_THREADS_INPUT': '', 'COVERAGE_IGNORE': ''},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(expected, result.stdout.splitlines())

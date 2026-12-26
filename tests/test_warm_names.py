import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.load((ROOT / '.github/workflows/gate.yml').read_text(), Loader=yaml.BaseLoader)


class WarmNamesTests(unittest.TestCase):
    def helper(self, step, environment):
        script = step['run'].split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp, 'output')
            result = subprocess.run(
                [sys.executable, '-c', textwrap.dedent(script)], capture_output=True, text=True,
                env={**os.environ, **environment, 'GITHUB_OUTPUT': str(output)})
            self.assertEqual(result.returncode, 0, result.stderr)
            return dict(line.split('=', 1) for line in output.read_text().splitlines())

    def test_each_workflow_call_has_a_namespace_shared_by_its_uploads_and_downloads(self):
        jobs = WORKFLOW['jobs']
        select = next(s for s in jobs['select']['steps'] if s.get('id') == 'warm-namespace')
        self.assertEqual(jobs['select']['outputs']['warm-namespace'],
                         '${{ steps.warm-namespace.outputs.namespace }}')
        first, second = (self.helper(select, {})['namespace'] for _ in range(2))
        self.assertNotEqual(first, second)
        names = {}
        for namespace in (first, second):
            names[namespace] = {}
            for job in ('warm', 'warm-merge'):
                naming = next(s for s in jobs[job]['steps'] if s.get('id') == 'warm-names')
                self.assertEqual(naming['env']['CALL_NAMESPACE'], '${{ needs.select.outputs.warm-namespace }}')
                names[namespace][job] = self.helper(naming, {
                    'CACHE_NAME': 'same', 'RUNNER_LABEL': 'ubuntu-24.04', 'CALL_NAMESPACE': namespace})
            self.assertEqual(names[namespace]['warm'], names[namespace]['warm-merge'])
        first_prefix = names[first]['warm']['prefix']
        second_prefix = names[second]['warm']['prefix']
        self.assertFalse((first_prefix + '1').startswith(second_prefix))
        self.assertFalse((second_prefix + '1').startswith(first_prefix))
        upload = next(s for s in jobs['warm']['steps'] if s.get('name') == "Upload the build's files")
        download = next(s for s in jobs['warm-merge']['steps'] if s.get('name') == "Download the warm legs' files")
        self.assertEqual(upload['with']['name'], '${{ steps.warm-names.outputs.prefix }}${{ matrix.shard }}')
        self.assertEqual(download['with']['pattern'], '${{ steps.warm-names.outputs.pattern }}')

    def test_a_missing_namespace_fails_the_naming_step(self):
        naming = next(s for s in WORKFLOW['jobs']['warm']['steps'] if s.get('id') == 'warm-names')
        script = naming['run'].split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run(
                [sys.executable, '-c', textwrap.dedent(script)], capture_output=True, text=True,
                env={**os.environ, 'CACHE_NAME': '', 'RUNNER_LABEL': 'ubuntu-24.04', 'CALL_NAMESPACE': '',
                     'GITHUB_OUTPUT': str(Path(temp, 'output'))})
        self.assertNotEqual(result.returncode, 0)

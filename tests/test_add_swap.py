"""actions/add-swap: the swap file and zswap are set up independently, and a missing zswap is not fatal.

test-add-swap.yml runs the action on a runner and swaps real memory."""
from pathlib import Path
import math
import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'actions/add-swap/add-swap.sh'
BASH = shutil.which('bash')


class AddSwapTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.calls = self.root / 'calls'
        self.zswap = self.root / 'zswap'
        self.stub('sudo', 'exec "$@"')
        for name in ('fallocate', 'chmod', 'mkswap', 'swapon', 'free'):
            self.stub(name, f'echo "{name} $*" >> "$CALLS"')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8', newline='\n')
        path.chmod(0o755)

    def run_script(self, free_gb, parameters):
        if parameters is not None:
            self.zswap.mkdir()
            for name, value in parameters.items():
                (self.zswap / name).write_text(value + '\n', encoding='utf-8')
        # GNU df rounds up to the block size.
        self.stub('df', f'case "$*" in *-B1G*) n={math.ceil(free_gb)} ;; *) n={int(free_gb * 2**30)} ;; esac\n'
                        'printf "Avail\\n%s\\n" "$n"')
        env = dict(os.environ, PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}',
                   CALLS=str(self.calls), ZSWAP_PARAMETERS=str(self.zswap))
        result = subprocess.run([BASH, str(SCRIPT)], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text(encoding='utf-8').splitlines()
        return result.stdout, [c.split()[2] for c in calls if c.startswith('fallocate')]

    def zswap_value(self, name):
        return (self.zswap / name).read_text(encoding='utf-8').strip()

    def test_turns_zswap_on_without_the_shrinker(self):
        out, files = self.run_script(90, {'enabled': 'N', 'max_pool_percent': '20', 'shrinker_enabled': 'Y'})
        self.assertNotIn('::warning::', out)
        self.assertEqual(len(files), 1)
        self.assertEqual(self.zswap_value('enabled'), 'Y')
        self.assertEqual(self.zswap_value('shrinker_enabled'), 'N')
        self.assertGreater(int(self.zswap_value('max_pool_percent')), 20)

    def test_a_kernel_without_the_shrinker_still_gets_zswap(self):
        out, _ = self.run_script(90, {'enabled': 'N', 'max_pool_percent': '20'})
        self.assertNotIn('::warning::', out)
        self.assertEqual(self.zswap_value('enabled'), 'Y')
        self.assertFalse((self.zswap / 'shrinker_enabled').exists())

    def test_a_kernel_without_zswap_still_gets_the_swap_file(self):
        out, files = self.run_script(90, None)
        self.assertIn('::warning::zswap', out)
        self.assertEqual(len(files), 1)

    def test_a_full_disk_gets_no_file_and_zswap_for_the_swap_the_runner_has(self):
        out, files = self.run_script(21, {'enabled': 'N', 'max_pool_percent': '20'})
        self.assertIn('::warning::too little free space', out)
        self.assertEqual(files, [])
        self.assertEqual(self.zswap_value('enabled'), 'Y')

    def test_the_file_leaves_free_space_for_the_build(self):
        _, files = self.run_script(35.5, {'enabled': 'N', 'max_pool_percent': '20'})
        self.assertEqual(files, ['15G'])


if __name__ == '__main__':
    unittest.main()

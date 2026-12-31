"""actions/windows-cross-build: what it refuses, and which LLVM tools it uses.

test-windows-cross-build.yml runs the action, compiles a crate with it and runs the tests on Windows."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ACTION = Path(__file__).resolve().parents[1] / 'actions/windows-cross-build'
BASH = shutil.which('bash')


class WindowsCrossBuildTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.bin = self.root / 'path'
        self.output = self.root / 'output'
        self.env = dict(os.environ, PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}',
                        GITHUB_ACTION_PATH=str(ACTION), GITHUB_WORKSPACE=str(self.root), GITHUB_ENV=str(self.root / 'env'),
                        GITHUB_PATH=str(self.root / 'paths'), GITHUB_OUTPUT=str(self.output))

    def program(self, path, body='exit 0'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8', newline='\n')
        path.chmod(0o755)

    def run_bash(self, *args, **env):
        return subprocess.run([BASH, *map(str, args)], env=dict(self.env, **env), text=True, capture_output=True,
                              check=False)

    def test_only_an_x86_64_linux_runner_is_accepted(self):
        steps = yaml.safe_load((ACTION / 'action.yml').read_text(encoding='utf-8'))['runs']['steps']
        script = next(step['run'] for step in steps if step.get('id') == 'sdk')
        for system, arch, accepted in (('Linux', 'X64', True), ('Linux', 'ARM64', False), ('Windows', 'X64', False)):
            with self.subTest(system=system, arch=arch):
                self.output.write_text('', encoding='utf-8')
                result = self.run_bash('-c', script, RUNNER_OS=system, RUNNER_ARCH=arch)
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)
                self.assertEqual(self.output.read_text(encoding='utf-8').startswith('key='), accepted)

    def test_a_failed_download_or_unpacking_leaves_the_folder_as_it_was(self):
        self.program(self.bin / 'curl', 'while [ "$1" != -o ]; do shift; done; echo other > "$2"')
        sdk = self.root / 'sdk'
        sdk.mkdir()
        (sdk / 'kept').touch()
        with self.subTest('another checksum'):
            result = self.run_bash(ACTION / 'sdk.sh', sdk)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('FAILED', result.stdout)
            self.assertTrue((sdk / 'kept').is_file())
        # The checksums pass from here on, and tar unpacks an xwin that writes a part and fails.
        self.program(self.bin / 'sha256sum')
        self.program(self.root / 'xwin', 'echo ran\nwhile [ "$1" != --output ]; do shift; done\n'
                                         'mkdir -p "$2"; touch "$2/partial"; exit 3')
        version = re.search(r'(?m)^xwin_version=(\S+)$', (ACTION / 'sdk.sh').read_text(encoding='utf-8'))[1]
        self.program(self.bin / 'tar', f'dir="$4/xwin-{version}-x86_64-unknown-linux-musl"\n'
                                       'mkdir "$dir"; cp "$XWIN" "$dir/xwin"')
        with self.subTest('xwin fails'):
            result = self.run_bash(ACTION / 'sdk.sh', sdk, XWIN=str(self.root / 'xwin'))
            self.assertEqual((result.returncode, result.stdout), (3, 'ran\n'), result.stderr)
            self.assertEqual([path.name for path in sdk.iterdir()], ['kept'])

    def test_all_tools_come_from_the_release_clang_names(self):
        llvm = self.root / 'llvm-18/bin'
        tools = ('clang', 'lld-link', 'llvm-lib', 'llvm-rc')
        for name in tools:
            self.program(llvm / name)
        clang = self.root / 'clang'
        clang.symlink_to(llvm / 'clang')
        # Another release first on PATH is not used.
        self.program(self.bin / 'clang')
        self.program(self.bin / 'lld-link')
        windows = self.root / 'windows'
        result = self.run_bash(ACTION / 'environment.sh', clang, windows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({path.resolve() for path in (windows / 'bin').iterdir()}, {llvm / name for name in tools})

        (llvm / 'llvm-lib').unlink()
        (self.root / 'env').unlink()
        result = self.run_bash(ACTION / 'environment.sh', clang, windows)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('has no llvm-lib', result.stdout)
        self.assertFalse((self.root / 'env').exists())

        clang.unlink()
        result = self.run_bash(ACTION / 'environment.sh', clang, windows)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'::error::windows-cross-build: {clang} is not an executable file', result.stdout)


if __name__ == '__main__':
    unittest.main()

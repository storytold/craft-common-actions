"""actions/windows-cross-build: what it refuses, its folder, which runs save the SDK, and which LLVM tools it uses.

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
STEPS = yaml.safe_load((ACTION / 'action.yml').read_text(encoding='utf-8'))['runs']['steps']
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

    def check_runner(self, system='Linux', arch='X64', environment='github-hosted', temp='/runner/_temp'):
        """The result of the action's first step and its outputs."""
        script = next(step['run'] for step in STEPS if step.get('id') == 'sdk')
        self.output.write_text('', encoding='utf-8')
        result = self.run_bash('-c', script, RUNNER_OS=system, RUNNER_ARCH=arch, ENVIRONMENT=environment,
                               RUNNER_TEMP=temp)
        lines = self.output.read_text(encoding='utf-8').splitlines()
        return result, dict(line.split('=', 1) for line in lines)

    def test_only_an_x86_64_linux_runner_is_accepted(self):
        for system, arch, accepted in (('Linux', 'X64', True), ('Linux', 'ARM64', False), ('Windows', 'X64', False)):
            with self.subTest(system=system, arch=arch):
                result, outputs = self.check_runner(system, arch)
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)
                self.assertEqual('key' in outputs, accepted)

    def test_runners_that_share_a_machine_use_separate_folders(self):
        def root(**runner):
            result, outputs = self.check_runner(**runner)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return outputs['root']

        # Jobs on GitHub-hosted runners pass builds to each other, and those hold the path.
        self.assertEqual(root(temp='/one/_temp'), root(temp='/two/_temp'))
        for temp in ('/one/_temp', '/two/_temp'):
            self.assertEqual(Path(root(environment='self-hosted', temp=temp)).parent, Path(temp))
        # The other steps take the folder from the first one.
        self.assertNotIn('/var/tmp', str([step for step in STEPS if step.get('id') != 'sdk']))
        for temp in ('/my runner/_temp', '/my;runner/_temp', '/runner[1]/_temp'):
            with self.subTest(temp=temp):
                result, outputs = self.check_runner(environment='self-hosted', temp=temp)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::windows-cross-build needs a runner folder', result.stdout)
                self.assertEqual(outputs, {})

    def test_runs_on_the_default_branch_save_the_sdk(self):
        condition = next(step['if'] for step in STEPS if step.get('uses', '').startswith('actions/cache/save@'))
        source = re.sub(r"'[^']*'|[a-z_]+(?:\.[a-z_-]+)+",
                        lambda match: match[0] if match[0][0] == "'" else f'value[{match[0]!r}]', condition)
        source = source.replace('&&', ' and ').replace('||', ' or ')

        def saves(event, ref='refs/heads/main', hit=''):
            value = {'steps.restore.outputs.cache-hit': hit, 'github.event_name': event, 'github.ref': ref,
                     'github.event.repository.default_branch': 'main'}
            return eval(source, {'__builtins__': {}}, {'value': value, 'format': str.format})

        for event in ('push', 'schedule', 'workflow_dispatch'):
            with self.subTest(event=event):
                self.assertTrue(saves(event))
                self.assertFalse(saves(event, hit='true'))
        for event, ref in (('push', 'refs/heads/release'), ('workflow_dispatch', 'refs/heads/release'),
                           ('workflow_dispatch', 'refs/tags/main'), ('pull_request', 'refs/pull/1/merge'),
                           ('pull_request_target', 'refs/heads/main')):
            with self.subTest(event=event, ref=ref):
                self.assertFalse(saves(event, ref))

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

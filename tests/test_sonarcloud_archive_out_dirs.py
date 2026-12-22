"""Folders a build script writes into OUT_DIR must reach the sharded coverage tests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
BUILD = 'Build instrumented test archive'

# Stands in for cargo: `llvm-cov show-env` and `metadata` answer as the step needs, `nextest list`
# prints $BINARIES, and `nextest archive` copies what cargo-nextest 0.9.150 puts in an archive:
# each OUT_DIR one level deep, then the `archive.include` paths of the tool config.
CARGO = '''#!{python}
import json, os, pathlib, shutil, sys, tomllib
args = sys.argv[1:]
if args[:2] == ['llvm-cov', 'show-env']:
    sys.exit()
if args[0] == 'metadata':
    print(json.dumps(dict(target_directory=os.environ['TARGET'])))
    sys.exit()
binaries = pathlib.Path(os.environ['BINARIES']).read_text()
with open(os.environ['CALLS'], 'a') as calls:
    calls.write(json.dumps(args) + '\\n')
if args[:2] == ['nextest', 'list']:
    print(binaries)
    sys.exit(int(os.environ.get('LIST_STATUS', 0)))
assert args[:2] == ['nextest', 'archive'], args
target, archive = pathlib.Path(os.environ['TARGET']), pathlib.Path(os.environ['ARCHIVE'])
for out in json.loads(binaries)['rust-build-meta']['build-script-out-dirs'].values():
    (archive / out).mkdir(parents=True)
    for file in (pathlib.Path(os.environ.get('CARGO_BUILD_BUILD_DIR', target)) / out).iterdir():
        if file.is_file():
            shutil.copy(file, archive / out)
if '--tool-config-file' in args:
    tool, path = args[args.index('--tool-config-file') + 1].split(':', 1)
    assert tool and os.path.isabs(path), (tool, path)
    for include in tomllib.loads(pathlib.Path(path).read_text())['profile']['default']['archive']['include']:
        assert include['relative-to'] == 'target' and include['depth'] == 'infinite', include
        if (target / include['path']).exists():
            shutil.copytree(target / include['path'], archive / include['path'], dirs_exist_ok=True)
        elif include.get('on-missing') == 'error':
            sys.exit(104)
'''


@unittest.skipUnless(shutil.which('bash') and shutil.which('jq'), 'requires bash and jq')
class ArchiveOutDirTests(unittest.TestCase):
    def setUp(self):
        workflow = yaml.load((ROOT / '.github/workflows/sonarcloud.yml').read_text(),
                             Loader=yaml.BaseLoader)
        self.step = next(step for step in workflow['jobs']['build']['steps'] if step.get('name') == BUILD)
        temp = tempfile.TemporaryDirectory(prefix='sonar out dirs ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / 'target'
        cargo = self.root / 'bin/cargo'
        cargo.parent.mkdir()
        cargo.write_text(CARGO.replace('{python}', sys.executable))
        cargo.chmod(0o755)
        (self.root / 'runner temp').mkdir()

    def build(self, out_dirs, **env):
        (self.root / 'binaries.json').write_text(
            json.dumps({'rust-build-meta': {'build-script-out-dirs': out_dirs}, 'rust-binaries': {}}))
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '-e', '-c', self.step['run']],
            cwd=self.root, capture_output=True, text=True,
            env={**os.environ, 'PATH': f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                 'RUNNER_TEMP': str(self.root / 'runner temp'), 'TARGET': str(self.target),
                 'ARCHIVE': str(self.root / 'archive'), 'BINARIES': str(self.root / 'binaries.json'),
                 'CALLS': str(self.root / 'calls'), 'SQLX_OFFLINE_INPUT': 'false',
                 'CARGO_FEATURES': 'app/extra', **env})

    def calls(self):
        return [json.loads(line) for line in (self.root / 'calls').read_text().splitlines()]

    def test_nested_out_dir_folders_reach_the_archive(self):
        # Both of cargo's build directory layouts: build/<package>/<hash>/out and build/<package>-<hash>/out.
        out_dirs = {'path+file:///app/text#0.1.0': 'debug/build/app-text/aa1e/out',
                    'path+file:///app/ui#0.1.0': 'debug/build/app-ui-4721/out'}
        for out in out_dirs.values():
            font = self.target / out / 'font-folder/bundled/Inter.ttf'
            font.parent.mkdir(parents=True)
            font.write_text('font')
            (self.target / out / 'table.rs').write_text('&[]')
        result = self.build(out_dirs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for out in out_dirs.values():
            self.assertTrue((self.root / 'archive' / out / 'table.rs').is_file())
            self.assertTrue((self.root / 'archive' / out / 'font-folder/bundled/Inter.ttf').is_file())

    def test_a_separate_build_directory_is_built_in_the_target_directory(self):
        out = 'debug/build/app-text/aa1e/out'
        font = self.target / out / 'font-folder/Inter.ttf'
        font.parent.mkdir(parents=True)
        font.write_text('font')
        result = self.build({'path+file:///app/text#0.1.0': out},
                            CARGO_BUILD_BUILD_DIR=str(self.root / 'separate build dir'))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / 'archive' / out / 'font-folder/Inter.ttf').is_file())

    def test_the_listing_selects_the_packages_and_features_the_archive_does(self):
        result = self.build({})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        listed, archived = self.calls()
        selection = ['--workspace', '--features', 'app/extra']
        self.assertEqual(listed[2:5], selection)
        self.assertEqual(archived[2:5], selection)

    def test_a_failed_listing_fails_the_build(self):
        result = self.build({}, LIST_STATUS='101')
        self.assertEqual(result.returncode, 101)
        self.assertEqual(len(self.calls()), 1)


if __name__ == '__main__':
    unittest.main()

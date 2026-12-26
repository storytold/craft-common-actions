"""Exercise disk headroom, input lifetimes and export filters in sharded Sonar coverage."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ('bash', 'jq', 'tar', 'zstd')


@unittest.skipUnless(all(shutil.which(tool) for tool in TOOLS),
                     'requires bash, jq, tar and zstd')
class SonarCloudDiskTests(unittest.TestCase):
    def setUp(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(),
            Loader=yaml.BaseLoader,
        )
        self.steps = workflow['jobs']['sonarcloud']['steps']
        self.cleanup = next(step for step in self.steps
                            if step.get('name') == 'Free disk space')
        self.combine = next(step for step in self.steps
                            if step.get('name') == 'Combine shard coverage')

    def test_cleanup_covers_both_rust_paths_before_downloads(self):
        self.assertEqual(self.cleanup['if'],
                         "steps.token.outputs.available == 'true' && "
                         "hashFiles('Cargo.toml') != ''")
        for name in ('Generate Rust coverage', 'Download shard profiles and archive',
                     'Download test archive'):
            step = next(step for step in self.steps if step.get('name') == name)
            self.assertLess(self.steps.index(self.cleanup), self.steps.index(step))

    def run_shell(self, script, root, **env):
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', script],
            cwd=root, env={**os.environ, **env}, capture_output=True, text=True,
        )

    def test_cleanup_reports_space_and_keeps_the_existing_removal_scope(self):
        # Stub privileged cleanup: this test never deletes runner/system directories.
        with tempfile.TemporaryDirectory(prefix='sonar cleanup ') as temp:
            root = Path(temp)
            for name in ('sudo', 'df'):
                tool = root / name
                tool.write_text('#!/bin/sh\nprintf "%s\\n" "$(basename "$0") $*" >> "$CALLS"\n')
                tool.chmod(0o755)
            calls = root / 'calls'
            result = self.run_shell(
                self.cleanup['run'], root, PATH=f'{root}{os.pathsep}{os.environ["PATH"]}',
                CALLS=str(calls), RUNNER_TEMP=str(root / 'runner temp'),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), [
                f'df -h . {root}/runner temp',
                'sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc '
                '/opt/hostedtoolcache/CodeQL',
                f'df -h . {root}/runner temp',
            ])

    def run_combine(self, failure='', target_dir='/home/runner/work/app/app/target\n', **env):
        with tempfile.TemporaryDirectory(prefix='sonar merge ') as temp:
            root = Path(temp)
            workspace = root / 'workspace'
            workspace.mkdir()
            runner_temp = root / 'runner temp'
            runner_temp.mkdir()
            sentinel = runner_temp / 'keep-unrelated.txt'
            sentinel.write_text('keep')
            profiles = workspace / 'profdata'
            profiles.mkdir()
            for shard in ('1', '2'):
                (profiles / f'shard-{shard}.profdata').write_text(shard)
            archive = workspace / 'archive'
            archive.mkdir()
            (archive / 'rustc-release.txt').write_text('1.99.1\n')
            (archive / 'target-dir.txt').write_text(target_dir)
            source = root / 'source'
            metadata = source / 'target/nextest/binaries-metadata.json'
            metadata.parent.mkdir(parents=True)
            metadata.write_text(json.dumps({'rust-binaries': {
                'test': {'build-platform': 'target', 'binary-path': '/target/debug/test-bin'},
            }, 'rust-build-meta': {'non-test-binaries': {'workspace': [
                {'name': 'desktop', 'kind': 'bin-exe', 'path': 'debug/desktop', 'build-platform': 'target'},
            ]}}}))
            binary = source / 'target/debug/test-bin'
            binary.parent.mkdir(parents=True)
            binary.write_text('test binary')
            (binary.parent / 'desktop').write_text('application binary')
            archive_file = archive / 'nextest-archive.tar.zst'
            subprocess.run(['tar', '--zstd', '-cf', str(archive_file), '-C', str(source),
                            'target'], check=True, capture_output=True)

            tools = root / 'tools'
            tools.mkdir()
            llvm = root / 'toolchain/lib/rustlib/test-host/bin'
            llvm.mkdir(parents=True)
            fake_tool = root / 'fake_tool.py'
            fake_tool.write_text('''#!/usr/bin/env python3
import os, pathlib, subprocess, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
failure = os.environ.get('FAIL_STAGE', '')
with open(os.environ['CALLS'], 'a') as calls:
    calls.write(name + '\\n')
if name == 'rustup':
    print(os.environ['SYSROOT'] if '--print' in args else 'host: test-host')
elif name == 'llvm-profdata':
    assert args[:2] == ['merge', '-sparse'], args
    assert sorted(args[2:4]) == ['profdata/shard-1.profdata', 'profdata/shard-2.profdata'], args
    if failure == 'merge':
        sys.exit(7)
    pathlib.Path(args[args.index('-o') + 1]).write_text('merged profile')
elif name == 'tar':
    assert pathlib.Path('coverage.profdata').is_file()
    assert not list(pathlib.Path('profdata').glob('*.profdata'))
    if failure == 'extract':
        (pathlib.Path(args[args.index('-C') + 1]) / 'partial').write_text('partial extract')
        sys.exit(8)
    sys.exit(subprocess.run([os.environ['REAL_TAR'], *args]).returncode)
elif name == 'llvm-cov':
    app = pathlib.Path(args[args.index('-object') + 1])
    assert app.name == 'desktop' and app.read_text() == 'application binary'
    assert pathlib.Path('coverage.profdata').is_file()
    assert not pathlib.Path('archive/nextest-archive.tar.zst').exists()
    if failure == 'export':
        sys.exit(9)
    [ignore] = [arg.split('=', 1)[1] for arg in args if arg.startswith('-ignore-filename-regex=')]
    pathlib.Path(os.environ['IGNORE_OUT']).write_text(ignore)
    print('TN:\\nSF:src/lib.rs\\nDA:1,2\\nend_of_record')
''')
            fake_tool.chmod(0o755)
            for name in ('rustup', 'tar'):
                (tools / name).symlink_to(fake_tool)
            for name in ('llvm-profdata', 'llvm-cov'):
                (llvm / name).symlink_to(fake_tool)
            calls = root / 'calls'
            ignore = root / 'ignore'
            result = self.run_shell(
                self.combine['run'], workspace,
                COVERAGE_APPLICATION_BINARIES='desktop', PATH=f'{tools}{os.pathsep}{os.environ["PATH"]}', RUNNER_TEMP=str(runner_temp),
                SYSROOT=str(root / 'toolchain'), CALLS=str(calls), FAIL_STAGE=failure,
                REAL_TAR=shutil.which('tar'), COVERAGE_IGNORE='tests/', IGNORE_OUT=str(ignore),
                **env,
            )
            return {
                'result': result,
                'calls': calls.read_text().splitlines(),
                'ignore': ignore.read_text() if ignore.exists() else None,
                'shard_profiles': sorted(path.name for path in profiles.glob('*.profdata')),
                'archive_exists': archive_file.exists(),
                'merged_exists': (workspace / 'coverage.profdata').exists(),
                'extracted': list(runner_temp.glob('coverage-archive*')),
                'sentinel': sentinel.read_text(),
                'lcov': (workspace / 'lcov.info').read_text()
                if (workspace / 'lcov.info').exists() else None,
            }

    def test_profiles_are_released_before_real_archive_extraction(self):
        observed = self.run_combine()
        self.assertEqual(observed['result'].returncode, 0, observed['result'].stderr)
        self.assertLess(observed['calls'].index('llvm-profdata'), observed['calls'].index('tar'))
        self.assertEqual(observed['shard_profiles'], [])
        self.assertFalse(observed['archive_exists'])
        self.assertFalse(observed['merged_exists'])
        self.assertEqual(observed['extracted'], [])
        self.assertEqual(observed['sentinel'], 'keep')
        self.assertEqual(observed['lcov'], 'TN:\nSF:src/lib.rs\nDA:1,2\nend_of_record\n')

    def test_failed_profile_merge_preserves_inputs_and_never_extracts(self):
        observed = self.run_combine('merge')
        self.assertEqual(observed['result'].returncode, 7, observed['result'].stderr)
        self.assertEqual(observed['shard_profiles'], ['shard-1.profdata', 'shard-2.profdata'])
        self.assertTrue(observed['archive_exists'])
        self.assertNotIn('tar', observed['calls'])
        self.assertEqual(observed['extracted'], [])
        self.assertIsNone(observed['lcov'])

    def test_failed_extraction_cleans_only_its_temporary_directory(self):
        observed = self.run_combine('extract')
        self.assertEqual(observed['result'].returncode, 8, observed['result'].stderr)
        self.assertTrue(observed['archive_exists'])
        self.assertTrue(observed['merged_exists'])
        self.assertEqual(observed['extracted'], [])
        self.assertEqual(observed['sentinel'], 'keep')
        self.assertNotIn('llvm-cov', observed['calls'])

    def test_failed_export_cleans_the_expanded_archive(self):
        observed = self.run_combine('export')
        self.assertEqual(observed['result'].returncode, 9, observed['result'].stderr)
        self.assertTrue(observed['merged_exists'])
        self.assertEqual(observed['extracted'], [])
        self.assertEqual(observed['sentinel'], 'keep')

    def test_export_leaves_out_dependency_toolchain_and_build_sources(self):
        # The dots and the space check that the paths are escaped, not read as regex syntax.
        cargo_home, rustup_home = '/home/run.ner/.cargo home', '/home/run.ner/.rustup'
        observed = self.run_combine(target_dir='/home/runner/work/app/app/tar.get\n',
                                    CARGO_HOME=cargo_home, RUSTUP_HOME=rustup_home)
        self.assertEqual(observed['result'].returncode, 0, observed['result'].stderr)
        ws = '/home/runner/work/app/app'

        def ignored(path):
            # llvm-cov reads -ignore-filename-regex as a POSIX extended regex, as grep -E does.
            return subprocess.run(['grep', '-qE', '--', observed['ignore']],
                                  input=path, text=True).returncode == 0

        for path in (f'{cargo_home}/registry/src/index.crates.io-1949cf8c6b5b557f/dep-1.0.0/src/lib.rs',
                     f'{cargo_home}/git/checkouts/dep-0123456789abcdef/6b3a6b8/src/lib.rs',
                     '/rustc/20ddd01b5b1a9f3e0a2c4d6e8f0a1b2c3d4e5f60/library/std/src/io/mod.rs',
                     '/rustc/1.95.0/library/core/src/option.rs',
                     f'{rustup_home}/toolchains/1.95.0-x86_64-unknown-linux-gnu/lib/rustlib/src/lib.rs',
                     f'{ws}/tar.get/debug/build/dep-0123/out/generated.rs',
                     f'{ws}/crates/ui/tests/it.rs'):
            with self.subTest(excluded=path):
                self.assertTrue(ignored(path))
        for path in (f'{ws}/src/lib.rs', f'{ws}/crates/rustc/src/lib.rs',
                     f'{ws}/tar.get-tools/src/lib.rs', f'{ws}/tarXget/debug/out.rs',
                     '/home/runXner/.cargo home/registry/src/lib.rs',
                     f'{ws}/vendored/registry/src/lib.rs'):
            with self.subTest(kept=path):
                self.assertFalse(ignored(path))

    def test_target_dir_that_is_not_one_absolute_path_stops_before_the_merge(self):
        for target_dir in ('target\n', '/a/target\n/b/target\n', '/a/../target\n'):
            with self.subTest(target_dir=target_dir):
                observed = self.run_combine(target_dir=target_dir)
                self.assertEqual(observed['result'].returncode, 1)
                self.assertIn('::error::archive/target-dir.txt must hold one absolute path',
                              observed['result'].stdout)
                self.assertNotIn('llvm-profdata', observed['calls'])
                self.assertEqual(observed['shard_profiles'], ['shard-1.profdata', 'shard-2.profdata'])


if __name__ == '__main__':
    unittest.main()

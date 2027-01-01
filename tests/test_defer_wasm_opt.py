"""actions/defer-wasm-opt: the web job records Trunk's wasm-opt calls and web-optimize runs them."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'actions/defer-wasm-opt/defer_wasm_opt.py'
sys.path.insert(0, str(SCRIPT.parent))
import defer_wasm_opt  # noqa: E402

# Stands in for `trunk build --release` and a packaging script around it. It runs the wasm-opt it
# finds on PATH as Trunk does, or, when that is not the stand-in, "optimizes" the wasm itself the
# way Trunk's own download would. `limit` fails when the wasm is large, as a packaging script's
# size check does; `gzip` compresses the wasm after wasm-opt, as newer Trunk releases can.
FAKE_BUILD = r'''
import base64, gzip, hashlib, os, shutil, subprocess, sys
from pathlib import Path
root, mode = Path(sys.argv[1]), sys.argv[2]
tool = shutil.which('wasm-opt')
deferred = bool(tool) and tool.startswith(os.environ['STATE_DIR'])
with open(root / 'runs.txt', 'a') as f:
    f.write(('deferred' if deferred else 'here') + '\n')
site = root / 'dist' / 'web'
link = {'linked': site, 'linked-dist': site.parent}.get(mode)
if link and not link.is_symlink():
    # A packaging script that keeps the site outside dist/ and links to it.
    (root / 'target' / mode).mkdir(parents=True)
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(root / 'target' / mode, target_is_directory=True)
stage = site / '.stage'
stage.mkdir(parents=True, exist_ok=True)
wasm = stage / 'app-1a2b_bg.wasm'
wasm.write_bytes(b'\0asm unoptimized ' * 100)
out = root / 'target' / 'opt.wasm'
out.parent.mkdir(exist_ok=True)
if deferred:
    version = subprocess.run([tool, '--version'], capture_output=True, text=True, check=True).stdout
    assert version.split(' ')[2] == '133', version
    subprocess.run([tool, f'--output={out}', '-Oz', str(wasm), '--enable-reference-types', '--converge'], check=True)
else:
    out.write_bytes(b'\0asm optimized here')
data = out.read_bytes()
if mode == 'gzip':
    data = gzip.compress(data)
name = 'app-1a2b_bg.wasm'
if mode == 'rename':
    # A post_build hook that names the file after its contents.
    name = 'app-' + hashlib.sha256(data).hexdigest()[:8] + '_bg.wasm'
shutil.rmtree(stage)
(site / name).write_bytes(data)
if mode == 'sidecar':
    # A post_build hook that precompresses the wasm beside it.
    (site / (name + '.gz')).write_bytes(gzip.compress(data))
sri = 'sha384-' + base64.b64encode(hashlib.sha384(data).digest()).decode()
(site / 'index.html').write_text(f'<link rel="preload" href="./{name}" integrity="{sri}">')
if mode == 'limit' and len(data) > 100:
    sys.exit('the wasm is over the size limit')
release = root / 'dist' / 'release'
release.mkdir(parents=True, exist_ok=True)
(release / 'app-web-1.0.zip').write_bytes(data)
'''

# Stands in for Binaryen's wasm-opt in the web-optimize job: writes its arguments beside itself.
FAKE_WASM_OPT = r'''
import sys
from pathlib import Path
Path(__file__).with_name('args.txt').write_text('\n'.join(sys.argv[1:]))
Path(sys.argv[1].removeprefix('--output=')).write_bytes(b'\0asm optimized later')
'''


def sri(data):
    return 'sha384-' + base64.b64encode(hashlib.sha384(data).digest()).decode()


class DeferWasmOptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.root = base / 'app'
        (self.root / 'apps/app-web').mkdir(parents=True)
        (self.root / 'packaging/web').mkdir(parents=True)
        (self.root / 'packaging/web/package.sh').write_text(
            'if [[ "${1:-}" != "--skip-build" ]]; then\n  trunk build --release\nfi\n')
        self.state = base / 'state'
        self.out = base / 'site'
        self.github_output = base / 'output'
        self.github_output.write_text('')
        self.github_env = base / 'env'
        self.github_env.write_text('')
        (base / 'fake_build.py').write_text(FAKE_BUILD)
        self.build_script = base / 'fake_build.py'
        self.tool = base / 'tool' / 'wasm-opt.py'
        self.tool.parent.mkdir()
        self.tool.write_text(FAKE_WASM_OPT)
        self.tool_wrapper = base / 'tool' / 'wasm-opt'
        self.tool_wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.tool}" "$@"\n')
        self.tool_wrapper.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def trunk_toml(self, path='apps/app-web/Trunk.toml', text='[tools]\nwasm_opt = "version_133"\n'):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def run_script(self, *args):
        env = dict(os.environ, GITHUB_OUTPUT=str(self.github_output), GITHUB_ENV=str(self.github_env),
                   STATE_DIR=str(self.state))
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True)

    def prepare(self, enabled='true', trunk='0.21.14'):
        result = self.run_script('prepare', '--state', str(self.state), '--root', str(self.root),
                                 '--trunk-version', trunk, '--enabled', enabled)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'DEFER_WASM_OPT_BUILD={self.state / "build"}', self.github_env.read_text())

    def build(self, mode='plain'):
        env = dict(os.environ, STATE_DIR=str(self.state))
        result = subprocess.run([str(self.state / 'build'), sys.executable, str(self.build_script), str(self.root), mode],
                                env=env, capture_output=True, text=True)
        runs = (self.root / 'runs.txt').read_text().split()
        return result, runs

    def finish(self):
        result = self.run_script('finish', '--state', str(self.state), '--root', str(self.root), '--out', str(self.out))
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split('=', 1) for line in self.github_output.read_text().splitlines())

    def test_the_version_is_the_one_every_trunk_build_runs(self):
        version = defer_wasm_opt.wasm_opt_version
        self.assertEqual(version(self.root, '0.21.14')[0], None)
        self.trunk_toml(text='[build]\ndist = "../../dist/web"\n')
        with mock.patch('shutil.which', return_value=None):
            self.assertEqual(version(self.root, '0.21.14'), ('version_123', ''))
            self.assertIsNone(version(self.root, '0.22.2')[0])
        # Unpinned, Trunk would run a wasm-opt already on PATH.
        with mock.patch('shutil.which', return_value='/usr/local/bin/wasm-opt'):
            self.assertIsNone(version(self.root, '0.21.14')[0])
        self.trunk_toml(path='apps/boot/Trunk.toml')
        self.assertIsNone(version(self.root, '0.21.14')[0])
        self.trunk_toml()
        self.assertEqual(version(self.root, '0.22.2'), ('version_133', ''))
        self.trunk_toml(path='apps/boot/Trunk.toml', text='[tools]\nwasm_opt = "version_123"\n')
        self.assertIsNone(version(self.root, '0.21.14')[0])
        self.trunk_toml(path='apps/boot/Trunk.toml', text='[tools]\nwasm_opt = "latest"\n')
        self.assertIsNone(version(self.root, '0.21.14')[0])
        # A Trunk.toml in the build's output or in a dependency checkout is not one of the app's.
        (self.root / 'apps/boot/Trunk.toml').unlink()
        self.trunk_toml(path='target/x/Trunk.toml', text='[tools]\nwasm_opt = "version_1"\n')
        self.assertEqual(version(self.root, '0.21.14'), ('version_133', ''))
        for guard in ('if [[ "${1:-}" != "--skip-build" ]]; then', 'if [ "${1:-}" != "--skip-build" ]; then'):
            self.assertTrue(defer_wasm_opt.SKIP_BUILD.search(guard), guard)
        self.assertFalse(defer_wasm_opt.SKIP_BUILD.search('# Usage: package.sh [--skip-build]'))
        # Trunk's other configuration formats are not read here.
        self.trunk_toml(path='apps/boot/.trunk.toml', text='[build]\n')
        self.assertIsNone(version(self.root, '0.21.14')[0])

    def test_web_optimize_runs_the_recorded_call_and_updates_the_integrity_value(self):
        self.trunk_toml()
        self.prepare()
        result, runs = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runs, ['deferred'])
        unoptimized = (self.root / 'dist/web/app-1a2b_bg.wasm').read_bytes()
        self.assertIn(b'unoptimized', unoptimized)
        # A loader that names the wasm by digest, itself named by digest in the page.
        loader = f'fetch("./app-1a2b_bg.wasm", {{integrity: "{sri(unoptimized)}"}})'.encode()
        (self.root / 'dist/web/loader.js').write_bytes(loader)
        with open(self.root / 'dist/web/index.html', 'a') as f:
            f.write(f'<script src="./loader.js" integrity="{sri(loader)}"></script>')
        self.assertEqual(self.finish()['deferred'], 'true')
        self.assertFalse((self.root / 'dist').exists())
        self.assertFalse((self.out / 'dist/release').exists())
        self.assertEqual((self.out / 'release-names.txt').read_text(), 'app-web-1.0.zip\n')

        result = self.run_script('replay', '--root', str(self.root), '--out', str(self.out), '--wasm-opt', str(self.tool_wrapper))
        self.assertEqual(result.returncode, 0, result.stderr)
        site = self.root / 'dist/web'
        optimized = (site / 'app-1a2b_bg.wasm').read_bytes()
        self.assertEqual(optimized, b'\0asm optimized later')
        args = (self.tool.parent / 'args.txt').read_text().splitlines()
        self.assertEqual(args[1:], ['-Oz', str(site / 'app-1a2b_bg.wasm'), '--enable-reference-types', '--converge'])
        html = (site / 'index.html').read_text()
        self.assertIn(sri(optimized), html)
        self.assertNotIn(sri(unoptimized), html)
        loader = (site / 'loader.js').read_bytes()
        self.assertIn(sri(optimized).encode(), loader)
        self.assertIn(sri(loader), html)

        (self.root / 'dist/release').mkdir()
        (self.root / 'dist/release/app-web-1.0.zip').write_bytes(b'zip')
        self.assertEqual(self.run_script('check-names', '--root', str(self.root), '--out', str(self.out)).returncode, 0)
        (self.root / 'dist/release/app-web-1.0.zip').rename(self.root / 'dist/release/app-web-0.9.zip')
        self.assertNotEqual(self.run_script('check-names', '--root', str(self.root), '--out', str(self.out)).returncode, 0)

    def test_web_optimize_refuses_a_call_the_stand_in_would_not_record(self):
        self.trunk_toml()
        self.prepare()
        self.assertEqual(self.build()[0].returncode, 0)
        self.assertEqual(self.finish()['deferred'], 'true')
        calls = self.out / 'calls.jsonl'
        record = json.loads(calls.read_text().splitlines()[0])
        for change in ({'flags': ['--symbolmap=/etc/x']}, {'level': '--output=/tmp/x'}, {'version': 'version_1/../x'}):
            with self.subTest(change=change):
                calls.write_text(json.dumps(dict(record, **change)) + '\n')
                result = self.run_script('replay', '--root', str(self.root), '--out', str(self.out), '--wasm-opt', str(self.tool_wrapper))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('would not record', result.stderr)
                self.assertFalse((self.tool.parent / 'args.txt').exists())
                shutil.move(self.root / 'dist', self.out / 'dist')

    def test_web_optimize_refuses_a_recorded_path_outside_the_site(self):
        self.trunk_toml()
        self.prepare()
        self.assertEqual(self.build()[0].returncode, 0)
        self.assertEqual(self.finish()['deferred'], 'true')
        calls = self.out / 'calls.jsonl'
        record = json.loads(calls.read_text().splitlines()[0])
        # The same bytes outside dist/, reached by `..`, by a link in dist/ and by an absolute path.
        outside = self.root / 'outside.wasm'
        outside.write_bytes((self.out / record['site_path']).read_bytes())
        (self.out / 'dist/linked.wasm').symlink_to(outside)
        for site_path in ('dist/../outside.wasm', 'dist/linked.wasm', str(outside)):
            with self.subTest(site_path=site_path):
                calls.write_text(json.dumps(dict(record, site_path=site_path)) + '\n')
                result = self.run_script('replay', '--root', str(self.root), '--out', str(self.out), '--wasm-opt', str(self.tool_wrapper))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('is not the file the web job recorded', result.stderr)
                self.assertFalse((self.tool.parent / 'args.txt').exists())
                shutil.move(self.root / 'dist', self.out / 'dist')

    def test_a_build_that_fails_with_the_stand_in_runs_again_with_wasm_opt_in_the_job(self):
        self.trunk_toml()
        self.prepare()
        result, runs = self.build('limit')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runs, ['deferred', 'here'])
        self.assertIn('::warning::', result.stdout)
        self.assertEqual(self.finish()['deferred'], 'false')
        self.assertTrue((self.root / 'dist/release/app-web-1.0.zip').exists())

    def test_a_wasm_changed_or_renamed_after_wasm_opt_runs_again_with_wasm_opt_in_the_job(self):
        for mode in ('gzip', 'rename', 'sidecar'):
            with self.subTest(mode=mode):
                self.trunk_toml()
                (self.root / 'runs.txt').unlink(missing_ok=True)
                shutil.rmtree(self.root / 'dist', ignore_errors=True)
                self.prepare()
                result, runs = self.build(mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(runs, ['deferred', 'here'])
                self.assertEqual(self.finish()['deferred'], 'false')

    def test_a_site_linked_into_dist_runs_again_with_wasm_opt_in_the_job(self):
        for mode in ('linked', 'linked-dist'):
            with self.subTest(mode=mode):
                self.trunk_toml()
                (self.root / 'runs.txt').unlink(missing_ok=True)
                shutil.rmtree(self.root / 'dist', ignore_errors=True)
                self.prepare()
                result, runs = self.build(mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(runs, ['deferred', 'here'])
                self.assertEqual(self.finish()['deferred'], 'false')

    def test_a_recorded_path_that_is_a_link_to_itself_is_not_in_the_site(self):
        loop = self.root.resolve() / 'dist/app.wasm'
        loop.parent.mkdir()
        loop.symlink_to(loop)
        record = {'size': 4, 'sha256': hashlib.sha256(b'\0asm').hexdigest(), 'site_path': str(loop)}
        self.assertIsNone(defer_wasm_opt.site_path(self.root.resolve(), record))

    def test_a_recorded_path_that_leaves_dist_is_not_in_the_site(self):
        root = self.root.resolve()
        for folder in ('dist/web', 'dist/release', 'target/web'):
            (root / folder).mkdir(parents=True)
            (root / folder / 'app.wasm').write_bytes(b'\0asm')
        record = {'size': 4, 'sha256': hashlib.sha256(b'\0asm').hexdigest()}
        for path, expected in (('dist/web/app.wasm', 'dist/web/app.wasm'), ('dist/../target/web/app.wasm', None),
                               ('dist/web/../release/app.wasm', None)):
            with self.subTest(path=path):
                self.assertEqual(defer_wasm_opt.site_path(root, dict(record, site_path=f'{root}/{path}')), expected)

    def test_without_a_known_version_or_when_turned_off_wasm_opt_stays_in_the_job(self):
        for enabled, trunk in (('false', '0.21.14'), ('true', '0.22.2')):
            with self.subTest(enabled=enabled, trunk=trunk):
                self.trunk_toml(text='[build]\n')
                (self.root / 'runs.txt').unlink(missing_ok=True)
                self.prepare(enabled, trunk)
                result, runs = self.build()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(runs, ['here'])
        # The web-optimize job runs package.sh --skip-build, which this script does not take.
        self.trunk_toml()
        (self.root / 'packaging/web/package.sh').write_text('# Usage: package.sh [--skip-build]\ntrunk build --release\n')
        (self.root / 'runs.txt').unlink(missing_ok=True)
        self.prepare()
        self.assertEqual(self.build()[1], ['here'])

    def test_a_failing_build_still_fails(self):
        self.trunk_toml()
        self.prepare()
        env = dict(os.environ, STATE_DIR=str(self.state))
        result = subprocess.run([str(self.state / 'build'), sys.executable, '-c', 'raise SystemExit(3)'],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 3)

    def test_the_stand_in_refuses_arguments_trunk_does_not_pass(self):
        self.trunk_toml()
        self.prepare()
        wasm = self.root / 'in.wasm'
        wasm.write_bytes(b'\0asm')
        env = dict(os.environ, DEFER_WASM_OPT_STATE=str(self.state))
        output = f'--output={self.root / "o.wasm"}'
        staged = self.root / 'dist/web/.stage/app_bg.wasm'
        staged.parent.mkdir(parents=True)
        staged.write_bytes(b'\0asm')
        # Trunk's argument order; a file Trunk has staged; a file outside Trunk's staging folder;
        # flags that name files the web-optimize job does not have.
        for args in (['-Oz', str(wasm), '-o', 'out.wasm'], [output, '-Oz', 'missing.wasm'], [output, '-Oz', str(wasm)],
                     [output, '-Oz', str(staged), '--input-source-map', 'app.wasm.map'],
                     [output, '-Oz', str(staged), '--symbolmap=symbols.txt']):
            with self.subTest(args=args):
                result = subprocess.run([str(self.state / 'bin/wasm-opt'), *args], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
        self.assertFalse((self.state / 'calls.jsonl').exists())


if __name__ == '__main__':
    unittest.main()

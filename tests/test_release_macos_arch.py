"""release.yml's macos-architectures input: per-arch macOS legs with backward-compatible universal default."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/release.yml'
DATA = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
INPUTS = DATA['on']['workflow_call']['inputs']
MACOS = DATA['jobs']['macos']
STEPS = MACOS['steps']


def step(name):
    return next(s for s in STEPS if s.get('name') == name)


def eval_targets_expr(expr, arch):
    """Evaluate release.yml's macOS rust-channel target expression for a given matrix.arch."""
    prefix, suffix = '${{', '}}'
    assert expr.startswith(prefix) and expr.endswith(suffix), expr
    body = expr[len(prefix):-len(suffix)].strip()
    # Evaluate the exact conditional expression shape used in release.yml.
    if body == (
        "matrix.arch == 'aarch64' && 'aarch64-apple-darwin' || "
        "(matrix.arch == 'x86_64' && 'x86_64-apple-darwin' || 'aarch64-apple-darwin, x86_64-apple-darwin')"
    ):
        if arch == 'aarch64':
            return 'aarch64-apple-darwin'
        if arch == 'x86_64':
            return 'x86_64-apple-darwin'
        return 'aarch64-apple-darwin, x86_64-apple-darwin'
    raise AssertionError(f'unexpected targets expression: {expr}')


class MacosArchitecturesTests(unittest.TestCase):
    def test_input_defaults_to_universal_only_for_backward_compatibility(self):
        spec = INPUTS['macos-architectures']
        self.assertEqual(spec['type'], 'string')
        self.assertEqual(spec['required'], 'false')
        self.assertEqual(json.loads(spec['default']), ['universal'])

    def test_macos_job_uses_matrix_and_per_arch_artifact_and_cache_keys(self):
        self.assertEqual(MACOS['name'], 'macOS ${{ matrix.arch }}')
        self.assertEqual(MACOS['strategy']['fail-fast'], 'false')
        self.assertEqual(MACOS['strategy']['matrix']['arch'], '${{ fromJSON(inputs.macos-architectures) }}')

        rust_step = next(s for s in STEPS if s.get('id') == 'rust')
        targets_expr = rust_step['with']['targets']
        self.assertEqual(eval_targets_expr(targets_expr, 'aarch64'), 'aarch64-apple-darwin')
        self.assertEqual(eval_targets_expr(targets_expr, 'x86_64'), 'x86_64-apple-darwin')
        self.assertEqual(eval_targets_expr(targets_expr, 'universal'), 'aarch64-apple-darwin, x86_64-apple-darwin')

        cache_step = next(s for s in STEPS if s.get('uses', '').startswith('Swatinem/rust-cache@'))
        self.assertEqual(cache_step['with']['key'], 'release-macos-${{ matrix.arch }}')

        upload_step = next(s for s in STEPS if s.get('uses', '').startswith('actions/upload-artifact@'))
        self.assertEqual(upload_step['with']['name'], 'release-macos-${{ matrix.arch }}')

    def test_architecture_check_accepts_supported_values_and_rejects_others(self):
        check = step('Check the macOS architecture')
        self.assertEqual(check['env']['ARCH'], '${{ matrix.arch }}')
        self.assertNotIn('${{', check['run'])

        for valid in ('universal', 'aarch64', 'x86_64'):
            with self.subTest(arch=valid):
                result = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', check['run']],
                    env=dict(os.environ, ARCH=valid),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        for invalid in ('', 'arm64', 'x64', 'aarch64; echo pwned', '$(id)'):
            with self.subTest(arch=invalid):
                result = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', check['run']],
                    env=dict(os.environ, ARCH=invalid),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::unsupported macOS architecture', result.stdout)

    def test_package_and_verify_steps_forward_matrix_arch(self):
        pkg_step = step('Build, sign, notarize')
        verify_step = step('Verify signatures and notarization')
        self.assertEqual(pkg_step['env']['MACOS_ARCH'], '${{ matrix.arch }}')
        self.assertEqual(verify_step['env']['MACOS_ARCH'], '${{ matrix.arch }}')
        self.assertNotIn('${{', pkg_step['run'])
        self.assertNotIn('${{', verify_step['run'])

        for arch in ('universal', 'aarch64', 'x86_64'):
            for split_build in ('false', 'true'):
                with self.subTest(arch=arch, split_build=split_build), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    macos_dir = root / 'packaging/macos'
                    macos_dir.mkdir(parents=True)
                    for name in ('package.sh', 'verify.sh'):
                        script = macos_dir / name
                        script.write_text(
                            f'#!{sys.executable}\n'
                            'import json, sys\n'
                            'from pathlib import Path\n'
                            f'Path({name!r} + ".json").write_text(json.dumps(sys.argv[1:]))\n'
                        )
                        script.chmod(0o755)

                    env = dict(os.environ, MACOS_ARCH=arch, SPLIT_BUILD=split_build)
                    pkg_res = subprocess.run(['bash', '-euo', 'pipefail', '-c', pkg_step['run']],
                                             cwd=root, env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(pkg_res.returncode, 0, pkg_res.stdout + pkg_res.stderr)
                    expected_pkg = ['--arch', arch] + (['--skip-build'] if split_build == 'true' else [])
                    self.assertEqual(json.loads((root / 'package.sh.json').read_text()), expected_pkg)

                    ver_res = subprocess.run(['bash', '-euo', 'pipefail', '-c', verify_step['run']],
                                             cwd=root, env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(ver_res.returncode, 0, ver_res.stdout + ver_res.stderr)
                    self.assertEqual(json.loads((root / 'verify.sh.json').read_text()), ['--arch', arch])

    def test_split_build_downloads_and_verifies_only_selected_architecture(self):
        dl_arm = step('Download Apple Silicon binaries')
        dl_x64 = step('Download Intel binaries')
        verify = step('Verify architecture inputs')

        self.assertEqual(dl_arm['if'], "inputs.macos-split-build && (matrix.arch == 'universal' || matrix.arch == 'aarch64')")
        self.assertEqual(dl_x64['if'], "inputs.macos-split-build && (matrix.arch == 'universal' || matrix.arch == 'x86_64')")
        self.assertEqual(verify['env']['MACOS_ARCH'], '${{ matrix.arch }}')
        self.assertNotIn('${{', verify['run'])

        for arch, expected_triples in (
            ('aarch64', [('aarch64-apple-darwin', 'arm64')]),
            ('x86_64', [('x86_64-apple-darwin', 'x86_64')]),
            ('universal', [('aarch64-apple-darwin', 'arm64'), ('x86_64-apple-darwin', 'x86_64')]),
        ):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tools = root / 'tools'
                tools.mkdir()
                lipo = tools / 'lipo'
                lipo.write_text(
                    f'#!{sys.executable}\n'
                    'import json, sys\n'
                    'from pathlib import Path\n'
                    'log = Path("lipo.log")\n'
                    'with log.open("a") as fh:\n'
                    '    fh.write(json.dumps(sys.argv[1:]) + "\\n")\n'
                )
                lipo.chmod(0o755)
                for triple, _ in expected_triples:
                    rel = root / 'target' / triple / 'release'
                    rel.mkdir(parents=True)
                    for binary in ('demo', 'demo-cli'):
                        (rel / binary).write_bytes(b'bin')

                env = dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}",
                           APP_NAME='demo', MACOS_ARCH=arch)
                res = subprocess.run(['bash', '-euo', 'pipefail', '-c', verify['run']],
                                     cwd=root, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                calls = [json.loads(line) for line in (root / 'lipo.log').read_text().splitlines()]
                expected_calls = [
                    [f'target/{triple}/release/{binary}', '-verify_arch', lipo_arch]
                    for binary in ('demo', 'demo-cli')
                    for triple, lipo_arch in expected_triples
                ]
                self.assertEqual(calls, expected_calls)

    def test_version_job_validates_macos_architectures_early(self):
        version_steps = DATA['jobs']['version']['steps']
        validate = next(s for s in version_steps if s.get('name') == 'Validate macos-architectures')
        self.assertNotIn('if', validate)
        self.assertEqual(validate['env']['MACOS_ARCHITECTURES'], '${{ inputs.macos-architectures }}')
        self.assertNotIn('${{', validate['run'])

        for valid in (
            '["universal"]',
            '["aarch64","x86_64"]',
            '["aarch64","x86_64","universal"]',
        ):
            with self.subTest(valid=valid):
                res = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', validate['run']],
                    env=dict(os.environ, MACOS_ARCHITECTURES=valid),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        for invalid in (
            'not-json',
            '[]',
            '{}',
            '[123]',
            '["arm64"]',
            '["aarch64","aarch64"]',
            '["universal","x64"]',
        ):
            with self.subTest(invalid=invalid):
                res = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', validate['run']],
                    env=dict(os.environ, MACOS_ARCHITECTURES=invalid),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn('::error::', res.stdout)

    def test_packaged_filename_check_prevents_cross_leg_collisions(self):
        check = step('Check packaged macOS filenames')
        self.assertEqual(check['env']['MACOS_ARCH'], '${{ matrix.arch }}')
        self.assertNotIn('${{', check['run'])

        for arch in ('aarch64', 'x86_64', 'universal'):
            with self.subTest(ok_arch=arch), tempfile.TemporaryDirectory() as directory:
                dist = Path(directory) / 'dist/release'
                dist.mkdir(parents=True)
                (dist / f'demo-1.0.0-macos-{arch}.dmg').write_bytes(b'dmg')
                (dist / f'demo-cli-1.0.0-macos-{arch}.zip').write_bytes(b'zip')
                res = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', check['run']],
                    cwd=directory,
                    env=dict(os.environ, MACOS_ARCH=arch),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        for bad_name in ('demo-1.0.0-macos-universal.dmg', 'demo-1.0.0-macos-x86_64.dmg', 'demo-1.0.0.dmg'):
            with self.subTest(bad_name=bad_name), tempfile.TemporaryDirectory() as directory:
                dist = Path(directory) / 'dist/release'
                dist.mkdir(parents=True)
                (dist / 'demo-1.0.0-macos-aarch64.dmg').write_bytes(b'dmg')
                (dist / bad_name).write_bytes(b'bad')
                res = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', check['run']],
                    cwd=directory,
                    env=dict(os.environ, MACOS_ARCH='aarch64'),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("does not contain '-macos-aarch64.'", res.stdout)

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'dist/release').mkdir(parents=True)
            res = subprocess.run(
                ['bash', '-euo', 'pipefail', '-c', check['run']],
                cwd=directory,
                env=dict(os.environ, MACOS_ARCH='aarch64'),
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('dist/release is empty', res.stdout)


if __name__ == '__main__':
    unittest.main()

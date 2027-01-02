"""release.yml's macos-architectures input: per-arch macOS legs with backward-compatible universal default."""
import hashlib
import json
import os
import platform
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

        upload_step = step('Upload macOS release package')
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

        result = subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', validate['run']],
            env=dict(os.environ, MACOS_ARCHITECTURES='["aarch64"]', REGRESSION_MANIFEST='catalog.json'),
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('requires a universal macOS package', result.stdout)

    def test_staged_release_check_runs_before_the_draft_and_blocks_a_failed_package(self):
        check = step('Check the staged macOS release')
        evidence_upload = step('Upload macOS regression evidence')
        upload = step('Upload macOS release package')
        draft = DATA['jobs']['release']
        version_steps = DATA['jobs']['version']['steps']
        prepare = next(s for s in version_steps if s.get('name') == 'Validate macOS regression catalog')
        resolve = next(s for s in version_steps if s.get('id') == 'v')
        self.assertLess(version_steps.index(prepare), version_steps.index(resolve))
        self.assertIn('version', DATA['jobs']['macos-build']['needs'])
        self.assertIn('preflight-release', prepare['run'])
        self.assertLess(STEPS.index(check), STEPS.index(evidence_upload))
        self.assertLess(STEPS.index(evidence_upload), STEPS.index(upload))
        self.assertEqual(evidence_upload['with']['name'], 'macos-regression-results-${{ github.run_attempt }}')
        self.assertEqual(evidence_upload['with']['path'], '${{ steps.macos-regression.outputs.evidence-path }}')
        self.assertNotIn('if', upload)
        self.assertIn("steps.macos-regression.outputs.approved-candidate", upload['with']['overwrite'])
        self.assertIn("matrix.arch == 'universal'", check['if'])
        self.assertIn('exec python3 -B', check['run'])
        self.assertIn('macos', draft['needs'])
        self.assertIn('package-regression', draft['needs'])
        self.assertIn('web-optimize', draft['needs'])
        self.assertEqual(MACOS['outputs']['approved-regression-candidate'], '${{ steps.macos-regression.outputs.approved-candidate }}')

        system = platform.system()
        host = 'macos' if system == 'Darwin' else system.lower()
        machine = platform.machine().lower()
        arch = {'aarch64': 'arm64', 'amd64': 'x64', 'x86_64': 'x64', 'i386': 'x86', 'i686': 'x86'}.get(machine, machine)
        adapter = """
import json
import os
from pathlib import Path
import sys

passed = Path(sys.argv[1]).read_bytes() == b"valid demo package"
result = {"version": 1, "status": "passed", "measurements": {"launch-time": {"unit": "ms", "samples": [8, 9, 10]}}} if passed else {
    "version": 1, "status": "failed", "message": "demo package failed its check"
}
Path(os.environ["CRAFT_REGRESSION_RESULT"]).write_text(json.dumps(result))
sys.exit(int(not passed))
"""
        catalog = {
            'version': 1,
            'app': 'demo',
            'targets': {'macos-arm64': {'host_os': host, 'host_arch': arch}},
            'interactions': {'launch': {'cli': ['macos-arm64']}},
            'scenarios': {
                'launch': {
                    'profiles': ['release'], 'targets': ['macos-arm64'], 'timeout_seconds': 10,
                    'covers': [{'interaction': 'launch', 'entry_point': 'cli'}],
                    'artifacts': ['macos-universal-dmg'], 'adapter_files': ['probe.py'],
                    'command': ['{python}', '-B', 'probe.py', '{artifact:macos-universal-dmg}'],
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', root], check=True)
            subprocess.run(
                ['git', '-C', root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture', '--allow-empty'],
                check=True,
            )
            (root / 'release-regression-tooling').symlink_to(ROOT, target_is_directory=True)
            (root / 'probe.py').write_text(adapter, encoding='utf-8')
            catalog_path = root / 'catalog.json'
            catalog['targets']['macos-arm64'] = {'host_os': 'macos', 'host_arch': 'arm64'}
            catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
            preflight = subprocess.run(
                ['bash', '-euo', 'pipefail', '-c', prepare['run']],
                cwd=root, env=dict(os.environ, REGRESSION_MANIFEST='catalog.json', APP_NAME='demo'),
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(preflight.returncode, 0, preflight.stderr)
            self.assertFalse((root / 'dist').exists())

            configure = next(s for s in version_steps if s.get('name') == 'Validate release regression configuration')
            oci = root / 'packaging/linux/flatpak-oci.sh'
            oci.parent.mkdir(parents=True)
            oci.touch(mode=0o755)
            config_output = root / 'config-output'
            config_env = dict(os.environ, APP_NAME='demo', GITHUB_REPOSITORY='storytold/demo',
                              RUNNER_TEMP=str(root), GITHUB_OUTPUT=str(config_output),
                              CRAFT_RELEASE_MANIFESTS='{"macos-arm64": "catalog.json"}',
                              LEGACY_MACOS_MANIFEST='', REGRESSION_RUNNER_CLASS='fixture', REGRESSION_BASELINE='')
            macos_catalog = {'macos-arm64': 'catalog.json'}
            for event, dry_run, staged, catalogs, allowed in (
                ('schedule', 'true', 'false', macos_catalog, True),
                ('workflow_dispatch', 'false', 'false', macos_catalog, False),
                ('workflow_dispatch', 'false', 'true', macos_catalog, True),
                ('workflow_dispatch', 'false', 'false', {}, True),
            ):
                with self.subTest(event=event, dry_run=dry_run, staged=staged, catalogs=catalogs):
                    config_output.unlink(missing_ok=True)
                    result = subprocess.run(
                        ['bash', '-euo', 'pipefail', '-c', configure['run']], cwd=root,
                        env=dict(config_env, GITHUB_EVENT_NAME=event, CRAFT_RELEASE_DRY_RUN=dry_run,
                                 CRAFT_STAGE_FLATPAK_OCI=staged, CRAFT_RELEASE_MANIFESTS=json.dumps(catalogs)),
                        capture_output=True, text=True, timeout=10,
                    )
                    if allowed:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        plan = dict(line.split('=', 1) for line in config_output.read_text().splitlines())
                        self.assertEqual(json.loads(plan['package-manifests']), catalogs)
                        self.assertEqual(bool(plan['package-matrix']), bool(catalogs) and dry_run == 'false')
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('set stage-flatpak-oci', result.stderr)
                        self.assertFalse(config_output.exists())

            catalog['targets']['macos-arm64'] = {'host_os': host, 'host_arch': arch}
            catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
            stage = root / 'dist/release'
            stage.mkdir(parents=True)
            runner_temp = root / 'runner temp'
            runner_temp.mkdir()
            old_evidence = root / 'macos-regression-results'
            old_evidence.mkdir()
            (old_evidence / 'report.json').write_text('old evidence', encoding='utf-8')
            env = dict(os.environ, REGRESSION_MANIFEST='catalog.json', REGRESSION_RUNNER_CLASS='fixture',
                       GITHUB_STEP_SUMMARY=str(runner_temp / 'summary.md'),
                       RUNNER_TEMP=str(runner_temp))

            package = stage / 'demo-macos-universal.dmg'
            observed_paths = set()
            for expected, payload in [(2, None), (0, b'valid demo package'), (1, b'invalid demo package')]:
                with self.subTest(exit_code=expected):
                    step_output = runner_temp / f'step-output-{expected}'
                    if payload is not None:
                        package.write_bytes(payload)
                    result = subprocess.run(
                        ['bash', '-euo', 'pipefail', '-c', check['run']],
                        cwd=root, env=dict(env, GITHUB_OUTPUT=str(step_output)),
                        capture_output=True, text=True, timeout=20,
                    )
                    outputs = dict(line.split('=', 1) for line in step_output.read_text(encoding='utf-8').splitlines())
                    evidence = Path(outputs.pop('evidence-path'))
                    self.assertEqual(evidence.parent.parent, runner_temp)
                    self.assertNotIn(evidence, observed_paths)
                    observed_paths.add(evidence)
                    stderr_log = evidence / 'launch/stderr.log'
                    details = result.stdout + result.stderr
                    if stderr_log.is_file():
                        details += stderr_log.read_text(encoding='utf-8')
                    self.assertEqual(result.returncode, expected, details)
                    if payload is None:
                        problem = json.loads((evidence / 'preflight-error.json').read_text(encoding='utf-8'))
                        self.assertIn('found 0', problem['message'])
                        self.assertFalse((evidence / 'release-decision.json').exists())
                    else:
                        decision = json.loads((evidence / 'release-decision.json').read_text(encoding='utf-8'))
                        self.assertEqual((decision['allowed'], decision['required']), (expected == 0, 1))
                        receipt = json.loads((evidence / 'candidate.json').read_text(encoding='utf-8'))
                        self.assertEqual(receipt['artifacts']['macos-universal-dmg']['path'], package.name)
                    if expected == 0:
                        self.assertEqual(json.loads(outputs.pop('approved-candidate')), receipt)
                        (root / 'baseline.json').write_bytes((evidence / 'report.json').read_bytes())
                    else:
                        self.assertNotIn('approved-candidate', outputs)
                    self.assertFalse(outputs)

            self.assertEqual((old_evidence / 'report.json').read_text(encoding='utf-8'), 'old evidence')

            catalog['scenarios']['launch']['budgets'] = [{
                'metric': 'launch-time', 'unit': 'ms', 'statistic': 'p95', 'min_samples': 3, 'mode': 'required',
                'max_regression_percent': 20,
            }]
            catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
            package.write_bytes(b'valid demo package')
            step_output = runner_temp / 'step-output-paired'
            paired = subprocess.run(
                ['bash', '-euo', 'pipefail', '-c', check['run']], cwd=root,
                env=dict(env, GITHUB_OUTPUT=str(step_output), REGRESSION_BASELINE='baseline.json'),
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(paired.returncode, 0, paired.stdout + paired.stderr)
            outputs = dict(line.split('=', 1) for line in step_output.read_text(encoding='utf-8').splitlines())
            decision = json.loads((Path(outputs['evidence-path']) / 'release-decision.json').read_bytes())
            budget = decision['required_cases'][0]['evidence']['budgets'][0]
            self.assertEqual((budget['status'], budget['baseline'], budget['actual']), ('passed', 10, 10))

            mac = json.loads(outputs['approved-candidate'])
            linux_artifact = {
                'linux-x64-appimage': {'path': 'demo.AppImage', 'sha256': hashlib.sha256(b'linux').hexdigest()},
            }
            linux = dict(mac, artifacts=linux_artifact)
            legacy_gate = next(s for s in draft['steps'] if s.get('name') == 'Require approved regression evidence')
            for approval in ('', json.dumps(mac)):
                with self.subTest(legacy_approval=bool(approval)):
                    legacy = subprocess.run(
                        ['bash', '-euo', 'pipefail', '-c', legacy_gate['run']], cwd=root,
                        env=dict(env, APPROVED_CANDIDATE=approval), capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(legacy.returncode, int(not approval), legacy.stderr)
                    if not approval:
                        self.assertIn('produced no approved candidate', legacy.stderr)

            combine = next(s for s in draft['steps'] if s.get('name') == 'Combine approved package inventories')
            approvals = runner_temp / 'approvals'
            for legacy, catalogs, mac_approval, linux_approval, expected, missing in (
                ('catalog.json', {'linux-x64': 'linux.json'}, mac, linux,
                 {**mac['artifacts'], **linux_artifact}, ''),
                ('', {'macos-arm64': 'catalog.json', 'linux-x64': 'linux.json'}, mac, linux,
                 {**mac['artifacts'], **linux_artifact}, ''),
                ('', {'macos-arm64': 'catalog.json', 'linux-x64': 'linux.json'}, None, linux, None, 'macos-arm64'),
                ('', {'macos-arm64': 'catalog.json', 'linux-x64': 'linux.json'}, mac, None, None, 'linux-x64'),
                ('catalog.json', {'linux-x64': 'linux.json'}, None, linux, None, 'macos-arm64'),
            ):
                with self.subTest(legacy=legacy, missing=missing):
                    for target, inventory in (('macos-arm64', mac_approval if not legacy else None),
                                              ('linux-x64', linux_approval)):
                        path = approvals / f'approval-{target}.json'
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if inventory:
                            path.write_text(json.dumps(inventory), encoding='utf-8')
                        else:
                            path.unlink(missing_ok=True)
                    step_output = runner_temp / 'draft-step-output'
                    step_output.unlink(missing_ok=True)
                    result = subprocess.run(
                        ['bash', '-euo', 'pipefail', '-c', combine['run']], cwd=root,
                        env=dict(env, APP_NAME='demo', GITHUB_SHA=mac['revision'], GITHUB_OUTPUT=str(step_output),
                                 CRAFT_RELEASE_MANIFESTS=json.dumps(catalogs), LEGACY_MACOS_MANIFEST=legacy,
                                 CRAFT_APPROVALS_DIR=str(approvals),
                                 APPROVED_LEGACY_MACOS=json.dumps(mac_approval) if legacy and mac_approval else ''),
                        capture_output=True, text=True, timeout=10,
                    )
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f'{missing} produced no approved candidate', result.stderr)
                        self.assertFalse(step_output.exists())
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        key, value = step_output.read_text(encoding='utf-8').split('=', 1)
                        self.assertEqual(key, 'approved-candidate')
                        self.assertEqual(json.loads(value), dict(mac, artifacts=expected))

    def test_downloaded_appimage_worker_restores_execute_mode_and_reports_the_verdict(self):
        host = 'macos' if platform.system() == 'Darwin' else platform.system().lower()
        machine = platform.machine().lower()
        arch = {'aarch64': 'arm64', 'amd64': 'x64', 'x86_64': 'x64'}.get(machine, machine)
        target = f'linux-{arch}'
        artifact = f'{target}-appimage'
        check = next(s for s in DATA['jobs']['package-regression']['steps'] if s.get('id') == 'check')
        catalog = {
            'version': 1,
            'app': 'demo',
            'targets': {target: {'host_os': host, 'host_arch': arch}},
            'interactions': {'launch': {'cli': [target]}},
            'scenarios': {'launch': {
                'profiles': ['release'], 'targets': [target], 'timeout_seconds': 10,
                'covers': [{'interaction': 'launch', 'entry_point': 'cli'}],
                'artifacts': [artifact], 'executables': [artifact],
                'adapter_files': ['probe.sh'],
                'command': ['bash', 'probe.sh', '{artifact:' + artifact + '}'],
            }},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '-q', root], check=True)
            subprocess.run(
                ['git', '-C', root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 '-c', 'commit.gpgSign=false', 'commit', '-qm', 'fixture', '--allow-empty'],
                check=True,
            )
            (root / 'release-regression-tooling').symlink_to(ROOT, target_is_directory=True)
            (root / 'catalog.json').write_text(json.dumps(catalog), encoding='utf-8')
            (root / 'probe.sh').write_text(
                'set -euo pipefail\n'
                'if [[ "$("$1")" == "demo 1.0.0" ]]; then\n'
                '  printf \'{"version":1,"status":"passed"}\n\' >"$CRAFT_REGRESSION_RESULT"\n'
                'else\n'
                '  printf \'{"version":1,"status":"failed","message":"unexpected package version"}\n\' '
                '>"$CRAFT_REGRESSION_RESULT"\n'
                '  exit 1\n'
                'fi\n',
                encoding='utf-8',
            )
            downloads = root / 'downloaded artifacts'
            downloads.mkdir()
            (downloads / 'other-package.tar.gz').touch()
            package = downloads / 'demo.AppImage'
            for version, passed in [('1.0.0', True), ('0.9.0', False)]:
                with self.subTest(version=version):
                    payload = f'#!/bin/sh\nprintf "demo {version}\n"\n'.encode()
                    package.write_bytes(payload)
                    package.chmod(0o644)
                    self.assertFalse(os.access(package, os.X_OK))
                    step_output = root / f'output-{version}'
                    result = subprocess.run(
                        ['bash', '-euo', 'pipefail', '-c', check['run']], cwd=root,
                        env=dict(os.environ, RUNNER_OS='macOS' if host == 'macos' else 'Linux',
                                 CRAFT_TARGET=target, REGRESSION_MANIFEST='catalog.json',
                                 CRAFT_ARTIFACTS_DIR=str(downloads), RUNNER_TEMP=str(root),
                                 GITHUB_OUTPUT=str(step_output), GITHUB_STEP_SUMMARY=str(root / 'summary')),
                        capture_output=True, text=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, int(not passed), result.stdout + result.stderr)
                    self.assertTrue(os.access(package, os.X_OK))
                    outputs = dict(line.split('=', 1) for line in step_output.read_text().splitlines())
                    evidence = Path(outputs['evidence-path'])
                    decision = json.loads((evidence / 'release-decision.json').read_bytes())
                    self.assertEqual(decision['allowed'], passed)
                    self.assertTrue((evidence / 'report.json').is_file())
                    if passed:
                        expected = {artifact: {'path': package.name, 'sha256': hashlib.sha256(payload).hexdigest()}}
                        self.assertEqual(json.loads(Path(outputs['approval-path']).read_text())['artifacts'], expected)
                    else:
                        self.assertNotIn('approval-path', outputs)
                        self.assertIn('unexpected package version', (evidence / 'report.json').read_text())

    def test_draft_checksum_step_requires_the_tested_revision_and_downloaded_bytes(self):
        action_dir = ROOT / 'actions/draft-release'
        action = yaml.load((action_dir / 'action.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
        steps = action['runs']['steps']
        check = next(s for s in steps if s.get('name') == 'Compute checksums')
        upload = next(s for s in steps if s.get('name') == 'Create or update draft release')
        self.assertLess(steps.index(check), steps.index(upload))

        revision = 'a' * 40
        tested_bytes = b'tested demo package'
        ordinary = 'demo-macos-universal.dmg'
        for filename, payload, source, existing, error in [
            (ordinary, tested_bytes, revision, False, ''),
            (ordinary, b'different downloaded bytes', revision, False, 'release SHA-256 differs'),
            (ordinary, None, revision, False, 'found 0'),
            (ordinary, tested_bytes, 'b' * 40, False, 'differs from the release source revision'),
            (ordinary, tested_bytes, revision, True, 'already contain SHA256SUMS.txt'),
        ]:
            with self.subTest(filename=filename, payload=payload, source=source), tempfile.TemporaryDirectory() as directory:
                artifacts = Path(directory)
                summary = artifacts / '.summary.md'
                candidate = {
                    'version': 1, 'app': 'demo', 'revision': revision,
                    'artifacts': {'macos-universal-dmg': {'path': filename, 'sha256': hashlib.sha256(tested_bytes).hexdigest()}},
                }
                env = dict(os.environ, GITHUB_ACTION_PATH=str(action_dir), SIGNING_ENABLED='false',
                           TESTED_CANDIDATE=json.dumps(candidate), RUNNER_TEMP=directory, GITHUB_STEP_SUMMARY=str(summary))
                (artifacts / 'untested.zip').touch()
                if existing:
                    (artifacts / 'SHA256SUMS.txt').write_text('staged checksum data\n', encoding='utf-8')
                if payload is not None:
                    (artifacts / filename).write_bytes(payload)
                result = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', check['run']],
                    cwd=artifacts, env=dict(env, GITHUB_SHA=source),
                    capture_output=True, text=True, timeout=10,
                )
                if error:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(error, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('Verified 1 tested release assets against SHA256SUMS', result.stdout)
                    self.assertIn('Other checksummed files outside the regression gate', summary.read_text())
                    self.assertIn('untested.zip', summary.read_text())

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

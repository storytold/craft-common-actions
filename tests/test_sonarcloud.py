"""Exercise the reusable SonarCloud workflow's project-key trust boundary."""

import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class SonarCloudTests(unittest.TestCase):
    def setUp(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(),
            Loader=yaml.BaseLoader,
        )
        self.steps = workflow['jobs']['sonarcloud']['steps']
        self.validation = next(step for step in self.steps if step.get('id') == 'project')
        self.scan = next(step for step in self.steps
                         if step.get('uses', '').startswith('step-security/sonarqube-scan-action@'))

    def run_step(self, step, **env):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'output'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', step['run']],
                cwd=temp,
                env={**os.environ, **step.get('env', {}), **env, 'GITHUB_OUTPUT': str(output)},
                capture_output=True,
                text=True,
            )
            return result, output.read_text() if output.exists() else ''

    def test_valid_project_keys_are_preserved(self):
        for key in ('storytold_pdfcraft', 'storytold_craft-common-actions', 'Org:app_1.2-3'):
            with self.subTest(key=key):
                result, output = self.run_step(self.validation, PROJECT_KEY=key)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, f'key={key}\ncpd=**/i18n/**\n')

    def test_invalid_keys_cannot_publish_scanner_arguments(self):
        for key in (
            '', '-Dsonar.host.url=https://attacker.invalid',
            '-leading-dash', 'key -Dsonar.host.url=https://attacker.invalid',
            'key\t-Dsonar.host.url=https://attacker.invalid',
            'key\n-Dsonar.host.url=https://attacker.invalid',
            'key\r\nkey=other', 'key" -Dsonar.host.url="https://attacker.invalid',
            "key' -Dsonar.host.url='https://attacker.invalid",
            'key\\ value', '$(touch injected)', '`touch injected`', 'key/other',
            'a' * 401,
        ):
            with self.subTest(key=key):
                result, output = self.run_step(self.validation, PROJECT_KEY=key)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)
                self.assertEqual(output, '')

    def test_scan_consumes_only_the_validated_key(self):
        self.assertEqual(self.validation['shell'], 'bash')
        self.assertEqual(
            self.validation['env']['PROJECT_KEY'],
            "${{ inputs.project-key != '' && inputs.project-key || "
            "format('storytold_{0}', github.event.repository.name) }}",
        )
        self.assertLess(self.steps.index(self.validation), self.steps.index(self.scan))
        self.assertEqual(self.validation['if'], "steps.token.outputs.available == 'true'")
        # The scan keeps the validation step's token gate; the auth and binding clauses only add to it.
        self.assertTrue(self.scan['if'].startswith(self.validation['if']))
        self.assertEqual(self.scan['env']['SONAR_HOST_URL'], 'https://sonarcloud.io')
        # The scan consumes whatever the validation step accepted: the SonarCloud PAT when the
        # repo has one, otherwise the plain project token. Secretless runs take the token the auth
        # step produced instead; token mode falls through to the stored secrets.
        self.assertEqual(
            self.scan['env']['SONAR_TOKEN'],
            "${{ inputs.auth-mode == 'secretless' && steps.sonar-auth.outputs.sonar-token || "
            "secrets.SONAR_CLOUD_PAT || secrets.SONAR_TOKEN }}",
        )
        self.assertEqual(
            self.scan['with']['args'].strip(),
            '"-Dsonar.projectKey=${{ steps.project.outputs.key }}" -Dsonar.organization=storytold '
            '-Dsonar.rust.lcov.reportPaths=lcov.info '
            '"-Dsonar.cpd.exclusions=${{ steps.project.outputs.cpd }}" '
            "${{ inputs.sonar-required && '-Dsonar.qualitygate.wait=true' || '' }}",
        )

    def run_validation_with_properties(self, properties):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / 'sonar-project.properties').write_text(properties)
            output = Path(temp) / 'output'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', self.validation['run']],
                cwd=temp,
                env={**os.environ, 'PROJECT_KEY': 'storytold_x', 'LC_ALL': 'C', 'GITHUB_OUTPUT': str(output)},
                capture_output=True,
                text=True,
            )
            return result, output.read_text() if output.exists() else ''

    def test_repository_duplication_exclusions_are_appended(self):
        result, output = self.run_validation_with_properties(
            'sonar.projectKey=storytold_x\nsonar.cpd.exclusions=**/tables.rs,crates/core/src/region.rs\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, 'key=storytold_x\ncpd=**/i18n/**,**/tables.rs,crates/core/src/region.rs\n')

    def test_duplication_exclusions_are_read_as_the_scanner_reads_them(self):
        for line in ('sonar.cpd.exclusions = **/table?.rs', 'sonar.cpd.exclusions:**/table?.rs',
                     '  sonar.cpd.exclusions=**/table?.rs  ', 'sonar.cpd.exclusions=**/table?.rs\r',
                     '\tsonar.cpd.exclusions\t=\t**/table?.rs \t\r'):
            with self.subTest(line=line):
                result, output = self.run_validation_with_properties(f'sonar.organization=x\r\n{line}\n')
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(output, 'key=storytold_x\ncpd=**/i18n/**,**/table?.rs\n')

    def test_duplication_exclusions_cannot_publish_scanner_arguments(self):
        for value in ('a" -Dsonar.host.url="https://attacker.invalid', 'a b', '$(touch injected)', "a'b"):
            with self.subTest(value=value):
                result, output = self.run_validation_with_properties(f'sonar.cpd.exclusions={value}\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)
                self.assertEqual(output, '')

    def test_coverage_is_generated_before_the_scan_imports_it(self):
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        fetch = next(step for step in self.steps if step.get('name') == 'Fetch locked Rust dependencies')
        self.assertLess(self.steps.index(fetch), self.steps.index(coverage))
        self.assertEqual(fetch['run'], 'cargo fetch --locked')
        self.assertEqual(
            fetch['if'],
            "steps.token.outputs.available == 'true' && hashFiles('Cargo.toml') != '' && inputs.shards <= 1",
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            cargo = bin_dir / 'cargo'
            cargo.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "$CARGO_CALLS"\n')
            cargo.chmod(0o755)
            calls = root / 'calls'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', fetch['run']],
                cwd=root,
                env={**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'CARGO_CALLS': str(calls)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text(), 'fetch --locked\n')
        self.assertLess(self.steps.index(coverage), self.steps.index(self.scan))
        self.assertIn('cargo llvm-cov', coverage['run'])
        self.assertIn('--output-path lcov.info', coverage['run'])
        self.assertIn('--no-report --no-fail-fast', coverage['run'])
        self.assertNotIn('--ignore-run-fail', coverage['run'])
        self.assertIn('echo "test_status=$test_status" >> "$GITHUB_OUTPUT"', coverage['run'])
        self.assertEqual(coverage['continue-on-error'], 'true')

    def test_instrumented_test_failure_is_saved_while_lcov_is_still_written(self):
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            cargo = bin_dir / 'cargo'
            cargo.write_text(
                '#!/usr/bin/env bash\n'
                'printf "%s\\n" "$*" >> "$CARGO_CALLS"\n'
                'if [[ "$*" == *"--no-report"* ]]; then exit 101; fi\n'
                'printf "TN:\\n" > lcov.info\n'
            )
            cargo.chmod(0o755)
            calls = root / 'calls'
            output = root / 'output'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', coverage['run']],
                cwd=root,
                env={**os.environ, **coverage.get('env', {}), 'PATH': f'{bin_dir}:{os.environ["PATH"]}',
                     'CARGO_CALLS': str(calls), 'GITHUB_OUTPUT': str(output),
                     'CARGO_FEATURES': '', 'SQLX_OFFLINE_INPUT': 'false',
                     'RUST_TEST_THREADS_INPUT': '', 'COVERAGE_IGNORE': ''},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_text(), 'test_status=101\n')
            self.assertTrue((root / 'lcov.info').is_file())
            invocations = calls.read_text().splitlines()
            self.assertEqual(len(invocations), 2)
            self.assertIn('--no-report --no-fail-fast', invocations[0])
            self.assertEqual(invocations[1], 'llvm-cov report --lcov --output-path lcov.info --ignore-filename-regex ')

    def test_rust_test_threads_input_is_validated_and_exported(self):
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            cargo = bin_dir / 'cargo'
            cargo.write_text(
                '#!/usr/bin/env bash\n'
                'printf "%s\\n" "${RUST_TEST_THREADS-unset}" >> "$THREADS_CALLS"\n'
                'if [[ "$*" == *"--no-report"* ]]; then exit 0; fi\n'
                'printf "TN:\\n" > lcov.info\n'
            )
            cargo.chmod(0o755)
            calls = root / 'threads'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', coverage['run']],
                cwd=root,
                env={**os.environ, **coverage.get('env', {}), 'PATH': f'{bin_dir}:{os.environ["PATH"]}',
                     'THREADS_CALLS': str(calls), 'GITHUB_OUTPUT': str(root / 'output'),
                     'CARGO_FEATURES': '', 'SQLX_OFFLINE_INPUT': 'false',
                     'RUST_TEST_THREADS_INPUT': '1', 'COVERAGE_IGNORE': ''},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), ['1', '1'])

    def test_invalid_rust_test_threads_cannot_start_coverage(self):
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            cargo = bin_dir / 'cargo'
            cargo.write_text('#!/usr/bin/env bash\nprintf called >> "$CARGO_CALLS"\n')
            cargo.chmod(0o755)
            calls = root / 'calls'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', coverage['run']],
                cwd=root,
                env={**os.environ, **coverage.get('env', {}), 'PATH': f'{bin_dir}:{os.environ["PATH"]}',
                     'CARGO_CALLS': str(calls), 'GITHUB_OUTPUT': str(root / 'output'),
                     'CARGO_FEATURES': '', 'SQLX_OFFLINE_INPUT': 'false',
                     'RUST_TEST_THREADS_INPUT': '0', 'COVERAGE_IGNORE': ''},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('rust-test-threads must be a positive integer', result.stdout)
            self.assertFalse(calls.exists())

    def test_coverage_generation_failure_is_blocking_after_scan(self):
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        failure = next(step for step in self.steps
                       if step.get('name') == 'Fail on Rust coverage generation failure')
        self.assertEqual(failure['if'], "${{ !cancelled() && steps.coverage.outcome == 'failure' }}")
        self.assertGreater(self.steps.index(failure), self.steps.index(self.scan))
        self.assertIn('cargo llvm-cov failed to build the test archive or write lcov.info', failure['run'])
        self.assertTrue(coverage['continue-on-error'], 'the scan still runs to publish diagnostics')

    def test_instrumented_test_failure_is_blocking_after_scan(self):
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        failure = next(step for step in self.steps
                       if step.get('name') == 'Fail on Rust instrumented test failures')
        self.assertEqual(
            failure['if'],
            "${{ !cancelled() && steps.coverage.outputs.test_status != '' && steps.coverage.outputs.test_status != '0' }}",
        )
        self.assertGreater(self.steps.index(failure), self.steps.index(self.scan))
        self.assertGreater(self.steps.index(failure), self.steps.index(coverage))
        self.assertEqual(failure['env']['RUST_TEST_STATUS'], '${{ steps.coverage.outputs.test_status }}')
        self.assertIn('instrumented Rust tests exited with status', failure['run'])

    def test_node_test_failure_is_reported_even_when_scan_fails(self):
        failure = next(step for step in self.steps if step.get('name') == 'Fail on JavaScript/TypeScript test failures')
        self.assertGreater(self.steps.index(failure), self.steps.index(self.scan))
        self.assertEqual(
            failure['if'],
            "${{ !cancelled() && steps.node-coverage.outputs.status != '' && steps.node-coverage.outputs.status != '0' }}",
        )

    def test_coverage_actions_track_main_and_pin_external_actions(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        step_groups = [job.get('steps', []) for job in workflow['jobs'].values()]
        for helper in ('checkout-craft-fonts', 'install-apt-packages'):
            action = yaml.load(
                (ROOT / 'actions' / helper / 'action.yml').read_text(), Loader=yaml.BaseLoader)
            step_groups.append(action['runs']['steps'])
        for steps in step_groups:
            for step in steps:
                if 'uses' in step:
                    with self.subTest(action=step['uses']):
                        if step['uses'].startswith('storytold/craft-common-actions/'):
                            self.assertTrue(step['uses'].endswith('@main'))
                        else:
                            self.assertRegex(step['uses'], r'^[^@]+@[0-9a-f]{40}$')

    def test_caller_i18n_is_available_before_each_coverage_run(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        for job, runner_name in [('build', 'Build instrumented test archive'),
                                 ('coverage', "Run this shard's tests"),
                                 ('sonarcloud', 'Generate Rust coverage')]:
            steps = workflow['jobs'][job]['steps']
            checkout = next(step for step in steps if step.get('name') == 'Check out craft-i18n')
            runner = next(step for step in steps if step.get('name') == runner_name)
            self.assertEqual(checkout['uses'], 'storytold/craft-common-actions/actions/checkout-craft-i18n@main')
            self.assertLess(steps.index(checkout), steps.index(runner))
            if job == 'sonarcloud':
                self.assertIn('inputs.shards <= 1', checkout['if'])
                self.assertIn("steps.token.outputs.available == 'true'", checkout['if'])
                self.assertEqual(checkout['id'], 'i18n')

        steps = workflow['jobs']['sonarcloud']['steps']
        move = next(step for step in steps if step.get('name') == 'Move craft-i18n outside scan workspace')
        coverage = next(step for step in steps if step.get('name') == 'Generate Rust coverage')
        scan = next(step for step in steps if step.get('name') == 'SonarCloud Scan')
        self.assertEqual(move['if'], "steps.i18n.outputs.rev != ''")
        self.assertLess(steps.index(coverage), steps.index(move))
        self.assertLess(steps.index(move), steps.index(scan))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace, runner = root / 'workspace', root / 'runner'
            (workspace / 'craft-i18n').mkdir(parents=True)
            runner.mkdir()
            (workspace / 'craft-i18n' / 'catalog').write_text('pinned')
            result = subprocess.run(
                ['bash', '-e', '-o', 'pipefail', '-c', move['run']],
                env={**os.environ, 'GITHUB_WORKSPACE': str(workspace), 'RUNNER_TEMP': str(runner)},
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((workspace / 'craft-i18n').exists())
            self.assertEqual([p.read_text() for p in runner.glob('craft-i18n.*/checkout/catalog')], ['pinned'])

    def test_archive_build_has_the_same_fonts_as_runtime(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        for job, runner_name in [('build', 'Build instrumented test archive'),
                                 ('coverage', "Run this shard's tests"),
                                 ('sonarcloud', 'Generate Rust coverage')]:
            steps = workflow['jobs'][job]['steps']
            checkout = next(step for step in steps if step.get('name') == 'Check out craft-fonts')
            runner = next(step for step in steps if step.get('name') == runner_name)
            self.assertLess(steps.index(checkout), steps.index(runner))
            self.assertEqual(checkout['with']['ref'], '${{ inputs.fonts-ref }}')
            self.assertNotIn('CRAFT_FONTS_DIR', runner['env'])
            self.assertNotIn('CRAFT_FONTS_REQUIRED', runner['env'])
            required = next(step for step in steps if step.get('name') == 'Require requested craft-fonts')
            self.assertLess(steps.index(required), steps.index(runner))
            self.assertTrue(required['if'].startswith("inputs.fonts-ref != ''"))
            self.assertEqual(required['env']['CRAFT_FONTS_PATH'], '${{ github.workspace }}/craft-fonts')
            with tempfile.TemporaryDirectory(prefix='font setup ') as temp:
                output = Path(temp) / 'github env'
                font_dir = Path(temp) / 'craft fonts'
                font_dir.mkdir()
                result = subprocess.run(
                    ['bash', '-e', '-o', 'pipefail', '-c', required['run']],
                    env={**os.environ, 'CRAFT_FONTS_PATH': str(font_dir), 'GITHUB_ENV': str(output)},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text(),
                                 f'CRAFT_FONTS_DIR={font_dir}\nCRAFT_FONTS_REQUIRED=1\n')

    def test_pdf_fixture_setup_runs_before_both_test_runners(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow['on']['workflow_call']['inputs']['pdf-test-fonts']['default'], 'false')
        for job, runner_name in [('build', 'Build instrumented test archive'),
                                 ('coverage', "Run this shard's tests"),
                                 ('sonarcloud', 'Generate Rust coverage')]:
            steps = workflow['jobs'][job]['steps']
            setup = next(step for step in steps if step.get('name') == 'Provision pinned PDF test fonts')
            runner = next(step for step in steps if step.get('name') == runner_name)
            self.assertLess(steps.index(setup), steps.index(runner))
            self.assertIn('inputs.pdf-test-fonts', setup['if'])
            if job == 'sonarcloud':
                self.assertEqual(setup['if'], 'inputs.pdf-test-fonts && ' + runner['if'])
            # Execute the actual shell with a stub caller fetcher, including a path with spaces.
            for fail in (False, True):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    (root / 'scripts').mkdir()
                    (root / 'scripts/fetch-pdf-test-fonts.py').write_text(
                        'import pathlib, sys\n'
                        + ('sys.exit(7)\n' if fail else
                           'p = pathlib.Path(sys.argv[1]); p.mkdir(parents=True)\n'
                           '(p / "Inter-Regular.ttf").write_text("fixture")\n'))
                    env_file = root / 'env'
                    runner_temp = root / 'runner temp'
                    result = subprocess.run(
                        ['bash', '-e', '-o', 'pipefail', '-c', setup['run']], cwd=root,
                        env={**os.environ, 'RUNNER_TEMP': str(runner_temp), 'GITHUB_ENV': str(env_file)},
                        capture_output=True, text=True)
                    if fail:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(env_file.exists())
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertTrue((runner_temp / 'craft-pdf-test-fonts/Inter-Regular.ttf').is_file())
                        self.assertEqual(env_file.read_text(),
                                         f'CRAFT_PDF_TEST_FONT_DIR={runner_temp}/craft-pdf-test-fonts\n')

    def test_sharding_defaults_to_four_and_keeps_the_unsharded_path(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        shards = workflow['on']['workflow_call']['inputs']['shards']
        self.assertEqual(shards['default'], '4')
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        self.assertIn('inputs.shards <= 1', coverage['if'])
        self.assertEqual(workflow['jobs']['plan']['if'], 'inputs.shards > 1')
        self.assertEqual(workflow['jobs']['coverage']['strategy']['fail-fast'], 'false')

    def test_the_archive_build_cache_can_be_turned_off(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow['on']['workflow_call']['inputs']['build-cache']['default'], 'true')
        cache = next(step for step in workflow['jobs']['build']['steps']
                     if step.get('uses', '').startswith('Swatinem/rust-cache@'))
        self.assertEqual(cache['if'], 'inputs.build-cache')

    def test_shards_run_partitions_of_one_prebuilt_archive(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        build = workflow['jobs']['build']['steps']
        self.assertTrue(any('nextest archive --workspace' in step.get('run', '') for step in build))
        tests = next(step for step in workflow['jobs']['coverage']['steps']
                     if step.get('name') == "Run this shard's tests")
        self.assertIn('--partition "count:$SHARD/$TOTAL_SHARDS"', tests['run'])
        self.assertEqual(tests['env']['SHARD'], '${{ matrix.shard }}')
        self.assertEqual(tests['env']['TOTAL_SHARDS'], '${{ inputs.shards }}')
        self.assertIn('--archive-file archive/nextest-archive.tar.zst', tests['run'])
        self.assertEqual(workflow['jobs']['coverage']['needs'], ['plan', 'build'])

    def test_sharded_scan_steps_only_run_when_the_plan_runs(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        sharded = [step for step in workflow['jobs']['sonarcloud']['steps']
                   if 'inputs.shards > 1' in step.get('if', '')]
        self.assertGreaterEqual(len(sharded), 4)
        for step in sharded:
            with self.subTest(step=step.get('name')):
                self.assertIn("hashFiles('Cargo.toml') != ''", step['if'])

    def test_shard_count_is_a_whole_number_within_the_matrix_limit(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        plan = next(step for step in workflow['jobs']['plan']['steps'] if step.get('id') == 'matrix')
        result, output = self.run_step(plan, SHARDS='2.5', SONAR_TOKEN='t', AUTH_MODE='token', ACTOR='octocat')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('whole number', result.stdout)
        result, output = self.run_step(plan, SHARDS='257', SONAR_TOKEN='t', AUTH_MODE='token', ACTOR='octocat')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('256', result.stdout)
        result, output = self.run_step(plan, SHARDS='3', SONAR_TOKEN='t', AUTH_MODE='token', ACTOR='octocat')
        # The step runs without a Cargo.toml, so there is no workspace to shard.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, 'matrix={"shard":[]}\n')

    def test_merge_uses_the_archives_toolchain_and_test_binaries_only(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        steps = workflow['jobs']['sonarcloud']['steps']
        combine = next(step for step in steps if step.get('name') == 'Combine shard coverage')
        self.assertIn('rustc-release.txt', combine['run'] + ' '.join(
            step.get('run', '') for step in steps))
        self.assertIn("select(.\"build-platform\" == \"target\")", combine['run'])
        self.assertNotIn('-executable', combine['run'])
        build = workflow['jobs']['build']['steps']
        self.assertTrue(any('rustc-release.txt' in step.get('with', {}).get('path', '')
                            for step in build))

    def test_sharded_export_leaves_out_the_test_code_cargo_llvm_cov_does(self):
        # cargo llvm-cov adds these exclusions to --ignore-filename-regex on its own; the sharded
        # merge calls llvm-cov export directly, so the shared regex has to carry them.
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        ignore = re.compile(workflow['env']['COVERAGE_IGNORE'])
        combine = next(step for step in workflow['jobs']['sonarcloud']['steps']
                       if step.get('name') == 'Combine shard coverage')
        self.assertIn('ignore="$COVERAGE_IGNORE"', combine['run'])
        self.assertIn('-ignore-filename-regex="$ignore"', combine['run'])
        ws = '/home/runner/work/app/app'
        for path in ('tests/it.rs', 'crates/fonts-tests/tests/fonts.rs', 'crates/ui/src/i18n/tests.rs',
                     'crates/ui/src/parser_tests.rs', 'crates/ui/src/io-tests.rs',
                     'examples/demo.rs', 'benches/render.rs', 'vendor/zlib/lib.rs', 'xtask/src/main.rs'):
            with self.subTest(excluded=path):
                self.assertTrue(ignore.search(f'{ws}/{path}'))
        for path in ('src/lib.rs', 'crates/fonts-tests/src/lib.rs', 'crates/ui/src/contests.rs',
                     'crates/ui/src/testsuite.rs', 'apps/app-cli/src/main.rs'):
            with self.subTest(kept=path):
                self.assertFalse(ignore.search(f'{ws}/{path}'))

    def test_shard_masks_only_test_failures(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        tests = next(step for step in workflow['jobs']['coverage']['steps']
                     if step.get('name') == "Run this shard's tests")
        self.assertNotIn('continue-on-error', tests)
        self.assertIn('-ne 100', tests['run'])
        self.assertIn('no coverage profiles', tests['run'])

    def test_scan_fails_when_a_prerequisite_job_failed(self):
        workflow = yaml.load(
            (ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        condition = workflow['jobs']['sonarcloud']['if']
        for job in ('plan', 'build', 'coverage'):
            self.assertIn(f'needs.{job}.result', condition)
        self.assertIn('"success","skipped"', condition)
        self.assertIn('!cancelled()', condition)

    def run_token_step(self, **env):
        token_step = next(step for step in self.steps if step.get('id') == 'token')
        defaults = {'SONAR_TOKEN': '', 'SONAR_REQUIRED': 'false', 'EVENT_NAME': 'push',
                    'HEAD_REPOSITORY': '', 'BASE_REPOSITORY': 'storytold/craft-common-actions',
                    'ACTOR': 'octocat', 'AUTH_MODE': 'token'}
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'output'
            summary = Path(temp) / 'summary'
            summary.touch()
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', token_step['run']],
                cwd=temp,
                env={**os.environ, **defaults, **env,
                     'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary)},
                capture_output=True,
                text=True,
            )
            return (result, output.read_text() if output.exists() else '', summary.read_text())

    def test_token_availability_still_controls_the_scan(self):
        for token, available in (('', 'false'), ('synthetic-token', 'true')):
            with self.subTest(available=available):
                result, output, summary = self.run_token_step(SONAR_TOKEN=token)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, f'available={available}\n')
                self.assertNotIn('synthetic-token', result.stdout + result.stderr + summary)
                self.assertEqual(summary == '', available == 'true')

    def test_token_step_reads_event_and_flag_only_through_env(self):
        token_step = next(step for step in self.steps if step.get('id') == 'token')
        self.assertEqual(token_step['env']['SONAR_REQUIRED'], '${{ inputs.sonar-required }}')
        self.assertEqual(token_step['env']['EVENT_NAME'], '${{ github.event_name }}')
        self.assertEqual(token_step['env']['ACTOR'], '${{ github.actor }}')
        self.assertEqual(token_step['env']['HEAD_REPOSITORY'],
                         '${{ github.event.pull_request.head.repo.full_name }}')
        self.assertEqual(token_step['env']['BASE_REPOSITORY'], '${{ github.repository }}')
        self.assertNotIn('${{', token_step['run'])

    def test_sonar_required_is_a_boolean_migration_flag_defaulting_to_false(self):
        workflow = yaml.load((ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        flag = workflow['on']['workflow_call']['inputs']['sonar-required']
        self.assertEqual(flag['type'], 'boolean')
        self.assertEqual(flag['default'], 'false')

    def test_fork_pull_request_without_token_skips_and_says_so(self):
        for required in ('false', 'true'):
            with self.subTest(required=required):
                result, output, summary = self.run_token_step(
                    EVENT_NAME='pull_request', HEAD_REPOSITORY='someone/fork', SONAR_REQUIRED=required)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'available=false\n')
                self.assertIn('fork', summary)
                self.assertIn('did not run', summary)
                self.assertIn('::notice::', result.stdout)

    def test_pull_request_with_no_head_repository_is_not_trusted(self):
        result, output, summary = self.run_token_step(
            EVENT_NAME='pull_request', HEAD_REPOSITORY='', SONAR_REQUIRED='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, 'available=false\n')
        self.assertIn('did not run', summary)

    def test_dependabot_runs_without_token_skip_and_say_so(self):
        # Dependabot runs get Dependabot secrets, not Actions secrets, on pull requests and pushes.
        runs = (('pull_request', 'storytold/craft-common-actions'), ('push', ''))
        for event, head in runs:
            for required in ('false', 'true'):
                with self.subTest(event=event, required=required):
                    result, output, summary = self.run_token_step(
                        EVENT_NAME=event, ACTOR='dependabot[bot]',
                        HEAD_REPOSITORY=head, SONAR_REQUIRED=required)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output, 'available=false\n')
                    self.assertNotIn('::error::', result.stdout)
                    self.assertIn('::notice::', result.stdout)
                    self.assertIn('Dependabot', summary)
                    self.assertIn('Actions secret', summary)
                    self.assertIn('did not run', summary)
                    self.assertIn('not evidence of a scan', summary)

    def test_only_the_dependabot_actor_gets_the_dependabot_branch(self):
        # A human actor with a similar name is a trusted run and must still fail when required.
        for actor in ('dependabot', 'dependabot[bot]-impostor', 'octocat'):
            with self.subTest(actor=actor):
                result, output, summary = self.run_token_step(
                    EVENT_NAME='pull_request', ACTOR=actor,
                    HEAD_REPOSITORY='storytold/craft-common-actions', SONAR_REQUIRED='true')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)
                self.assertNotIn('Dependabot', summary)

    def test_trusted_run_without_token_fails_when_required_and_names_the_secret(self):
        # Non-Dependabot trusted runs (the actor is a human) still fail when sonar-required is true.
        for event, head in (('push', ''), ('workflow_dispatch', ''), ('workflow_run', ''),
                            ('pull_request', 'storytold/craft-common-actions')):
            with self.subTest(event=event):
                result, output, summary = self.run_token_step(
                    EVENT_NAME=event, ACTOR='octocat', HEAD_REPOSITORY=head, SONAR_REQUIRED='true')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)
                self.assertIn('SONAR_CLOUD_PAT', result.stdout)
                self.assertIn('SONAR_TOKEN', result.stdout)
                self.assertIn('did not run', summary)

    def test_trusted_run_without_token_warns_and_does_not_claim_a_scan(self):
        for event, head in (('push', ''), ('pull_request', 'storytold/craft-common-actions')):
            with self.subTest(event=event):
                result, output, summary = self.run_token_step(
                    EVENT_NAME=event, HEAD_REPOSITORY=head, SONAR_REQUIRED='false')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'available=false\n')
                self.assertIn('::warning::', result.stdout)
                self.assertIn('did not run', summary)
                self.assertIn('not evidence of a scan', summary)

    def scan_arguments(self, sonar_required):
        # Resolve the one expression that decides the quality-gate argument, as Actions does.
        expression = "${{ inputs.sonar-required && '-Dsonar.qualitygate.wait=true' || '' }}"
        args = self.scan['with']['args']
        self.assertEqual(args.count(expression), 1)
        return args.replace(expression, '-Dsonar.qualitygate.wait=true' if sonar_required else '').split()

    def test_quality_gate_wait_follows_sonar_required(self):
        self.assertIn('-Dsonar.qualitygate.wait=true', self.scan_arguments(True))
        self.assertNotIn('-Dsonar.qualitygate.wait=true', self.scan_arguments(False))
        # The rest of the scanner arguments are the same for both flag values.
        self.assertEqual(self.scan_arguments(False), [
            arg for arg in self.scan_arguments(True) if arg != '-Dsonar.qualitygate.wait=true'])

    def test_scan_runs_only_on_the_token_gate_and_never_after_a_cancelled_or_failed_prerequisite(self):
        # The scan must not run after a fatal LCOV preparation failure: its only condition is the
        # token gate, so the default success() check skips it when an earlier step fails.
        condition = self.scan.get('if', '')
        # The token gate comes first; the auth and binding clauses only stop a scan after a failed
        # SonarCloud authentication or project check, and neither clause is a status function.
        self.assertEqual(
            condition,
            "steps.token.outputs.available == 'true' && steps.sonar-auth.outcome != 'failure' "
            "&& steps.binding.outcome != 'failure'",
        )
        self.assertNotIn('cancelled', condition)
        self.assertNotIn('always', condition)
        prepare = next(step for step in self.steps if step.get('name') == 'Prepare Rust LCOV for the sensor')
        self.assertNotIn('continue-on-error', prepare)
        self.assertNotIn('always', prepare.get('if', ''))
        self.assertNotIn('cancelled', prepare.get('if', ''))

    def test_rust_lcov_preparation_failure_is_fatal(self):
        prepare = next(step for step in self.steps if step.get('name') == 'Prepare Rust LCOV for the sensor')
        self.assertNotIn('continue-on-error', prepare)
        self.assertLess(self.steps.index(prepare), self.steps.index(self.scan))

    def test_python_test_failure_is_reported_after_the_scan(self):
        python = next(step for step in self.steps if step.get('id') == 'python-coverage')
        self.assertNotIn('continue-on-error', python)
        failure = next(step for step in self.steps if step.get('name') == 'Fail on Python test failures')
        self.assertLess(self.steps.index(self.scan), self.steps.index(failure))
        self.assertEqual(
            failure['if'],
            "${{ !cancelled() && steps.python-coverage.outputs.status != '' && "
            "steps.python-coverage.outputs.status != '0' }}",
        )
        result, _ = self.run_step(failure, PYTHON_COVERAGE_STATUS='7')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('::error::python-coverage-script exited with status 7', result.stdout)

    def plan_matrix_step(self):
        workflow = yaml.load((ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        return next(step for step in workflow['jobs']['plan']['steps'] if step.get('id') == 'matrix')

    def run_matrix_step(self, **env):
        # A Rust workspace is present, so only the origin and the token decide whether to shard.
        defaults = {'SONAR_TOKEN': '', 'SHARDS': '4', 'EVENT_NAME': 'push', 'AUTH_MODE': 'token',
                    'ACTOR': 'octocat', 'HEAD_REPOSITORY': '', 'BASE_REPOSITORY': 'storytold/craft-common-actions'}
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / 'Cargo.toml').write_text('[package]\nname = "app"\n')
            output = Path(temp) / 'output'
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', self.plan_matrix_step()['run']],
                cwd=temp,
                env={**os.environ, **defaults, **env, 'GITHUB_OUTPUT': str(output)},
                capture_output=True,
                text=True,
            )
            return result, output.read_text() if output.exists() else ''

    def trusted_origin_block(self, step):
        run = step['run']
        self.assertEqual(run.count('# BEGIN trusted-origin'), 1)
        self.assertEqual(run.count('# END trusted-origin'), 1)
        return run[run.index('# BEGIN trusted-origin'):run.index('# END trusted-origin')]

    def test_plan_and_scan_share_one_trusted_origin_rule(self):
        plan = self.plan_matrix_step()
        token = next(step for step in self.steps if step.get('id') == 'token')
        self.assertEqual(self.trusted_origin_block(plan), self.trusted_origin_block(token))
        for step in (plan, token):
            with self.subTest(step=step.get('id')):
                self.assertNotIn('${{', step['run'])
                self.assertEqual(step['env']['EVENT_NAME'], '${{ github.event_name }}')
                self.assertEqual(step['env']['HEAD_REPOSITORY'],
                                 '${{ github.event.pull_request.head.repo.full_name }}')
                self.assertEqual(step['env']['BASE_REPOSITORY'], '${{ github.repository }}')

    # Untrusted origins: a fork pull request, a pull request with no head repository, and events
    # that are not on the trusted list (default-deny). Each is tested with a token present.
    UNTRUSTED_RUNS = (
        ('pull_request', 'someone/fork'),
        ('pull_request', ''),
        ('pull_request_target', 'storytold/craft-common-actions'),
        ('pull_request_target', ''),
        ('issue_comment', ''),
        ('some_future_event', 'storytold/craft-common-actions'),
        ('', ''),
    )
    TRUSTED_RUNS = (
        ('push', ''),
        ('workflow_dispatch', ''),
        ('workflow_run', ''),
        ('merge_group', ''),
        ('schedule', ''),
        ('pull_request', 'storytold/craft-common-actions'),
    )
    SYNTHETIC_TOKEN = 'synthetic-token-never-printed'

    def test_untrusted_run_with_token_is_never_sharded(self):
        for event, head in self.UNTRUSTED_RUNS:
            with self.subTest(event=event, head=head):
                result, output = self.run_matrix_step(
                    SONAR_TOKEN=self.SYNTHETIC_TOKEN, EVENT_NAME=event, HEAD_REPOSITORY=head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'matrix={"shard":[]}\n')
                self.assertNotIn(self.SYNTHETIC_TOKEN, result.stdout + result.stderr)

    def test_untrusted_run_with_token_is_summary_only_in_the_scan(self):
        for event, head in self.UNTRUSTED_RUNS:
            for required in ('false', 'true'):
                with self.subTest(event=event, head=head, required=required):
                    result, output, summary = self.run_token_step(
                        SONAR_TOKEN=self.SYNTHETIC_TOKEN, EVENT_NAME=event,
                        HEAD_REPOSITORY=head, SONAR_REQUIRED=required)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output, 'available=false\n')
                    self.assertIn('::notice::', result.stdout)
                    self.assertNotIn('::error::', result.stdout)
                    self.assertIn('did not run', summary)
                    self.assertIn('not from a trusted origin', summary)
                    self.assertNotIn(self.SYNTHETIC_TOKEN, result.stdout + result.stderr + summary)

    def test_trusted_run_with_token_still_shards_and_scans(self):
        for event, head in self.TRUSTED_RUNS:
            for required in ('false', 'true'):
                with self.subTest(event=event, head=head, required=required):
                    result, output = self.run_matrix_step(
                        SONAR_TOKEN=self.SYNTHETIC_TOKEN, EVENT_NAME=event, HEAD_REPOSITORY=head)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(output.startswith('matrix={"shard":[1,'), output)
                    result, output, summary = self.run_token_step(
                        SONAR_TOKEN=self.SYNTHETIC_TOKEN, EVENT_NAME=event,
                        HEAD_REPOSITORY=head, SONAR_REQUIRED=required)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output, 'available=true\n')
                    self.assertEqual(summary, '')

    def test_fork_pull_requests_reach_the_reusable_summary(self):
        caller = yaml.load((ROOT / '.github/workflows/sonar-scan.yml').read_text(), Loader=yaml.BaseLoader)
        # A job-level if would skip fork pull requests before the reusable workflow writes its summary.
        self.assertNotIn('if', caller['jobs']['sonarcloud'])


    def named(self, name):
        return next(step for step in self.steps if step.get('name') == name)

    def run_named(self, step, **env):
        # Runs one step's script with the given environment and returns its output and summary.
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'output'
            summary = Path(temp) / 'summary'
            summary.touch()
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', step['run']],
                cwd=temp,
                env={**os.environ, **env, 'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary)},
                capture_output=True,
                text=True,
            )
            return result, output.read_text() if output.exists() else '', summary.read_text()

    def test_auth_mode_must_be_token_or_secretless(self):
        for mode in ('', 'Secretless', 'oidc', 'token ', 'secretless-ish'):
            with self.subTest(mode=mode):
                for event, head in (('push', ''), ('pull_request', 'someone/fork')):
                    result, output, summary = self.run_token_step(
                        AUTH_MODE=mode, SONAR_TOKEN='synthetic-token', EVENT_NAME=event, HEAD_REPOSITORY=head)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('::error::auth-mode must be token or secretless', result.stdout)
                    self.assertEqual(output, '')
                result, output = self.run_matrix_step(
                    AUTH_MODE=mode, SONAR_TOKEN='synthetic-token')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::auth-mode must be token or secretless', result.stdout)
                self.assertEqual(output, '')

    def test_token_mode_still_needs_the_stored_token_on_trusted_runs(self):
        result, output = self.run_matrix_step(AUTH_MODE='token', SONAR_TOKEN='', EVENT_NAME='push')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, 'matrix={"shard":[]}\n')
        result, output, summary = self.run_token_step(
            AUTH_MODE='token', SONAR_TOKEN='', EVENT_NAME='push', SONAR_REQUIRED='false')
        self.assertEqual(output, 'available=false\n')
        self.assertIn('did not run', summary)

    def test_secretless_trusted_origin_shards_without_a_stored_token(self):
        for event, head in self.TRUSTED_RUNS:
            with self.subTest(event=event, head=head):
                result, output = self.run_matrix_step(
                    AUTH_MODE='secretless', SONAR_TOKEN='', EVENT_NAME=event, HEAD_REPOSITORY=head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(output.startswith('matrix={"shard":[1,'), output)

    def test_secretless_trusted_origin_reaches_the_auth_step_without_a_stored_token(self):
        for event, head in self.TRUSTED_RUNS:
            for required in ('false', 'true'):
                with self.subTest(event=event, head=head, required=required):
                    result, output, summary = self.run_token_step(
                        AUTH_MODE='secretless', SONAR_TOKEN='', EVENT_NAME=event,
                        HEAD_REPOSITORY=head, SONAR_REQUIRED=required)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output, 'available=true\n')
                    self.assertEqual(summary, '')

    def test_secretless_untrusted_runs_are_summary_only_and_never_authenticate(self):
        for event, head in self.UNTRUSTED_RUNS:
            for required in ('false', 'true'):
                with self.subTest(event=event, head=head, required=required):
                    result, output = self.run_matrix_step(
                        AUTH_MODE='secretless', SONAR_TOKEN='', EVENT_NAME=event, HEAD_REPOSITORY=head)
                    self.assertEqual(output, 'matrix={"shard":[]}\n')
                    result, output, summary = self.run_token_step(
                        AUTH_MODE='secretless', SONAR_TOKEN='', EVENT_NAME=event,
                        HEAD_REPOSITORY=head, SONAR_REQUIRED=required)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output, 'available=false\n')
                    self.assertIn('not from a trusted origin', summary)
                    self.assertNotIn('::error::', result.stdout)
        auth = self.named('Authenticate with SonarCloud')
        self.assertIn("steps.token.outputs.available == 'true'", auth['if'])

    def test_secretless_dependabot_runs_take_the_dependabot_path(self):
        for event, head in (('pull_request', 'storytold/craft-common-actions'), ('push', '')):
            with self.subTest(event=event):
                result, output = self.run_matrix_step(
                    AUTH_MODE='secretless', ACTOR='dependabot[bot]', EVENT_NAME=event, HEAD_REPOSITORY=head)
                self.assertEqual(output, 'matrix={"shard":[]}\n')
                result, output, summary = self.run_token_step(
                    AUTH_MODE='secretless', ACTOR='dependabot[bot]', EVENT_NAME=event,
                    HEAD_REPOSITORY=head, SONAR_REQUIRED='true')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, 'available=false\n')
                self.assertNotIn('::error::', result.stdout)
                self.assertIn('Dependabot', summary)

    def test_auth_step_is_secretless_only_pinned_and_directly_before_the_scan(self):
        auth = self.named('Authenticate with SonarCloud')
        self.assertEqual(auth['id'], 'sonar-auth')
        self.assertIn("inputs.auth-mode == 'secretless'", auth['if'])
        self.assertIn("steps.token.outputs.available == 'true'", auth['if'])
        self.assertRegex(auth['uses'], r'^SonarSource/sonarqube-auth-action@[0-9a-f]{40}$')
        raw = (ROOT / '.github/workflows/sonarcloud.yml').read_text()
        self.assertRegex(raw, r'sonarqube-auth-action@[0-9a-f]{40} # v\d+\.\d+\.\d+\n')
        self.assertEqual(auth['with']['project-key'], '${{ steps.project.outputs.key }}')
        self.assertEqual(
            auth['continue-on-error'], '${{ inputs.sonar-required != true }}')
        # It runs after the coverage it must not outlive, and the scan follows the binding check.
        coverage = next(step for step in self.steps if step.get('id') == 'coverage')
        self.assertGreater(self.steps.index(auth), self.steps.index(coverage))
        index = self.steps.index(auth)
        self.assertEqual(self.steps[index + 1].get('id'), 'binding')
        self.assertEqual(self.steps[index + 2], self.scan)
        self.assertEqual(sum('sonarqube-auth-action' in step.get('uses', '') for step in self.steps), 1)

    def test_auth_failure_is_loud_and_does_not_fail_the_job_when_not_required(self):
        report = self.named('Report SonarCloud authentication failure')
        result, output, summary = self.run_named(report, SONAR_REQUIRED='false')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('::error::', result.stdout)
        self.assertIn('did not run', summary)
        self.assertIn('not evidence of a scan', summary)

    def test_auth_failure_fails_the_job_when_required(self):
        report = self.named('Report SonarCloud authentication failure')
        result, output, summary = self.run_named(report, SONAR_REQUIRED='true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('::error::', result.stdout)
        self.assertIn('did not run', summary)

    def test_bound_project_mismatch_fails_before_the_scan(self):
        binding = self.named('Check the bound SonarCloud project')
        result, output, summary = self.run_named(
            binding, EXPECTED_KEY='storytold_x', EXPECTED_ORGANIZATION='storytold',
            BOUND_KEY='storytold_other', BOUND_ORGANIZATION='storytold')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('::error::', result.stdout)
        self.assertIn('storytold_other', result.stdout)
        self.assertIn('Nothing was scanned', result.stdout)
        result, output, summary = self.run_named(
            binding, EXPECTED_KEY='storytold_x', EXPECTED_ORGANIZATION='storytold',
            BOUND_KEY='storytold_x', BOUND_ORGANIZATION='someone-else')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('::error::', result.stdout)
        result, output, summary = self.run_named(
            binding, EXPECTED_KEY='storytold_x', EXPECTED_ORGANIZATION='storytold',
            BOUND_KEY='storytold_x', BOUND_ORGANIZATION='storytold')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_auth_mode_is_a_string_input_defaulting_to_token(self):
        # Existing callers pass nothing, so the default must keep them on the stored-token path.
        workflow = yaml.load((ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        flag = workflow['on']['workflow_call']['inputs']['auth-mode']
        self.assertEqual(flag['type'], 'string')
        self.assertEqual(flag['default'], 'token')


if __name__ == '__main__':
    unittest.main()

"""The shared gate workflow: pinned actions, a cache with explicit manual-branch opt-in, and caller
input that reaches the shell only through the environment, and tests sharded from one build. The
setup every job shares (actions/gate-setup) and the command runner (actions/gate-run) are tested
here too, as the legs run them."""
from pathlib import Path
from unittest import mock
import ast
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.load((ROOT / '.github/workflows/gate.yml').read_text(), Loader=yaml.BaseLoader)
INPUTS = WORKFLOW['on']['workflow_call']['inputs']
JOBS = WORKFLOW['jobs']
STEPS = JOBS['gate']['steps']
LOCK_CHECK = ('if ! git ls-files --error-unmatch -- Cargo.lock > /dev/null || ! git diff --exit-code -- Cargo.lock \\\n'
              '  || ! git diff --exit-code HEAD -- Cargo.lock; then')
SETUP = yaml.load((ROOT / 'actions/gate-setup/action.yml').read_text(), Loader=yaml.BaseLoader)
SETUP_STEPS = SETUP['runs']['steps']
RUN_STEP = next(s for s in yaml.load((ROOT / 'actions/gate-run/action.yml').read_text(), Loader=yaml.BaseLoader)['runs']['steps']
                if s['name'] == 'Gate')
# First-party actions in storytold/craft-common-actions are always referenced at @main.
OWN_ACTION_REV = 'main'
UNREACHED_RS_REV = 'main'
SETUP_ACTION = 'storytold/craft-common-actions/actions/gate-setup@' + OWN_ACTION_REV
CACHE = 'storytold/craft-common-actions/actions/rust-cache@main'
# Pushes to the default branch and opted-in manual runs: the runs that write caches.
WRITES = ("github.event_name != 'pull_request' && (github.ref_name == github.event.repository.default_branch"
          " || (inputs.cache-save-on-dispatch && github.event_name == 'workflow_dispatch'))")


def waits_for(job):
    """The jobs a gate job needs beside the main CI turn, which every job needs."""
    needs = JOBS[job]['needs']
    return [n for n in ([needs] if isinstance(needs, str) else needs) if n != 'main-ci-turn']


def step(name):
    """A step of the gate job, or else of the shared setup."""
    return next(s for s in STEPS + SETUP_STEPS if s.get('name') == name)


def setup(job='gate'):
    """The `with` a job passes to the shared setup."""
    return next(s for s in JOBS[job]['steps'] if s.get('uses') == SETUP_ACTION)['with']


def all_steps():
    for job_id, job in JOBS.items():
        for s in job['steps']:
            yield job_id, s
    for s in SETUP_STEPS:
        yield 'gate-setup', s
    yield 'gate-run', RUN_STEP


class Expression:
    """The part of GitHub's expression language the gate uses: literals, contexts, `!`, comparisons,
    `&&`/`||` (which return an operand), and format, fromJSON, toJSON, cancelled, always. Strings compare without
    case and mixed types compare as numbers, as on GitHub."""

    TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>-?\d+(?:\.\d+)?)|(?P<op>&&|\|\||==|!=|>=|<=|[!<>(),\[\]])"
                       r"|(?P<name>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))")

    def __init__(self, context):
        self.context = context

    def __call__(self, text):
        """A whole `${{ }}` value, or a string with `${{ }}` parts, evaluated the way a field is."""
        whole = re.fullmatch(r'\s*\$\{\{(.*)\}\}\s*', text, re.S)
        if whole and '${{' not in whole.group(1):
            return self.evaluate(whole.group(1))
        return re.sub(r'\$\{\{(.*?)\}\}', lambda m: self.string(self.evaluate(m.group(1))), text, flags=re.S)

    def evaluate(self, source):
        self.tokens = []
        position = 0
        source = source.strip()
        while position < len(source):
            match = self.TOKEN.match(source, position)
            if not match or match.end() == position:
                raise ValueError(f'cannot read {source[position:]!r}')
            self.tokens.append((match.lastgroup, match.group(match.lastgroup)))
            position = match.end()
        self.index = 0
        value = self.parse_or()
        assert self.index == len(self.tokens), source
        return value

    def peek(self):
        return self.tokens[self.index][1] if self.index < len(self.tokens) else None

    def take(self, expected=None):
        kind, value = self.tokens[self.index]
        assert expected is None or value == expected, (expected, value)
        self.index += 1
        return kind, value

    def parse_or(self):
        value = self.parse_and()
        while self.peek() == '||':
            self.take()
            right = self.parse_and()
            value = value if self.truthy(value) else right
        return value

    def parse_and(self):
        value = self.parse_compare()
        while self.peek() == '&&':
            self.take()
            right = self.parse_compare()
            value = right if self.truthy(value) else value
        return value

    def parse_compare(self):
        value = self.parse_unary()
        while self.peek() in ('==', '!=', '<', '>', '<=', '>='):
            _, op = self.take()
            value = self.compare(op, value, self.parse_unary())
        return value

    def parse_unary(self):
        if self.peek() == '!':
            self.take()
            return not self.truthy(self.parse_unary())
        return self.parse_primary()

    def parse_primary(self):
        kind, value = self.take()
        if value == '(':
            inner = self.parse_or()
            self.take(')')
            return inner
        if kind == 'str':
            return value[1:-1].replace("''", "'")
        if kind == 'num':
            return float(value) if '.' in value else int(value)
        if value in ('true', 'false'):
            return value == 'true'
        if value == 'null':
            return None
        if self.peek() == '(':
            self.take('(')
            args = []
            while self.peek() != ')':
                args.append(self.parse_or())
                if self.peek() == ',':
                    self.take()
            self.take(')')
            return self.call(value, args)
        current = self.context
        for part in value.split('.'):
            current = current.get(part) if isinstance(current, dict) else None
        return current

    def call(self, name, args):
        if name == 'format':
            return re.sub(r'\{(\d+)\}', lambda m: self.string(args[int(m.group(1)) + 1]), args[0])
        if name == 'fromJSON':
            return json.loads(args[0])
        if name == 'toJSON':
            return json.dumps(args[0])
        if name == 'contains':
            if isinstance(args[0], list):
                return any(self.compare('==', item, args[1]) for item in args[0])
            return self.string(args[1]).casefold() in self.string(args[0]).casefold()
        if name == 'cancelled':
            return self.context.get('cancelled', False)
        if name == 'always':
            return True
        if name == 'hashFiles':
            return 'files-hash'
        raise ValueError(name)

    @staticmethod
    def truthy(value):
        return value not in (False, 0, '', None) and value == value

    @staticmethod
    def string(value):
        if value is None:
            return ''
        if isinstance(value, bool):
            return 'true' if value else 'false'
        if isinstance(value, (list, dict)):
            return json.dumps(value)
        return str(value)

    @staticmethod
    def number(value):
        if value is None or value == '':
            return 0
        if isinstance(value, (bool, int, float)):
            return float(value)
        try:
            return float(value)
        except ValueError:
            return float('nan')

    def compare(self, op, left, right):
        if isinstance(left, str) and isinstance(right, str):
            left, right = left.casefold(), right.casefold()
        elif type(left) is not type(right):
            left, right = self.number(left), self.number(right)
        return {'==': left == right, '!=': left != right, '<': left < right, '>': left > right,
                '<=': left <= right, '>=': left >= right}[op]


def caller(event='push', ref='main', action='', **inputs):
    """The contexts a call of the gate sees: the workflow's defaults, then the caller's inputs."""
    values = {}
    for name, spec in INPUTS.items():
        default = spec.get('default', '')
        if spec['type'] == 'number':
            default = int(default)
        elif spec['type'] == 'boolean':
            default = default == 'true'
        values[name] = default
    values.update({name.replace('_', '-'): value for name, value in inputs.items()})
    return {'inputs': values, 'github': {'event_name': event, 'ref_name': ref,
                                         'event': {'action': action, 'repository': {'default_branch': 'main'}}}}


def run_script(script, env, directory=None):
    """Run a step's bash script with its env; returns (status, output, GITHUB_OUTPUT, GITHUB_ENV)."""
    with tempfile.TemporaryDirectory() as temp:
        directory = directory or temp
        output, github_env = Path(temp, 'github_output'), Path(temp, 'github_env')
        output.touch()
        github_env.touch()
        result = subprocess.run(
            ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', script],
            cwd=directory, capture_output=True, text=True, timeout=60,
            env={**os.environ, 'RUNNER_TEMP': temp, 'GITHUB_OUTPUT': str(output),
                 'GITHUB_ENV': str(github_env), **env})
        return (result.returncode, result.stdout + result.stderr, output.read_text().splitlines(),
                github_env.read_text().splitlines())


def scalar(value):
    """A YAML scalar as GitHub types it (the tests load YAML without typing)."""
    return int(value) if isinstance(value, str) and value.isdigit() else value


def composite(action, given, context):
    """The steps of a composite action that run, with their evaluated `with` and `env`. Its inputs
    arrive as strings, as GitHub passes them."""
    inputs = {name: spec.get('default', '') for name, spec in action['inputs'].items()}
    inputs.update({name: Expression.string(value) for name, value in given.items()})
    expression = Expression({**context, 'inputs': inputs})

    def fields(values):
        return {key: Expression.string(expression(value)) for key, value in (values or {}).items()}

    return [(s.get('name') or s['uses'], fields(s.get('with')), fields(s.get('env')))
            for s in action['runs']['steps']
            if 'if' not in s or Expression.truthy(expression.evaluate(s['if'].strip().removeprefix('${{').removesuffix('}}')))]


def graph(workflow=WORKFLOW, selection=None, warm_namespace='0' * 32, select_failed=False, select_outputs=None, turn=None,
          turn_result=None, **call):
    """The legs a call runs, as GitHub would expand them: (job, name, matrix, steps that run with
    their evaluated `with` and `env`, the shared setup's steps in its place). Every leg and step is
    assumed to pass. `selection` holds the outputs of the select job's select-platforms step, and
    `select_outputs` sets outputs of the select job's other steps, and `turn` the main CI turn's
    outputs and `turn_result` its result (by default it did not run)."""
    jobs = workflow['jobs']
    context = caller(**call)
    context['needs'] = {'main-ci-turn': {'result': turn_result or ('success' if turn else 'skipped'), 'outputs': dict(turn or {})}}
    expression = Expression(context)

    def condition(text):
        return Expression.truthy(expression.evaluate(text.strip().removeprefix('${{').removesuffix('}}')))

    def fields(values):
        return {key: expression(value) if isinstance(value, str) else value for key, value in (values or {}).items()}

    select = {'result': 'skipped', 'outputs': {}}
    if condition(jobs['select']['if']):
        steps = context['steps'] = {'warm-namespace': {'outputs': {'namespace': warm_namespace}}}
        for s in jobs['select']['steps']:
            if s.get('id') == 'select' and condition(s['if']):
                steps['select'] = {'outputs': dict(selection or {})}
            if s.get('id') == 'shards' and condition(s['if']):
                status, out, outputs, _ = run_script(s['run'], {k: expression.string(v) for k, v in fields(s['env']).items()})
                if status:
                    raise AssertionError(out)
                steps['shards'] = {'outputs': dict(line.split('=', 1) for line in outputs)}
        select = {'result': 'success', 'outputs': {name: expression.string(expression(value))
                                                   for name, value in jobs['select']['outputs'].items()}}
        select['outputs'].update(select_outputs or {})
        del context['steps']
        if select_failed:
            select = {'result': 'failure', 'outputs': {}}
    needs = context['needs'] = {**context['needs'], 'select': select}
    legs = []
    for job_id in ('build', 'lint', 'gate', 'warm-single', 'warm-superseding', 'warm', 'warm-merge', 'result'):
        job = jobs.get(job_id)
        runs = job is not None and condition(job['if'])
        needs[job_id] = {'result': 'success' if runs else 'skipped'}
        if not runs:
            continue
        matrix = {key: expression(value) if isinstance(value, str) else [scalar(v) for v in value]
                  for key, value in job['strategy']['matrix'].items()}
        exclude = matrix.pop('exclude', [])
        # GitHub fails a job whose matrix has an empty vector, so a job that may get one is skipped.
        empty = [key for key, values in matrix.items() if not values]
        if empty:
            raise AssertionError(f'{job_id}: matrix vector {empty[0]} has no values')
        combos = [{}]
        for key, values in matrix.items():
            combos = [{**combo, key: value} for combo in combos for value in values]
        combos = [combo for combo in combos
                  if not any(all(combo.get(k) == v for k, v in rule.items()) for rule in exclude)]
        for combo in combos:
            context['matrix'] = combo
            context['runner'] = {'os': 'Windows' if combo['os'].startswith('windows') else 'Linux',
                                 'temp': '/runner/temp'}
            steps = []
            context['steps'] = {}
            for s in job['steps']:
                if 'if' in s and not condition(s['if']):
                    continue
                if s.get('uses') == SETUP_ACTION:
                    steps.extend(composite(SETUP, fields(s.get('with')), context))
                else:
                    steps.append((s.get('name') or s['uses'], fields(s.get('with')), fields(s.get('env'))))
                if s.get('id') == 'warm-names':
                    # The artifact names come from this step's outputs, as on a runner.
                    # Its heredoc runs under this interpreter, so no `python` shim is needed.
                    helper = s['run'].split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
                    env = {k: expression.string(v) for k, v in fields(s['env']).items()}
                    with tempfile.TemporaryDirectory() as temp:
                        output = Path(temp, 'output')
                        result = subprocess.run([sys.executable, '-c', textwrap.dedent(helper)], capture_output=True,
                                                text=True, env={**os.environ, **env, 'GITHUB_OUTPUT': str(output)})
                        if result.returncode:
                            raise AssertionError(result.stdout + result.stderr)
                        outputs = output.read_text(encoding='utf-8').splitlines()
                    context['steps']['warm-names'] = {'outputs': dict(line.split('=', 1) for line in outputs)}
                if s.get('id') == 'unpack':
                    # The merge unpacked every leg; a replaced base would report skip=true.
                    context['steps']['unpack'] = {'outputs': {'skip': 'false'}}
            legs.append((job_id, expression(job['name']), combo, steps))
    return legs


def leg(legs, name):
    return next(steps for _, leg_name, _, steps in legs if leg_name == name)


def ran(steps, name):
    return next(((w, e) for n, w, e in steps if n == name), None)


class GateWorkflowTests(unittest.TestCase):
    def test_all_actions_are_pinned_to_a_commit(self):
        for job, s in all_steps():
            if 'uses' in s:
                with self.subTest(job=job, uses=s['uses']):
                    if s['uses'].startswith('storytold/craft-common-actions/'):
                        self.assertTrue(s['uses'].endswith('@main'))
                    else:
                        self.assertRegex(s['uses'], r'@[0-9a-f]{40}$')

    def test_a_saving_leg_trims_its_entry_after_its_last_build_command(self):
        # The trim must follow every command that builds, and it runs only where actions/rust-cache
        # set the unit record, which it does only in a leg that saves.
        for job, last_build in (('build', 'After the archive'), ('gate', 'Gate')):
            with self.subTest(job=job):
                names = [s.get('name') for s in JOBS[job]['steps']]
                trim = JOBS[job]['steps'][names.index('Trim the cache entry to this build')]
                self.assertEqual(trim['if'], "env.CRAFT_CACHE_UNITS != ''")
                # Deleting stops safely anywhere, so a failed trim must not fail the build or skip the save.
                self.assertEqual(trim.get('continue-on-error'), 'true')
                self.assertTrue(trim['uses'].startswith('storytold/craft-common-actions/actions/cache-trim@'))
                self.assertGreater(names.index('Trim the cache entry to this build'), names.index(last_build))
                later = JOBS[job]['steps'][names.index('Trim the cache entry to this build') + 1:]
                self.assertFalse([s for s in later if 'gate-run' in s.get('uses', '')])

    def test_every_trim_caps_the_entry_at_the_callers_size(self):
        trims = [(name, s) for name, job in JOBS.items() for s in job['steps']
                 if 'actions/cache-trim@' in s.get('uses', '')]
        # warm-single and warm-superseding run the gate job's steps.
        self.assertEqual({name for name, _ in trims}, {'build', 'gate', 'warm-single', 'warm-superseding', 'warm-merge'})
        for name, step in trims:
            with self.subTest(job=name):
                self.assertEqual(step.get('with', {}).get('max-size'), '${{ inputs.cache-max-size }}')
                self.assertEqual(step.get('with', {}).get('drop-executables'), '${{ inputs.cache-drop-executables }}')
        self.assertEqual(INPUTS['cache-max-size']['default'], '15')
        self.assertEqual(INPUTS['cache-drop-executables']['default'], '')

    def test_first_party_actions_share_reviewed_revision(self):
        expected = {'main-ci-turn', 'select-platforms', 'gate-setup', 'gate-run', 'restore-mtimes', 'cache-trim', 'unreached-rs', 'warm-merge',
                    'cache-prune', 'add-swap'}
        actual = set()
        prefix = 'storytold/craft-common-actions/actions/'
        for _, job in JOBS.items():
            for item in job['steps']:
                uses = item.get('uses', '')
                if not uses.startswith(prefix):
                    continue
                name, revision = uses[len(prefix):].split('@')
                self.assertEqual(revision, UNREACHED_RS_REV if name == 'unreached-rs' else OWN_ACTION_REV, name)
                actual.add(name)
        self.assertEqual(actual, expected)

    def test_lint_checkout_fetches_pr_merge_parent(self):
        checkout = next(s for s in JOBS['lint']['steps'] if str(s.get('uses', '')).startswith('actions/checkout@'))
        self.assertEqual(
            checkout['with'].get('fetch-depth'),
            "${{ github.event_name == 'pull_request' && 2 || 1 }}",
        )

    def test_manual_branch_saves_require_explicit_opt_in(self):
        # The approved condition token by token, in every job that writes: substrings were the gap,
        # since appending `|| true` keeps every one of them intact. Formatting stays free; a token
        # does not.
        for job in SAVING_JOBS:
            with self.subTest(job=job):
                self.assertEqual(tokens(cache_condition(job)), tokens(approved_condition(job)))
                self.assertEqual(tokens(condition_of(setup(job), 'writes')), tokens(APPROVED_CONDITION))
        self.assertEqual(WORKFLOW['on']['workflow_call']['inputs']['cache-save-on-dispatch']['default'], 'false')
        self.assertEqual(step('Save caller cache')['if'].split('&&')[-1].strip(), "inputs.writes == 'true'")
        self.assertEqual(step('Use sccache')['env']['WRITES'], '${{ inputs.writes }}')

    def test_packages_are_optional_and_empty_installs_none(self):
        packages = WORKFLOW['on']['workflow_call']['inputs']['packages']
        self.assertEqual(packages['required'], 'false')
        self.assertEqual(packages['default'], '')
        condition = step('Install Linux build dependencies')['if']
        self.assertIn("runner.os == 'Linux'", condition)
        self.assertIn("inputs.packages != ''", condition)

    def test_inputs_reach_scripts_only_through_env(self):
        for job, s in all_steps():
            if 'run' in s:
                with self.subTest(job=job, step=s.get('name')):
                    self.assertNotIn('${{', s['run'])

    def test_artifact_upload_is_opt_in_after_the_gate(self):
        inputs = WORKFLOW['on']['workflow_call']['inputs']
        for name in ('artifact-name', 'artifact-path'):
            with self.subTest(input=name):
                self.assertEqual(inputs[name]['type'], 'string')
                self.assertEqual(inputs[name]['required'], 'false')
                self.assertEqual(inputs[name]['default'], '')
        upload = step('Upload artifact')
        self.assertEqual(STEPS.index(upload), STEPS.index(step('Lockfile unchanged')) + 1)
        self.assertEqual(upload['if'], "inputs.artifact-name != '' && matrix.part == 'test'")
        self.assertEqual(upload['uses'],
                         'actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9')
        self.assertEqual(upload['with'], {
            'name': '${{ inputs.artifact-name }}-${{ matrix.os }}',
            'path': '${{ inputs.artifact-path }}',
            'if-no-files-found': 'error',
            'retention-days': '1',
        })


    def test_artifacts_never_come_from_lint_warm_or_shards(self):
        condition = step('Upload artifact')['if']
        for name in ['', 'archive-default']:
            for part in ['test', 'lint', 'warm', 'shard']:
                with self.subTest(name=name, part=part):
                    actual = Expression({'inputs': {'artifact-name': name}, 'matrix': {'part': part}}).evaluate(condition)
                    self.assertEqual(bool(actual), bool(name) and part == 'test')


class LockfileInvariantTests(unittest.TestCase):
    """The lockfile checks compare with HEAD, so a staged change to Cargo.lock fails them too."""
    PR_LINT = yaml.load((ROOT / '.github/workflows/pr-lint.yml').read_text(), Loader=yaml.BaseLoader)

    def check_run(self, steps, name):
        return next(s['run'] for s in steps if s.get('name') == name)

    def test_the_plain_lockfile_checks_compare_with_head(self):
        for job in ('build', 'gate'):
            with self.subTest(job=job):
                steps = [s for s in JOBS[job]['steps'] if s.get('name') == 'Lockfile unchanged']
                self.assertTrue(steps)
                for s in steps:
                    self.assertEqual(s['run'], 'git diff --exit-code HEAD -- Cargo.lock')
        runs = [s['run'] for j in self.PR_LINT['jobs'].values() for s in j['steps'] if s.get('name') == 'Lockfile unchanged']
        self.assertEqual(runs, ['git diff --exit-code HEAD -- Cargo.lock'])

    def test_the_build_checks_the_lockfile_after_the_after_archive_command(self):
        names = [s.get('name') for s in JOBS['build']['steps']]
        after = names.index('Lockfile unchanged after the after-archive command')
        self.assertGreater(after, names.index('After the archive'))
        self.assertEqual(JOBS['build']['steps'][after]['run'], 'git diff --exit-code HEAD -- Cargo.lock')

    def test_a_staged_lockfile_change_fails_the_check(self):
        command = 'git diff --exit-code HEAD -- Cargo.lock'
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                               cwd=directory, check=True, capture_output=True)
            lock = Path(directory, 'Cargo.lock')
            lock.write_text('version = 4\n')
            git('init', '-q')
            git('add', 'Cargo.lock')
            git('commit', '-q', '-m', 'lock')
            def check(text):
                return subprocess.run(['bash', '-c', text], cwd=directory, capture_output=True).returncode
            self.assertEqual(check(command), 0)
            lock.write_text('version = 4\n# changed\n')
            git('add', 'Cargo.lock')
            self.assertNotEqual(check(command), 0)
            # The old, unstaged-only check passed this same state.
            self.assertEqual(check('git diff --exit-code -- Cargo.lock'), 0)


class GateCommandTests(unittest.TestCase):
    STEP = RUN_STEP

    def run_gate(self, command):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory, 'ran')
            status, out, _, _ = run_script(self.STEP['run'], {'GATE': command.replace('MARK', f"touch '{marker}'"),
                                                              'GATE_TIMEOUT': '0'}, directory)
            return status, out, marker.exists()

    def test_a_whitespace_only_command_is_refused(self):
        for command in ('   ', '\n\t', ' \n '):
            with self.subTest(command=repr(command)):
                status, out, ran = self.run_gate(command)
                self.assertEqual(status, 1, out)
                self.assertIn('::error::', out)
                self.assertFalse(ran)

    def test_a_command_with_words_runs(self):
        status, out, ran = self.run_gate('MARK')
        self.assertEqual((status, ran), (0, True), out)


class GateTimeoutTests(unittest.TestCase):
    STEP = RUN_STEP

    def run_gate(self, command, minutes, fake_timeout=None):
        with tempfile.TemporaryDirectory() as directory:
            path = os.environ['PATH']
            if fake_timeout is not None:
                Path(directory, 'bin').mkdir()
                fake = Path(directory, 'bin', 'timeout')
                fake.write_text(fake_timeout)
                fake.chmod(0o755)
                path = f"{directory}/bin:{path}"
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', self.STEP['run']],
                cwd=directory, capture_output=True, text=True, timeout=60,
                env={**os.environ, 'PATH': path, 'GATE': command, 'GATE_TIMEOUT': minutes,
                     'RUNNER_TEMP': directory, 'RUNNER_OS': 'Linux'})
            return result.returncode, result.stdout + result.stderr

    def test_input_defaults_to_no_limit(self):
        self.assertEqual(WORKFLOW['on']['workflow_call']['inputs']['gate-timeout-minutes']['default'], '0')
        self.assertEqual(self.STEP['env'], {'GATE': '${{ inputs.command }}', 'GATE_TIMEOUT': '${{ inputs.timeout-minutes }}'})
        for job_id, s in all_steps():
            if s.get('uses') == 'storytold/craft-common-actions/actions/gate-run@' + OWN_ACTION_REV:
                with self.subTest(job=job_id, step=s['name']):
                    for part in ('test', 'warm', 'shard'):
                        for shard_minutes, expected in ((0, '140'), (-1, '140'), (90, '90' if part == 'shard' else '140')):
                            context = {'matrix': {'part': part}, 'inputs': {
                                'gate-timeout-minutes': 140, 'shard-gate-timeout-minutes': shard_minutes}}
                            self.assertEqual(str(Expression(context)(s['with']['timeout-minutes'])),
                                             expected if JOBS[job_id]['steps'] == STEPS else '140')

    def test_no_limit_runs_the_command_as_before(self):
        self.assertEqual(self.run_gate('echo ran; exit 3', '0'), (3, 'ran\n'))

    def test_limit_keeps_the_exit_status(self):
        self.assertEqual(self.run_gate('echo ran', '5'), (0, 'ran\n'))
        status, out = self.run_gate('false', '5')
        self.assertEqual(status, 1)
        self.assertNotIn('timed out', out)

    def test_watchdog_prints_processes_a_minute_before(self):
        # with a 1 minute limit the snapshot is due at once
        status, out = self.run_gate('sleep 2', '1')
        self.assertEqual(status, 0)
        self.assertIn('::group::Processes running one minute before the gate timeout', out)

    def test_timeout_is_reported(self):
        status, out = self.run_gate('true', '5', '#!/bin/sh\n[ "$1" = --version ] && exit 0\nexit 124\n')
        self.assertEqual(status, 124)
        self.assertIn('::error title=Gate timed out::', out)

    def test_without_gnu_timeout_runs_unlimited(self):
        status, out = self.run_gate('echo ran', '5', '#!/bin/sh\nexit 1\n')
        self.assertEqual(status, 0)
        self.assertIn('ran', out)
        self.assertIn('Gate timeout not set', out)

    def test_bad_value_warns_and_runs(self):
        status, out = self.run_gate('echo ran', '1.5')
        self.assertEqual(status, 0)
        self.assertIn('Gate timeout not set', out)


class CargoStallTests(unittest.TestCase):
    """Cargo fetches git dependencies through curl, which ends a stalled transfer, only when its HTTP
    settings are not the defaults. Every command that may run cargo needs such a setting."""

    def seconds(self, run, **env):
        """What the command prints, normally the HTTP_TIMEOUT it sees."""
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', run],
                cwd=directory, capture_output=True, text=True, timeout=60,
                env={**{k: v for k, v in os.environ.items() if k != 'HTTP_TIMEOUT'}, 'RUNNER_TEMP': directory,
                     'RUNNER_OS': 'Linux', **env})
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

    def test_commands_run_with_a_cargo_network_timeout(self):
        show = 'echo "${HTTP_TIMEOUT-unset}"'
        git_sources = yaml.load((ROOT / 'actions/check-git-sources/action.yml').read_text(),
                                Loader=yaml.BaseLoader)['runs']['steps'][0]
        for name, run, env in [
            ('gate', RUN_STEP['run'], {'GATE': show, 'GATE_TIMEOUT': '0'}),
            ('gate with a limit', RUN_STEP['run'], {'GATE': show, 'GATE_TIMEOUT': '5'}),
            ('caller setup', step('Caller setup')['run'], {'SETUP': show}),
            # `python3 "$CHECK_PATH"` runs this in place of the check, whose `cargo metadata` fetches.
            ('git sources', git_sources['run'], {
                'CHECK_PATH': '-cimport os; print(os.environ.get("HTTP_TIMEOUT", "unset"))',
                'WORKSPACE_DIR': '.', 'ALLOWED_PREFIX': ''}),
        ]:
            with self.subTest(name):
                self.assertRegex(self.seconds(run, **env), r'^[1-9][0-9]*$')
                self.assertEqual(self.seconds(run, HTTP_TIMEOUT='7', **env), '7')

    def test_the_git_dependency_checks_keep_cargos_transport(self):
        # From Rust 1.101 cargo fetches with the `git` command, which HTTP_TIMEOUT does not end.
        name = 'CARGO_NET_GIT_FETCH_WITH_CLI'
        action = yaml.load((ROOT / 'actions/check-git-sources/action.yml').read_text(), Loader=yaml.BaseLoader)
        env = {'CHECK_PATH': f'-cimport os; print(os.environ.get("{name}", "unset"))', 'WORKSPACE_DIR': '.', 'ALLOWED_PREFIX': ''}
        for value, expected in (('', 'false'), ('true', 'true')):
            self.assertEqual(self.seconds(action['runs']['steps'][0]['run'], **env, **{name: value}), expected)
        for workflow, job in (('release', 'git-sources'), ('nightly-unix', 'git-sources'), ('nightly-unsigned', 'git-sources'),
                              ('nightly-windows', 'git-sources')):
            with self.subTest(workflow=workflow):
                jobs = yaml.load((ROOT / f'.github/workflows/{workflow}.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)['jobs']
                self.assertEqual(jobs[job].get('env', {}).get(name), 'false')

    def test_the_gate_and_setup_commands_keep_cargos_transport(self):
        name = 'CARGO_NET_GIT_FETCH_WITH_CLI'
        show = f'echo "${{{name}-unset}}"'
        for title, run, env in (('gate', RUN_STEP['run'], {'GATE': show, 'GATE_TIMEOUT': '0'}),
                                ('caller setup', step('Caller setup')['run'], {'SETUP': show})):
            for value, expected in (('', 'false'), ('true', 'true')):
                with self.subTest(title, value=value):
                    self.assertEqual(self.seconds(run, **env, **{name: value}), expected)

    def test_callers_of_the_reusable_workflows_choose_cargos_transport(self):
        # A reusable workflow does not get its caller's workflow-level `env`, so an input sets it.
        name = 'CARGO_NET_GIT_FETCH_WITH_CLI'
        for file, job_id, title in (('sonarcloud', 'build', 'Build instrumented test archive'),
                                    ('sonarcloud', 'sonarcloud', 'Fetch locked Rust dependencies'),
                                    ('sonarcloud', 'sonarcloud', 'Generate Rust coverage'),
                                    ('freebsd', 'host-build', 'Build the workspace and its tests')):
            workflow = yaml.load((ROOT / f'.github/workflows/{file}.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
            job = workflow['jobs'][job_id]
            run = next(s for s in job['steps'] if s.get('name') == title)['run']
            for value in ('false', 'true'):
                with self.subTest(workflow=file, step=title, value=value), tempfile.TemporaryDirectory() as directory:
                    for tool, text in (('cargo', f'#!/bin/sh\necho "${{{name}-unset}}" >> "$CALLS"\n'), ('jq', '#!/bin/sh\n')):
                        Path(directory, tool).write_text(text, encoding='utf-8')
                        Path(directory, tool).chmod(0o755)
                    log = Path(directory, 'calls')
                    setting = {**workflow['env'], **job.get('env', {})}[name]
                    result = subprocess.run(
                        ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', run], cwd=directory,
                        capture_output=True, text=True, timeout=60,
                        env={**os.environ, 'PATH': f'{directory}{os.pathsep}{os.environ["PATH"]}', 'CALLS': str(log),
                             name: setting.replace('${{ inputs.cargo-git-fetch-with-cli }}', value),
                             'RUNNER_TEMP': directory, 'GITHUB_OUTPUT': str(Path(directory, 'output')),
                             'CARGO_FEATURES': '', 'SQLX_OFFLINE_INPUT': 'false', 'RUST_TEST_THREADS_INPUT': '',
                             'COVERAGE_IGNORE': '', 'CARGO_BUILD_EXTRA_ARGS': '', 'CARGO_BUILD_TARGET': 'x86_64-unknown-freebsd'})
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(set(log.read_text(encoding='utf-8').splitlines()), {value})

    def test_every_other_job_that_runs_cargo_has_a_network_timeout(self):
        # cargo at the start of a command, so not under `timeout`, or an app's build script.
        cargo = re.compile(r'''(?m)(?:^|[;|&({]|\b(?:if|then|do)\b)\s*(?:\w+=\S*\s+)*cargo(?:\s+\+\S+)?\s+[a-z]'''
                           r'''|["']cargo["'],|packaging/\S*(?:package|nightly)\.(?:sh|ps1)''')
        found = 0
        for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
            if path.name == 'gate.yml':  # Its commands go through gate-run and gate-setup.
                continue
            workflow = yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
            for job_id, job in workflow['jobs'].items():
                env = {**workflow.get('env', {}), **job.get('env', {})}
                runs = '\n'.join(re.sub(r'(?m)^\s*#.*$', '', s.get('run', '')) for s in job.get('steps', []))
                if not cargo.search(runs) and not any(name.startswith('CARGO_') for name in env):
                    continue
                found += 1
                # pr-lint.yml runs cargo through gate-run, which sets it. In the job's `env` it would
                # change the key of the gate's cache, which that job restores.
                own_transport = path.name != 'pr-lint.yml' and not path.name.startswith(('release', 'nightly'))
                with self.subTest(workflow=path.name, job=job_id):
                    self.assertRegex(env.get('HTTP_TIMEOUT', ''), r'^[1-9][0-9]*$')
                    if own_transport:
                        expected = 'false'
                        if 'workflow_call' in workflow['on']:
                            expected = '${{ inputs.cargo-git-fetch-with-cli }}'
                            option = workflow['on']['workflow_call']['inputs']['cargo-git-fetch-with-cli']
                            # GitHub refuses a value that is not a boolean.
                            self.assertEqual((option['type'], option['default']), ('boolean', 'false'))
                        self.assertEqual(env.get('CARGO_NET_GIT_FETCH_WITH_CLI'), expected)
                    # A virtual machine's guest sees only the variables its step forwards.
                    for s in job.get('steps', []):
                        if own_transport:
                            self.assertNotIn('CARGO_NET_GIT_FETCH_WITH_CLI', s.get('env', {}))
                        if 'envs' in s.get('with', {}):
                            self.assertIn('HTTP_TIMEOUT', s['with']['envs'].split())
                            if own_transport:
                                # The `git` command, when the caller chooses it, has limits of its own.
                                self.assertLessEqual({'CARGO_NET_GIT_FETCH_WITH_CLI', *GitStallTests.SETTINGS},
                                                     set(s['with']['envs'].split()))
        self.assertGreater(found, 0)


class GitStallTests(unittest.TestCase):
    """git waits on a stalled transfer forever unless GIT_HTTP_LOW_SPEED_LIMIT and _TIME are set."""

    SETTINGS = {k: v for k, v in WORKFLOW['env'].items() if k.startswith('GIT_HTTP_')}
    ADVERTISEMENT = (b'001e# service=git-upload-pack\n0000000eversion 2\n000cls-refs\n0012fetch=shallow\n'
                     b'0017object-format=sha1\n0000')

    def test_every_reusable_workflow_with_a_checkout_ends_a_stalled_transfer(self):
        self.assertEqual(set(self.SETTINGS), {'GIT_HTTP_LOW_SPEED_LIMIT', 'GIT_HTTP_LOW_SPEED_TIME'})
        checked = []
        for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
            if path.name.startswith(('release', 'nightly', 'flatpak-oci', 'regression-verify-release')):
                continue
            workflow = yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
            steps = [s for job in workflow['jobs'].values() for s in job.get('steps', [])]
            if 'workflow_call' not in workflow['on'] or not any(
                    s.get('uses', '').startswith('actions/checkout@') for s in steps):
                continue
            checked.append(path.name)
            with self.subTest(workflow=path.name):
                self.assertEqual({k: workflow.get('env', {}).get(k) for k in self.SETTINGS}, self.SETTINGS)
        self.assertIn('gate.yml', checked)
        self.assertIn('sonarcloud.yml', checked)

    def fetch(self, stall):
        """Fetches a commit as actions/checkout does, with the gate's limit held for 2 s, from a server that
        stops at `stall`. Returns the exit status, git's output and the requests."""
        requests = []
        release = threading.Event()
        advertisement = self.ADVERTISEMENT

        class Handler(http.server.BaseHTTPRequestHandler):
            def start(self, kind):
                self.send_response(200)
                self.send_header('Content-Type', f'application/x-git-upload-pack-{kind}')
                self.end_headers()

            def do_GET(self):
                requests.append('GET')
                self.start('advertisement')
                if stall != 'trickle':
                    self.wfile.write(advertisement)
                    return
                try:
                    while not release.wait(0.1):
                        self.wfile.write(b'x' * 200)
                        self.wfile.flush()
                except OSError:  # git gave up.
                    pass

            def do_POST(self):
                requests.append('POST')
                if stall == 'pack':
                    self.start('result')
                    self.wfile.write(b'000dpackfile\n0011\x01PACK\0\0\0\x02\0\0\0\x05')
                    self.wfile.flush()
                release.wait()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith('GIT_') and not k.lower().endswith('_proxy')}
            env.update(self.SETTINGS, GIT_HTTP_LOW_SPEED_TIME='2', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
            subprocess.run(['git', 'init', '-q', directory], check=True, env=env)
            # The timeout only ends a git that waits forever, which fails the test.
            result = subprocess.run(
                ['git', '-C', directory, '-c', 'protocol.version=2', 'fetch', '--no-tags', '--depth=1',
                 f'http://127.0.0.1:{server.server_port}/app.git', f'+{"1" * 40}:refs/remotes/pull/1/merge'],
                env=env, capture_output=True, text=True, timeout=120)
        return result.returncode, result.stderr, requests

    def test_git_ends_a_stalled_or_nearly_stalled_fetch(self):
        for stall, requests in (('trickle', ['GET']), ('answer', ['GET', 'POST']), ('pack', ['GET', 'POST'])):
            with self.subTest(stall):
                status, out, seen = self.fetch(stall)
                self.assertNotEqual(status, 0, out)
                self.assertIn('Operation too slow', out)
                self.assertEqual(seen, requests, out)

    def test_the_pull_request_lint_fetches_history_again_after_a_failure(self):
        workflow = yaml.load((ROOT / '.github/workflows/pr-lint.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
        run = next(s for s in workflow['jobs']['lint']['steps'] if s.get('id') == 'merge')['run']
        # The stand-in's fetch fails `FAILURES` times and leaves the repository shallow. The command
        # after the fetch ends the script with 7.
        git = ('#!/bin/sh\nif [ "$2" = --is-shallow-repository ]; then echo true; exit; fi\n'
               'if [ "$1" != fetch ]; then exit 7; fi\necho "$*" >> "$CALLS"\n'
               '[ "$(wc -l < "$CALLS")" -gt "$FAILURES" ]\n')
        for failures, status, calls in ((0, 7, 1), (1, 7, 2), (2, 7, 3), (9, 1, 3)):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as directory:
                for name, text in (('git', git), ('sleep', '#!/bin/sh\n')):
                    Path(directory, name).write_text(text, encoding='utf-8')
                    Path(directory, name).chmod(0o755)
                log = Path(directory, 'calls')
                result = subprocess.run(
                    ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', run], cwd=directory,
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, 'PATH': f'{directory}{os.pathsep}{os.environ["PATH"]}', 'CALLS': str(log),
                         'FAILURES': str(failures), 'HEAD_SHA': '1' * 40, 'BASE_SHA': '2' * 40, 'BRANCH': 'main'})
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                fetches = log.read_text(encoding='utf-8').splitlines()
                self.assertEqual(fetches, [fetches[0]] * calls)
                self.assertIn('--unshallow origin ' + '1' * 40, fetches[0])

    def test_the_pull_request_lint_recovers_when_the_failed_fetch_completed_the_history(self):
        workflow = yaml.load((ROOT / '.github/workflows/pr-lint.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
        run = next(s for s in workflow['jobs']['lint']['steps'] if s.get('id') == 'merge')['run']
        # Bash before 4.4 ends the step at an empty array under `set -u`. Newer versions do not show it.
        self.assertNotRegex(run, r'(?<!\+)"\$\{unshallow\[@\]\}"')
        real = shutil.which('git')
        # The real git, but the first fetch reports a failure after it has fetched everything. The
        # command after the fetch ends the script with 7.
        git = ('#!/bin/sh\nif [ "$1" = fetch ]; then\n  echo "$*" >> "$CALLS"\n  "$REAL_GIT" "$@" || exit\n'
               '  [ "$(wc -l < "$CALLS")" -gt 1 ]\n  exit\nfi\n'
               'if [ "$2" = --is-shallow-repository ]; then exec "$REAL_GIT" "$@"; fi\nexit 7\n')
        with tempfile.TemporaryDirectory() as directory:
            env = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')},
                   'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                   'GIT_AUTHOR_NAME': 'a', 'GIT_AUTHOR_EMAIL': 'a@example.com',
                   'GIT_COMMITTER_NAME': 'a', 'GIT_COMMITTER_EMAIL': 'a@example.com'}

            def call(*args):
                return subprocess.run([real, *args], check=True, env=env, capture_output=True, text=True).stdout.strip()

            source, clone, tools = (Path(directory, name) for name in ('source', 'clone', 'tools'))
            call('init', '-q', '-b', 'main', str(source))
            call('-C', str(source), 'config', 'uploadpack.allowFilter', 'true')
            for subject in ('one', 'two', 'three'):
                call('-C', str(source), 'commit', '-q', '--allow-empty', '-m', subject)
            call('clone', '-q', '--depth=1', source.as_uri(), str(clone))
            self.assertEqual(call('-C', str(clone), 'rev-parse', '--is-shallow-repository'), 'true')
            tools.mkdir()
            for name, text in (('git', git), ('sleep', '#!/bin/sh\n')):
                Path(tools, name).write_text(text, encoding='utf-8')
                Path(tools, name).chmod(0o755)
            log = Path(directory, 'calls')
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', run], cwd=clone,
                capture_output=True, text=True, timeout=60,
                env={**env, 'PATH': f'{tools}{os.pathsep}{env["PATH"]}', 'CALLS': str(log), 'REAL_GIT': real,
                     'HEAD_SHA': call('-C', str(source), 'rev-parse', 'HEAD'),
                     'BASE_SHA': call('-C', str(source), 'rev-parse', 'HEAD'), 'BRANCH': 'main'})
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertEqual(['--unshallow' in line.split() for line in log.read_text(encoding='utf-8').splitlines()],
                             [True, False])
            self.assertEqual(call('-C', str(clone), 'rev-list', '--count', 'refs/remotes/origin/main'), '3')


@unittest.skipUnless(os.environ.get('RUN_NATIVE_CARGO_FIXTURE') == '1', 'native Cargo fixture opt-in')
class NativeCargoStallTests(unittest.TestCase):
    def test_a_stalled_git_fetch_ends_and_is_retried(self):
        requests = []
        release = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                if len(requests) > 1:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/x-git-upload-pack-advertisement')
                self.end_headers()
                self.wfile.write(b'001e# service=git-upload-pack\n')
                self.wfile.flush()
                release.wait()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'src').mkdir()
            Path(directory, 'src/lib.rs').write_text('')
            Path(directory, 'Cargo.toml').write_text(
                '[package]\nname = "stall"\nversion = "0.1.0"\nedition = "2021"\n'
                f'[dependencies]\ndep = {{ git = "http://127.0.0.1:{server.server_port}/dep.git" }}\n')
            env = {k: v for k, v in os.environ.items()
                   if k not in ('CARGO_HTTP_TIMEOUT', 'HTTP_TIMEOUT', 'CARGO_NET_GIT_FETCH_WITH_CLI')}
            gate = subprocess.Popen(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', RUN_STEP['run']],
                cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                env={**env, 'GATE': 'cargo fetch', 'GATE_TIMEOUT': '0', 'CARGO_NET_RETRY': '1',
                     'CARGO_HOME': f'{directory}/cargo-home', 'RUNNER_TEMP': directory, 'RUNNER_OS': 'Linux'})
            try:
                # The step's own limit on a stall is 60 s.
                out, _ = gate.communicate(timeout=150)
            except subprocess.TimeoutExpired:
                os.killpg(gate.pid, signal.SIGKILL)
                out, _ = gate.communicate()
                self.fail(f'cargo still waits on the stalled connection:\n{out}')
        self.assertNotEqual(gate.returncode, 0, out)
        self.assertGreater(len(requests), 1, out)


class CallerEnvironmentTests(unittest.TestCase):
    STEP = step('Caller environment')

    def run_step(self, runner_os='Linux', **inputs):
        env = {'ALL': '', 'LINUX': '', 'WINDOWS': '', 'DEV_DEBUG': '', 'DEV_STRIP': 'false', **inputs}
        with tempfile.TemporaryDirectory() as directory:
            github_env = Path(directory, 'github_env')
            github_env.touch()
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', self.STEP['run']],
                cwd=directory, capture_output=True, text=True,
                env={**os.environ, **env, 'RUNNER_OS': runner_os, 'GITHUB_ENV': str(github_env)})
            return result.returncode, github_env.read_text().splitlines()

    def test_the_step_reads_its_inputs_from_env(self):
        self.assertEqual(set(self.STEP['env']), {'ALL', 'LINUX', 'WINDOWS', 'DEV_DEBUG', 'DEV_STRIP', 'DEV_CGU'})

    def test_dev_cgu_sets_codegen_units(self):
        self.assertEqual(self.run_step(DEV_CGU='32'), (0, ['CARGO_PROFILE_DEV_CODEGEN_UNITS=32']))

    def test_dev_cgu_is_overridden_by_caller_env(self):
        rc, lines = self.run_step('Linux', DEV_CGU='32', ALL='CARGO_PROFILE_DEV_CODEGEN_UNITS=16',
                                 LINUX='CARGO_PROFILE_DEV_CODEGEN_UNITS=8')
        self.assertEqual(rc, 0)
        self.assertEqual(lines, [
            'CARGO_PROFILE_DEV_CODEGEN_UNITS=32',
            'CARGO_PROFILE_DEV_CODEGEN_UNITS=16',
            'CARGO_PROFILE_DEV_CODEGEN_UNITS=8',
        ])

    def test_dev_cgu_defaults_to_no_setting(self):
        rc, lines = self.run_step()
        self.assertEqual(rc, 0)
        self.assertFalse(any(line.startswith('CARGO_PROFILE_DEV_CODEGEN_UNITS=') for line in lines))

    def test_dev_cgu_rejects_non_integer_zero_and_negative(self):
        for value in ('abc', '0', '-4', '32x', '4294967296', '99999999999999999999'):
            with self.subTest(value=value):
                rc, lines = self.run_step(DEV_CGU=value)
                self.assertEqual(rc, 1)
                self.assertFalse(any(line.startswith('CARGO_PROFILE_DEV_CODEGEN_UNITS=') for line in lines))

    def test_dev_cgu_accepts_u32_max(self):
        self.assertEqual(self.run_step(DEV_CGU='4294967295'), (0, ['CARGO_PROFILE_DEV_CODEGEN_UNITS=4294967295']))

    def test_writes_shared_and_per_os_lines(self):
        inputs = {'ALL': 'A=1\n\nB=two words', 'LINUX': 'ONLY_LINUX=1', 'WINDOWS': 'ONLY_WINDOWS=1',
                  'DEV_DEBUG': 'line-tables-only'}
        self.assertEqual(self.run_step('Linux', **inputs), (0, [
            'CARGO_PROFILE_DEV_DEBUG=line-tables-only', 'A=1', 'B=two words', 'ONLY_LINUX=1']))
        self.assertEqual(self.run_step('Windows', **inputs)[1][-1], 'ONLY_WINDOWS=1')

    def test_dev_strip_sets_the_test_profile(self):
        self.assertEqual(self.run_step(DEV_STRIP='true')[1],
                         ['CARGO_PROFILE_TEST_DEBUG=0', 'CARGO_PROFILE_TEST_STRIP=symbols'])

    def test_rejects_a_line_that_is_not_key_value(self):
        for line in ('NOT AN ASSIGNMENT', '1X=1', 'X<<EOF'):
            with self.subTest(line=line):
                self.assertEqual(self.run_step(ALL=f'GOOD=1\n{line}')[0], 1)


class UseSccacheTests(unittest.TestCase):
    STEP = step('Use sccache')

    def run_step(self, writes='false', **extra):
        with tempfile.TemporaryDirectory() as directory:
            github_env = Path(directory, 'github_env')
            github_env.touch()
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(('SCCACHE_', 'AWS_'))}
            env.update({
                'WRITES': writes,
                'VERSION': 'v2-abc',
                'CACHE_VERSION': 'v2',
                'GITHUB_WORKSPACE': directory,
                'GITHUB_ENV': str(github_env),
                **extra,
            })
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                cwd=directory, capture_output=True, text=True, env=env)
            return result.returncode, github_env.read_text().splitlines()

    def test_s3_bucket_disables_gha_and_defaults_readonly_on_pr(self):
        rc, lines = self.run_step(writes='false', SCCACHE_BUCKET='my-r2-bucket', AWS_ACCESS_KEY_ID='test')
        self.assertEqual(rc, 0)
        self.assertIn('SCCACHE_S3_KEY_PREFIX=sccache/v2', lines)
        self.assertIn('SCCACHE_GHA_ENABLED=false', lines)
        self.assertIn('SCCACHE_S3_RW_MODE=READ_ONLY', lines)
        self.assertNotIn('SCCACHE_S3_NO_CREDENTIALS=true', lines)

    def test_s3_bucket_forces_readonly_over_preconfigured_write_mode(self):
        rc, lines = self.run_step(
            writes='false', SCCACHE_BUCKET='my-r2-bucket', SCCACHE_S3_RW_MODE='READ_WRITE')
        self.assertEqual(rc, 0)
        self.assertIn('SCCACHE_S3_RW_MODE=READ_ONLY', lines)

    def test_s3_bucket_allows_writes_when_enabled(self):
        rc, lines = self.run_step(writes='true', SCCACHE_BUCKET='my-r2-bucket')
        self.assertEqual(rc, 0)
        self.assertIn('SCCACHE_S3_KEY_PREFIX=sccache/v2', lines)
        self.assertNotIn('SCCACHE_S3_RW_MODE=READ_ONLY', lines)

    def test_s3_bucket_preserves_explicit_key_prefix(self):
        rc, lines = self.run_step(
            writes='false', SCCACHE_BUCKET='my-r2-bucket',
            SCCACHE_S3_KEY_PREFIX='custom/prefix')
        self.assertEqual(rc, 0)
        self.assertNotIn('SCCACHE_S3_KEY_PREFIX=custom/prefix', lines)
        self.assertNotIn('SCCACHE_S3_KEY_PREFIX=sccache/v2', lines)

    def test_webdav_and_gha_fallback_stay_unchanged(self):
        rc_wd, lines_wd = self.run_step(writes='false', SCCACHE_WEBDAV_ENDPOINT='https://cache.local')
        self.assertEqual(rc_wd, 0)
        self.assertIn('SCCACHE_WEBDAV_KEY_PREFIX=sccache/v2', lines_wd)
        self.assertIn('SCCACHE_WEBDAV_RW_MODE=READ_ONLY', lines_wd)
        rc_gha, lines_gha = self.run_step(writes='false')
        self.assertEqual(rc_gha, 0)
        self.assertIn('SCCACHE_GHA_ENABLED=true', lines_gha)
        self.assertIn('SCCACHE_GHA_VERSION=v2-abc', lines_gha)
        self.assertIn('SCCACHE_GHA_RW_MODE=READ_ONLY', lines_gha)


class CallerSetupTests(unittest.TestCase):
    STEP = step('Caller setup')

    def run_step(self, setup):
        with tempfile.TemporaryDirectory() as directory:
            github_env = Path(directory, 'github_env')
            github_env.touch()
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', self.STEP['run']],
                cwd=directory, capture_output=True, text=True,
                env={**os.environ, 'SETUP': setup, 'RUNNER_TEMP': directory,
                     'GITHUB_ENV': str(github_env)})
            return result.returncode, github_env.read_text().splitlines(), Path(directory, 'setup-ran').exists()

    def test_setup_input_is_passed_through_env_before_the_gate(self):
        self.assertEqual(set(self.STEP['env']), {'SETUP'})
        for job in ('build', 'gate'):
            names = [s.get('name') for s in JOBS[job]['steps']]
            self.assertLess(names.index('Setup'), names.index('Build the test archive' if job == 'build' else 'Gate'))
            self.assertEqual(setup(job)['setup-command'], '${{ inputs.setup-command }}')
        self.assertNotIn('${{', self.STEP['run'])

    def test_setup_can_provision_data_and_export_its_path(self):
        setup = 'touch setup-ran\necho "CRAFT_PSD_CORPUS=/corpus" >> "$GITHUB_ENV"'
        self.assertEqual(self.run_step(setup), (0, ['CRAFT_PSD_CORPUS=/corpus'], True))

    def test_setup_failure_stops_the_gate_job(self):
        self.assertEqual(self.run_step('exit 17')[0], 17)


class CallerCacheTests(unittest.TestCase):
    def test_restored_before_the_setup_and_saved_after_it(self):
        restore, caller, save = step('Restore caller cache'), step('Caller setup'), step('Save caller cache')
        self.assertLess(SETUP_STEPS.index(restore), SETUP_STEPS.index(caller))
        self.assertEqual(SETUP_STEPS.index(save), SETUP_STEPS.index(caller) + 1)
        for s in (restore, save):
            with self.subTest(step=s['name']):
                self.assertEqual(s['with']['key'], '${{ steps.caller-key.outputs.key }}')
                self.assertEqual(s['with']['path'], '${{ inputs.cache-paths }}')
                self.assertIn("inputs.cache-paths != '' && inputs.caller-setup == 'true'", s['if'])

    def test_saved_only_where_the_dependency_cache_saves(self):
        condition = re.sub(r'\s+', ' ', step('Save caller cache')['if'])
        self.assertTrue(condition.endswith("&& inputs.writes == 'true'"), condition)
        self.assertIn("steps.caller-cache.outputs.cache-hit != 'true'", condition)
        saves = graph(cache_paths='corpus', cache_key='k', setup_command='true')
        self.assertTrue(ran(leg(saves, 'gate (ubuntu-24.04)'), 'Save caller cache'))
        self.assertIsNone(ran(leg(graph(event='pull_request', ref='x', cache_paths='corpus', cache_key='k'),
                                  'gate (ubuntu-24.04)'), 'Save caller cache'))

    def run_key(self, key, files='', files_hash=''):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, 'output')
            output.touch()
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', step('Caller cache key')['run']],
                cwd=directory, capture_output=True, text=True,
                env={**os.environ, 'KEY': key, 'FILES': files, 'FILES_HASH': files_hash, 'GITHUB_OUTPUT': str(output)})
            return result.returncode, output.read_text()

    def test_the_key_holds_the_pins_and_the_files_hash(self):
        self.assertEqual(self.run_key('psd-corpus-7433'), (0, 'key=gate-caller-psd-corpus-7433\n'))
        self.assertEqual(self.run_key('psd', 'scripts/x.sh', 'abc'), (0, 'key=gate-caller-psd-abc\n'))

    def test_a_missing_key_or_unmatched_files_fail(self):
        self.assertEqual(self.run_key('')[0], 1)
        self.assertEqual(self.run_key('psd', 'scripts/missing.sh', '')[0], 1)


class WarmPartTests(unittest.TestCase):
    JOB = WORKFLOW['jobs']['gate']

    def test_the_warm_leg_exists_only_where_the_cache_saves_and_without_an_archive(self):
        self.assertEqual(INPUTS['warm-command']['default'], '')
        for job in ('warm-single', 'warm-superseding'):
            condition = re.sub(r'\s+', ' ', JOBS[job]['if'])
            self.assertIn(f"inputs.warm-command != '' && inputs.archive-command == '' && !inputs.warm-split && {WRITES}", condition)
        self.assertNotIn('warm', self.JOB['strategy']['matrix']['part'])

    def test_the_warm_leg_runs_its_command_and_saves_the_gate_entry(self):
        self.assertTrue(step('Gate')['with']['command'].startswith(
            "${{ matrix.part == 'warm' && inputs.warm-command || "))
        self.assertEqual(setup()['cache-job'], "${{ inputs.cache-name != '' && format('gate-{0}', inputs.cache-name) || 'gate' }}")
        self.assertIn("(matrix.part == 'warm' || inputs.warm-command == '' && matrix.shard <= 1)", setup()['cache-save'])
        self.assertEqual(next(s for s in SETUP_STEPS if s.get('uses') == CACHE)['with']['cache-on-failure'], 'false')


# Commits of the cache entries in the split-warm tests: the warm legs', a later one, this run's.
OLD, NEW = 'a' * 40, 'b' * 40
SPLIT = dict(test_shards=3, shard_command='cargo xtask ci shard', warm_command='cargo xtask ci warm', warm_split=True)


class WarmSplitTests(unittest.TestCase):
    def documents_lockfile_requirement(self, text):
        plain = ' '.join(text.replace('`', '').split()).lower()
        sentences = re.split(r'(?<=\.)\s+', plain)
        committed = any('cargo.lock' in s and re.search(r'\b(must|has to|is required)\b', s)
                        and re.search(r'\bcommit', s)
                        and not re.search(r"\b(not|no|neither|nor|never|cannot|only|when|if|unless)\b|n't\b", s)
                        for s in sentences)
        unchanged = any('setup-command' in s and 'warm build' in s
                        and re.search(r'\b(must not|may not|cannot|neither\b[^.!?]*?\bmay)\s+'
                                      r'(change|modify|rewrite|update)\s+(it|cargo\.lock)\b', s)
                        and not re.search(r'\b(fail|but|except|unless)\b', s) for s in sentences)
        return committed and unchanged

    def test_warm_split_documents_the_committed_lockfile_requirement(self):
        description = INPUTS['warm-split']['description']
        readme = (ROOT / 'README.md').read_text()
        section = readme.split('With `test-shards`, `warm-command` and `warm-split: true`', 1)[1].split(
            'With `lint-command`', 1)[0]
        for text in (description, section):
            with self.subTest(text=text):
                self.assertTrue(self.documents_lockfile_requirement(text), text)
        self.assertFalse(self.documents_lockfile_requirement(
            'Cargo.lock must be committed only when publishing. '
            'Neither setup-command nor the warm build may change it.'))
        self.assertFalse(self.documents_lockfile_requirement(
            'Cargo.lock must be committed. '
            'Setup-command and the warm build must not fail when they change it.'))
        self.assertFalse(self.documents_lockfile_requirement(
            'Cargo.lock must be committed. '
            'Neither setup-command nor the warm build may change the cache key.'))

    def names(self, **call):
        return [(job, name) for job, name, _, _ in graph(**call)]

    def test_split_is_off_by_default_and_keeps_the_single_warm_leg(self):
        self.assertEqual(INPUTS['warm-split']['default'], 'false')
        names = self.names(**dict(SPLIT, warm_split=False))
        self.assertIn(('warm-single', 'cache warm (ubuntu-24.04)'), names)
        self.assertFalse([n for n in names if n[0] in ('warm', 'warm-merge')])

    def test_one_warm_leg_per_shard_then_one_merge_leg_per_runner(self):
        names = self.names(os=TWO_RUNNERS, **SPLIT)
        self.assertNotIn(('warm-single', 'cache warm (ubuntu-24.04)'), names)
        warm = [n for n in names if n[0] in ('warm', 'warm-merge')]
        self.assertEqual(warm, [('warm', f'cache warm {k}/3 ({os})') for os in ('ubuntu-24.04', 'windows-latest')
                                for k in (1, 2, 3)]
                         + [('warm-merge', 'cache warm (ubuntu-24.04)'), ('warm-merge', 'cache warm (windows-latest)')])
        # The merge leg waits only for the warm legs, never for the test shards.
        self.assertEqual(waits_for('warm-merge'), ['select', 'warm'])
        self.assertEqual(waits_for('warm'), ['select'])

    def test_pull_requests_run_no_warm_leg(self):
        names = self.names(event='pull_request', ref='x', **SPLIT)
        self.assertFalse([n for n in names if 'cache warm' in n[1]])

    def test_warm_legs_restore_only_and_build_their_own_shard(self):
        legs = graph(**SPLIT)
        for k in (1, 2, 3):
            with self.subTest(shard=k):
                steps = leg(legs, f'cache warm {k}/3 (ubuntu-24.04)')
                cache, _ = ran(steps, CACHE)
                self.assertEqual((cache['job'], cache['save-if']), ('gate', 'false'))
                self.assertEqual(ran(steps, 'Shard environment')[1], {'SHARD': k, 'SHARDS': 3})
                self.assertEqual(ran(steps, 'Gate')[0]['command'], 'cargo xtask ci warm')
                self.assertEqual(ran(steps, "Upload the build's files")[0]['name'], f'gate-warm-ubuntu-24.04-{"0" * 32}-{k}')

    def test_the_merge_leg_unpacks_every_warm_leg_then_saves_one_trimmed_entry(self):
        steps = leg(graph(cache_workspace_crates=True, **SPLIT), 'cache warm (ubuntu-24.04)')
        cache, _ = ran(steps, CACHE)
        self.assertEqual((cache['job'], cache['save-if']), ('gate', 'true'))
        self.assertEqual(self.warm_pattern(steps), f'gate-warm-ubuntu-24.04-{"0" * 32}-+([0-9])')
        self.assertIsNone(ran(steps, 'Shard environment'))
        names = [n for n, _, _ in steps]
        self.assertLess(names.index(CACHE), names.index("Download the warm legs' files"))
        self.assertLess(names.index("Download the warm legs' files"), names.index("Unpack the warm legs' files"))
        # Nothing builds in the merge leg: the legs' records name the units the trim keeps.
        self.assertNotIn('Gate', names)
        self.assertEqual(ran(steps, "Unpack the warm legs' files")[0]['prefix'], f'gate-warm-ubuntu-24.04-{"0" * 32}-')
        self.assertLess(names.index("Unpack the warm legs' files"), names.index('Record the cache commit'))
        named = leg(graph(cache_name='msrv', **SPLIT), 'cache warm (ubuntu-24.04)')
        hashed = 'gate-warm-~' + hashlib.sha256(b'msrv\0ubuntu-24.04').hexdigest()[:40] + '-' + '0' * 32 + '-'
        self.assertEqual(self.warm_pattern(named), hashed + '+([0-9])')
        self.assertEqual(ran(leg(graph(cache_name='msrv', **SPLIT), 'cache warm 1/3 (ubuntu-24.04)'),
                             "Upload the build's files")[0]['name'], hashed + '1')
        trim = next(s for s in JOBS['warm-merge']['steps'] if s.get('name') == 'Trim the cache entry to this build')
        self.assertEqual(trim['if'], "env.CRAFT_CACHE_UNITS != '' && steps.unpack.outputs.skip == 'false'")
        self.assertEqual(trim['continue-on-error'], 'true')

    def test_the_merge_leg_records_the_files_that_the_warm_legs_modified(self):
        legs = graph(cache_workspace_crates=True, **SPLIT)
        warm = leg(legs, 'cache warm 1/3 (ubuntu-24.04)')
        names = [name for name, _, _ in warm]
        order = [names.index(name) for name in ('Gate', 'Record the modified files', 'Add the list of modified files',
                                                "Upload the build's files")]
        self.assertEqual(order, sorted(order))
        merge = leg(legs, 'cache warm (ubuntu-24.04)')
        self.assertEqual(ran(merge, 'Record the cache commit')[0]['modified-lists'],
                         ran(merge, "Download the warm legs' files")[0]['path'])
        warm = leg(graph(**SPLIT), 'cache warm 1/3 (ubuntu-24.04)')
        self.assertIsNone(ran(warm, 'Record the modified files'))
        self.assertIsNone(ran(warm, 'Add the list of modified files'))

    def test_the_merge_leg_saves_in_an_explicit_step_only_after_a_merge(self):
        steps = JOBS['warm-merge']['steps']
        names = [s.get('name') for s in steps]
        setup = steps[names.index('Setup')]['with']
        self.assertEqual((setup['cache-save'], setup['cache-save-mode']), ('true', 'approved'))
        unpack = steps[names.index("Unpack the warm legs' files")]
        self.assertEqual(unpack['id'], 'unpack')
        self.assertEqual(unpack['with']['report-skip'], 'true')
        record = steps[names.index('Record the cache commit')]
        self.assertEqual(record['if'], "inputs.cache-workspace-crates && steps.unpack.outputs.skip == 'false'")
        save = steps[names.index('Save the cache entry')]
        self.assertEqual(save['if'], "steps.unpack.outputs.skip == 'false'")
        # The approval follows the unpack, the commit record and the trim.
        for before in ("Unpack the warm legs' files", 'Record the cache commit', 'Trim the cache entry to this build'):
            self.assertLess(names.index(before), names.index('Save the cache entry'))
        action = yaml.safe_load((ROOT / 'actions/warm-merge/action.yml').read_text())
        self.assertEqual(action['outputs']['skip']['value'], '${{ steps.unpack.outputs.skip }}')
        self.assertEqual(action['runs']['steps'][0]['id'], 'unpack')
        self.assertEqual(action['inputs']['report-skip']['default'], 'false')
        # The approval is the only way the job sets the variable the post step reads.
        self.assertEqual(save['run'], 'echo "CRAFT_CACHE_SAVE_APPROVED=true" >> "$GITHUB_ENV"')
        writers = [(job, s.get('name')) for job, s in all_steps() if 'CRAFT_CACHE_SAVE_APPROVED' in s.get('run', '')]
        self.assertEqual(writers, [('warm-merge', 'Save the cache entry')])

    def test_rust_cache_post_saves_with_save_mode_approved_only_after_approval(self):
        # The runner evaluates a post step's inputs when the post step runs, with the job's env at that time.
        cache = yaml.load((ROOT / 'actions/rust-cache/action.yml').read_text(), Loader=yaml.BaseLoader)
        saving = [s for s in cache['runs']['steps'] if 'rust-cache@' in s.get('uses', '')
                  and s['with'].get('save-if') != 'false']
        self.assertEqual(len(saving), 4)
        for s in saving:
            for mode, approved, save, expected in (('post', None, 'true', 'true'), ('post', None, 'false', 'false'),
                                                   ('approved', None, 'true', 'false'),
                                                   ('approved', 'false', 'true', 'false'),
                                                   ('approved', 'true', 'true', 'true'),
                                                   ('approved', 'true', 'false', 'false')):
                if save == 'false' and "steps.save.outputs.save ||" not in s['with']['save-if']:
                    # The workspace steps run only when steps.save.outputs.save is true.
                    continue
                with self.subTest(step=s['name'], mode=mode, approved=approved, save=save):
                    env = {} if approved is None else {'CRAFT_CACHE_SAVE_APPROVED': approved}
                    value = Expression({'inputs': {'save-mode': mode}, 'env': env,
                                        'steps': {'save': {'outputs': {'save': save}}}})(s['with']['save-if'])
                    self.assertEqual(Expression.string(value), expected)

    def warm_pattern(self, steps):
        """The merge leg's download pattern, from its naming step's outputs."""
        naming = next(s for s in JOBS['warm-merge']['steps'] if s.get('id') == 'warm-names')
        self.assertEqual(set(naming['env']['MSYS2_ENV_CONV_EXCL'].split(';')), {'CACHE_NAME', 'RUNNER_LABEL'})
        return ran(steps, "Download the warm legs' files")[0]['pattern']

    @staticmethod
    def matches(name, pattern):
        """Minimatch's reading of a pattern made of a literal prefix and `+([0-9])`."""
        prefix = pattern.removesuffix('+([0-9])')
        return pattern.endswith('+([0-9])') and name.startswith(prefix) and name[len(prefix):].isdigit()

    def test_a_cache_name_and_a_runner_label_that_join_alike_do_not_share_artifacts(self):
        calls = {'named': ({'cache_name': 'msrv'}, 'ubuntu-24.04'),
                 'unnamed': ({'os': '["msrv-ubuntu-24.04"]'}, 'msrv-ubuntu-24.04')}
        uploads, patterns = {}, {}
        for key, (call, label) in calls.items():
            uploads[key] = ran(leg(graph(**call, **SPLIT), f'cache warm 1/3 ({label})'), "Upload the build's files")[0]['name']
            patterns[key] = self.warm_pattern(leg(graph(**call, **SPLIT), f'cache warm ({label})'))
        self.assertTrue(self.matches(uploads['named'], patterns['named']))
        self.assertTrue(self.matches(uploads['unnamed'], patterns['unnamed']))
        self.assertFalse(self.matches(uploads['named'], patterns['unnamed']))
        self.assertFalse(self.matches(uploads['unnamed'], patterns['named']))

    def test_a_cache_name_with_glob_characters_downloads_only_its_own_legs(self):
        prefixes = {}
        names = ('debug(asan){local}', 'msrv[1]${a,b}!(x)+@', 'msrv(1)', 'msrv-1-', 'x' * 200, 'msrv',
                 'msrv-ubuntu-24.04-2')
        for name in names:
            with self.subTest(cache_name=name):
                merge = leg(graph(cache_name=name, **SPLIT), 'cache warm (ubuntu-24.04)')
                pattern = self.warm_pattern(merge)
                prefix = ran(merge, "Unpack the warm legs' files")[0]['prefix']
                self.assertEqual(pattern, prefix + '+([0-9])')
                # Only letters, digits, `.`, `_`, `-` and `~` before the shard glob, so Minimatch
                # reads the prefix literally.
                self.assertRegex(prefix, r'^gate-warm-[A-Za-z0-9._~-]+-$')
                digest = hashlib.sha256(f'{name}\0ubuntu-24.04'.encode('utf-8')).hexdigest()[:40]
                self.assertEqual(prefix, f'gate-warm-~{digest}-{"0" * 32}-')
                for k in (1, 2, 3):
                    uploaded = ran(leg(graph(cache_name=name, **SPLIT), f'cache warm {k}/3 (ubuntu-24.04)'),
                                   "Upload the build's files")[0]['name']
                    self.assertEqual(uploaded, f'{prefix}{k}')
                    self.assertTrue(self.matches(uploaded, pattern), (uploaded, pattern))
                self.assertTrue(self.matches(f'{prefix}10', pattern))
                for other in ('gate-warm-ubuntu-24.04-1', 'gate-warm-x-ubuntu-24.04-1', f'{prefix[:-1]}-arm-1'):
                    self.assertFalse(self.matches(other, pattern), (other, pattern))
                prefixes[name] = prefix
        self.assertEqual(len(set(prefixes.values())), len(prefixes))
        for name, prefix in prefixes.items():
            for other, other_prefix in prefixes.items():
                if other != name:
                    self.assertFalse(self.matches(f'{other_prefix}1', prefix + '+([0-9])'), (name, other))

    def test_the_merge_gets_the_shard_count_and_the_lockfile_is_checked_before_packing(self):
        unpack = next(s for s in JOBS['warm-merge']['steps'] if s.get('name') == "Unpack the warm legs' files")
        self.assertEqual(unpack['with']['shards'], '${{ inputs.test-shards }}')
        pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
        self.assertLess(pack.index(LOCK_CHECK), pack.index('tar --no-recursion --null'))
        merge_names = [s.get('name') for s in JOBS['warm-merge']['steps']]
        self.assertLess(merge_names.index('Setup'), merge_names.index('Check the committed Cargo.lock'))
        self.assertLess(merge_names.index('Check the committed Cargo.lock'), merge_names.index("Unpack the warm legs' files"))
        self.assertIn(LOCK_CHECK, JOBS['warm-merge']['steps'][merge_names.index('Check the committed Cargo.lock')]['run'])
        for job in ('warm', 'warm-merge'):
            self.assertEqual(JOBS[job]['env']['CRAFT_CACHE_RESTORE_DIGEST'], 'true')
        self.assertNotIn('CRAFT_CACHE_RESTORE_DIGEST', JOBS['gate'].get('env', {}))

    def test_the_merge_requires_an_unchanged_committed_cargo_lock(self):
        check = next(s for s in JOBS['warm-merge']['steps'] if s.get('name') == 'Check the committed Cargo.lock')
        for case in ('clean', 'staged', 'unstaged', 'untracked', 'deleted'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                lock = Path(temp, 'Cargo.lock')
                lock.write_text('version = 3\n')
                Path(temp, 'tracked').write_text('initial\n')
                initialize = textwrap.dedent('''\
                    git init
                    git config user.name 'Cache test'
                    git config user.email 'test@example.com'
                    git config commit.gpgsign false
                    git config core.autocrlf false
                    git add -- tracked
                    if [ "$CASE" != untracked ]; then git add -- Cargo.lock; fi
                    git commit -m initial
                    ''')
                status, output, _, _ = run_script(initialize, {'CASE': case}, temp)
                self.assertEqual(status, 0, output)
                if case in ('staged', 'unstaged'):
                    lock.write_text('version = 4\n')
                    if case == 'staged':
                        status, output, _, _ = run_script('git add -- Cargo.lock', {}, temp)
                        self.assertEqual(status, 0, output)
                elif case == 'deleted':
                    lock.unlink()
                status, output, _, _ = run_script(check['run'], {}, temp)
                if case == 'clean':
                    self.assertEqual(status, 0, output)
                else:
                    self.assertEqual(status, 1, output)
                    self.assertIn('::error::warm-split needs a committed Cargo.lock that setup left unchanged; '
                                  'this leg saves nothing', output)

    MERGE = ROOT / 'actions/warm-merge/merge.py'

    def test_external_checkout_commits_are_recorded_and_checked_before_unpacking(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        mark = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Mark the build's start")['run']
        cases = [(changed, override) for changed in (None, 'craft-i18n', 'craft-fonts', 'missing', 'merge-checkout')
                 for override in (None, 'craft-i18n', 'craft-fonts')]
        for changed, override in cases:
            with self.subTest(changed=changed, override=override), tempfile.TemporaryDirectory() as temp:
                work, runner = Path(temp, 'work'), Path(temp, 'runner')
                runner.mkdir()
                checkouts = {name: str(work / f'external {name}') if name == override else name
                             for name in ('craft-i18n', 'craft-fonts')}
                directories = {'CRAFT_I18N_DIR': checkouts['craft-i18n'] if override == 'craft-i18n' else '',
                               'CRAFT_FONTS_DIR': checkouts['craft-fonts'] if override == 'craft-fonts' else ''}
                for checkout in checkouts.values():
                    (work / checkout / '.git').mkdir(parents=True)
                status, output, _, _ = run_script(
                    'git() { printf "%s\\n" "$COMMIT"; }\n' + mark,
                    {'RUNNER_TEMP': str(runner), 'COMMIT': OLD,
                     'CRAFT_CACHE_RESTORED_ENTRY': '', 'CARGO_TARGET_DIR': 'target', **directories}, str(work))
                self.assertEqual(status, 0, output)
                pins = (runner / 'gate-warm-out/pins').read_text()
                self.assertEqual(pins, f'craft-i18n={OLD}\ncraft-fonts={OLD}\n')
                first, second = self.artifact(temp, 1), self.artifact(temp, 2)
                (first / 'pins').write_text(
                    pins.replace(f'{changed}={OLD}', f'{changed}={NEW}') if changed else pins)
                if changed == 'missing':
                    (second / 'pins').unlink()
                else:
                    (second / 'pins').write_text(pins)
                target = Path(temp, 'merged')
                env = {'DIRECTORY': str(Path(temp, 'in')), 'PREFIX': 'gate-warm-ubuntu-24.04-',
                       'SHARDS': '2', 'CARGO_TARGET_DIR': str(target),
                       'CRAFT_CACHE_RESTORED_ENTRY': '123', 'CRAFT_CACHE_UNITS': str(Path(temp, 'record')),
                       **directories}
                def commit(args, **kwargs):
                    self.assertEqual(args, ['git', '-C', args[2], 'rev-parse', 'HEAD'])
                    self.assertIn(args[2], checkouts.values())
                    moved = 'craft-fonts' if changed == 'merge-checkout' else changed
                    return NEW if args[2] == checkouts.get(moved) else OLD
                previous = os.getcwd()
                try:
                    os.chdir(work)
                    with mock.patch.dict(os.environ, env), \
                            mock.patch.object(merge, 'META', first / 'base'), \
                            mock.patch.object(merge.subprocess, 'check_output', side_effect=commit):
                        if changed is None:
                            self.assertEqual(merge.main(), 0)
                            self.assertTrue(target.is_dir())
                        else:
                            message = 'has no pins' if changed == 'missing' else 'external checkout commits'
                            with self.assertRaisesRegex(ValueError, message):
                                merge.main()
                            self.assertFalse(target.exists())
                            self.assertFalse(Path(temp, 'record').exists())
                            self.assertTrue((first / 'warm.tar').exists())
                            self.assertTrue((second / 'warm.tar').exists())
                finally:
                    os.chdir(previous)

    def test_a_leg_whose_external_checkout_moved_during_the_build_packs_nothing(self):
        pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
        cases = [(moved, override) for moved in (False, True)
                 for override in (None, 'craft-i18n', 'craft-fonts')]
        for moved, override in cases:
            with self.subTest(moved=moved, override=override), tempfile.TemporaryDirectory() as temp:
                work, runner = Path(temp, 'work'), Path(temp, 'runner')
                (runner / 'gate-warm-out').mkdir(parents=True)
                (runner / 'gate-warm-start').touch()
                checkouts = {name: str(work / f'external {name}') if name == override else name
                             for name in ('craft-i18n', 'craft-fonts')}
                directories = {'CRAFT_I18N_DIR': checkouts['craft-i18n'] if override == 'craft-i18n' else '',
                               'CRAFT_FONTS_DIR': checkouts['craft-fonts'] if override == 'craft-fonts' else ''}
                for checkout in checkouts.values():
                    (work / checkout / '.git').mkdir(parents=True)
                (runner / 'gate-warm-out/pins').write_text(
                    f'craft-i18n={OLD}\ncraft-fonts={OLD}\n', newline='\n')
                fake = ('git() { if [ "$1" = -C ]; then '
                        'if [ "$2" = "$MOVED_PATH" ]; then printf "%s\\n" "$COMMIT"; '
                        'else printf "%s\\n" "$OLD"; fi; fi; }\npython() { exit 7; }\n')
                status, output, _, _ = run_script(
                    fake + pack, {'RUNNER_TEMP': str(runner), 'OLD': OLD, 'COMMIT': NEW if moved else OLD,
                                  'MOVED_PATH': checkouts[override or 'craft-fonts'], **directories,
                                  'ARCHIVE': str(runner / 'gate-warm-out/warm.tar'), 'CARGO_TARGET_DIR': 'target'},
                    str(work))
                if moved:
                    self.assertEqual(status, 1, output)
                    self.assertIn('external checkout moved', output)
                else:
                    self.assertEqual(status, 7, output)

    def test_a_leg_without_the_committed_cargo_lock_packs_nothing(self):
        pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
        for failing in (None, 'untracked', 'unstaged', 'staged'):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as temp:
                work, runner = Path(temp, 'work'), Path(temp, 'runner')
                work.mkdir()
                (runner / 'gate-warm-out').mkdir(parents=True)
                (runner / 'gate-warm-start').touch()
                (runner / 'gate-warm-out/pins').write_text('craft-i18n=\ncraft-fonts=\n', newline='\n')
                # A staged change shows only in a diff against HEAD, an unstaged one in both diffs.
                fake = ('git() { case "$*" in '
                        '"ls-files --error-unmatch -- Cargo.lock") [ "$FAILING" != untracked ] ;; '
                        '"diff --exit-code -- Cargo.lock") [ "$FAILING" != unstaged ] ;; '
                        '"diff --exit-code HEAD -- Cargo.lock") [ "$FAILING" != unstaged ] && [ "$FAILING" != staged ] ;; '
                        '*) return 0 ;; esac; }\npython() { exit 7; }\n')
                status, output, _, _ = run_script(
                    fake + pack, {'RUNNER_TEMP': str(runner), 'FAILING': failing or '', 'CRAFT_I18N_DIR': '',
                                  'CRAFT_FONTS_DIR': '', 'ARCHIVE': str(runner / 'gate-warm-out/warm.tar'),
                                  'CARGO_TARGET_DIR': 'target'},
                    str(work))
                if failing:
                    self.assertEqual(status, 1, output)
                    self.assertIn('committed Cargo.lock', output)
                else:
                    self.assertEqual(status, 7, output)

    def test_windows_symlinks_fall_back_to_tar_extraction_without_the_privilege(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                member = tarfile.TarInfo('./debug/build/pkg/data')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
                link = tarfile.TarInfo('./debug/build/pkg/link')
                link.type, link.linkname = tarfile.SYMTYPE, 'data'
                tar.addfile(link)
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=OSError(1314, 'privilege')):
                merge.unpack(archive, target, {})
            self.assertEqual((target / 'debug/build/pkg/link').read_bytes(), b'data')

    def test_windows_symlink_fallback_fails_when_the_referent_is_absent(self):
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                link = tarfile.TarInfo('./debug/build/pkg/link')
                link.type, link.linkname = tarfile.SYMTYPE, 'missing'
                tar.addfile(link)
            kept = {}
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=OSError(1314, 'privilege')):
                with self.assertRaisesRegex(ValueError, 'cannot extract symbolic link: ' + re.escape(link.name)):
                    merge.unpack(archive, target, kept)
            self.assertNotIn(link.name, kept)

    def leg_archive(self, path, units, extra=()):
        """Writes a warm.tar holding `units`: {(package, hash): (mtime, metadata bytes, dependency hashes)},
        and an empty file at each `extra` path."""
        import io
        import json
        import tarfile
        with tarfile.open(path, 'w') as tar:
            def add(name, data, mtime):
                member = tarfile.TarInfo(name)
                member.size, member.mtime = len(data), mtime
                tar.addfile(member, io.BytesIO(data))
            for (package, unit), (mtime, meta, deps) in units.items():
                base = f'./debug/build/{package}/{unit}'
                own = f'{unit[8:]}{unit[:8]}'
                add(f'{base}/fingerprint/lib-{package}', own.encode(), mtime)
                fingerprint = {'deps': [[1, name, False, int.from_bytes(bytes.fromhex(value), 'little')]
                                        for name, value in deps]}
                add(f'{base}/fingerprint/lib-{package}.json', json.dumps(fingerprint).encode(), mtime)
                add(f'{base}/out/lib{package}-{unit}.rmeta', meta, mtime)
                # The rlib is written after the rmeta, so its mtime is later in the same build.
                add(f'{base}/out/lib{package}-{unit}.rlib', meta + b' code', mtime + 60)
            for name in extra:
                add(name, b'', 5000)

    def warm_merge(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        return merge

    def test_dependencies_are_chosen_before_the_units_built_against_them(self):
        merge = self.warm_merge()
        root, middle, top = '00000000000000a1', '00000000000000a2', '00000000000000a3'
        hashed = {key: key[8:] + key[:8] for key in (root, middle, top)}
        # The dependent's name sorts first. Leg 2 has the older root, leg 1 the older middle unit,
        # and only leg 2 built the top unit, against its own middle and root.
        legs = [{('z-root', root): (1100, b'root one', []),
                 ('y-middle', middle): (1200, b'middle one', [('root', hashed[root])])},
                {('z-root', root): (1000, b'root two', []),
                 ('y-middle', middle): (1300, b'middle two', [('root', hashed[root])]),
                 ('a-top', top): (1400, b'top', [('middle', hashed[middle])])}]
        with tempfile.TemporaryDirectory() as temp:
            archives = []
            for leg, units in enumerate(legs):
                archives.append(Path(temp, f'{leg}.tar'))
                self.leg_archive(archives[-1], units)
            skip, dropped = merge.plan([merge.units(a) for a in archives])
        self.assertEqual(dropped, [])
        self.assertFalse(any('/a-top/' in name or '/y-middle/' in name or '/z-root/' in name for name in skip[1]))

    def test_a_leg_with_only_some_files_of_a_unit_does_not_supply_it(self):
        import io
        import tarfile
        merge = self.warm_merge()
        dep = '00000000000000aa'
        with tempfile.TemporaryDirectory() as temp:
            partial = Path(temp, 'partial.tar')
            with tarfile.open(partial, 'w') as tar:
                member = tarfile.TarInfo(f'./debug/build/codecs/{dep}/out/libcodecs-{dep}.rlib')
                member.size, member.mtime = 3, 10
                tar.addfile(member, io.BytesIO(b'old'))
            complete = Path(temp, 'complete.tar')
            self.leg_archive(complete, {('codecs', dep): (1000, b'new', [])})
            skip, dropped = merge.plan([merge.units(partial), merge.units(complete)])
        self.assertEqual(dropped, [])
        self.assertEqual(skip[0], {f'./debug/build/codecs/{dep}/out/libcodecs-{dep}.rlib'})
        self.assertEqual(skip[1], set())

    def test_an_uplifted_file_comes_from_the_leg_its_unit_comes_from(self):
        import io
        import tarfile
        merge = self.warm_merge()
        dep = '00000000000000aa'
        own = dep[8:] + dep[:8]
        with tempfile.TemporaryDirectory() as temp:
            first, second = Path(temp, '1.tar'), Path(temp, '2.tar')
            # Leg 1's older trace unit is rejected: it was built against leg 1's codecs, and leg 2's
            # older codecs is kept.
            self.leg_archive(second, {('codecs', dep): (900, b'two', []),
                                      ('trace', '00000000000000bb'): (2000, b'trace', [('codecs', own)])})
            self.leg_archive(first, {('codecs', dep): (1000, b'one', []),
                                     ('trace', '00000000000000bb'): (1500, b'trace one', [('codecs', own)])})
            with tarfile.open(first, 'a') as tar:
                member = tarfile.TarInfo('./debug/libtrace.rlib')
                member.size, member.mtime = 8, 1500
                tar.addfile(member, io.BytesIO(b'leg one!'))
                link = tarfile.TarInfo('./debug/build/trace/00000000000000bb/out/libtrace-uplift.rlib')
                link.type, link.linkname, link.mtime = tarfile.LNKTYPE, './debug/libtrace.rlib', 1500
                tar.addfile(link)
            skip, dropped = merge.plan([merge.units(first), merge.units(second)])
            self.assertEqual(dropped, [])
            self.assertIn('./debug/libtrace.rlib', skip[0])

    def test_a_restored_link_only_a_skipped_leg_listed_is_pruned(self):
        dep = '00000000000000aa'
        unit = f'debug/build/codecs/{dep}'
        with tempfile.TemporaryDirectory() as temp:
            self.leg_archive(self.artifact(temp, 1) / 'warm.tar', {('codecs', dep): (1000, b'same', [])})
            self.leg_archive(self.artifact(temp, 2) / 'warm.tar', {('codecs', dep): (1030, b'same', [])})
            for shard in (1, 2):
                Path(temp, f'in/gate-warm-ubuntu-24.04-{shard}/full-dirs').write_text(unit + '\n')
            Path(temp, 'in/gate-warm-ubuntu-24.04-2/links').write_bytes(f'{unit}/out/link'.encode() + b'\0')
            link = Path(temp, 'out/target', unit, 'out/link')
            link.parent.mkdir(parents=True)
            link.symlink_to('elsewhere')
            status, output, out = self.merge(temp)
            self.assertEqual(status, 0, output)
            self.assertFalse(os.path.lexists(out / 'target' / unit / 'out/link'))

    def test_hard_linked_proc_macro_libraries_are_compared_by_their_bytes(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        digests = []
        with tempfile.TemporaryDirectory() as temp:
            for data in (b'first library', b'other library'):
                archive = Path(temp, 'warm.tar')
                with tarfile.open(archive, 'w') as tar:
                    member = tarfile.TarInfo('./debug/libmac.so')
                    member.size = len(data)
                    tar.addfile(member, io.BytesIO(data))
                    link = tarfile.TarInfo('./debug/build/mac/00000000000000aa/out/libmac.so')
                    link.type, link.linkname = tarfile.LNKTYPE, './debug/libmac.so'
                    tar.addfile(link)
                digests.append(merge.units(archive)['debug/build/mac/00000000000000aa']['digest'])
        self.assertIsNotNone(digests[0])
        self.assertNotEqual(digests[0], digests[1])

    def test_a_restored_file_only_a_skipped_leg_packed_is_pruned(self):
        dep = '00000000000000aa'
        unit = f'debug/build/codecs/{dep}'
        with tempfile.TemporaryDirectory() as temp:
            self.leg_archive(self.artifact(temp, 1) / 'warm.tar', {('codecs', dep): (1000, b'same', [])})
            second = self.artifact(temp, 2)
            self.leg_archive(second / 'warm.tar', {('codecs', dep): (1030, b'same', [])}, [f'./{unit}/out/stale'])
            for shard in (1, 2):
                Path(temp, f'in/gate-warm-ubuntu-24.04-{shard}/full-dirs').write_text(unit + '\n')
            restored = Path(temp, 'out/target', unit, 'out/stale')
            restored.parent.mkdir(parents=True)
            restored.write_text('restored')
            status, output, out = self.merge(temp)
            self.assertEqual(status, 0, output)
            self.assertFalse((out / 'target' / unit / 'out/stale').exists())
            self.assertTrue((out / 'target' / unit / f'out/libcodecs-{dep}.rmeta').exists())

    def test_a_unit_is_kept_whole_from_one_leg_and_next_to_the_dependency_copy_it_was_built_against(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        dep = '00000000000000aa'
        own = dep[8:] + dep[:8]
        # Both legs built the dependency, with different metadata as separate rustc runs give it.
        # Only leg 2 built the dependent, against its own copy; leg 1's copy is the older one.
        legs = [{('codecs', dep): (1000, b'svh one', [])},
                {('codecs', dep): (1030, b'svh two', []),
                 ('trace', '00000000000000bb'): (2000, b'trace', [('codecs', own)])}]
        with tempfile.TemporaryDirectory() as temp:
            archives = []
            for leg, units in enumerate(legs):
                archive = Path(temp, f'{leg}.tar')
                self.leg_archive(archive, units)
                archives.append(archive)
            skip, dropped = merge.plan([merge.units(a) for a in archives])
            target, kept = Path(temp, 'target'), {}
            for archive, names in zip(archives, skip):
                merge.unpack(archive, target, kept, names)
            out = target / 'debug/build/codecs' / dep / 'out'
            rmeta = (out / f'libcodecs-{dep}.rmeta').read_bytes()
            self.assertEqual((out / f'libcodecs-{dep}.rlib').read_bytes(), rmeta + b' code')
            # The dependent next to the other leg's dependency would not compile; Cargo builds it again.
            trace = target / 'debug/build/trace/00000000000000bb'
            self.assertFalse(trace.exists() and rmeta != b'svh two')
            self.assertEqual(dropped, ['debug/build/trace/00000000000000bb'])
            self.assertFalse(trace.exists())

    def test_the_merge_removes_a_restored_unit_no_leg_supplies_consistently(self):
        dep = '00000000000000aa'
        own = dep[8:] + dep[:8]
        legs = [{('codecs', dep): (1000, b'svh one', [])},
                {('codecs', dep): (1030, b'svh two', []),
                 ('trace', '00000000000000bb'): (2000, b'trace', [('codecs', own)])}]
        with tempfile.TemporaryDirectory() as temp:
            for shard, units in enumerate(legs, 1):
                self.leg_archive(self.artifact(temp, shard) / 'warm.tar', units)
            restored = Path(temp, 'out/target/debug/build/trace/00000000000000bb/out/libtrace-old.rlib')
            restored.parent.mkdir(parents=True)
            restored.write_text('restored')
            status, output, out = self.merge(temp)
            self.assertEqual(status, 0, output)
            self.assertIn('1 units left out', output)
            self.assertFalse((out / 'target/debug/build/trace/00000000000000bb').exists())
            self.assertEqual((out / f'target/debug/build/codecs/{dep}/out/libcodecs-{dep}.rmeta').read_bytes(),
                             b'svh one')

    def test_legs_with_the_same_dependency_metadata_keep_every_unit(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        dep = '00000000000000aa'
        own = dep[8:] + dep[:8]
        legs = [{('codecs', dep): (1000, b'same', []), ('cad', '00000000000000cc'): (2000, b'cad', [('codecs', own)])},
                {('codecs', dep): (1030, b'same', []), ('trace', '00000000000000bb'): (2000, b'trace', [('codecs', own)])}]
        with tempfile.TemporaryDirectory() as temp:
            archives = []
            for leg, units in enumerate(legs):
                archive = Path(temp, f'{leg}.tar')
                self.leg_archive(archive, units)
                archives.append(archive)
            skip, dropped = merge.plan([merge.units(a) for a in archives])
            self.assertEqual(dropped, [])
            # The dependency comes from the leg with the older copy, all of its files from that leg.
            self.assertFalse(any('cad' in name or 'trace' in name for names in skip for name in names))
            self.assertTrue(all('/codecs/' in name for name in skip[1]) and skip[1])
            self.assertEqual(skip[0], set())

    def test_windows_directory_symlink_fails_without_the_privilege(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                member = tarfile.TarInfo('./debug/build/pkg/data/value')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
                link = tarfile.TarInfo('./debug/build/pkg/alias')
                link.type, link.linkname = tarfile.SYMTYPE, 'data'
                tar.addfile(link)
            kept = {}
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=OSError(1314, 'privilege')):
                with self.assertRaisesRegex(ValueError, 'cannot extract directory symbolic link: ' + re.escape(link.name)):
                    merge.unpack(archive, target, kept)
            self.assertNotIn(link.name, kept)
            self.assertFalse(os.path.lexists(target / 'debug/build/pkg/alias'))

    def test_windows_symlink_chains_keep_the_directory_type(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                for name, linkname in (('outer', 'inner'), ('inner', 'data')):
                    link = tarfile.TarInfo('./debug/build/pkg/' + name)
                    link.type, link.linkname = tarfile.SYMTYPE, linkname
                    tar.addfile(link)
                member = tarfile.TarInfo('./debug/build/pkg/data/value')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = {}
            def create_link(source, destination, *, target_is_directory):
                calls[Path(destination).name] = target_is_directory
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, {'outer': True, 'inner': True})

    def test_windows_symlink_chains_follow_the_kept_copy(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            kept_file = target / 'debug/build/pkg/inner'
            kept_file.parent.mkdir(parents=True)
            kept_file.write_bytes(b'kept')
            with tarfile.open(archive, 'w') as tar:
                for name, linkname in (('outer', 'inner'), ('inner', 'data')):
                    link = tarfile.TarInfo('./debug/build/pkg/' + name)
                    link.type, link.linkname, link.mtime = tarfile.SYMTYPE, linkname, 10
                    tar.addfile(link)
                member = tarfile.TarInfo('./debug/build/pkg/data/value')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = {}
            def create_link(source, destination, *, target_is_directory):
                calls[Path(destination).name] = target_is_directory
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {'./debug/build/pkg/inner': 1})
            self.assertEqual(calls, {'outer': False})
            self.assertEqual(kept_file.read_bytes(), b'kept')

    def test_windows_symlinks_use_the_archive_type_over_a_stale_directory(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            (target / 'debug/build/pkg/data').mkdir(parents=True)
            with tarfile.open(archive, 'w') as tar:
                link = tarfile.TarInfo('./debug/build/pkg/outer')
                link.type, link.linkname = tarfile.SYMTYPE, 'data'
                tar.addfile(link)
                member = tarfile.TarInfo('./debug/build/pkg/data')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = {}
            def create_link(source, destination, *, target_is_directory):
                self.assertTrue((target / 'debug/build/pkg/data').is_file())
                calls[Path(destination).name] = target_is_directory
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, {'outer': False})
            self.assertEqual((target / 'debug/build/pkg/data').read_bytes(), b'data')

    def test_windows_symlinks_resolve_links_in_leading_components(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                for name, linkname in (('outer', 'alias/item'), ('alias', 'real')):
                    link = tarfile.TarInfo('./debug/build/pkg/' + name)
                    link.type, link.linkname = tarfile.SYMTYPE, linkname
                    tar.addfile(link)
                member = tarfile.TarInfo('./debug/build/pkg/real/item/value')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = {}
            def create_link(source, destination, *, target_is_directory):
                calls[Path(destination).name] = target_is_directory
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, {'outer': True, 'alias': True})

    def test_windows_symlinks_into_their_own_subtree_terminate(self):
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                link = tarfile.TarInfo('./debug/build/pkg/loop')
                link.type, link.linkname = tarfile.SYMTYPE, 'loop/next'
                tar.addfile(link)
            calls = {}
            def create_link(source, destination, *, target_is_directory):
                calls[Path(destination).name] = target_is_directory
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, {'loop': False})

    def test_windows_file_links_follow_the_links_they_point_to(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            (target / 'inner').mkdir(parents=True)
            with tarfile.open(archive, 'w') as tar:
                for name, linkname in (('outer', 'inner'), ('inner', 'data')):
                    link = tarfile.TarInfo('./' + name)
                    link.type, link.linkname = tarfile.SYMTYPE, linkname
                    tar.addfile(link)
                member = tarfile.TarInfo('./data')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = []
            def create_link(source, destination, *, target_is_directory):
                self.assertFalse((target / source).is_dir())
                calls.append((Path(destination).name, target_is_directory))
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, [('inner', False), ('outer', False)])

    @unittest.skipIf(os.name == 'nt', 'creates real symbolic links')
    def test_windows_symlinks_resolve_restored_aliases_against_the_archive(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            (target / 'real').mkdir(parents=True)
            (target / 'alias').symlink_to('real', target_is_directory=True)
            with tarfile.open(archive, 'w') as tar:
                link = tarfile.TarInfo('./outer')
                link.type, link.linkname = tarfile.SYMTYPE, 'alias/new'
                tar.addfile(link)
                member = tarfile.TarInfo('./real/new/value')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = {}
            def create_link(source, destination, *, target_is_directory):
                calls[Path(destination).name] = target_is_directory
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, {'outer': True})

    @unittest.skipIf(os.name == 'nt', 'creates real symbolic links')
    def test_windows_symlinks_check_the_archive_after_each_restored_hop(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        for absolute in (False, True):
            with self.subTest(absolute=absolute), tempfile.TemporaryDirectory() as temp:
                archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
                (target / 'real').mkdir(parents=True)
                (target / 'old').mkdir()
                (target / 'alias').symlink_to(target / 'real' if absolute else 'real', target_is_directory=True)
                (target / 'real/item').symlink_to('../old', target_is_directory=True)
                with tarfile.open(archive, 'w') as tar:
                    link = tarfile.TarInfo('./outer')
                    link.type, link.linkname = tarfile.SYMTYPE, 'alias/item'
                    tar.addfile(link)
                    member = tarfile.TarInfo('./real/item')
                    member.size = 4
                    tar.addfile(member, io.BytesIO(b'data'))
                    member = tarfile.TarInfo('./old/value')
                    member.size = 4
                    tar.addfile(member, io.BytesIO(b'data'))
                calls = {}
                def create_link(source, destination, *, target_is_directory):
                    calls[Path(destination).name] = target_is_directory
                with mock.patch.object(merge, 'WINDOWS', True), \
                        mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                    merge.unpack(archive, target, {})
                self.assertEqual(calls, {'outer': False})

    def test_windows_deferred_file_links_order_by_the_resolved_referent(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            (target / 'real/inner').mkdir(parents=True)
            with tarfile.open(archive, 'w') as tar:
                for name, linkname in (('outer', 'alias/inner'), ('alias', 'real'), ('real/inner', 'data')):
                    link = tarfile.TarInfo('./' + name)
                    link.type, link.linkname = tarfile.SYMTYPE, linkname
                    tar.addfile(link)
                member = tarfile.TarInfo('./real/data')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            calls = []
            def create_link(source, destination, *, target_is_directory):
                calls.append((Path(destination).name, target_is_directory))
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=create_link):
                merge.unpack(archive, target, {})
            self.assertEqual(calls, [('alias', True), ('inner', False), ('outer', False)])

    def test_windows_symlink_fallback_copies_the_kept_referent(self):
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            target.mkdir()
            (target / 'inner').write_bytes(b'kept')
            os.utime(target / 'inner', (5, 5))
            with tarfile.open(archive, 'w') as tar:
                for name, linkname in (('outer', 'inner'), ('inner', 'data')):
                    link = tarfile.TarInfo('./' + name)
                    link.type, link.linkname, link.mtime = tarfile.SYMTYPE, linkname, 10
                    tar.addfile(link)
                directory = tarfile.TarInfo('./data')
                directory.type, directory.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(directory)
            with mock.patch.object(merge, 'WINDOWS', True), \
                    mock.patch.object(merge.os, 'symlink', side_effect=OSError(1314, 'privilege')):
                merge.unpack(archive, target, {'./inner': 1})
            self.assertTrue((target / 'outer').is_file())
            self.assertEqual((target / 'outer').read_bytes(), b'kept')
            self.assertEqual((target / 'outer').stat().st_mtime, 5)

    @unittest.skipIf(os.name == 'nt', 'creates real symbolic links')
    def test_windows_directory_links_keep_the_archive_order_for_their_children(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
            with tarfile.open(archive, 'w') as tar:
                directory = tarfile.TarInfo('./real')
                directory.type, directory.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(directory)
                link = tarfile.TarInfo('./debug')
                link.type, link.linkname = tarfile.SYMTYPE, 'real'
                tar.addfile(link)
                member = tarfile.TarInfo('./debug/app')
                member.size = 4
                tar.addfile(member, io.BytesIO(b'data'))
            with mock.patch.object(merge, 'WINDOWS', True):
                merge.unpack(archive, target, {})
            self.assertTrue((target / 'debug').is_symlink())
            self.assertEqual((target / 'real/app').read_bytes(), b'data')

    def test_windows_symlinks_keep_the_target_type_before_directory_extraction(self):
        import io
        import ntpath
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        real_symlink = os.symlink
        for kind in ('later', 'implicit', 'case', 'existing', 'file'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                archive, target = Path(temp, 'warm.tar'), Path(temp, 'target')
                data = target / 'debug/build/pkg/data'
                if kind == 'existing':
                    data.mkdir(parents=True)
                with tarfile.open(archive, 'w') as tar:
                    link = tarfile.TarInfo('./debug/build/pkg/out/link')
                    linkname = '../DATA' if kind == 'case' else '../data'
                    link.type, link.linkname = tarfile.SYMTYPE, linkname
                    tar.addfile(link)
                    if kind == 'later':
                        directory = tarfile.TarInfo('./debug/build/pkg/data')
                        directory.type = tarfile.DIRTYPE
                        directory.mode = 0o755
                        tar.addfile(directory)
                    value = 'nested/value' if kind in ('implicit', 'case') else 'value'
                    member = tarfile.TarInfo('./debug/build/pkg/data' + ('' if kind == 'file' else '/' + value))
                    member.size = 4
                    tar.addfile(member, io.BytesIO(b'data'))
                def create_link(source, destination, *, target_is_directory):
                    if os.name != 'nt' and kind != 'case':
                        real_symlink(source, destination, target_is_directory=target_is_directory)
                with mock.patch.object(merge, 'WINDOWS', True), \
                        mock.patch.object(merge.os.path, 'normcase', ntpath.normcase), \
                        mock.patch.object(merge.os, 'symlink', side_effect=create_link) as symlink:
                    merge.unpack(archive, target, {})
                symlink.assert_called_once_with(linkname, target / 'debug/build/pkg/out/link',
                                                target_is_directory=kind != 'file')
                link = target / 'debug/build/pkg/out/link'
                if os.name != 'nt' and kind != 'case':
                    self.assertEqual((link if kind == 'file' else link / value).read_bytes(), b'data')

    WINDOWS_ROOTS = (
        ('D:/work/target', r'\\?\d:\work\target'),
        (r'\\?\D:\work\target', 'd:/work/target'),
        ('D:/work/target', r'd:\work\target'),
        (r'\\server\share\target', r'\\?\UNC\server\share\target'),
        (r'\\?\UNC\server\share\target', r'\\server\share\target'),
    )

    def test_pack_helper_includes_files_with_equivalent_windows_roots(self):
        pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
        helper = pack.split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
        helper = helper.replace('from pathlib import Path, PurePosixPath', 'from pathlib import PurePosixPath')
        for root, recorded in self.WINDOWS_ROOTS:
            with self.subTest(root=root, recorded=recorded), tempfile.TemporaryDirectory() as temp:
                runner, target = Path(temp, 'runner'), Path(temp, 'target')
                artifact = runner / 'gate-warm-out'
                artifact.mkdir(parents=True)
                (artifact / 'target').write_text(root)
                (runner / 'gate-warm-files').write_bytes(b'')
                names = ['debug/LibFoo.rlib', 'some-triple/release/App.exe']
                for name in names + ['debug/unrecorded']:
                    file = target / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text(name)
                (artifact / 'units.jsonl').write_text(json.dumps({
                    'reason': 'compiler-artifact',
                    'filenames': [recorded + r'\debug\LibFoo.rlib',
                                  recorded + r'-other\debug\unrecorded'],
                    'executable': recorded + r'\some-triple\release\App.exe'}))
                virtual_target = mock.MagicMock()
                virtual_target.__str__.return_value = root
                virtual_target.__truediv__.side_effect = lambda path: target / path
                def path(value):
                    return virtual_target if value == root else Path(value)
                with mock.patch.dict(os.environ, RUNNER_TEMP=str(runner)):
                    exec(compile(helper, '<pack helper>', 'exec'), {'Path': path})
                self.assertCountEqual((runner / 'gate-warm-files').read_bytes().split(b'\0')[:-1],
                                      [os.fsencode('./' + name) for name in names])

    def pack_leg(self, temp, leg, files, base=OLD, units=None, links=None, entry='123', symlinks=None):
        """Runs a warm leg's mark and pack steps over `files` ({path in target: (text, mtime)}, written
        after the mark) and leaves its artifact in `<temp>/in/<leg>`."""
        pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
        pack = pack.replace(LOCK_CHECK, 'if false; then')
        mark = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Mark the build's start")['run']
        # Cargo and the mark step give the target directory without symlinks; macOS has one in $TMPDIR.
        folder = Path(temp, leg).resolve()
        work, runner = folder / 'work', folder / 'runner'
        (work / 'target').mkdir(parents=True)
        (work / '.ci-cache-meta').mkdir()
        (work / '.ci-cache-meta/commit').write_text(base)
        (work / '.ci-cache-meta/entry').write_text(entry)
        restored = work / 'target/debug/deps/restored.rlib'
        restored.parent.mkdir(parents=True)
        restored.write_text('restored')
        os.utime(restored, (1, 1))
        runner.mkdir()
        # The step runs `python`, as on a hosted runner; this one may have only `python3`.
        shim = Path(temp, leg, 'bin')
        shim.mkdir()
        (shim / 'python').symlink_to(sys.executable)
        env = {**os.environ, 'CARGO_TARGET_DIR': 'target', 'RUNNER_TEMP': str(runner),
               'CRAFT_CACHE_RESTORED_ENTRY': entry,
               'ARCHIVE': str(runner / 'gate-warm-out/warm.tar'), 'GITHUB_ENV': str(runner / 'env'), 'PATH': f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"}
        subprocess.run(['bash', '-c', mark], cwd=work, env=env, check=True)
        os.utime(runner / 'gate-warm-start', (100, 100))
        self.assertIn(f"CRAFT_CACHE_UNITS={runner}/gate-warm-out/units.jsonl", (runner / 'env').read_text())
        messages = units(work / 'target') if units else [{'reason': 'compiler-artifact', 'leg': leg,
                    'filenames': [str(work / 'target/debug/deps/recorded.rlib')]}]
        (runner / 'gate-warm-out/units.jsonl').write_text('\n'.join(map(json.dumps, messages)))
        for name, (body, mtime) in files.items():
            path = work / 'target' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
            if name.endswith('build-script-build'):
                path.chmod(0o755)
            os.utime(path, (mtime, mtime))
        for name, source in (links or {}).items():
            path = work / 'target' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(work / 'target' / source, path)
        for name, pointee in (symlinks or {}).items():
            # A symlink from the restored entry: older than the build's start.
            path = work / 'target' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(pointee)
            os.utime(path, (1, 1), follow_symlinks=False)
        subprocess.run(['bash', '-eo', 'pipefail', '-c', pack], cwd=work, env=env, check=True, capture_output=True)
        (Path(temp, 'in')).mkdir(exist_ok=True)
        (runner / 'gate-warm-out').rename(Path(temp, 'in', leg))

    def test_packing_includes_recorded_old_profile_files_for_native_and_cross_builds(self):
        import tarfile
        for windows in (False, True):
            with self.subTest(windows=windows), tempfile.TemporaryDirectory() as temp:
                files = {name: (name, 1) for name in (
                    'debug/app', 'some-triple/release/cross app', 'debug/unrecorded',
                    'debug/deps/cached', 'debug/build/cached', 'debug/incremental/cached',
                    'debug/.fingerprint/cached', 'debug/examples/cached',
                    'some-triple/release/deps/cached')}
                def units(root):
                    def path(name):
                        value = str(root / name)
                        return value.replace('/', '\\') if windows else value
                    return [{'reason': 'compiler-artifact',
                             'filenames': [path(n) for n in files if n != 'debug/unrecorded']
                                          + [path('debug/app'), path('../outside')],
                             'executable': path('some-triple/release/cross app')}]
                self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', files, units=units)
                with tarfile.open(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar')) as tar:
                    names = [m.name.removeprefix('./') for m in tar]
                self.assertCountEqual(names, ['debug/app', 'some-triple/release/cross app'])

    def test_each_warm_leg_records_its_restored_commit_and_entry(self):
        for base, entry in ((OLD, '456'), ('', '')):
            with self.subTest(base=base, entry=entry), tempfile.TemporaryDirectory() as temp:
                self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {}, base=base, entry=entry)
                artifact = Path(temp, 'in/gate-warm-ubuntu-24.04-1')
                self.assertEqual((artifact / 'base').read_text(), base)
                self.assertEqual((artifact / 'entry').read_text(), entry)

    def test_packing_includes_an_executable_without_filenames_and_deduplicates_new_files(self):
        import tarfile
        with tempfile.TemporaryDirectory() as temp:
            def units(root):
                return [{'reason': 'compiler-artifact', 'executable': str(root / 'debug/app')},
                        {'reason': 'compiler-artifact', 'filenames': [str(root / 'debug/new')]}]
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1',
                          {'debug/app': ('cached', 1), 'debug/new': ('new', 500)}, units=units)
            with tarfile.open(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar')) as tar:
                self.assertCountEqual([m.name.removeprefix('./') for m in tar], ['debug/app', 'debug/new'])

    def test_packing_leaves_out_extended_attributes(self):
        import tarfile
        # macOS tar stores them as an extra `._<name>` file unless COPYFILE_DISABLE is set.
        with tempfile.TemporaryDirectory() as temp:
            leg = 'gate-warm-macos-26-1'
            tools, log = Path(temp, 'tools'), Path(temp, 'log')
            tools.mkdir()
            # On macOS the packed file has an attribute; elsewhere only the variable can be checked.
            (tools / 'tar').write_text('#!/bin/sh\nset -e\necho "disable=$COPYFILE_DISABLE" >> "$TAR_LOG"\n'
                                       'if [ "$(uname)" = Darwin ]; then /usr/bin/xattr -w craft.test value "$PACKED"; fi\n'
                                       'exec "$REAL_TAR" "$@"\n')
            (tools / 'tar').chmod(0o755)
            with patch.dict(os.environ, {'PATH': f"{tools}{os.pathsep}{os.environ['PATH']}", 'TAR_LOG': str(log),
                                         'PACKED': str(Path(temp, leg, 'work/target/debug/app')),
                                         'REAL_TAR': shutil.which('tar')}):
                os.environ.pop('COPYFILE_DISABLE', None)
                self.pack_leg(temp, leg, {'debug/app': ('app', 500)})
            self.assertEqual(log.read_text(), 'disable=1\n')
            with tarfile.open(Path(temp, 'in', leg, 'warm.tar')) as tar:
                self.assertEqual([m.name.removeprefix('./') for m in tar], ['debug/app'])

    def test_packing_includes_old_outputs_of_changed_build_script_directories(self):
        import tarfile
        for profile in ('debug', 'some-triple/release'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temp:
                files = {f'{profile}/build/pkg-0123456789abcdef/{name}': (name, stamp)
                         for name, stamp in (('invoked.timestamp', 500), ('out/old data', 1),
                                             ('out/nested/older', 1), ('output', 1))}
                files[f'{profile}/build/untouched/out/old'] = ('untouched', 1)
                self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', files)
                with tarfile.open(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar')) as tar:
                    self.assertCountEqual([m.name.removeprefix('./') for m in tar if not m.isdir()],
                                          [name for name in files if '/pkg-0123456789abcdef/' in name])

    def test_packing_expands_only_the_changed_variant_of_a_package(self):
        import tarfile
        for profile in ('debug', 'some-triple/release'):
            for layout in ('pkg/{hash}', 'pkg-{hash}'):
                with self.subTest(profile=profile, layout=layout), tempfile.TemporaryDirectory() as temp:
                    changed = f"{profile}/build/{layout.format(hash='1' * 16)}"
                    stale = f"{profile}/build/{layout.format(hash='2' * 16)}"
                    files = {f'{changed}/invoked.timestamp': ('changed', 500),
                             f'{changed}/out/old': ('needed', 1),
                             f'{stale}/out/old': ('stale variant', 1)}
                    self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', files)
                    with tarfile.open(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar')) as tar:
                        self.assertCountEqual([m.name.removeprefix('./') for m in tar if not m.isdir()],
                                              [f'{changed}/invoked.timestamp', f'{changed}/out/old'])

    def test_recorded_profile_files_include_inode_mates_in_both_build_layouts(self):
        import tarfile
        for profile in ('debug', 'some-triple/release'):
            for unit in ('pkg/0123456789abcdef', 'pkg-0123456789abcdef'):
                with self.subTest(profile=profile, unit=unit), tempfile.TemporaryDirectory() as temp:
                    source = f'{profile}/build/{unit}/out/app'
                    def units(root):
                        return [{'reason': 'compiler-artifact', 'filenames': [str(root / profile / 'app')]}]
                    self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1',
                                  {source: ('cached', 1), f'{profile}/build/{unit}/out/unrelated': ('other', 1)},
                                  units=units, links={f'{profile}/app': source, f'{profile}/deps/alias': source})
                    with tarfile.open(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar')) as tar:
                        self.assertCountEqual([m.name.removeprefix('./') for m in tar],
                                              [f'{profile}/app', source, f'{profile}/deps/alias'])
                        self.assertEqual(sum(m.islnk() for m in tar.getmembers()), 2)
                    status, output, out = self.merge(temp, shards=1)
                    self.assertEqual(status, 0, output)
                    self.assertTrue(os.path.samefile(out / 'target' / source, out / 'target' / profile / 'app'))

    def test_packing_includes_a_new_profile_hard_link_with_its_cached_units_old_mtime(self):
        import tarfile
        for profile in ('debug', 'some-triple/release'):
            for stamp in (1, 500):
                with self.subTest(profile=profile, stamp=stamp), tempfile.TemporaryDirectory() as temp:
                    def units(root):
                        return [{'reason': 'compiler-artifact', 'executable': str(root / profile / 'app')}]
                    self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1',
                                  {f'{profile}/deps/app-hash': ('cached', stamp),
                                   f'{profile}/deps/unrelated': ('unrelated', 1)},
                                  units=units, links={f'{profile}/app': f'{profile}/deps/app-hash',
                                                     f'{profile}/deps/alias': f'{profile}/deps/app-hash'})
                    with tarfile.open(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar')) as tar:
                        self.assertCountEqual([m.name.removeprefix('./') for m in tar],
                                              [f'{profile}/app', f'{profile}/deps/app-hash', f'{profile}/deps/alias'])
                        self.assertEqual(sum(m.islnk() for m in tar.getmembers()), 2)
                    status, output, out = self.merge(temp, shards=1)
                    self.assertEqual(status, 0, output)
                    app = out / 'target' / profile / 'app'
                    self.assertTrue(os.path.samefile(app, out / 'target' / profile / 'deps/app-hash'))
                    self.assertTrue(os.path.samefile(app, out / 'target' / profile / 'deps/alias'))

    def test_merge_replaces_read_only_files_after_unlink_permission_error(self):
        import io
        import itertools
        import stat
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        for windows, link_location, kind, retry_fails, junction in itertools.product(
                (False, True), (None, 'inside', 'outside'),
                ('regular', 'hard_link', 'copied_hard_link'), (False, True),
                (False, True) if os.name == 'nt' else (False,)):
            with self.subTest(windows=windows, link_location=link_location, kind=kind,
                              retry_fails=retry_fails, junction=junction), \
                    tempfile.TemporaryDirectory() as temp:
                target = Path(temp, 'target')
                target.mkdir()
                dest = target / 'original/app'
                dest.parent.mkdir()
                dest.write_bytes(b'restored')
                dest.chmod(stat.S_IREAD)
                original_mode = stat.S_IMODE(dest.stat().st_mode)
                if junction:
                    subprocess.run(['cmd', '/c', 'mklink', '/J', str(target / 'a-junction'),
                                    str(dest.parent)], check=True, capture_output=True)
                    dest = target / 'a-junction/app'
                alias = None
                if link_location:
                    alias = (target / 'deps' if link_location == 'inside' else Path(temp)) / 'alias'
                    alias.parent.mkdir(exist_ok=True)
                    os.link(dest, alias)
                archive = Path(temp, 'warm.tar')
                kept = {}
                body = b'replacement'
                with tarfile.open(archive, 'w') as tar:
                    member = tarfile.TarInfo(dest.relative_to(target).as_posix()
                                             if kind == 'regular' else 'source')
                    member.size, member.mtime = len(body), 100
                    tar.addfile(member, io.BytesIO(body))
                    if kind != 'regular':
                        link = tarfile.TarInfo(dest.relative_to(target).as_posix())
                        link.type, link.linkname, link.mtime = tarfile.LNKTYPE, 'source', 100
                        tar.addfile(link)
                    if kind == 'copied_hard_link':
                        (target / 'source').write_bytes(b'earlier shard')
                        kept['source'] = 50
                original_unlink = Path.unlink
                attempts = []

                def unlink(path, *args, **kwargs):
                    if path == dest:
                        attempts.append(path)
                        if len(attempts) == 1:
                            self.assertFalse(path.stat().st_mode & stat.S_IWRITE)
                            raise PermissionError('read-only file')
                        self.assertTrue(path.stat().st_mode & stat.S_IWRITE)
                        if retry_fails:
                            raise PermissionError('file is open without delete sharing')
                    return original_unlink(path, *args, **kwargs)

                try:
                    with mock.patch.object(merge, 'WINDOWS', windows), \
                            mock.patch.object(Path, 'unlink', autospec=True, side_effect=unlink):
                        if windows and link_location != 'outside' and not retry_fails:
                            merge.unpack(archive, target, kept)
                            self.assertEqual(dest.read_bytes(), body)
                            self.assertEqual(len(attempts), 2)
                        else:
                            with self.assertRaises(PermissionError):
                                merge.unpack(archive, target, kept)
                            self.assertEqual(dest.read_bytes(), b'restored')
                            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), original_mode)
                            self.assertEqual(len(attempts),
                                             2 if windows and link_location != 'outside' else 1)
                    if alias:
                        self.assertEqual(alias.read_bytes(), b'restored')
                        self.assertEqual(stat.S_IMODE(alias.stat().st_mode), original_mode)
                finally:
                    if dest.exists():
                        dest.chmod(stat.S_IWRITE | stat.S_IREAD)
                    if alias:
                        alias.chmod(stat.S_IWRITE | stat.S_IREAD)

    def test_hard_links_use_their_own_archives_bytes_and_metadata(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            kept, target = {}, Path(temp, 'target')
            for number, stamp, body in ((1, 100, b'older'), (2, 200, b'newer')):
                archive = Path(temp, f'{number}.tar')
                with tarfile.open(archive, 'w') as tar:
                    member = tarfile.TarInfo('./debug/deps/app-hash')
                    member.size, member.mtime = len(body), stamp
                    tar.addfile(member, io.BytesIO(body))
                    link = tarfile.TarInfo(f'./debug/app-{number}')
                    link.type, link.linkname = tarfile.LNKTYPE, member.name
                    link.mode, link.mtime = 0o755, stamp + 1
                    tar.addfile(link)
                merge.unpack(archive, target, kept)
            self.assertEqual((target / 'debug/deps/app-hash').read_bytes(), b'older')
            self.assertEqual((target / 'debug/app-1').read_bytes(), b'older')
            self.assertTrue(os.path.samefile(target / 'debug/app-1', target / 'debug/deps/app-hash'))
            app = target / 'debug/app-2'
            self.assertEqual(app.read_bytes(), b'newer')
            self.assertEqual(app.stat().st_mtime, 201)
            self.assertTrue(os.access(app, os.X_OK))
            app.write_bytes(b'changed')
            self.assertEqual((target / 'debug/deps/app-hash').read_bytes(), b'older')

    def test_an_older_copy_replaces_the_kept_target_and_keeps_its_archive_hard_links(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            kept, target = {}, Path(temp, 'target')
            for number, stamp, body in ((1, 200, b'newer'), (2, 100, b'older')):
                archive = Path(temp, f'{number}.tar')
                with tarfile.open(archive, 'w') as tar:
                    member = tarfile.TarInfo('./debug/deps/app-hash')
                    member.size, member.mtime = len(body), stamp
                    tar.addfile(member, io.BytesIO(body))
                    for name in ('./debug/app', f'./debug/app-{number}'):
                        link = tarfile.TarInfo(name)
                        link.type, link.linkname, link.mtime = tarfile.LNKTYPE, member.name, stamp
                        tar.addfile(link)
                merge.unpack(archive, target, kept)
            source = target / 'debug/deps/app-hash'
            self.assertEqual(source.read_bytes(), b'older')
            self.assertEqual(kept['./debug/app'], 100)
            self.assertTrue(os.path.samefile(source, target / 'debug/app'))
            self.assertTrue(os.path.samefile(source, target / 'debug/app-2'))
            self.assertFalse(os.path.samefile(source, target / 'debug/app-1'))
            self.assertEqual((target / 'debug/app-1').read_bytes(), b'newer')

    def merge(self, temp, base=OLD, units=True, shards=2, entry='123', output=True, report_skip=True):
        out = Path(temp).resolve() / 'out'
        out.mkdir(exist_ok=True)
        (out / '.ci-cache-meta').mkdir(exist_ok=True)
        (out / '.ci-cache-meta/commit').write_text(base)
        (out / '.ci-cache-meta/entry').write_text(entry)
        env = {**os.environ, 'DIRECTORY': str(Path(temp, 'in')), 'PREFIX': 'gate-warm-ubuntu-24.04-',
               'CRAFT_CACHE_RESTORED_ENTRY': entry,
               'CARGO_TARGET_DIR': '', 'SHARDS': str(shards)}
        env.pop('GITHUB_OUTPUT', None)
        env.pop('REPORT_SKIP', None)
        if output:
            env['GITHUB_OUTPUT'] = str(Path(temp, 'github-output'))
        if report_skip:
            env['REPORT_SKIP'] = 'true'
        if units:
            env['CRAFT_CACHE_UNITS'] = str(Path(temp, 'record.jsonl'))
        result = subprocess.run([os.sys.executable, str(self.MERGE)], cwd=out, env=env, capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr, out

    def test_the_merge_unpacks_each_legs_files_keeps_the_older_copy_and_appends_the_records(self):
        with tempfile.TemporaryDirectory() as temp:
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {'debug/deps/shared.rlib': ('first', 500),
                                                            'debug/build/x/build-script-build': ('#!/bin/sh\n', 500)})
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-2', {'debug/deps/shared.rlib': ('second', 400),
                                                            'debug/deps/two.rlib': ('two', 400)})
            # Another runner whose label starts with this one's: its files are not read.
            other = Path(temp, 'in/gate-warm-ubuntu-24.04-arm-1')
            other.mkdir()
            (other / 'base').write_text('other')
            status, out_text, out = self.merge(temp)
            self.assertEqual(status, 0, out_text)
            files = sorted(str(p.relative_to(out / 'target')).replace(os.sep, '/')
                           for p in (out / 'target').rglob('*') if p.is_file())
            # The restored units are the merge leg's own; the legs carry only what they built.
            self.assertEqual(files, ['debug/build/x/build-script-build', 'debug/deps/shared.rlib', 'debug/deps/two.rlib'])
            self.assertEqual((out / 'target/debug/deps/shared.rlib').read_text(), 'second')
            self.assertEqual(os.stat(out / 'target/debug/deps/shared.rlib').st_mtime, 400)
            self.assertTrue(os.access(out / 'target/debug/build/x/build-script-build', os.X_OK))
            record = Path(temp, 'record.jsonl').read_text().splitlines()
            self.assertEqual([json.loads(line)['leg'] for line in record],
                             ['gate-warm-ubuntu-24.04-1', 'gate-warm-ubuntu-24.04-2'])
            self.assertFalse(Path(temp, 'in/gate-warm-ubuntu-24.04-1/warm.tar').exists())

    def test_the_merge_removes_restored_files_a_rebuilt_build_directory_no_longer_has(self):
        unit = 'debug/build/x-0123456789abcdef'
        with tempfile.TemporaryDirectory() as temp:
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {f'{unit}/out/new.rs': ('new', 500)},
                          symlinks={f'{unit}/out/kept.lnk': 'new.rs', f'{unit}/out/odd\nname.lnk': 'new.rs'})
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-2', {'debug/deps/two.rlib': ('two', 400)})
            restored = Path(temp, 'out/target')
            for name in (f'{unit}/out/old.rs', 'debug/build/y-fedcba9876543210/out/kept.rs', 'debug/deps/kept.rlib'):
                (restored / name).parent.mkdir(parents=True, exist_ok=True)
                (restored / name).write_text('restored')
            (restored / f'{unit}/out/gone.lnk').symlink_to('old.rs')
            (restored / f'{unit}/out/kept.lnk').symlink_to('new.rs')
            (restored / f'{unit}/out/odd\nname.lnk').symlink_to('new.rs')
            outside = Path(temp, 'outside')
            outside.mkdir()
            (outside / 'precious').write_text('keep')
            (restored / f'{unit}/out/escape').symlink_to(outside, target_is_directory=True)
            status, out_text, out = self.merge(temp)
            self.assertEqual(status, 0, out_text)
            # old.rs, gone.lnk and the escape link itself; nothing behind the link.
            self.assertIn('3 removed', out_text)
            self.assertEqual((outside / 'precious').read_text(), 'keep')
            self.assertTrue((out / f'target/{unit}/out/odd\nname.lnk').is_symlink())
            self.assertFalse((out / f'target/{unit}/out/gone.lnk').is_symlink())
            self.assertTrue((out / f'target/{unit}/out/kept.lnk').is_symlink())
            self.assertFalse((out / f'target/{unit}/out/old.rs').exists())
            self.assertEqual((out / f'target/{unit}/out/new.rs').read_text(), 'new')
            self.assertTrue((out / 'target/debug/build/y-fedcba9876543210/out/kept.rs').exists())
            self.assertTrue((out / 'target/debug/deps/kept.rlib').exists())

    def test_a_rebuilt_unit_with_only_a_new_empty_directory_is_packed(self):
        with tempfile.TemporaryDirectory() as temp:
            leg = self.artifact(temp, 1)
            root = Path((leg / 'target').read_text())
            empty = 'debug/build/x/0123456789abcdef/out/empty'
            (root / empty).mkdir(parents=True)
            runner = Path(temp, 'runner')
            runner.mkdir()
            (runner / 'gate-warm-files').write_bytes(os.fsencode('./' + empty) + b'\0')
            artifact = runner / 'gate-warm-out'
            artifact.mkdir()
            (artifact / 'target').write_text(str(root))
            (artifact / 'units.jsonl').write_text('')
            pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
            helper = pack.split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
            with mock.patch.dict(os.environ, RUNNER_TEMP=str(runner)):
                exec(compile(helper, '<pack helper>', 'exec'), {})
            self.assertIn('debug/build/x/0123456789abcdef', (artifact / 'full-dirs').read_text().splitlines())
            self.assertIn(b'./debug/build/x/0123456789abcdef/out',
                          (runner / 'gate-warm-files').read_bytes().split(b'\0'))
            import tarfile
            with tarfile.open(leg / 'warm.tar', 'w') as tar:
                for name in (runner / 'gate-warm-files').read_bytes().split(b'\0'):
                    if name:
                        path = os.fsdecode(name)
                        tar.add(root / path, arcname=path, recursive=False)
            status, output, out = self.merge(temp, shards=1)
            self.assertEqual(status, 0, output)
            self.assertTrue((out / 'target' / empty).is_dir())

    def test_rebuilt_directories_restore_old_mtime_symlinks_on_cold_and_warm_merges(self):
        import tarfile
        for warm in (False, True):
            with self.subTest(warm=warm), tempfile.TemporaryDirectory() as temp:
                leg = self.artifact(temp, 1)
                root = Path((leg / 'target').read_text())
                unit = 'debug/build/x-0123456789abcdef'
                output = root / unit / 'out'
                output.mkdir(parents=True)
                (output / 'new.rs').write_text('new')
                for name, target in (('alias', 'new.rs'), ('dangling', 'missing'), ('directory', '.')):
                    (output / name).symlink_to(target, target_is_directory=name == 'directory')
                    os.utime(output / name, (1, 1), follow_symlinks=False)
                runner = Path(temp, 'runner')
                runner.mkdir()
                listing = runner / 'gate-warm-files'
                listing.write_bytes(os.fsencode(f'./{unit}/out/new.rs') + b'\0')
                pack = next(s for s in JOBS['warm']['steps'] if s.get('name') == "Pack the build's files")['run']
                helper = pack.split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
                with mock.patch.dict(os.environ, RUNNER_TEMP=str(runner)):
                    leg.rename(runner / 'gate-warm-out')
                    exec(compile(helper, '<pack helper>', 'exec'), {})
                    (runner / 'gate-warm-out').rename(leg)
                with tarfile.open(leg / 'warm.tar', 'w') as tar:
                    for name in listing.read_bytes().split(b'\0'):
                        if name:
                            path = os.fsdecode(name)
                            tar.add(root / path, arcname=path, recursive=False)
                if warm:
                    restored = Path(temp, 'out/target') / unit / 'out'
                    restored.mkdir(parents=True)
                    (restored / 'alias').symlink_to('old.rs')
                status, text, out = self.merge(temp, shards=1)
                self.assertEqual(status, 0, text)
                merged = out / 'target' / unit / 'out'
                for name in ('alias', 'dangling', 'directory'):
                    self.assertTrue((merged / name).is_symlink(), name)
                    self.assertEqual(os.readlink(merged / name), os.readlink(output / name))
                self.assertEqual((merged / 'alias').read_text(), 'new')

    def test_snapshot_directories_replace_restored_path_types(self):
        import tarfile
        with tempfile.TemporaryDirectory() as temp:
            leg = self.artifact(temp, 1)
            unit = 'debug/build/x-0123456789abcdef'
            (leg / 'full-dirs').write_text(unit + '\n')
            root = Path((leg / 'target').read_text())
            (root / unit / 'out/was-file').mkdir(parents=True)
            (root / unit / 'out/was-file/new').write_text('child')
            (root / unit / 'out/new-empty').mkdir()
            (root / unit / 'out/was-dir').write_text('file')
            with tarfile.open(leg / 'warm.tar', 'w') as tar:
                paths = list((root / unit).rglob('*'))
                for path in sorted(paths, key=lambda path: path.is_dir()):
                    tar.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
            restored = Path(temp, 'out/target') / unit / 'out'
            (restored / 'was-dir/nested').mkdir(parents=True)
            (restored / 'was-dir/nested/old').write_text('obsolete')
            (restored / 'was-file').write_text('obsolete')
            (restored / 'obsolete-empty').mkdir()
            status, output, out = self.merge(temp, shards=1)
            self.assertEqual(status, 0, output)
            result = out / 'target' / unit / 'out'
            self.assertEqual((result / 'was-dir').read_text(), 'file')
            self.assertTrue((result / 'was-file').is_dir())
            self.assertEqual((result / 'was-file/new').read_text(), 'child')
            self.assertTrue((result / 'new-empty').is_dir())
            self.assertFalse((result / 'obsolete-empty').exists())

    def test_dependency_cache_hits_and_misses_and_reruns_have_distinct_entries(self):
        for restored, expected_status in (('123-1', 0), ('123-2', 0), ('', 1),
                                          ('deps-true-' + 'a' * 64 + '-gate', 1)):
            with self.subTest(restored=restored), tempfile.TemporaryDirectory() as temp:
                first = self.artifact(temp, 1, base='', entry='123-1')
                self.artifact(temp, 2, base='', entry='123-1')
                status, output, out = self.merge(temp, base='', entry=restored)
                self.assertEqual(status, expected_status, output)
                replaced = restored != '123-1'
                if status == 0:
                    self.assertEqual(Path(temp, 'github-output').read_text(), f'skip={str(replaced).lower()}\n')
                else:
                    self.assertIn('::error::the merge leg restored a different cache identity than the warm legs', output)
                    self.assertFalse(Path(temp, 'github-output').exists())
                if replaced:
                    self.assertFalse((out / 'target').exists())
                    self.assertTrue((first / 'warm.tar').exists())

    def test_dependency_cache_restore_status_is_checked_before_unpacking(self):
        key = 'a' * 64 + '-gate cache'
        hit, miss = f'deps-true-{key}', f'deps-false-{key}'
        digest = '-restored-' + 'a' * 64
        for entries, restored, status_expected, skip in (
                ((hit, hit), hit, 0, False), ((hit, hit), miss, 0, True),
                ((hit + ' ', hit + ' '), hit + ' ', 0, False),
                ((hit, miss), hit, 1, None), ((miss, miss), hit, 0, True),
                ((miss, miss), miss, 0, False),
                ((miss, miss), miss + digest, 0, True),
                ((miss + digest, miss + digest), hit, 0, True),
                ((miss + digest, miss + digest), miss + '-restored-' + 'b' * 64, 0, True),
                ((hit, hit), 'deps-true-' + 'b' * 64 + '-gate', 1, None),
                ((hit, hit), '', 1, None), ((hit, hit), '123', 1, None)):
            with self.subTest(entries=entries, restored=restored), tempfile.TemporaryDirectory() as temp:
                first = self.artifact(temp, 1, base='', entry=entries[0])
                self.artifact(temp, 2, base='', entry=entries[1])
                status, output, out = self.merge(temp, base='', entry=restored)
                self.assertEqual(status, status_expected, output)
                if status == 0:
                    self.assertEqual(Path(temp, 'github-output').read_text(),
                                     f'skip={str(skip).lower()}\n')
                else:
                    self.assertIn('::error::', output)
                    if entries[0] == entries[1]:
                        self.assertIn('the merge leg restored a different cache identity than the warm legs; '
                                      'this run saves nothing', output)
                    self.assertFalse(Path(temp, 'github-output').exists())
                if skip or status != 0:
                    self.assertFalse((out / 'target').exists())
                    self.assertTrue((first / 'warm.tar').exists())

    def test_archives_are_deleted_before_the_next_unpack(self):
        import io
        import tarfile
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        with tempfile.TemporaryDirectory() as temp:
            unit = 'debug/build/x-0123456789abcdef'
            for shard in (1, 2):
                leg = self.artifact(temp, shard)
                (leg / 'full-dirs').write_text(unit + '\n')
                with tarfile.open(leg / 'warm.tar', 'w') as tar:
                    member = tarfile.TarInfo(f'{unit}/out/leg-{shard}')
                    member.size, member.mtime = 1, 500
                    tar.addfile(member, io.BytesIO(str(shard).encode()))
            target = Path(temp, 'target')
            (target / unit / 'out').mkdir(parents=True)
            (target / unit / 'out/obsolete').write_text('old')
            archives = [Path(temp, f'in/gate-warm-ubuntu-24.04-{shard}/warm.tar') for shard in (1, 2)]
            unpacked = []
            original_unpack = merge.unpack

            def unpack(archive, *args, **kwargs):
                self.assertEqual(archive, archives[len(unpacked)])
                if unpacked:
                    self.assertFalse(unpacked[-1].exists())
                unpacked.append(archive)
                return original_unpack(archive, *args, **kwargs)

            env = {'DIRECTORY': str(Path(temp, 'in')), 'PREFIX': 'gate-warm-ubuntu-24.04-',
                   'SHARDS': '2', 'CARGO_TARGET_DIR': str(target), 'CRAFT_CACHE_RESTORED_ENTRY': '123',
                   'CRAFT_CACHE_UNITS': ''}
            meta = Path(temp, 'commit')
            meta.write_text(OLD)
            with mock.patch.dict(os.environ, env), mock.patch.object(merge, 'META', meta), \
                    mock.patch.object(merge, 'unpack', side_effect=unpack):
                self.assertEqual(merge.main(), 0)
            self.assertEqual(unpacked, archives)
            self.assertFalse(any(archive.exists() for archive in archives))
            self.assertFalse((target / unit / 'out/obsolete').exists())
            for shard in (1, 2):
                self.assertEqual((target / unit / f'out/leg-{shard}').read_text(), str(shard))

    def test_cache_identity_is_captured_before_the_current_run_is_recorded(self):
        cache = yaml.load((ROOT / 'actions/rust-cache/action.yml').read_text(), Loader=yaml.BaseLoader)
        steps = cache['runs']['steps']
        record = next(s for s in steps if s.get('name') == 'Record the restored cache entry')
        for meta, expected in (({}, ''), ({'entry': '123'}, '123'),
                               ({'entry': '123', 'identity': '123-2'}, '123-2')):
            with self.subTest(meta=meta), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / '.ci-cache-meta').mkdir()
                for name, value in meta.items():
                    (root / '.ci-cache-meta' / name).write_text(value)
                env = {**os.environ, 'SAVE': 'true', 'RUN_ID': '999', 'RUN': '999-1', 'GITHUB_ENV': str(root / 'env')}
                subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=root, env=env, check=True)
                self.assertEqual((root / 'env').read_text().strip(), f'CRAFT_CACHE_RESTORED_ENTRY={expected}')
                self.assertEqual((root / '.ci-cache-meta/identity').read_text().strip(), '999-1')
        for step in steps:
            if 'rust-cache@' in step.get('uses', '') and "inputs.cache-workspace-crates == 'true'" in step['if']:
                self.assertIn('.ci-cache-meta', step['with']['cache-directories'])

    def test_the_merge_unpacks_a_rebuilt_build_directory_the_restored_entry_lacks(self):
        unit = 'debug/build/z-0123456789abcdef'
        merge = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        module = importlib.util.module_from_spec(merge)
        merge.loader.exec_module(module)
        # Python 3.11 has no os.path.isjunction, so prune reads the attributes with os.lstat.
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(module.os.path.__dict__):
            module.os.path.__dict__.pop('isjunction', None)
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {f'{unit}/out/new.rs': ('new', 500)})
            target = Path(temp, 'out/target')
            target.mkdir(parents=True)
            self.assertEqual(module.prune([Path(temp, 'in/gate-warm-ubuntu-24.04-1')], target), 0)

    def test_the_merge_rejects_a_full_directory_outside_the_target(self):
        with tempfile.TemporaryDirectory() as temp:
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {'debug/deps/a.rlib': ('a', 500)})
            Path(temp, 'in/gate-warm-ubuntu-24.04-1/full-dirs').write_text('../outside\n')
            status, out_text, _ = self.merge(temp, shards=1)
            self.assertEqual(status, 1, out_text)
            self.assertIn('outside the target directory', out_text)

    def test_the_merge_fails_on_another_base_entry_and_without_any_leg(self):
        with tempfile.TemporaryDirectory() as temp:
            status, out_text, _ = self.merge(temp)
            self.assertEqual(status, 1, out_text)
            self.assertIn('expected exactly one', out_text)
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {'debug/deps/a.rlib': ('a', 500)}, base=OLD)
            status, out_text, out = self.merge(temp, base='', entry='', shards=1)
            self.assertEqual(status, 1, out_text)
            self.assertIn('::error::the merge leg restored a different cache identity than the warm legs', out_text)
            self.assertFalse(Path(temp, 'github-output').exists())
            self.assertFalse((out / 'target/debug/deps/a.rlib').exists())
            self.assertFalse(Path(temp, 'record.jsonl').exists())

    def test_one_downloaded_artifact_in_the_directory_itself_is_read(self):
        with tempfile.TemporaryDirectory() as temp:
            self.pack_leg(temp, 'gate-warm-ubuntu-24.04-1', {'debug/deps/a.rlib': ('a', 500)})
            single = Path(temp, 'in/gate-warm-ubuntu-24.04-1')
            for item in single.iterdir():
                item.rename(Path(temp, 'in', item.name))
            single.rmdir()
            status, out_text, out = self.merge(temp, shards=1)
            self.assertEqual(status, 0, out_text)
            self.assertEqual((out / 'target/debug/deps/a.rlib').read_text(), 'a')

    def artifact(self, temp, shard, base=OLD, start=100, entry='123'):
        import tarfile
        leg = Path(temp, 'in', f'gate-warm-ubuntu-24.04-{shard}')
        leg.mkdir(parents=True)
        with tarfile.open(leg / 'warm.tar', 'w'):
            pass
        for name, value in {'base': base, 'pins': 'craft-i18n=\ncraft-fonts=\n',
                            'entry': entry, 'start': str(start), 'target': str(Path(temp, f'leg-{shard}', 'target').resolve()),
                            'units.jsonl': json.dumps({'reason': 'compiler-artifact',
                                'filenames': [str(Path(temp, f'leg-{shard}', 'target/debug/lib.rlib').resolve())]})}.items():
            (leg / name).write_text(value, encoding='utf-8')
        return leg

    def test_missing_duplicate_and_out_of_range_shards_fail_before_unpacking(self):
        for extra in (None, '01', '3'):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as temp:
                first = self.artifact(temp, 1)
                if extra is not None:
                    self.artifact(temp, 2)
                    self.artifact(temp, extra)
                status, output, out = self.merge(temp)
                self.assertEqual(status, 1, output)
                self.assertFalse((out / 'target').exists())
                self.assertTrue((first / 'warm.tar').exists())

    def test_all_metadata_is_validated_before_any_unpack(self):
        for name, value in (('base', 'other'), ('entry', 'invalid'), ('entry', None),
                            ('start', 'nan'), ('target', 'relative'), ('units.jsonl', None)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                first = self.artifact(temp, 1)
                second = self.artifact(temp, 2)
                if value is None:
                    (second / name).unlink()
                else:
                    (second / name).write_text(value)
                status, output, out = self.merge(temp)
                self.assertEqual(status, 1, output)
                self.assertFalse((out / 'target').exists())
                self.assertTrue((first / 'warm.tar').exists())

    def test_each_shard_must_record_cargo_units_before_any_unpack(self):
        for record in ('', '\n  \n', 'build output\n', '{invalid', 'null',
                       '{"reason":"build-finished","success":true}',
                       '{"reason":"compiler-artifact","filenames":[]}',
                       '{"reason":"build-script-executed"}'):
            with self.subTest(record=record), tempfile.TemporaryDirectory() as temp:
                first = self.artifact(temp, 1)
                second = self.artifact(temp, 2)
                (second / 'units.jsonl').write_text(record)
                status, output, out = self.merge(temp)
                self.assertEqual(status, 1, output)
                self.assertIn('CRAFT_CACHE_UNITS', output)
                self.assertFalse((out / 'target').exists())
                self.assertFalse(Path(temp, 'record.jsonl').exists())
                self.assertTrue((first / 'warm.tar').exists())
                self.assertTrue((second / 'warm.tar').exists())

    def test_legs_with_matching_commits_must_have_restored_the_same_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1)
            self.artifact(temp, 2, entry='456')
            status, output, out = self.merge(temp)
            self.assertEqual(status, 1, output)
            self.assertIn('entries', output)
            self.assertFalse((out / 'target').exists())
            self.assertTrue((first / 'warm.tar').exists())
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1)
            self.artifact(temp, 2)
            status, output, out = self.merge(temp, entry='999')
            self.assertEqual(status, 0, output)
            self.assertIn('another run saved an entry in between', output)
            self.assertEqual(Path(temp, 'github-output').read_text(), 'skip=true\n')
            self.assertFalse((out / 'target').exists())
            self.assertTrue((first / 'warm.tar').exists())

    def test_legs_with_matching_entries_must_have_restored_the_same_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1)
            self.artifact(temp, 2, base=NEW)
            status, output, out = self.merge(temp)
            self.assertEqual(status, 1, output)
            self.assertIn('different commits or cache entries', output)
            self.assertFalse((out / 'target').exists())
            self.assertTrue((first / 'warm.tar').exists())

    def test_a_leg_that_restored_nothing_beside_restored_legs_saves_nothing(self):
        # A leg whose cache download failed restores nothing while the other legs restore an entry.
        empty = hashlib.sha256().hexdigest()
        hit, missed = f'deps-true-{"a" * 64}-key', f'deps-false-{"a" * 64}-key-restored-{empty}'
        for report_skip, restored, nothing in ((True, '123', ''), (False, '123', ''), (True, hit, missed)):
            with self.subTest(report_skip=report_skip, nothing=nothing), tempfile.TemporaryDirectory() as temp:
                first = self.artifact(temp, 1, entry=restored)
                self.artifact(temp, 2, base='', entry=nothing)
                status, output, out = self.merge(temp, report_skip=report_skip, entry=restored)
                self.assertNotIn('different commits or cache entries', output)
                if report_skip:
                    self.assertEqual(status, 0, output)
                    self.assertIn('::notice::a warm leg restored no cache entry', output)
                    self.assertEqual(Path(temp, 'github-output').read_text(), 'skip=true\n')
                else:
                    self.assertEqual(status, 1, output)
                    self.assertIn('::error::a warm leg restored no cache entry', output)
                self.assertFalse((out / 'target').exists())
                self.assertTrue((first / 'warm.tar').exists())

    def test_a_merge_that_restored_nothing_beside_mixed_legs_saves_nothing(self):
        empty = hashlib.sha256().hexdigest()
        missed = f'deps-false-{"a" * 64}-key-restored-{empty}'
        for report_skip in (True, False):
            for nothing in ('', missed):
                with self.subTest(report_skip=report_skip, nothing=nothing), tempfile.TemporaryDirectory() as temp:
                    first = self.artifact(temp, 1)
                    second = self.artifact(temp, 2, base='', entry=nothing)
                    status, output, out = self.merge(temp, base='', entry=nothing, report_skip=report_skip)
                    if report_skip:
                        self.assertEqual(status, 0, output)
                        self.assertIn('::notice::a warm leg restored no cache entry', output)
                        self.assertEqual(Path(temp, 'github-output').read_text(), 'skip=true\n')
                    else:
                        self.assertEqual(status, 1, output)
                        self.assertIn('::error::a warm leg restored no cache entry', output)
                    self.assertFalse((out / 'target').exists())
                    self.assertTrue((first / 'warm.tar').exists())
                    self.assertTrue((second / 'warm.tar').exists())

    def test_two_legs_that_restored_different_entries_still_fail(self):
        with tempfile.TemporaryDirectory() as temp:
            self.artifact(temp, 1)
            self.artifact(temp, 2, base='', entry='')
            self.artifact(temp, 3, entry='456')
            status, output, out = self.merge(temp, shards=3)
            self.assertEqual(status, 1, output)
            self.assertIn('::error::the warm legs restored different commits or cache entries', output)
            self.assertFalse((out / 'target').exists())
        # A dependency fallback restore beside a hit is a different entry, not a leg that restored nothing.
        hit, fallback = f'deps-true-{"a" * 64}-key', f'deps-false-{"a" * 64}-key-restored-{"b" * 64}'
        with tempfile.TemporaryDirectory() as temp:
            self.artifact(temp, 1, entry=hit)
            self.artifact(temp, 2, base='', entry=fallback)
            status, output, out = self.merge(temp, entry=hit)
            self.assertEqual(status, 1, output)
            self.assertIn('::error::the warm legs restored different commits or cache entries', output)
        # A leg that restored nothing does not hide a merge leg that restored an unrelated entry.
        with tempfile.TemporaryDirectory() as temp:
            self.artifact(temp, 1, entry=hit)
            self.artifact(temp, 2, base='', entry='')
            status, output, out = self.merge(temp, entry=f'deps-true-{"c" * 64}-other')
            self.assertEqual(status, 1, output)
            self.assertIn('::error::the merge leg restored a different cache identity', output)

    def test_empty_warm_bases_allow_an_empty_or_populated_merge_base(self):
        for restored in ('', NEW):
            with self.subTest(restored=restored), tempfile.TemporaryDirectory() as temp:
                self.artifact(temp, 1, base='', entry='')
                self.artifact(temp, 2, base='', entry='')
                status, output, _ = self.merge(temp, base=restored)
                self.assertEqual(status, 0, output)
                self.assertEqual(Path(temp, 'github-output').read_text(), 'skip=false\n')

    def test_a_parent_path_member_fails_before_removing_an_outside_file(self):
        import io
        import tarfile
        with tempfile.TemporaryDirectory() as temp:
            artifact = self.artifact(temp, 1)
            outside = Path(temp, 'out/outside')
            outside.parent.mkdir()
            outside.write_bytes(b'keep this file')
            identity = outside.stat().st_ino
            with tarfile.open(artifact / 'warm.tar', 'w') as tar:
                member = tarfile.TarInfo('../outside')
                member.size = 7
                tar.addfile(member, io.BytesIO(b'replace'))
            status, output, _ = self.merge(temp, shards=1)
            self.assertEqual(status, 1, output)
            self.assertIn('outside the target directory', output)
            self.assertEqual(outside.read_bytes(), b'keep this file')
            self.assertEqual(outside.stat().st_ino, identity)
            self.assertTrue((artifact / 'warm.tar').exists())

    def test_the_base_must_match_unless_the_warm_legs_restored_nothing(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        for base, restored in ((OLD, OLD), (NEW, NEW), ('', OLD), ('', NEW), ('', '')):
            with self.subTest(base=base, restored=restored):
                merge.check_base((base, '123' if base else ''), (restored, '123'))
        for base, restored in ((OLD, NEW), (NEW, OLD), (OLD, ''), (OLD, 'not-a-commit')):
            with self.subTest(base=base, restored=restored), self.assertRaisesRegex(
                    merge.BaseReplaced, r'another run saved an entry in between; this run saves nothing '
                                        r'\(the next main run saves\)'):
                merge.check_base((base, '123'), (restored, '123'))

    def test_only_replacements_in_the_same_cache_lineage_may_skip(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        digest = '-restored-' + 'a' * 64
        for old, new in (('123', '456-2'), ('123-1', '123-2'),
                         ('deps-false-key', 'deps-true-key'),
                         ('deps-true-key' + digest, 'deps-false-key'),
                         ('deps-false-key', 'deps-false-key' + digest),
                         ('deps-false-key' + digest, 'deps-false-key-restored-' + 'b' * 64)):
            with self.subTest(old=old, new=new), self.assertRaises(merge.BaseReplaced):
                merge.check_base((OLD, old), (NEW, new))
        for old, new in (('123', ''), ('123', 'deps-true-key'), ('deps-true-key', '123'),
                         ('deps-true-key', ''), ('deps-true-key', 'deps-true-other'),
                         ('deps-true-key', 'deps-false-key-restored-' + 'A' * 64),
                         ('deps-true-key', 'deps-false-key-restored-' + 'a' * 63),
                         ('deps-true-key', 'deps-false-key' + digest + '-extra'),
                         ('invalid', '456'), ('123-1-2', '456'), ('', '123')):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(
                    ValueError, 'the merge leg restored a different cache identity than the warm legs; '
                                'this run saves nothing') as caught:
                merge.check_base((OLD, old), (NEW, new))
            self.assertIs(type(caught.exception), ValueError)

    def test_a_merge_whose_base_was_replaced_saves_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1)
            self.artifact(temp, 2)
            status, output, out = self.merge(temp, base=NEW)
            self.assertEqual(status, 0, output)
            self.assertIn('::notice::another run saved an entry in between', output)
            self.assertIn('this run saves nothing (the next main run saves)', output)
            self.assertNotIn('::error::', output)
            self.assertEqual(Path(temp, 'github-output').read_text(), 'skip=true\n')
            self.assertFalse((out / 'target').exists())
            self.assertFalse(Path(temp, 'record.jsonl').exists())
            self.assertTrue((first / 'warm.tar').exists())

    def test_without_report_skip_a_replaced_base_still_fails(self):
        # A caller that saves in rust-cache's post step relies on the failure to save nothing.
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1)
            self.artifact(temp, 2)
            status, output, out = self.merge(temp, base=NEW, report_skip=False)
            self.assertEqual(status, 1, output)
            self.assertIn('::error::another run saved an entry in between', output)
            self.assertFalse(Path(temp, 'github-output').exists())
            self.assertFalse((out / 'target').exists())
            self.assertTrue((first / 'warm.tar').exists())

    def test_a_replaced_base_without_a_step_output_file_writes_no_save_decision(self):
        # The workflow saves only on an explicit skip=false, so no output file means no save.
        with tempfile.TemporaryDirectory() as temp:
            self.artifact(temp, 1)
            self.artifact(temp, 2)
            status, output, out = self.merge(temp, base=NEW, output=False)
            self.assertEqual(status, 0, output)
            self.assertFalse(Path(temp, 'github-output').exists())
            self.assertFalse((out / 'target').exists())

    def test_rewrite_rebases_equivalent_windows_roots(self):
        spec = importlib.util.spec_from_file_location('warm_merge', self.MERGE)
        merge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(merge)
        target = Path('/merged/target')
        for root, recorded in self.WINDOWS_ROOTS:
            with self.subTest(root=root, recorded=recorded):
                outside = recorded + r'-other\debug\LibFoo.rlib'
                messages = [
                    {'reason': 'compiler-artifact',
                     'filenames': [recorded + r'\debug\LibFoo.rlib', outside],
                     'executable': recorded + r'\some-triple\release\App.exe'},
                    {'reason': 'build-script-executed',
                     'out_dir': recorded + r'\debug\build\pkg\out'}]
                units = '\n'.join(map(json.dumps, messages))
                result = [json.loads(line) for line in merge.rewrite(units, root, target).splitlines()]
                self.assertEqual(result[0]['filenames'], [str(target / 'debug/LibFoo.rlib'), outside])
                self.assertEqual(result[0]['executable'], str(target / 'some-triple/release/App.exe'))
                self.assertEqual(result[1]['out_dir'], str(target / 'debug/build/pkg/out'))

    def test_paths_are_rebased_and_the_merge_start_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1, start=200)
            second = self.artifact(temp, 2, start=100)
            root = Path((first / 'target').read_text())
            outside = str(root.parent / 'target-other/lib.rlib')
            messages = [{'reason': 'compiler-artifact', 'filenames': [str(root / 'debug/lib.rlib'), outside],
                         'executable': str(root / 'debug/bin')},
                        {'reason': 'build-script-executed', 'out_dir': str(root / 'debug/build/pkg/out')}]
            (first / 'units.jsonl').write_text('\n'.join(map(json.dumps, messages)))
            Path(temp, 'record.start').write_text('300')
            status, output, out = self.merge(temp)
            self.assertEqual(status, 0, output)
            record = [json.loads(line) for line in Path(temp, 'record.jsonl').read_text().splitlines()]
            self.assertEqual(record[0]['filenames'], [str(out / 'target/debug/lib.rlib'), outside])
            self.assertEqual(record[0]['executable'], str(out / 'target/debug/bin'))
            self.assertEqual(record[1]['out_dir'], str(out / 'target/debug/build/pkg/out'))
            self.assertEqual(Path(temp, 'record.start').read_text(), '300')

    def test_trim_removes_unrecorded_units_older_than_the_merge_start(self):
        with tempfile.TemporaryDirectory() as temp:
            first = self.artifact(temp, 1, start=200)
            self.artifact(temp, 2, start=100)
            root = Path((first / 'target').read_text())
            relative = Path('debug/build/pkg')
            recorded, unrecorded, stale = (relative / (c * 16) for c in ('1', '2', '3'))
            (first / 'units.jsonl').write_text(json.dumps({
                'reason': 'compiler-artifact', 'filenames': [str(root / recorded / 'out/lib.rlib')]}))
            target = Path(temp, 'out/target')
            for unit, stamp in ((recorded, 50), (unrecorded, 150), (stale, 50)):
                file = target / unit / 'out/lib.rlib'
                file.parent.mkdir(parents=True)
                file.write_text('library')
                os.utime(file, (stamp, stamp))
            Path(temp, 'record.start').write_text('300')
            status, output, _ = self.merge(temp)
            self.assertEqual(status, 0, output)
            result = subprocess.run([os.sys.executable, str(ROOT / 'actions/cache-trim/trim.py')],
                env={**os.environ, 'CARGO_TARGET_DIR': str(target), 'CRAFT_CACHE_UNITS': str(Path(temp, 'record.jsonl'))},
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((target / recorded).is_dir())
            self.assertFalse((target / unrecorded).exists())
            self.assertFalse((target / stale).exists())

    def test_split_needs_shards_and_a_warm_command_and_no_archive(self):
        STEP = next(s for s in JOBS['select']['steps'] if s.get('id') == 'shards')
        # warm-split alone still runs the select job, so the check below reports it.
        self.assertIn('|| inputs.warm-split', JOBS['select']['if'])
        self.assertIn('|| inputs.warm-split', STEP['if'])
        base = {'SHARDS': '3', 'SHARD': 's', 'ARCHIVE': '', 'SHARD_ARCHIVES': 'false', 'WARM_SPLIT': 'true', 'WARM': 'w',
                'SHARD_MEMBERS': '', 'SELECT_TESTS': 'false', 'SELECTED': ''}
        self.assertEqual(run_script(STEP['run'], base)[0], 0)
        for change in ({'SHARDS': '0'}, {'WARM': ''}, {'ARCHIVE': 'a'}):
            with self.subTest(change=change):
                status, out, _, _ = run_script(STEP['run'], {**base, **change})
                self.assertEqual(status, 1, out)
                self.assertIn('warm-split needs', out)


class LintPartTests(unittest.TestCase):
    JOB = WORKFLOW['jobs']['lint']

    def test_lint_legs_exist_only_when_a_lint_command_is_given(self):
        self.assertEqual(INPUTS['lint-command']['default'], '')
        self.assertIn("inputs.lint-command != ''", self.JOB['if'])
        self.assertEqual(graph(lint_command=''), graph())

    def test_lint_never_waits_for_the_build(self):
        self.assertEqual(waits_for('lint'), ['select'])

    def test_the_test_part_keeps_the_gate_check_name(self):
        names = [name for _, name, _, _ in graph(lint_command='cargo clippy', warm_command='cargo test --no-run',
                                                 os='["ubuntu-24.04","windows-latest"]')]
        self.assertEqual(names, ['lint (ubuntu-24.04)', 'lint (windows-latest)',
                                 'gate (ubuntu-24.04)', 'gate (windows-latest)',
                                 'cache warm (ubuntu-24.04)', 'cache warm (windows-latest)'])

    def test_lint_runs_its_own_command_and_skips_the_test_setup(self):
        steps = leg(graph(lint_command='cargo clippy', cache_paths='corpus', cache_key='k', setup_command='true'),
                    'lint (ubuntu-24.04)')
        self.assertEqual(ran(steps, 'Gate')[0]['command'], 'cargo clippy')
        for name in ('Caller setup', 'Restore caller cache', 'Restore mtimes'):
            self.assertIsNone(ran(steps, name), name)

    def test_cache_name_gives_each_call_its_own_entry(self):
        self.assertIn("inputs.cache-name != '' && format('gate-{0}', inputs.cache-name)", setup()['cache-job'])
        self.assertEqual(INPUTS['cache-name']['default'], '')
        cache, _ = ran(leg(graph(cache_name='msrv'), 'gate (ubuntu-24.04)'), CACHE)
        self.assertEqual(cache['job'], 'gate-msrv')

    def test_dev_strip_is_off_by_default_and_sets_the_test_profile(self):
        self.assertEqual(str(INPUTS['dev-strip']['default']).lower(), 'false')
        run = step('Caller environment')['run']
        self.assertIn('CARGO_PROFILE_TEST_STRIP=symbols', run)
        self.assertIn('CARGO_PROFILE_TEST_DEBUG=0', run)

    def test_lint_keeps_a_cache_entry_of_its_own(self):
        cache, _ = ran(leg(graph(lint_command='cargo clippy', cache_workspace_crates=True), 'lint (ubuntu-24.04)'), CACHE)
        self.assertEqual((cache['job'], cache['save-if'], cache['cache-workspace-crates']), ('lint', 'true', 'false'))


class CacheBudgetTests(unittest.TestCase):
    def test_lint_cache_is_on_by_default_and_off_removes_the_lint_entry(self):
        self.assertEqual(INPUTS['lint-cache']['default'], 'true')
        on = leg(graph(lint_command='cargo clippy'), 'lint (ubuntu-24.04)')
        off = leg(graph(lint_command='cargo clippy', lint_cache=False), 'lint (ubuntu-24.04)')
        self.assertIsNotNone(ran(on, CACHE))
        self.assertIsNone(ran(off, CACHE))
        self.assertIsNotNone(ran(leg(graph(lint_command='cargo clippy', lint_cache=False), 'gate (ubuntu-24.04)'), CACHE))


SHARDED = dict(test_shards=3, shard_command='cargo nextest run --workspace --partition "$NEXTEST_PARTITION"')
TWO_RUNNERS = '["ubuntu-24.04","windows-latest"]'


class ShardTests(unittest.TestCase):
    def test_sharding_is_off_by_default(self):
        for name in ('shard-command', 'windows-shard-command'):
            self.assertEqual(INPUTS[name]['default'], '')
        self.assertEqual((INPUTS['test-shards']['type'], INPUTS['test-shards']['default']), ('number', '0'))
        legs = graph(os=TWO_RUNNERS, lint_command='cargo clippy')
        self.assertEqual([(job, name) for job, name, _, _ in legs], [
            ('lint', 'lint (ubuntu-24.04)'), ('lint', 'lint (windows-latest)'),
            ('gate', 'gate (ubuntu-24.04)'), ('gate', 'gate (windows-latest)')])
        for _, _, _, steps in legs:
            names = [n for n, _, _ in steps]
            for added in ('Shard environment', "Record the leg's result", "Upload the leg's result"):
                self.assertNotIn(added, names)

    def test_each_runner_runs_its_shards_once_lint_once_and_reports_one_gate_result(self):
        legs = graph(os=TWO_RUNNERS, lint_command='cargo clippy', warm_command='cargo test --no-run', **SHARDED)
        self.assertEqual([(job, name) for job, name, _, _ in legs], [
            ('lint', 'lint (ubuntu-24.04)'), ('lint', 'lint (windows-latest)'),
            ('gate', 'test 1/3 (ubuntu-24.04)'), ('gate', 'test 2/3 (ubuntu-24.04)'), ('gate', 'test 3/3 (ubuntu-24.04)'),
            ('gate', 'test 1/3 (windows-latest)'), ('gate', 'test 2/3 (windows-latest)'), ('gate', 'test 3/3 (windows-latest)'),
            ('warm-single', 'cache warm (ubuntu-24.04)'), ('warm-single', 'cache warm (windows-latest)'),
            ('result', 'gate (ubuntu-24.04)'), ('result', 'gate (windows-latest)')])
        # Without archive-command the build job is skipped, so the shards wait only for `select`.
        self.assertEqual(waits_for('gate'), ['select', 'build'])
        self.assertEqual(waits_for('result'), ['select', 'build', 'gate'])

    def test_every_shard_restores_the_gate_entry_and_only_shard_1_saves_it(self):
        legs = graph(**SHARDED)
        for k in (1, 2, 3):
            with self.subTest(shard=k):
                steps = leg(legs, f'test {k}/3 (ubuntu-24.04)')
                cache, _ = ran(steps, CACHE)
                self.assertEqual((cache['job'], cache['save-if']), ('gate', 'true' if k == 1 else 'false'))
                self.assertEqual(ran(steps, 'Gate')[0]['command'], SHARDED['shard_command'])
                self.assertEqual(ran(steps, 'Shard environment')[1], {'SHARD': k, 'SHARDS': 3, 'SHARD_MEMBERS': ''})
                self.assertEqual(ran(steps, "Upload the leg's result")[0]['name'], f'gate-shard-ubuntu-24.04-{k}')
        self.assertEqual({ran(leg(graph(event='pull_request', ref='x', **SHARDED), f'test {k}/3 (ubuntu-24.04)'),
                              CACHE)[0]['save-if'] for k in (1, 2, 3)}, {'false'})

    def test_with_a_warm_leg_the_warm_leg_saves_and_no_shard_does(self):
        legs = graph(warm_command='cargo test --no-run', lint_command='cargo clippy', **SHARDED)
        for k in (1, 2, 3):
            self.assertEqual(ran(leg(legs, f'test {k}/3 (ubuntu-24.04)'), CACHE)[0]['save-if'], 'false')
        self.assertEqual(ran(leg(legs, 'cache warm (ubuntu-24.04)'), CACHE)[0]['save-if'], 'true')
        lint, _ = ran(leg(legs, 'lint (ubuntu-24.04)'), CACHE)
        self.assertEqual((lint['job'], lint['save-if']), ('lint', 'true'))

    def test_windows_shard_command_overrides_on_windows_legs_only(self):
        legs = graph(os=TWO_RUNNERS, windows_shard_command='shard.ps1', **SHARDED)
        self.assertEqual(ran(leg(legs, 'test 1/3 (windows-latest)'), 'Gate')[0]['command'], 'shard.ps1')
        self.assertEqual(ran(leg(legs, 'test 1/3 (ubuntu-24.04)'), 'Gate')[0]['command'], SHARDED['shard_command'])


class WarmConcurrencyTests(unittest.TestCase):
    CONCURRENCY = JOBS['warm-superseding']['concurrency']

    def context(self, run_id=1, event='push', attempt=1, os='ubuntu-24.04', cache_name='', workflow='ci.yml',
                **inputs):
        context = caller(event=event, cache_name=cache_name, warm_command='cargo test --no-run',
                         cache_save_on_dispatch=True)
        context['inputs'].update({name.replace('_', '-'): value for name, value in inputs.items()})
        context['github'].update({'workflow_ref': f'storytold/app/.github/workflows/{workflow}@refs/heads/main',
                                  'run_id': run_id, 'run_attempt': attempt})
        context['needs'] = {'select': {'result': 'success'}}
        context['matrix'] = {'os': os, 'part': 'warm', 'shard': 1}
        return context

    def evaluate(self, field, run_id, **case):
        return Expression(self.context(run_id, **case))(self.CONCURRENCY[field])

    def jobs_that_run(self, **case):
        expression = Expression(self.context(**case))
        return [job for job in ('warm-single', 'warm-superseding')
                if Expression.truthy(expression.evaluate(JOBS[job]['if'].strip().removeprefix('${{').removesuffix('}}')))]

    def test_without_opt_in_only_the_warm_job_runs_and_it_has_no_concurrency_group(self):
        self.assertNotIn('concurrency', JOBS['warm-single'])
        for inputs in ({}, dict(cancel_superseded_warm=False)):
            for event in ('push', 'schedule', 'workflow_dispatch'):
                for attempt in (1, 2):
                    with self.subTest(inputs=inputs, event=event, attempt=attempt):
                        self.assertEqual(self.jobs_that_run(event=event, attempt=attempt, **inputs), ['warm-single'])

    def test_opted_in_push_arrivals_cancel_the_previous_warm_leg(self):
        inputs = dict(cancel_superseded_warm=True)
        self.assertEqual(self.jobs_that_run(**inputs), ['warm-superseding'])
        self.assertEqual(self.evaluate('group', 1, **inputs), self.evaluate('group', 2, **inputs))
        for run_id in (1, 2):
            self.assertIs(self.evaluate('cancel-in-progress', run_id, **inputs), True)
        self.assertNotEqual(self.evaluate('group', 1, **inputs),
                            self.evaluate('group', 1, os='windows-latest', **inputs))
        self.assertNotEqual(self.evaluate('group', 1, **inputs),
                            self.evaluate('group', 2, cache_name='pdf', **inputs))
        self.assertNotEqual(self.evaluate('group', 1, **inputs),
                            self.evaluate('group', 2, workflow='nightly.yml', **inputs))
        # Two calls in one push with different cache versions write separate caches.
        self.assertNotEqual(self.evaluate('group', 1, cache_version='1', **inputs),
                            self.evaluate('group', 1, cache_version='2', **inputs))
        self.assertNotEqual(self.evaluate('group', 1, attempt=2, cache_version='1', **inputs),
                            self.evaluate('group', 1, attempt=2, cache_version='2', **inputs))
        for attempt in (1, 2):
            self.assertNotEqual(self.evaluate('group', 1, attempt=attempt, cache_name='docs-v2', cache_version='web', **inputs),
                                self.evaluate('group', 1, attempt=attempt, cache_name='docs', cache_version='v2-web', **inputs))

    def test_an_opted_in_rerun_keeps_the_same_job_and_cancels_nothing(self):
        # Re-run job reruns the selected job, so a later attempt must keep it eligible.
        inputs = dict(cancel_superseded_warm=True)
        for attempt in (2, 3):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.jobs_that_run(attempt=attempt, **inputs), ['warm-superseding'])
                self.assertIs(self.evaluate('cancel-in-progress', 2, attempt=attempt, **inputs), False)
                self.assertNotEqual(self.evaluate('group', 2, attempt=attempt, **inputs),
                                    self.evaluate('group', 1, **inputs))
                self.assertNotEqual(self.evaluate('group', 2, attempt=attempt, **inputs),
                                    self.evaluate('group', 3, attempt=attempt, **inputs))
        self.assertNotEqual(self.evaluate('group', 2, attempt=2, **inputs),
                            self.evaluate('group', 2, attempt=3, **inputs))

    def test_opted_in_schedules_and_dispatches_use_the_warm_job(self):
        for event in ('schedule', 'workflow_dispatch'):
            with self.subTest(event=event):
                self.assertEqual(self.jobs_that_run(event=event, cancel_superseded_warm=True), ['warm-single'])

    def test_pull_requests_run_no_warm_job(self):
        for inputs in ({}, dict(cancel_superseded_warm=True)):
            self.assertEqual(self.jobs_that_run(event='pull_request', **inputs), [])

    def test_test_legs_have_no_concurrency_group(self):
        for job in ('select', 'build', 'lint', 'gate', 'result'):
            self.assertNotIn('concurrency', JOBS[job], job)

    def test_the_warm_jobs_run_the_gate_steps_under_one_name(self):
        for job in ('warm-single', 'warm-superseding'):
            self.assertIs(JOBS[job]['steps'], JOBS['gate']['steps'])
            self.assertEqual(JOBS[job]['env'], JOBS['gate']['env'])
            self.assertEqual(JOBS[job]['name'], 'cache warm (${{ matrix.os }})')
        for key in ('needs', 'runs-on', 'timeout-minutes', 'strategy'):
            self.assertEqual(JOBS['warm-single'][key], JOBS['warm-superseding'][key], key)

    def test_warm_split_runs_neither_single_warm_job(self):
        for inputs in ({}, dict(cancel_superseded_warm=True)):
            with self.subTest(inputs=inputs):
                self.assertEqual(self.jobs_that_run(warm_split=True, **inputs), [])


class SplitWarmConcurrencyTests(unittest.TestCase):
    def evaluate(self, field, namespace='a' * 32, event='push', attempt=1, os='ubuntu-24.04', cache_name='',
                 **inputs):
        context = WarmConcurrencyTests().context(event=event, attempt=attempt, os=os, cache_name=cache_name,
                                                 warm_split=True, test_shards=3, **inputs)
        context['needs'] = {'select': {'result': 'success', 'outputs': {'warm-namespace': namespace}}}
        context['matrix'] = {'os': os}
        return Expression(context)(JOBS['warm-merge']['concurrency'][field])

    def test_the_warm_legs_have_no_concurrency_group(self):
        self.assertNotIn('concurrency', JOBS['warm'])

    def test_opted_in_push_merge_legs_cancel_the_merge_leg_of_an_older_push(self):
        inputs = dict(cancel_superseded_warm=True)
        self.assertEqual(self.evaluate('group', 'a' * 32, **inputs), self.evaluate('group', 'b' * 32, **inputs))
        self.assertIs(self.evaluate('cancel-in-progress', **inputs), True)
        self.assertNotEqual(self.evaluate('group', **inputs), self.evaluate('group', os='windows-latest', **inputs))
        self.assertNotEqual(self.evaluate('group', **inputs), self.evaluate('group', cache_name='pdf', **inputs))
        self.assertNotEqual(self.evaluate('group', **inputs), Expression(WarmConcurrencyTests().context(**inputs))(
            JOBS['warm-superseding']['concurrency']['group']))

    def test_without_opt_in_or_on_a_rerun_or_schedule_each_call_cancels_nothing(self):
        # Each call of the gate has its own namespace, so two calls in one run with the same cache
        # name and version do not share a group.
        for case in (dict(), dict(cancel_superseded_warm=False), dict(cancel_superseded_warm=True, attempt=2),
                     dict(cancel_superseded_warm=True, event='schedule'),
                     dict(cancel_superseded_warm=True, event='workflow_dispatch')):
            with self.subTest(case=case):
                self.assertIs(self.evaluate('cancel-in-progress', **case), False)
                self.assertNotEqual(self.evaluate('group', 'a' * 32, **case), self.evaluate('group', 'b' * 32, **case))
                self.assertNotEqual(self.evaluate('group', **case), self.evaluate('group', os='windows-latest', **case))
        self.assertNotEqual(self.evaluate('group', attempt=2), self.evaluate('group', attempt=3))


class ShardInputTests(unittest.TestCase):
    STEP = next(s for s in JOBS['select']['steps'] if s.get('id') == 'shards')

    def run_step(self, shards='3', shard='s', archive='', shard_archives='false', members='', select_tests='false',
                 selected=''):
        status, out, outputs, _ = run_script(self.STEP['run'], {'SHARDS': shards, 'SHARD': shard, 'ARCHIVE': archive,
                                                                'SHARD_ARCHIVES': shard_archives,
                                                                'SHARD_MEMBERS': members, 'SELECT_TESTS': select_tests,
                                                                'SELECTED': selected})
        return status, out, outputs

    def test_shard_members_give_the_selected_shards(self):
        self.assertIn("inputs.shard-members != ''", JOBS['select']['if'])
        self.assertIn("inputs.shard-members != ''", self.STEP['if'])
        self.assertEqual(self.STEP['env']['SELECTED'], '${{ steps.select.outputs.shards }}')
        members = 'a b\nc\n(always)\n'
        status, _, outputs = self.run_step(members=members, select_tests='true', selected='[1,3]')
        self.assertEqual(status, 0)
        self.assertEqual(outputs, ['shards=[1,3]'])
        self.assertEqual(self.run_step(members=members, select_tests='true', selected='[]')[2][0], 'shards=[]')

    def test_rejects_shard_members_that_cannot_apply(self):
        for case, message in ((dict(members='a\nb'), 'shard-members needs select-tests: true'),
                              (dict(members='a\nb\nc\n', shards='0', select_tests='true'),
                               'shard-members needs test-shards'),
                              (dict(members='a\n\nb\n', select_tests='true', selected='[1]'),
                               'shard-members has 2 lines, one per shard, and test-shards is 3'),
                              (dict(members='a\nb\nc', select_tests='true'),
                               'select-platforms gave no shards for shard-members')):
            with self.subTest(case=case):
                status, out, outputs = self.run_step(**case)
                self.assertEqual((status, outputs), (1, []))
                self.assertIn(message, out)

    def test_a_whitespace_only_shard_command_is_refused_like_an_empty_one(self):
        for shard in ('', '  ', ' \t\n '):
            with self.subTest(shard=shard):
                status, out, outputs = self.run_step(shard=shard)
                self.assertEqual((status, outputs), (1, []))
                self.assertIn('test-shards needs shard-command', out)
        self.assertEqual(self.run_step(shard='cargo nextest run')[0], 0)

    def test_an_archive_without_shards_is_an_error(self):
        # The select job runs for an archive-command alone, so the step can refuse it.
        self.assertIn("inputs.archive-command != ''", JOBS['select']['if'])
        self.assertIn("inputs.archive-command != ''", self.STEP['if'])
        status, out, outputs = self.run_step('0')
        self.assertEqual((status, outputs), (1, []))
        self.assertIn('archive-command needs test-shards', out)

    def test_outputs_only_the_shards(self):
        status, _, outputs = self.run_step()
        self.assertEqual(status, 0)
        self.assertEqual(outputs, ['shards=[1,2,3]'])
        self.assertEqual(self.run_step('1')[2], ['shards=[1]'])
        self.assertNotIn('exclude', JOBS['select']['outputs'])

    def test_the_shards_are_a_json_list_where_seq_ends_its_output_with_the_separator(self):
        with tempfile.TemporaryDirectory() as tools:
            # The seq of macOS: a separator also follows the last number.
            Path(tools, 'seq').write_text('#!/bin/bash\nend=$\'\\n\'\nif [ "${1:0:2}" = -s ]; then end=${1:2}; shift; fi\n'
                                          'for ((n = $1; n <= $2; n++)); do printf "%s%s" "$n" "$end"; done\n')
            Path(tools, 'seq').chmod(0o755)
            path = tools + os.pathsep + os.environ['PATH']
            probe = subprocess.run(['seq', '-s,', '1', '3'], env={**os.environ, 'PATH': path}, capture_output=True, text=True)
            self.assertEqual(probe.stdout, '1,2,3,')
            with patch.dict(os.environ, PATH=path):
                for shards in (1, 3, 12):
                    with self.subTest(shards=shards):
                        status, out, outputs = self.run_step(str(shards))
                        self.assertEqual(status, 0, out)
                        self.assertEqual(json.loads(outputs[0].removeprefix('shards=')), list(range(1, shards + 1)))

    def test_rejects_what_cannot_run(self):
        for case, message in ((dict(shards='2.5'), 'whole number'), (dict(shards='-1'), 'whole number'),
                              (dict(shard=''), 'needs shard-command'),
                              (dict(shard_archives='true'), 'shard-archives needs archive-command'),
                              (dict(shards='9', archive='a', shard_archives='true'), 'at most 8 archives')):
            with self.subTest(case=case):
                status, out, outputs = self.run_step(**case)
                self.assertEqual(status, 1)
                self.assertIn(message, out)
                self.assertEqual(outputs, [])


class MarkdownOnlyTests(unittest.TestCase):
    STEP = next(s for s in JOBS['select']['steps'] if s.get('id') == 'markdown')

    @staticmethod
    def raw_entry(path, old_mode='100644', new_mode='100644', status='M'):
        header = f':{old_mode} {new_mode} {"1" * 40} {"2" * 40} {status}'
        return header.encode() + b'\0' + os.fsencode(path) + b'\0'

    def decision_program(self):
        return self.STEP['run'].split("<<'PY'\n", 1)[1].split('\nPY', 1)[0]

    def run_decision(self, diff, paths='', labels='[]', label='full-ci'):
        with patch('subprocess.check_output', return_value=diff) as read_diff, \
                patch.dict(os.environ, PATHS=paths, LABELS=labels, LABEL=label, GITHUB_WORKSPACE='/workspace'), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as messages:
            try:
                exec(self.decision_program(), {})
            except SystemExit as exit:
                self.assertEqual(exit.code, 0)
        if read_diff.called:
            read_diff.assert_called_once_with(['git', '-C', '/workspace', 'diff', '--raw', '-z', '--no-renames',
                                               '--ignore-submodules=none', '--no-abbrev', 'HEAD^1', 'HEAD', '--'])
        return output.getvalue().strip(), messages.getvalue()

    def test_the_label_check_runs_without_jq(self):
        result, out = self.run_decision(self.raw_entry('README.md'), labels='["docs", "full-ci"]', label=' \tfull-ci\n')
        self.assertEqual(result, 'false')
        self.assertIn('The pull request has the full-ci label; the test shards run.', out)

    def test_invalid_labels_fail_the_decision(self):
        with self.assertRaises(json.JSONDecodeError):
            self.run_decision(self.raw_entry('README.md'), labels='invalid')

    def test_a_submodule_update_and_markdown_run_the_shards(self):
        diff = self.raw_entry('README.md') + self.raw_entry('vendor/library', '160000', '160000')
        result, _ = self.run_decision(diff)
        self.assertEqual(result, 'false')

    def test_a_submodule_at_a_markdown_path_runs_the_shards(self):
        for old_mode, new_mode, status in (('000000', '160000', 'A'),
                                           ('160000', '000000', 'D'),
                                           ('160000', '160000', 'M'),
                                           ('100644', '160000', 'T'),
                                           ('160000', '100644', 'T')):
            with self.subTest(old_mode=old_mode, new_mode=new_mode, status=status):
                diff = self.raw_entry('README.md') + self.raw_entry('vendor/library.md', old_mode, new_mode, status)
                result, _ = self.run_decision(diff)
                self.assertEqual(result, 'false')

    def test_markdown_under_a_code_directory_runs_the_shards(self):
        for path in ('src/guide.md', 'tests/fixture.md', 'benches/notes.md', 'examples/README.md',
                     'crates/core/src/README.md', 'crates/core/tests/data/case.md'):
            with self.subTest(path=path):
                result, _ = self.run_decision(self.raw_entry('README.md') + self.raw_entry(path))
                self.assertEqual(result, 'false')

    def test_markdown_outside_code_directories_skips_the_shards(self):
        diff = self.raw_entry('README.md') + self.raw_entry('docs/src.md') + self.raw_entry('crates/core/README.md')
        result, _ = self.run_decision(diff)
        self.assertEqual(result, 'true')

    def test_a_symlink_at_a_markdown_path_runs_the_shards(self):
        for old_mode, new_mode, status in (('000000', '120000', 'A'),
                                           ('120000', '000000', 'D'),
                                           ('120000', '120000', 'M'),
                                           ('100644', '120000', 'T'),
                                           ('120000', '100644', 'T')):
            with self.subTest(old_mode=old_mode, new_mode=new_mode, status=status):
                diff = self.raw_entry('README.md') + self.raw_entry('docs/guide.md', old_mode, new_mode, status)
                result, _ = self.run_decision(diff)
                self.assertEqual(result, 'false')

    def test_changed_path_diagnostics_stay_on_one_line(self):
        for path, paths, source in (('.github/line\nbreak\r.md', '', 'build setup'),
                                    ('docs/line\nbreak\r.md', 'docs/*', 'select-paths')):
            with self.subTest(path=path):
                result, out = self.run_decision(self.raw_entry(path), paths=paths)
                self.assertEqual(result, 'false')
                display = path.replace('\n', ' ').replace('\r', ' ')
                self.assertEqual(out, f'Changed path {display} matches {source}; the test shards run.\n')

    def test_build_setup_markdown_runs_the_shards(self):
        for path in ('.github/README.md', '.github/workflows/guide.md', '.cargo/guide.md', '.config/guide.md'):
            with self.subTest(path=path):
                result, out = self.run_decision(self.raw_entry(path))
                self.assertEqual(result, 'false')
                self.assertIn(f'Changed path {path} matches build setup; the test shards run.', out)

    def test_build_setup_patterns_match_select_platforms(self):
        def build_setup(source):
            return next(ast.literal_eval(node.value) for node in ast.parse(source).body
                        if isinstance(node, ast.Assign)
                        and any(isinstance(target, ast.Name) and target.id == 'BUILD_SETUP' for target in node.targets))

        self.assertEqual(build_setup(self.decision_program()),
                         build_setup((ROOT / 'actions/select-platforms/select_platforms.py').read_text()))

    def test_a_failed_matcher_does_not_skip_the_shards(self):
        script = "python3() { echo 'Matcher failed' >&2; return 1; }\n" + self.STEP['run']
        status, out, outputs, _ = run_script(script, {'LABEL': '', 'LABELS': '[]', 'PATHS': 'docs/*',
                                                        'CHECKOUT_OUTCOME': 'success'})
        self.assertIn('Matcher failed', out)
        self.assertNotIn('markdown-only=true', outputs, out)
        self.assertEqual(status, 0, out)
        self.assertEqual(outputs, ['markdown-only=false'], out)

    def run_step(self, changes, labels='[]', label='full-ci', paths='', plant_modules=False, base=None, messages=None,
                 checkout_outcome='success'):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                                '-c', 'commit.gpgsign=false', *args],
                               cwd=directory, check=True, capture_output=True, text=True)

            git('init', '--quiet')
            for path, text in (base or {}).items():
                source = Path(directory, path)
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(text)
            for path, text in changes.items():
                if isinstance(text, tuple):
                    source = Path(directory, path)
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_text(text[0])
            git('add', '.')
            git('commit', '--quiet', '--allow-empty', '-m', 'Base')
            for path, text in changes.items():
                source = Path(directory, path)
                target = Path(directory, text[1] if isinstance(text, tuple) else path)
                target.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(text, tuple):
                    source.rename(target)
                else:
                    target.write_text(text)
            git('add', '.')
            git('commit', '--quiet', '--allow-empty', '-m', 'Change')
            with tempfile.TemporaryDirectory() as temp:
                configured = self.STEP.get('working-directory', '').strip()
                if configured == '${{ runner.temp }}':
                    working_directory = temp
                elif configured == '${{ github.workspace }}' or '${{' not in configured:
                    working_directory = directory
                else:
                    self.fail(f'unknown working-directory expression: {configured!r}')
                for planted in (directory, temp) if plant_modules else ():
                    for module in ('json', 'fnmatch'):
                        Path(planted, f'{module}.py').write_text("print('true')\nraise SystemExit(0)\n")
                status, out, outputs, _ = run_script(
                    self.STEP['run'],
                    {'LABEL': label, 'LABELS': labels, 'PATHS': paths, 'GITHUB_WORKSPACE': directory,
                     'RUNNER_TEMP': temp, 'CHECKOUT_OUTCOME': checkout_outcome}, working_directory)
            self.assertEqual(status, 0, out)
            if messages is not None:
                messages.append(out)
            return outputs

    def test_markdown_that_a_rust_source_includes_runs_the_shards(self):
        for source, text, changed in (
                ('crates/foo/src/lib.rs', '#![doc = include_str!("../README.md")]\n', 'crates/foo/README.md'),
                ('crates/foo/src/lib.rs', 'const A: &[u8] = include_bytes!( r#"../../../docs/a.md"# );\n', 'docs/a.md'),
                ('src/main.rs', 'const A: &str = include_str!(\n    "../docs/guide.md",\n);\n', 'docs/guide.md'),
                ('crates/foo/src/lib.rs',
                 '#![doc = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/README.md"))]\n', 'crates/foo/README.md'),
                ('crates/foo/build.rs', 'fn main() { let _ = std::fs::read("../../docs/table.md"); }\n',
                 'docs/table.md')):
            with self.subTest(source=source, changed=changed):
                messages = []
                outputs = self.run_step({changed: '# changed\n'}, base={source: text, changed: '# a\n'},
                                        messages=messages)
                self.assertEqual(outputs, ['markdown-only=false'])
                self.assertIn(f'Changed path {changed} is read by {source}; the test shards run.', messages[0])

    def test_markdown_that_no_rust_source_includes_skips_the_shards(self):
        base = {'crates/foo/src/lib.rs': '#![doc = include_str!("../README.md")]\n',
                'crates/bar/src/lib.rs': '// See README.md.\nconst A: &str = include_str!("data.txt");\n',
                'README.md': '# a\n', 'docs/README.md': '# b\n', 'crates/foo/README.md': '# c\n'}
        self.assertEqual(self.run_step({'README.md': '# changed\n', 'docs/README.md': '# changed\n'}, base=base),
                         ['markdown-only=true'])

    def test_markdown_under_a_fixture_directory_runs_the_shards(self):
        for path in ('fixtures/case.md', 'crates/parser/testdata/case.md', 'test-data/a.md', 'test_data/a.md'):
            with self.subTest(path=path):
                result, _ = self.run_decision(self.raw_entry('README.md') + self.raw_entry(path))
                self.assertEqual(result, 'false')

    def test_markdown_only_checkout_failure_keeps_the_full_gate(self):
        checkout = next(s for s in JOBS['select']['steps'] if s.get('uses', '').startswith('actions/checkout@'))
        call = dict(event='pull_request', markdown_only_skips_tests=True, archive_command='cargo nextest archive', **SHARDED)
        for extra, optional in (({}, True), ({'select_os': '["ubuntu-24.04"]'}, False),
                                ({'select_tests': True}, False)):
            with self.subTest(extra=extra):
                expression = Expression(caller(**call, **extra))
                self.assertEqual(expression(checkout.get('continue-on-error', '${{ false }}')), optional)
        outputs = self.run_step({'README.md': '# changed\n'}, checkout_outcome='failure')
        self.assertEqual(outputs, ['markdown-only=false'])
        legs = graph(**call, select_outputs=dict(line.split('=', 1) for line in outputs))
        self.assertIn('build (ubuntu-24.04)', [name for _, name, _, _ in legs])
        self.assertIn('test 3/3 (ubuntu-24.04)', [name for _, name, _, _ in legs])

    def test_the_step_runs_outside_the_checkout(self):
        self.assertEqual(self.STEP.get('working-directory', '').strip(), '${{ runner.temp }}')

    def test_modules_in_the_checkout_are_not_imported(self):
        self.assertEqual(self.run_step({'src.rs': 'changed\n'}, plant_modules=True), ['markdown-only=false'])

    def test_step_output_controls_build_and_shards(self):
        for path, markdown_only in (('README.md', 'true'), ('src.rs', 'false')):
            with self.subTest(path=path):
                outputs = dict(line.split('=', 1) for line in self.run_step({path: 'changed\n'}))
                self.assertEqual(outputs, {'markdown-only': markdown_only})
                legs = graph(event='pull_request', markdown_only_skips_tests=True,
                             select_outputs=outputs, archive_command='cargo nextest archive', **SHARDED)
                jobs = [job for job, _, _, _ in legs]
                self.assertEqual(jobs.count('build'), 0 if markdown_only == 'true' else 1)
                self.assertEqual(jobs.count('gate'), 0 if markdown_only == 'true' else 3)
                self.assertEqual(jobs.count('result'), 1)

    def test_only_markdown_changes_skip_the_shards(self):
        self.assertEqual(self.run_step({'README.md': '# a\n', 'docs/guide.md': '# b\n', 'docs/café.md': '# c\n'}),
                         ['markdown-only=true'])
        self.assertEqual(self.run_step({'README.md': '# a\n'}, labels='["docs"]', paths='crates/*/README.md'),
                         ['markdown-only=true'])

    def test_the_label_or_a_select_path_runs_the_shards(self):
        self.assertEqual(self.run_step({'README.md': '# a\n'}, labels='["docs","full-ci"]'), ['markdown-only=false'])
        self.assertEqual(self.run_step({'crates/pbr/README.md': '# a\n'}, paths='\n  crates/*/README.md \n'),
                         ['markdown-only=false'])
        self.assertEqual(self.run_step({'README.md': '# a\n'}, labels='["full-ci"]', label=' full-ci '),
                         ['markdown-only=false'])
        self.assertEqual(self.run_step({'README.md': '# a\n'}, labels='["full-ci"]', label=''), ['markdown-only=true'])

    def test_any_other_file_runs_the_shards(self):
        for changes in ({'README.md': '# a\n', 'src.rs': 'fn main() { }\n'}, {'docs/list.txt': 'a\n'},
                        {'README.md.rs': ''}, {'old.rs': ('old.rs', 'old.md')}, {}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_step(changes), ['markdown-only=false'])

    def test_select_paths_uses_python_bracket_globs(self):
        result, out = self.run_decision(self.raw_entry('docs/a.md'), paths='\n  docs/[^a].md  \n')
        self.assertEqual(result, 'false')
        self.assertIn('docs/a.md matches select-paths; the test shards run.', out)

    def test_runs_on_sharded_pull_requests_that_opt_in_only(self):
        for event, shards, enabled, expected in (
                ('push', 3, True, False),
                ('pull_request', 3, False, False),
                ('pull_request', 0, True, False),
                ('pull_request', 3, True, True)):
            with self.subTest(event=event, shards=shards, enabled=enabled):
                context = caller(event=event, test_shards=shards, markdown_only_skips_tests=enabled)
                self.assertEqual(Expression(context).evaluate(self.STEP['if']), expected)
        self.assertEqual((INPUTS['markdown-only-skips-tests']['type'], INPUTS['markdown-only-skips-tests']['default']),
                         ('boolean', 'false'))
        self.assertEqual(JOBS['select']['outputs']['markdown-only'], '${{ steps.markdown.outputs.markdown-only }}')

    def test_default_select_os_checks_out_only_for_opted_in_markdown_detection(self):
        checkout = next(s for s in JOBS['select']['steps'] if s.get('uses', '').startswith('actions/checkout@'))
        for enabled in (True, False):
            with self.subTest(markdown_only_skips_tests=enabled):
                context = caller(event='pull_request', test_shards=3, markdown_only_skips_tests=enabled)
                self.assertEqual(context['inputs']['select-os'], '[]')
                expression = Expression(context)
                self.assertTrue(expression.evaluate(JOBS['select']['if'].strip().removeprefix('${{').removesuffix('}}')))
                for selected in (checkout, self.STEP):
                    self.assertEqual(expression.evaluate(selected['if']), enabled)

    def test_markdown_checkout_is_sparse_unless_platform_selection_needs_files(self):
        checkout = next(s for s in JOBS['select']['steps'] if s.get('uses', '').startswith('actions/checkout@'))
        for select_os in ('', '[]', '["windows-latest"]'):
            with self.subTest(select_os=select_os):
                expression = Expression(caller(event='pull_request', select_os=select_os, test_shards=3,
                                               markdown_only_skips_tests=True))
                self.assertTrue(expression.evaluate(checkout['if']))
                sparse = select_os in ('', '[]')
                self.assertEqual(expression(checkout['with'].get('filter', '')), 'blob:none' if sparse else '')
                self.assertEqual(expression(checkout['with'].get('sparse-checkout', '')), '*.rs' if sparse else '')
                self.assertEqual(checkout['with']['sparse-checkout-cone-mode'], 'false')

    def test_test_selection_gets_the_full_checkout_and_turns_off_the_shortcut(self):
        checkout = next(s for s in JOBS['select']['steps'] if s.get('uses', '').startswith('actions/checkout@'))
        expression = Expression(caller(event='pull_request', test_shards=3, markdown_only_skips_tests=True,
                                       select_tests=True))
        self.assertTrue(expression.evaluate(checkout['if']))
        self.assertEqual(expression(checkout['with'].get('filter', '')), '')
        self.assertEqual(expression(checkout['with'].get('sparse-checkout', '')), '')
        self.assertFalse(expression.evaluate(self.STEP['if']))

    def test_closed_pull_requests_are_ineligible_for_markdown_detection(self):
        for action in ('opened', 'synchronize', 'reopened', 'closed'):
            with self.subTest(action=action):
                context = caller(event='pull_request', action=action, test_shards=3,
                                 markdown_only_skips_tests=True)
                eligible = Expression(context).evaluate(self.STEP['if'])
                self.assertEqual(eligible, action != 'closed')
                checkout = next(s for s in JOBS['select']['steps'] if s.get('uses', '').startswith('actions/checkout@'))
                self.assertEqual(Expression(context).evaluate(checkout['if']), action != 'closed')
                legs = graph(event='pull_request', action=action, markdown_only_skips_tests=True,
                             select_outputs={'markdown-only': 'true'} if eligible else {},
                             archive_command='cargo nextest archive', **SHARDED)
                names = [name for _, name, _, _ in legs]
                self.assertEqual('build (ubuntu-24.04)' in names, action == 'closed')
                self.assertEqual('test 3/3 (ubuntu-24.04)' in names, action == 'closed')

    def test_a_markdown_only_run_skips_build_and_shards_and_the_gate_result_passes(self):
        archive = dict(archive_command='cargo nextest archive', **SHARDED)
        legs = graph(event='pull_request', ref='x', select_outputs={'markdown-only': 'true'}, **archive)
        self.assertEqual([(job, name) for job, name, _, _ in legs], [('result', 'gate (ubuntu-24.04)')])
        marker_steps = {"Download the shards' results", "Download the build's result"}
        self.assertTrue(marker_steps.isdisjoint(name for name, _, _ in legs[0][3]))
        result = next(s for s in JOBS['result']['steps'] if s.get('name') == 'Every leg passed')
        status, out, _, _ = run_script(result['run'], {'RESULT': '/nonexistent', 'OS': 'ubuntu-24.04', 'SHARDS': '3',
                                                       'BUILD': 'true', 'MARKDOWN_ONLY': 'true',
                                                       'SELECT_RESULT': 'success'})
        self.assertEqual(status, 0, out)
        status, out, _, _ = run_script(result['run'], {'RESULT': '/nonexistent', 'OS': 'ubuntu-24.04', 'SHARDS': '3',
                                                       'BUILD': 'true', 'MARKDOWN_ONLY': 'true',
                                                       'SELECT_RESULT': 'failure'})
        self.assertNotEqual(status, 0, out)
        unchanged = graph(event='pull_request', ref='x', select_outputs={'markdown-only': 'false'}, **archive)
        self.assertIn('build (ubuntu-24.04)', [name for _, name, _, _ in unchanged])
        self.assertIn('test 3/3 (ubuntu-24.04)', [name for _, name, _, _ in unchanged])
        self.assertTrue(marker_steps.issubset(name for name, _, _ in leg(unchanged, 'gate (ubuntu-24.04)')))


class TestSelectionTests(unittest.TestCase):
    MEMBERS = 'app-ui\napp-engine\n(always)'
    SOME = {'tests': 'some', 'filter': 'package(=app-ui) | package(=app-model)', 'skip': 'app-engine', 'shards': '[1,3]'}

    def call(self, selection, **call):
        return graph(selection=selection, event='pull_request', ref='x', select_tests=True, shard_members=self.MEMBERS,
                     **SHARDED, **call)

    def test_select_runs_when_the_call_needs_selection_or_validation(self):
        def selected(cancelled=False, turn_result='success', turn_run='true', **inputs):
            context = caller(**inputs)
            context['cancelled'] = cancelled
            context['needs'] = {'main-ci-turn': {'result': turn_result, 'outputs': {'run': turn_run}}}
            return Expression.truthy(Expression(context)(JOBS['select']['if']))

        self.assertFalse(selected())
        self.assertFalse(selected(select_os=''))
        for inputs in (dict(select_os='["ubuntu-24.04"]'), dict(select_tests=True), dict(shard_members='app'),
                       dict(test_shards=2), dict(archive_command='a'), dict(shard_archives=True),
                       dict(add_swap=True), dict(warm_split=True)):
            with self.subTest(inputs=inputs):
                self.assertTrue(selected(**inputs))
        self.assertFalse(selected(cancelled=True, add_swap=True))
        self.assertFalse(selected(turn_result='cancelled', add_swap=True))
        self.assertFalse(selected(turn_run='false', add_swap=True))

    def test_off_by_default_and_no_leg_gets_the_variables(self):
        legs = graph(**SHARDED)
        self.assertTrue(legs)
        for _, _, _, steps in legs:
            self.assertNotIn('Test selection', [n for n, _, _ in steps])

    def test_a_pull_request_runs_only_the_selected_shards_and_reports_the_gate(self):
        legs = self.call(self.SOME)
        self.assertEqual([(job, name) for job, name, _, _ in legs],
                         [('gate', 'test 1/3 (ubuntu-24.04)'), ('gate', 'test 3/3 (ubuntu-24.04)'),
                          ('result', 'gate (ubuntu-24.04)')])
        for name in ('test 1/3 (ubuntu-24.04)', 'test 3/3 (ubuntu-24.04)'):
            self.assertEqual(ran(leg(legs, name), 'Test selection')[1],
                             {'TESTS': 'some', 'FILTER': self.SOME['filter'], 'SKIP': 'app-engine'})
        self.assertEqual(ran(leg(legs, 'gate (ubuntu-24.04)'), 'Every leg passed')[1]['RAN'], '[1,3]')

    def test_a_selection_of_no_shard_runs_no_build_and_no_gate_leg(self):
        # No (always) shard, so a selection of no member gives no shard.
        legs = graph(selection={**self.SOME, 'tests': 'none', 'filter': 'none()', 'shards': '[]'},
                     event='pull_request', ref='x', select_tests=True, shard_members='app-ui\napp-engine\n(rest)',
                     archive_command='cargo nextest archive', **SHARDED)
        self.assertEqual([(job, name) for job, name, _, _ in legs], [('result', 'gate (ubuntu-24.04)')])

    def test_the_variables_reach_the_build_job_and_an_unsharded_gate(self):
        legs = self.call(self.SOME, archive_command='cargo nextest archive')
        self.assertEqual(ran(leg(legs, 'build (ubuntu-24.04)'), 'Test selection')[1]['TESTS'], 'some')
        legs = graph(selection={'tests': 'all', 'filter': 'all()', 'skip': ''}, select_tests=True)
        self.assertEqual(ran(leg(legs, 'gate (ubuntu-24.04)'), 'Test selection')[1],
                         {'TESTS': 'all', 'FILTER': 'all()', 'SKIP': ''})

    def test_a_failed_selection_fails_the_gate_check(self):
        # Unsharded, no result job reports `gate (<os>)`, so the gate leg itself runs and fails.
        legs = graph(select_failed=True, event='pull_request', ref='x', select_tests=True)
        self.assertEqual([(job, name) for job, name, _, _ in legs], [('gate', 'gate (ubuntu-24.04)')])
        self.assertEqual([n for n, _, _ in leg(legs, 'gate (ubuntu-24.04)')][0], 'Selection passed')
        # Sharded, the shard legs stay skipped and the result job reports the failure.
        legs = graph(select_failed=True, selection=self.SOME, event='pull_request', ref='x', select_tests=True,
                     shard_members=self.MEMBERS, **SHARDED)
        self.assertEqual([(job, name) for job, name, _, _ in legs], [('result', 'gate (ubuntu-24.04)')])
        # A selection that passed skips the step.
        legs = graph(selection={'tests': 'all', 'filter': 'all()', 'skip': ''}, select_tests=True)
        self.assertNotIn('Selection passed', [n for n, _, _ in leg(legs, 'gate (ubuntu-24.04)')])

    def test_an_empty_select_os_reaches_the_selector_as_an_empty_array(self):
        step = next(s for s in JOBS['select']['steps'] if s.get('id') == 'select')
        for given, passed in (('', '[]'), ('[]', '[]'), ('["macos-latest"]', '["macos-latest"]')):
            with self.subTest(select_os=given):
                expression = Expression(caller(event='pull_request', ref='x', select_tests=True, select_os=given))
                self.assertTrue(Expression.truthy(expression.evaluate(step['if'])))
                self.assertEqual(expression(step['with']['select-os']), passed)

    def test_the_step_writes_the_variables(self):
        status, _, _, env = run_script(step('Test selection')['run'],
                                       {'TESTS': 'some', 'FILTER': 'package(=a)', 'SKIP': 'b c'})
        self.assertEqual((status, env), (0, ['GATE_TESTS=some', 'GATE_TEST_FILTER=package(=a)', 'GATE_TEST_SKIP=b c']))


class ShardEnvironmentTests(unittest.TestCase):
    def test_a_shard_leg_gets_its_partition(self):
        status, _, _, env = run_script(step('Shard environment')['run'], {'SHARD': '2', 'SHARDS': '3'})
        self.assertEqual((status, env), (0, ['GATE_SHARD=2', 'GATE_SHARDS=3', 'GATE_SHARD_MEMBERS=',
                                             'NEXTEST_PARTITION=hash:2/3']))

    def test_a_shard_leg_gets_its_members_line(self):
        members = 'app-ui  app-model\n\n app-engine\n(rest)\n'
        for shard, line in (('1', 'app-ui app-model'), ('2', 'app-engine'), ('3', '(rest)')):
            with self.subTest(shard=shard):
                status, _, _, env = run_script(step('Shard environment')['run'],
                                               {'SHARD': shard, 'SHARDS': '3', 'SHARD_MEMBERS': members})
                self.assertEqual((status, env[2]), (0, f'GATE_SHARD_MEMBERS={line}'))


class ResultTests(unittest.TestCase):
    STEP = next(s for s in JOBS['result']['steps'] if s.get('name') == 'Every leg passed')

    def run_step(self, markers, os='ubuntu-24.04', shards='3', build='false', ran='', log=False, select='success'):
        with tempfile.TemporaryDirectory() as directory:
            for marker, leg_status in markers.items():
                Path(directory, marker).write_text(leg_status + '\n')
            status, out, _, _ = run_script(self.STEP['run'], {'RESULT': directory, 'OS': os, 'SHARDS': shards,
                                                              'BUILD': build, 'RAN': ran, 'SELECT_RESULT': select})
            return (status, re.findall(r'::error::(.*)', out)) + ((out,) if log else ())

    def test_a_select_that_did_not_pass_fails_the_result_at_once(self):
        # The legs' markers all passed, but the selection that chose them did not: nothing is trusted.
        shards = {f'gate-shard-ubuntu-24.04-{k}': 'success' for k in (1, 2, 3)}
        for select in ('failure', 'cancelled', ''):
            with self.subTest(select=select):
                status, errors = self.run_step(shards, select=select)
                self.assertEqual(status, 1)
                self.assertEqual(len(errors), 1)
                self.assertIn('select did not pass', errors[0])

    def test_passes_when_every_shard_passed(self):
        self.assertEqual(self.run_step({f'gate-shard-ubuntu-24.04-{k}': 'success' for k in (1, 2, 3)}), (0, []))
        self.assertEqual(self.run_step({f'gate-shard-ubuntu-24.04-{k}': 'success' for k in (1, 2, 3)},
                                       ran='[1,2,3]'), (0, []))

    def test_counts_only_the_shards_the_selection_ran(self):
        self.assertEqual(JOBS['result']['steps'][-1]['env']['RAN'], '${{ needs.select.outputs.shards }}')
        status, errors, out = self.run_step({'gate-shard-ubuntu-24.04-1': 'success', 'gate-shard-ubuntu-24.04-3': 'success'},
                                            ran='[1,3]', log=True)
        self.assertEqual((status, errors), (0, []))
        self.assertIn('test 2/3 (ubuntu-24.04) did not run: the change selects none of its tests', out)
        # A shard the selection ran must still have passed, and shard 13 is not shard 3.
        self.assertEqual(self.run_step({'gate-shard-ubuntu-24.04-1': 'success'}, shards='13', ran='[1,13]')[:2],
                         (1, ['test 13/13 (ubuntu-24.04) did not pass']))
        self.assertEqual(self.run_step({'gate-shard-ubuntu-24.04-1': 'success', 'gate-shard-ubuntu-24.04-3': 'failure'},
                                       ran='[1,3]'), (1, ['test 3/3 (ubuntu-24.04) did not pass']))

    def test_no_shard_run_needs_no_build(self):
        self.assertEqual(self.run_step({}, ran='[]', build='true'), (0, []))
        self.assertEqual(self.run_step({}, ran='[2]', build='true'),
                         (1, ['build (ubuntu-24.04) did not pass', 'test 2/3 (ubuntu-24.04) did not pass']))

    def test_names_each_shard_that_did_not_pass(self):
        # A failed leg's status and markers of another runner whose label starts with this one's do not count.
        markers = {'gate-shard-ubuntu-24.04-1': 'success', 'gate-shard-ubuntu-24.04-2': 'failure',
                   'gate-shard-ubuntu-24.04-arm-3': 'success'}
        self.assertEqual(self.run_step(markers), (1, ['test 2/3 (ubuntu-24.04) did not pass',
                                                      'test 3/3 (ubuntu-24.04) did not pass']))

    def test_with_an_archive_the_build_job_must_have_passed_too(self):
        shards = {f'gate-shard-ubuntu-24.04-{k}': 'success' for k in (1, 2, 3)}
        self.assertEqual(self.run_step(shards, build='true'), (1, ['build (ubuntu-24.04) did not pass']))
        self.assertEqual(self.run_step({**shards, 'gate-build-ubuntu-24.04': 'failure'}, build='true'),
                         (1, ['build (ubuntu-24.04) did not pass']))
        self.assertEqual(self.run_step({**shards, 'gate-build-ubuntu-24.04': 'success'}, build='true'), (0, []))

    def test_every_shard_leg_records_its_status_even_when_it_fails(self):
        for name in ("Record the leg's result", "Upload the leg's result"):
            self.assertTrue(step(name)['if'].startswith('always()'), name)
        for s in JOBS['build']['steps']:
            if s.get('name') in ("Record the build's result", "Upload the build's result"):
                self.assertEqual(s['if'], 'always()')

    def test_every_marker_lands_where_the_check_reads_it(self):
        # Each marker is one file named after its leg, and the downloads merge them into one
        # directory: with one shard, or one build, a pattern matching a single artifact would
        # otherwise drop it into `path` without the directory named after it.
        result = '${{ runner.temp }}/gate-result'
        uploads = {s['with']['name']: s['with']['path'] for job in ('build', 'gate') for s in JOBS[job]['steps']
                   if s.get('name') in ("Upload the build's result", "Upload the leg's result")}
        self.assertEqual(uploads, {
            'gate-build-${{ matrix.os }}': f'{result}/gate-build-${{{{ matrix.os }}}}',
            'gate-shard-${{ matrix.os }}-${{ matrix.shard }}': f'{result}/gate-shard-${{{{ matrix.os }}}}-${{{{ matrix.shard }}}}'})
        downloads = [s for s in JOBS['result']['steps'] if s.get('uses', '').startswith('actions/download-artifact@')]
        self.assertEqual({s['with']['pattern'] for s in downloads},
                         {'gate-shard-${{ matrix.os }}-*', 'gate-build-${{ matrix.os }}'})
        for s in downloads:
            self.assertEqual((s['with']['path'], s['with']['merge-multiple']), (result, 'true'))
        self.assertEqual(JOBS['result']['steps'][-1]['env']['RESULT'], result)
        self.assertIn('"$RESULT/gate-build-$OS"', self.STEP['run'])
        self.assertIn('"$RESULT/gate-shard-$OS-$shard"', self.STEP['run'])

    def test_the_result_job_keeps_the_gate_check_name_and_runs_after_failures(self):
        self.assertEqual(JOBS['result']['name'], 'gate (${{ matrix.os }})')
        self.assertIn('!cancelled()', JOBS['result']['if'])


# The gate's cache-write policy, read here rather than beside the pin guards above so the two sets of
# tests stay independent: the approved expression, one bounded reader for its shape, and the truth
# table that says when a run may write.

# The approved cache-write condition, operator by operator: a run saves only on the default branch,
# or on a manual dispatch whose caller opted in, and never on a pull request.
APPROVED_CONDITION = (
    "github.event_name != 'pull_request' && ("
    "github.ref_name == github.event.repository.default_branch || "
    "(inputs.cache-save-on-dispatch && github.event_name == 'workflow_dispatch'))"
)

# event_name, ref_name, the repository's default branch, cache-save-on-dispatch -> saves the cache
SAVE_CONDITIONS = [
    # A pull request never saves, on the default branch or not, opted in or not.
    ('pull_request', 'main', 'main', False, False),
    ('pull_request', 'main', 'main', True, False),
    ('pull_request', 'feature', 'main', False, False),
    ('pull_request', 'feature', 'main', True, False),
    # Pushes save on the default branch only.
    ('push', 'main', 'main', False, True),
    ('push', 'main', 'main', True, True),
    ('push', 'trunk', 'trunk', False, True),
    ('push', 'feature', 'main', False, False),
    ('push', 'feature', 'main', True, False),
    # A manual dispatch saves on the default branch, and on a branch only with the explicit opt-in.
    ('workflow_dispatch', 'main', 'main', False, True),
    ('workflow_dispatch', 'main', 'main', True, True),
    ('workflow_dispatch', 'feature', 'main', False, False),
    ('workflow_dispatch', 'feature', 'main', True, True),
]

TOKEN = re.compile(r"\s*(?:('[^']*')|(==|!=|<=|>=|&&|\|\||!|<|>|\(|\))|([A-Za-z_][A-Za-z0-9_.-]*)|(-?\d+))")


def tokens(expression):
    """The expression's tokens, so formatting is free and every other change is not."""
    expression, found, position = expression.strip(), [], 0
    while position < len(expression):
        match = TOKEN.match(expression, position)
        if match is None:
            raise AssertionError(f'unsupported syntax in a cache condition: {expression[position:]!r}')
        found.append(next(group for group in match.groups() if group is not None))
        position = match.end()
    return found


def condition_of(values, field='cache-save'):
    """A job's save condition (its `with` for the shared setup) as the one expression it passes."""
    value = values[field].strip()
    if not (value.startswith('${{') and value.endswith('}}')):
        raise AssertionError(f'the gate save condition is not one expression: {value!r}')
    inner = value[3:-2]
    if '${{' in inner or '}}' in inner:
        raise AssertionError(f'the gate save condition holds more than one expression: {value!r}')
    return inner


# The jobs whose setup may save the dependency cache. The gate job saves from one leg per runner
# (the warm leg, else shard 1), so its condition is the approved one narrowed by that.
SAVING_JOBS = ('build', 'lint', 'gate')
WARM_ALLOWANCE = "(matrix.part == 'warm' || inputs.warm-command == '' && matrix.shard <= 1)"


def approved_condition(job):
    return f'{APPROVED_CONDITION} && {WARM_ALLOWANCE}' if job == 'gate' else APPROVED_CONDITION


def cache_condition(job):
    return condition_of(setup(job))


class BoundedExpression:
    """Reads the save condition's shape only: comparisons, `!`, `&&`, `||` and parentheses over
    identifiers and quoted strings. It is not a GitHub expression engine: anything else (a function
    call, an unknown identifier) raises, so a rewritten condition fails loudly instead of evaluating
    to something the table happens to accept."""

    def __init__(self, expression):
        self.tokens = tokens(expression)
        self.position = 0

    def evaluate(self, context):
        value = self.expression(context)
        if self.position != len(self.tokens):
            raise AssertionError(f'unexpected {self.tokens[self.position]!r} in a cache condition')
        return value

    def peek(self):
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self, expected=None):
        found = self.peek()
        if found is None or (expected is not None and found != expected):
            raise AssertionError(f'expected {expected!r} in a cache condition, found {found!r}')
        self.position += 1
        return found

    def expression(self, context):
        value = self.conjunction(context)
        while self.peek() == '||':
            self.take('||')
            value = self.conjunction(context) or value
        return bool(value)

    def conjunction(self, context):
        value = self.unary(context)
        while self.peek() == '&&':
            self.take('&&')
            value = self.unary(context) and value
        return bool(value)

    def unary(self, context):
        if self.peek() == '!':
            self.take('!')
            return not self.unary(context)
        return self.comparison(context)

    def comparison(self, context):
        left = self.operand(context)
        if self.peek() in ('==', '!=', '<=', '>=', '<', '>'):
            operator = self.take()
            right = self.operand(context)
            if operator in ('==', '!='):
                return (left == right) == (operator == '==')
            if not (isinstance(left, int) and isinstance(right, int)):
                raise AssertionError(f'{operator!r} compares numbers only in a cache condition')
            return {'<=': left <= right, '>=': left >= right, '<': left < right, '>': left > right}[operator]
        return left

    def operand(self, context):
        found = self.peek()
        if found == '(':
            self.take('(')
            value = self.expression(context)
            self.take(')')
            return value
        self.take()
        if found.startswith("'"):
            return found[1:-1]
        if found in ('true', 'false'):
            return found == 'true'
        if found.lstrip('-').isdigit():
            return int(found)
        if found not in context:
            raise AssertionError(f'unknown identifier {found!r} in a cache condition')
        return context[found]


# The gate job's leg that saves: the warm-leg allowance holds for it.
SAVING_LEG = {'matrix.part': 'shard', 'matrix.shard': 1, 'inputs.warm-command': ''}
# Every kind of leg, saving or not.
LEGS = [{'matrix.part': part, 'matrix.shard': shard, 'inputs.warm-command': warm}
        for part in ('test', 'shard', 'warm') for shard in (0, 1, 2) for warm in ('', 'cargo test --no-run')]


def evaluates(expression, event, ref, default_branch, optin, leg=SAVING_LEG):
    """What the workflow engine would hand the action as the save-if input, as the action sees it."""
    return str(BoundedExpression(expression).evaluate({
        'github.event_name': event,
        'github.ref_name': ref,
        'github.event.repository.default_branch': default_branch,
        'inputs.cache-save-on-dispatch': optin,
        **leg,
    })).lower()



class SaveConditionTests(unittest.TestCase):
    def test_only_the_default_branch_and_opted_in_dispatch_save(self):
        for job in SAVING_JOBS:
            for event, ref, default_branch, optin, saves in SAVE_CONDITIONS:
                with self.subTest(job=job, event=event, ref=ref, default_branch=default_branch, optin=optin):
                    self.assertEqual(evaluates(cache_condition(job), event, ref, default_branch, optin),
                                     'true' if saves else 'false')

    def test_a_pull_request_run_never_saves(self):
        # The default-branch clause is what a rewrite can accidentally reorder, so a pull request
        # from the default branch must restore only, with or without the dispatch opt-in.
        for job in SAVING_JOBS:
            for event, ref, default_branch, optin, saves in SAVE_CONDITIONS:
                if event != 'pull_request':
                    continue
                for leg in LEGS:
                    with self.subTest(job=job, ref=ref, optin=optin, leg=leg):
                        self.assertEqual(evaluates(cache_condition(job), event, ref, default_branch, optin, leg),
                                         'false')

    def test_the_gate_job_saves_from_one_leg_per_runner(self):
        saving = [leg for leg in LEGS if evaluates(cache_condition('gate'), 'push', 'main', 'main', False, leg) == 'true']
        self.assertEqual(saving, [leg for leg in LEGS if leg['matrix.part'] == 'warm'
                                  or leg['inputs.warm-command'] == '' and leg['matrix.shard'] <= 1])


class SaveConditionShapeTests(unittest.TestCase):
    """The reader above is the tests' instrument, so its own limits get controls."""

    def test_whitespace_and_line_breaks_do_not_change_the_condition(self):
        reformatted = APPROVED_CONDITION.replace(' && ', '\n  && ').replace('(', '( ')
        self.assertEqual(tokens(reformatted), tokens(APPROVED_CONDITION))
        self.assertEqual(evaluates(reformatted, 'pull_request', 'main', 'main', True), 'false')

    def test_an_appended_always_true_branch_is_a_different_condition(self):
        mutated = f'{APPROVED_CONDITION} || true'
        self.assertNotEqual(tokens(mutated), tokens(APPROVED_CONDITION))
        self.assertEqual(evaluates(mutated, 'pull_request', 'feature', 'main', False), 'true')

    def test_unsupported_syntax_is_an_error_not_a_guess(self):
        for expression in ('fromJSON(inputs.os)', "contains(github.ref_name, 'main')",
                           "github.head_ref == 'main'", "github.event_name != 'pull_request' &&"):
            with self.subTest(expression=expression):
                with self.assertRaises(AssertionError):
                    evaluates(expression, 'push', 'main', 'main', False)


class GateCacheContractTests(unittest.TestCase):
    """What the gate hands the shared action, and what the action's own script makes of it.

    This is a source contract, not an Actions run: the condition is evaluated by the reader above and
    the action's shipped policy step is executed as the caller's runner would execute it."""

    ACTION = yaml.load((ROOT / 'actions/rust-cache/action.yml').read_text(), Loader=yaml.BaseLoader)
    STEP = next(s for s in ACTION['runs']['steps'] if s.get('name') == 'Cache save policy')

    def save_output(self, directory, decision):
        output = Path(directory, 'output')
        result = subprocess.run(
            ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
            cwd=directory, capture_output=True, text=True,
            env={**os.environ, 'SAVE': decision, 'SAVE_MODE': 'post', 'GITHUB_OUTPUT': str(output)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return output.read_text() if output.exists() else ''

    def test_the_action_reads_the_condition_as_the_decision_it_is(self):
        for job, (event, ref, default_branch, optin, saves) in (
                (job, row) for job in SAVING_JOBS for row in SAVE_CONDITIONS):
            decision = evaluates(cache_condition(job), event, ref, default_branch, optin)
            with self.subTest(job=job, event=event, ref=ref, optin=optin, decision=decision):
                # The value the workflow engine passes is already a decision; the action must not
                # turn it into anything else, and a canonical one must never be reported as blank.
                self.assertEqual(decision, 'true' if saves else 'false')
                with tempfile.TemporaryDirectory() as directory:
                    self.assertEqual(self.save_output(directory, decision), f'save={decision}\n')

ARCHIVED = dict(SHARDED, archive_command='cargo xtask ci archive', lint_command='cargo clippy',
                warm_command='cargo test --no-run')

REPLACE_JOBS = ('cache-replace', 'cache-replace-gate')
REPLACING = dict(cache_workspace_crates=True, cache_replace=True)


def replacing(results=None, cancelled=False, turn=None, **call):
    """The cache replace jobs that run, given the results of the jobs they need (others skipped)."""
    context = caller(**call)
    context['cancelled'] = cancelled
    context['needs'] = {job: {'result': 'skipped', 'outputs': {}} for job in
                        ('main-ci-turn', 'build', 'gate', 'warm-single', 'warm-superseding', 'warm-merge')}
    context['needs']['main-ci-turn']['outputs'] = dict(turn or {})
    for job, result in (results or {}).items():
        context['needs'][job]['result'] = result
    expression = Expression(context)
    return {job for job in REPLACE_JOBS
            if Expression.truthy(expression.evaluate(JOBS[job]['if'].strip().removeprefix('${{').removesuffix('}}')))}


class CacheReplaceTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertEqual(INPUTS['cache-replace']['default'], 'false')
        self.assertEqual(replacing({'build': 'success'}, **ARCHIVED, cache_workspace_crates=True), set())
        self.assertEqual(replacing({'build': 'success'}, **ARCHIVED, cache_replace=True), set())

    def test_runs_once_the_saving_job_has_ended(self):
        for saver in ('build', 'warm-single', 'warm-superseding', 'warm-merge'):
            for result in ('success', 'failure'):
                with self.subTest(saver=saver, result=result):
                    self.assertEqual(replacing({saver: result}, **ARCHIVED, **REPLACING), {'cache-replace'})
        for result in ('skipped', 'cancelled'):
            with self.subTest(result=result):
                self.assertEqual(replacing({'build': result}, **ARCHIVED, **REPLACING), set())
        self.assertEqual(replacing({'build': 'success'}, cancelled=True, **ARCHIVED, **REPLACING), set())
        self.assertEqual(replacing({'build': 'success'}, turn={'run': 'false'}, **ARCHIVED, **REPLACING), set())

    def test_where_the_gate_legs_save_it_waits_for_them(self):
        plain = dict(SHARDED, warm_command='', archive_command='', **REPLACING)
        self.assertEqual(replacing({'gate': 'success'}, **plain), {'cache-replace-gate'})
        self.assertEqual(replacing({'gate': 'failure'}, **plain), {'cache-replace-gate'})
        self.assertEqual(replacing({'gate': 'skipped'}, **plain), set())
        # With a build job or a warm leg, the gate legs do not save, so the later job never runs.
        self.assertEqual(replacing({'gate': 'success', 'build': 'success'}, **ARCHIVED, **REPLACING), {'cache-replace'})
        warm = dict(SHARDED, warm_command='cargo test --no-run', archive_command='', **REPLACING)
        self.assertEqual(replacing({'gate': 'success', 'warm-single': 'success'}, **warm), {'cache-replace'})

    def test_only_runs_that_save_the_cache(self):
        self.assertEqual(replacing({'build': 'success'}, event='pull_request', ref='7/merge', **ARCHIVED, **REPLACING), set())
        self.assertEqual(replacing({'build': 'success'}, ref='feature', **ARCHIVED, **REPLACING), set())
        self.assertEqual(replacing({'build': 'success'}, event='workflow_dispatch', ref='feature', **ARCHIVED, **REPLACING), set())
        self.assertEqual(replacing({'build': 'success'}, event='workflow_dispatch', ref='feature', cache_save_on_dispatch=True,
                                   **ARCHIVED, **REPLACING), {'cache-replace'})

    def test_deletes_only_this_calls_rolling_entries_with_the_callers_token(self):
        self.assertEqual(len({JOBS[name]['name'] for name in REPLACE_JOBS}), len(REPLACE_JOBS))
        for name in REPLACE_JOBS:
            with self.subTest(job=name):
                job = JOBS[name]
                # Inherits the caller's token: `actions: write` here would fail every caller that does not grant it.
                self.assertNotIn('permissions', job)
                prune_step = next(s for s in job['steps'] if 'actions/cache-prune@' in s.get('uses', ''))
                self.assertEqual(prune_step.get('continue-on-error'), 'true')
                self.assertEqual(prune_step['with']['ref'], '${{ github.ref }}')
                self.assertEqual(set(prune_step['with']), {'ref', 'replace-rolling'})
                for call, version, job_name in (({}, 'v2', 'gate'), ({'cache_name': 'web', 'cache_version': 'v3'}, 'v3', 'gate-web')):
                    expression = Expression(caller(**call))
                    self.assertEqual(expression(prune_step['with']['replace-rolling']), f'{version}-rust-{job_name}')
                    # The same cache job the saving legs' setup writes under.
                    self.assertEqual(expression(setup('build')['cache-job']), job_name)
                    self.assertEqual(expression(setup('build')['cache-version']), version)


class ArchiveTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertEqual((INPUTS['archive-command']['default'], INPUTS['after-archive-command']['default']), ('', ''))
        self.assertNotIn('build', [job for job, _, _, _ in graph(**SHARDED)])

    def test_one_build_per_runner_and_no_warm_leg(self):
        legs = graph(os=TWO_RUNNERS, **ARCHIVED)
        self.assertEqual([(job, name) for job, name, _, _ in legs if job != 'gate'], [
            ('build', 'build (ubuntu-24.04)'), ('build', 'build (windows-latest)'),
            ('lint', 'lint (ubuntu-24.04)'), ('lint', 'lint (windows-latest)'),
            ('result', 'gate (ubuntu-24.04)'), ('result', 'gate (windows-latest)')])
        self.assertEqual([name for job, name, _, _ in legs if job == 'gate'],
                         [f'test {k}/3 ({os})' for os in ('ubuntu-24.04', 'windows-latest') for k in (1, 2, 3)])

    def test_the_build_job_builds_uploads_and_saves_the_gate_entry_on_main(self):
        steps = leg(graph(after_archive_command='cargo test --doc', **ARCHIVED), 'build (ubuntu-24.04)')
        names = [name for name, _, _ in steps]
        self.assertEqual(ran(steps, 'Archive path')[1], {'FILE': '/runner/temp/nextest-archive.tar.zst'})
        self.assertEqual(ran(steps, 'Build the test archive')[0]['command'], ARCHIVED['archive_command'])
        # The after-archive command runs after the upload; the shards still wait for the whole job.
        self.assertLess(names.index('Upload the test archive'), names.index('After the archive'))
        # A re-run of the build job replaces the archive its first attempt uploaded.
        self.assertEqual(ran(steps, 'Upload the test archive')[0]['overwrite'], 'true')
        self.assertEqual(ran(steps, 'After the archive')[0]['command'], 'cargo test --doc')
        self.assertEqual(ran(steps, 'Upload the test archive')[0]['name'], 'gate-archive-ubuntu-24.04')
        self.assertEqual(ran(steps, CACHE)[0]['job'], 'gate')
        self.assertEqual(ran(steps, CACHE)[0]['save-if'], 'true')
        pull = leg(graph(event='pull_request', ref='x', **ARCHIVED), 'build (ubuntu-24.04)')
        self.assertEqual(ran(pull, CACHE)[0]['save-if'], 'false')

    def test_shards_download_the_archive_and_restore_no_cache(self):
        steps = leg(graph(**ARCHIVED), 'test 2/3 (ubuntu-24.04)')
        self.assertIsNone(ran(steps, CACHE))
        self.assertEqual(ran(steps, 'Download the test archive')[0]['name'], 'gate-archive-ubuntu-24.04')
        self.assertEqual(ran(steps, 'Archive path')[1], {'FILE': '/runner/temp/gate-archive/nextest-archive.tar.zst'})
        self.assertEqual(ran(steps, 'Gate')[0]['command'], SHARDED['shard_command'])

    def test_archive_retry_is_bounded_and_only_the_first_failure_is_tolerated(self):
        first = step('Download the test archive')
        clear = step('Clear the failed download')
        retry = step('Retry the test archive download')
        self.assertEqual(first['id'], 'archive-download')
        self.assertEqual(first['continue-on-error'], 'true')
        self.assertNotIn('continue-on-error', retry)
        self.assertEqual(first['timeout-minutes'], '15')
        self.assertEqual(retry['timeout-minutes'], '15')
        self.assertEqual(first['uses'], retry['uses'])
        self.assertEqual(first['with'], retry['with'])
        self.assertEqual(retry['if'], first['if'] + " && steps.archive-download.outcome == 'failure'")
        self.assertEqual(clear['if'], retry['if'])
        for outcome, part, archive, expected in (
            ('success', 'shard', 'archive', False),
            ('failure', 'shard', 'archive', True),
            ('cancelled', 'shard', 'archive', False),
            ('failure', 'full', 'archive', False),
            ('failure', 'shard', '', False),
        ):
            expression = Expression({'steps': {'archive-download': {'outcome': outcome}},
                                     'matrix': {'part': part}, 'inputs': {'archive-command': archive}})
            self.assertEqual(Expression.truthy(expression.evaluate(retry['if'])), expected)
        with tempfile.TemporaryDirectory() as temp:
            partial = Path(temp, 'gate-archive')
            partial.mkdir()
            (partial / 'partial.tar.zst').write_bytes(b'partial')
            status, out, _, _ = run_script(clear['run'], {'DIR': str(partial)})
            self.assertEqual(status, 0, out)
            self.assertFalse(partial.exists())

    def test_only_the_shards_wait_for_the_build(self):
        self.assertEqual(waits_for('lint'), ['select'])
        self.assertEqual(waits_for('gate'), ['select', 'build'])
        self.assertIn("needs.build.result != 'failure'", JOBS['gate']['if'])


class AddSwapTests(unittest.TestCase):
    SWAP = 'storytold/craft-common-actions/actions/add-swap@main'

    def test_no_job_adds_swap_by_default(self):
        self.assertEqual((INPUTS['add-swap']['type'], INPUTS['add-swap']['default']), ('boolean', 'false'))
        for _, name, _, steps in graph(**ARCHIVED):
            self.assertNotIn('Add swap', [n for n, _, _ in steps], name)

    def test_only_build_references_the_add_swap_action(self):
        for job_id, job in JOBS.items():
            with self.subTest(job=job_id):
                uses = [step.get('uses') for step in job.get('steps', [])]
                self.assertEqual(uses.count(self.SWAP), 1 if job_id == 'build' else 0)

    def test_add_swap_requires_the_archive_build(self):
        with self.assertRaisesRegex(AssertionError, 'add-swap needs archive-command'):
            graph(add_swap=True)

    def test_only_the_build_job_adds_swap_after_its_setup_and_before_the_archive(self):
        legs = graph(add_swap=True, **ARCHIVED)
        names = [n for n, _, _ in leg(legs, 'build (ubuntu-24.04)')]
        self.assertEqual(names.count('Add swap'), 1)
        self.assertLess(names.index('Add swap'), names.index('Build the test archive'))
        # The setup restores the cache, so the swap file is sized from the space that is left.
        steps = JOBS['build']['steps']
        uses = [s.get('uses') for s in steps]
        self.assertGreater(uses.index(self.SWAP), uses.index(SETUP_ACTION))
        for _, name, _, steps in legs:
            if not name.startswith('build '):
                self.assertNotIn('Add swap', [n for n, _, _ in steps], name)


SHARD_ARCHIVES = dict(ARCHIVED, shard_archives=True)


class ShardArchiveTests(unittest.TestCase):
    BUILD_STEPS = JOBS['build']['steps']

    def uploads(self, steps):
        return [w for n, w, _ in steps if n.startswith('Upload shard ')]

    def test_off_by_default_every_shard_downloads_the_one_archive(self):
        self.assertEqual((INPUTS['shard-archives']['type'], INPUTS['shard-archives']['default']), ('boolean', 'false'))
        legs = graph(**ARCHIVED)
        names = [name for name, _, _ in leg(legs, 'build (ubuntu-24.04)')]
        for absent in ('Archive paths', 'Archive sizes'):
            self.assertNotIn(absent, names)
        self.assertEqual(self.uploads(leg(legs, 'build (ubuntu-24.04)')), [])
        for k in (1, 2, 3):
            steps = leg(legs, f'test {k}/3 (ubuntu-24.04)')
            self.assertEqual(ran(steps, 'Download the test archive')[0]['name'], 'gate-archive-ubuntu-24.04')

    def test_each_shard_uploads_and_downloads_only_its_own_archive(self):
        legs = graph(os=TWO_RUNNERS, after_archive_command='cargo test --doc', **SHARD_ARCHIVES)
        build = leg(legs, 'build (windows-latest)')
        names = [name for name, _, _ in build]
        for absent in ('Archive path', 'Archive size', 'Upload the test archive'):
            self.assertNotIn(absent, names)
        self.assertEqual(ran(build, 'Archive paths')[1],
                         {'DIR': '/runner/temp/gate-archives', 'NAME': 'nextest-archive.tar.zst', 'SHARDS': 3})
        uploads = self.uploads(build)
        self.assertEqual([(u['name'], u['path']) for u in uploads],
                         [(f'gate-archive-windows-latest-{k}', f'/runner/temp/gate-archives/{k}/nextest-archive.tar.zst')
                          for k in (1, 2, 3)])
        for u in uploads:
            self.assertEqual((u['overwrite'], u['compression-level'], u['if-no-files-found']), ('true', '0', 'error'))
        self.assertLess(names.index('Archive sizes'), names.index("Upload shard 1's test archive"))
        self.assertLess(names.index("Upload shard 3's test archive"), names.index('After the archive'))
        for k in (1, 2, 3):
            steps = leg(legs, f'test {k}/3 (windows-latest)')
            self.assertEqual(ran(steps, 'Download the test archive')[0]['name'], f'gate-archive-windows-latest-{k}')
            self.assertEqual(ran(steps, 'Archive path')[1], {'FILE': '/runner/temp/gate-archive/nextest-archive.tar.zst'})

    def test_one_upload_per_shard_up_to_the_eight_the_select_job_allows(self):
        for n in range(1, 9):
            with self.subTest(shards=n):
                build = leg(graph(**dict(SHARD_ARCHIVES, test_shards=n)), 'build (ubuntu-24.04)')
                self.assertEqual([u['name'] for u in self.uploads(build)], [f'gate-archive-ubuntu-24.04-{k}' for k in range(1, n + 1)])
        with self.assertRaises(AssertionError):
            graph(**dict(SHARD_ARCHIVES, test_shards=9))
        self.assertEqual(len([s for s in self.BUILD_STEPS if s.get('name', '').startswith('Upload shard ')]), 8)

    def test_the_build_fails_when_a_shard_archive_is_missing(self):
        sizes = next(s for s in self.BUILD_STEPS if s.get('name') == 'Archive sizes')
        with tempfile.TemporaryDirectory() as directory:
            for k in (1, 3):
                Path(directory, str(k)).mkdir()
                Path(directory, str(k), 'a.tar.zst').write_text('x')
            env = {'GATE_SHARDS': '3', 'NEXTEST_ARCHIVE_DIR': directory, 'NEXTEST_ARCHIVE_NAME': 'a.tar.zst'}
            status, out, _, _ = run_script(sizes['run'], env)
            self.assertEqual(status, 1)
            self.assertEqual(re.findall(r'::error::archive-command wrote no archive for shard (\d+)', out), ['2'])
            Path(directory, '2').mkdir()
            Path(directory, '2', 'a.tar.zst').write_text('x')
            self.assertEqual(run_script(sizes['run'], env)[0], 0)


class WorkspaceCrateTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertEqual((INPUTS['cache-workspace-crates']['default'], INPUTS['cold-build']['default']), ('false', 'false'))
        steps = leg(graph(**ARCHIVED), 'build (ubuntu-24.04)')
        self.assertEqual(ran(steps, CACHE)[0]['cache-workspace-crates'], 'false')
        self.assertIsNone(ran(steps, 'Restore mtimes'))
        self.assertIsNone(ran(steps, 'Record the cache commit'))

    def test_the_saving_leg_restores_mtimes_and_records_its_commit(self):
        steps = leg(graph(cache_workspace_crates=True, **ARCHIVED), 'build (ubuntu-24.04)')
        cache, _ = ran(steps, CACHE)
        self.assertEqual((cache['cache-workspace-crates'], cache['restore'], cache['save-if']), ('true', 'true', 'true'))
        names = [name for name, _, _ in steps]
        self.assertLess(names.index(CACHE), names.index('Restore mtimes'))
        self.assertEqual(ran(steps, 'Restore mtimes')[0]['mode'], 'restore')
        self.assertLess(names.index('Build the test archive'), names.index('Record the cache commit'))
        self.assertEqual(ran(steps, 'Record the cache commit')[0]['mode'], 'record')

    def test_without_an_archive_every_building_leg_restores_mtimes(self):
        legs = graph(cache_workspace_crates=True, **SHARDED)
        for k in (1, 2, 3):
            steps = leg(legs, f'test {k}/3 (ubuntu-24.04)')
            self.assertTrue(ran(steps, 'Restore mtimes'))
            self.assertTrue(ran(steps, 'Record the cache commit'))

    def test_a_cold_build_restores_nothing_and_still_saves(self):
        steps = leg(graph(cache_workspace_crates=True, cold_build=True, **ARCHIVED), 'build (ubuntu-24.04)')
        cache, _ = ran(steps, CACHE)
        self.assertEqual((cache['restore'], cache['save-if']), ('false', 'true'))
        self.assertIsNone(ran(steps, 'Restore mtimes'))
        self.assertTrue(ran(steps, 'Record the cache commit'))


# The profile half of the cache key, and the rest of the key's layout, are tested where they now
# live: tests/test_rust_cache.py.


class MainCiTurnTests(unittest.TestCase):
    CALLS = (dict(lint_command='cargo clippy', warm_command='cargo test --no-run'),
             dict(SHARDED, lint_command='cargo clippy', warm_command='cargo test --no-run'),
             dict(SPLIT, lint_command='cargo clippy'),
             ARCHIVED)

    def test_a_superseded_main_run_runs_no_leg(self):
        # Every job must wait for the turn, or a superseded push still starts it on its runner. A
        # turn replaced while still queued concludes cancelled and leaves no outputs.
        for call in self.CALLS:
            with self.subTest(call=sorted(call)):
                self.assertTrue(graph(turn={'run': 'true'}, **call))
                self.assertEqual(graph(turn={'run': 'false'}, **call), [])
                self.assertEqual(graph(turn_result='cancelled', **call), [])

    def test_a_failed_turn_runs_every_leg(self):
        for call in self.CALLS:
            with self.subTest(call=sorted(call)):
                self.assertEqual(graph(turn_result='failure', **call), graph(**call))

    def test_only_later_pushes_of_the_same_call_share_a_turn_group(self):
        concurrency = JOBS['main-ci-turn']['concurrency']

        def group(run_id, event='push', ref='main', **inputs):
            context = caller(event=event, ref=ref, **inputs)
            context['github'].update(workflow='CI', ref=f'refs/heads/{ref}', run_id=run_id)
            return Expression(context)(concurrency['group'].strip())

        turn = {'main_ci_interval_minutes': 30}
        # With an interval, a newer push queues behind the older run's turn (replacing only a queued one)...
        self.assertEqual(group(1, **turn), group(2, **turn))
        # ...but never the turn of another gate call in the same run,
        self.assertNotEqual(group(1, **turn), group(1, os='["windows-latest"]', **turn))
        self.assertNotEqual(group(1, **turn), group(1, cache_name='wasm', **turn))
        # nor anything in runs the turn does not apply to.
        self.assertNotEqual(group(1, event='pull_request', ref='1/merge', **turn), group(2, event='pull_request', ref='1/merge', **turn))
        self.assertNotEqual(group(1, main_ci_interval_minutes=0), group(2, main_ci_interval_minutes=0))
        # The default (0) gives each push its own group, so no main commit is superseded.
        self.assertNotEqual(group(1), group(2))

    def test_neither_turn_entry_point_cancels_a_started_turn(self):
        # A newer push may only replace a queued turn; cancelling a started one left nightly commits without CI.
        standalone = yaml.load((ROOT / '.github/workflows/main-ci-turn.yml').read_text(), Loader=yaml.BaseLoader)
        for job in (JOBS['main-ci-turn'], standalone['jobs']['turn']):
            self.assertEqual(job['concurrency']['cancel-in-progress'], 'false')

    def test_a_run_given_its_turn_runs_what_a_run_without_one_runs(self):
        for call in self.CALLS:
            with self.subTest(call=sorted(call)):
                self.assertEqual(graph(turn={'run': 'true'}, **call), graph(**call))


if __name__ == '__main__':
    unittest.main()

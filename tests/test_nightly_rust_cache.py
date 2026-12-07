"""The nightly compiler jobs' dependency cache: what it restores, where it saves, and its target."""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ('nightly-unsigned.yml', 'nightly-unix.yml', 'nightly-windows.yml')
TOOLCHAIN = 'step-security/dtolnay-rust-toolchain@'


def load(name):
    return yaml.load((ROOT / '.github/workflows' / name).read_text(), Loader=yaml.BaseLoader)


def release_rust_cache():
    """The pinned rust-cache the shared release workflow uses."""
    uses = {step['uses'] for job in load('release.yml')['jobs'].values() for step in job.get('steps', [])
            if 'rust-cache' in step.get('uses', '')}
    assert len(uses) == 1, uses
    return uses.pop()


def compiler_jobs():
    """Every job of the nightly workflows that installs a Rust toolchain, as (workflow, name, job)."""
    for name in WORKFLOWS:
        for job_name, job in load(name)['jobs'].items():
            steps = job.get('steps', [])
            if any(step.get('uses', '').startswith(TOOLCHAIN) for step in steps):
                yield name, job_name, job


class Absent:
    """A missing context field: GitHub expressions read it as null."""

    def __getattr__(self, _name):
        return self

    def __eq__(self, other):
        return isinstance(other, Absent)

    def __hash__(self):
        return 0


class Context:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __getattr__(self, _name):
        return Absent()


def evaluate(expression, event_name, ref, event):
    """Evaluate a save-if expression built only from ==, !=, &&, ||, parentheses and format()."""
    inner = re.fullmatch(r'\$\{\{(.*)\}\}', expression.strip(), re.S)
    assert inner, expression
    source = inner[1].replace('&&', ' and ').replace('||', ' or ').replace('format(', 'fmt(')
    assert re.fullmatch(r"[\w.\s'(),{}/=!]*", source.replace(' and ', ' ').replace(' or ', ' ')), source
    github = Context(event_name=event_name, ref=ref, event=event)
    return eval(source, {'__builtins__': {}}, {'github': github, 'fmt': lambda text, *args: text.format(*args)})


def default_branch_event(branch='main'):
    return Context(repository=Context(default_branch=branch))


class NightlyRustCacheTests(unittest.TestCase):
    def setUp(self):
        self.jobs = list(compiler_jobs())
        self.pinned = release_rust_cache()

    def cache_step(self, steps):
        caches = [step for step in steps if 'rust-cache' in step.get('uses', '')]
        self.assertEqual(len(caches), 1)
        return caches[0]

    def test_every_compiler_job_restores_the_release_workflows_pinned_cache_before_it_builds(self):
        # The unsigned Windows, macOS, Linux and Linux-package jobs, and the signed Linux, macOS and Windows jobs.
        self.assertGreaterEqual(len(self.jobs), 7)
        for workflow, name, job in self.jobs:
            with self.subTest(workflow=workflow, job=name):
                steps = job['steps']
                cache = self.cache_step(steps)
                self.assertEqual(cache['uses'], self.pinned)
                toolchain = next(i for i, step in enumerate(steps) if step.get('uses', '').startswith(TOOLCHAIN))
                build = next(i for i, step in enumerate(steps)
                             if re.search(r'nightly\.sh|package\.sh|package\.ps1', step.get('run', '')))
                self.assertLess(toolchain, steps.index(cache))
                self.assertLess(steps.index(cache), build)

    def test_attesters_signers_and_other_jobs_restore_no_cache(self):
        compilers = {(workflow, name) for workflow, name, _ in self.jobs}
        for workflow in WORKFLOWS + ('nightly-signing-unix.yml', 'nightly-release.yml', 'nightly.yml'):
            for name, job in load(workflow)['jobs'].items():
                if (workflow, name) in compilers:
                    continue
                with self.subTest(workflow=workflow, job=name):
                    for step in job.get('steps', []):
                        self.assertNotIn('cache', step.get('uses', ''))

    def test_the_cache_holds_dependencies_only(self):
        for workflow, name, job in self.jobs:
            with self.subTest(workflow=workflow, job=name):
                options = self.cache_step(job['steps']).get('with', {})
                for option in ('cache-all-crates', 'cache-workspace-crates', 'cache-on-failure'):
                    self.assertNotEqual(options.get(option, 'false').strip().lower(), 'true')

    def test_each_job_and_target_has_its_own_key(self):
        keys = []
        for workflow, name, job in self.jobs:
            key = self.cache_step(job['steps'])['with']['key']
            targets = job.get('strategy', {}).get('matrix', {}).get('include', [])
            keys += [key.replace('${{ matrix.target }}', entry['target']) for entry in targets] or [key]
            if targets:
                self.assertIn('${{ matrix.target }}', key)
        self.assertEqual(len(keys), len(set(keys)), keys)

    def test_only_scheduled_runs_and_manual_runs_on_the_default_branch_save(self):
        saves = {
            ('schedule', 'refs/heads/main', Context(schedule='30 6 * * *')): True,
            ('workflow_dispatch', 'refs/heads/main', default_branch_event()): True,
            ('workflow_dispatch', 'refs/heads/topic', default_branch_event()): False,
            ('workflow_dispatch', 'refs/heads/main', default_branch_event('trunk')): False,
            ('pull_request', 'refs/pull/7/merge', default_branch_event()): False,
            ('pull_request_target', 'refs/heads/main', default_branch_event()): False,
            ('push', 'refs/heads/main', default_branch_event()): False,
        }
        for workflow, name, job in self.jobs:
            expression = self.cache_step(job['steps'])['with']['save-if']
            for (event_name, ref, event), expected in saves.items():
                with self.subTest(workflow=workflow, job=name, event=event_name, ref=ref):
                    self.assertIs(evaluate(expression, event_name, ref, event), expected)

    def test_a_job_with_its_own_target_directory_caches_that_directory(self):
        checked = 0
        for workflow, name, job in self.jobs:
            steps = job['steps']
            cache = self.cache_step(steps)
            build = next(step for step in steps if re.search(r'nightly\.sh|package\.sh|package\.ps1', step.get('run', '')))
            target_dir = build.get('env', {}).get('CARGO_TARGET_DIR')
            with self.subTest(workflow=workflow, job=name):
                if target_dir is None:
                    self.assertNotIn('workspaces', cache.get('with', {}))
                    continue
                self.assertEqual(target_dir, '${{ runner.temp }}/nightly-targets')
                self.assertEqual(cache['with']['workspaces'], '${{ steps.cache-target.outputs.workspaces }}')
                script = next(step for step in steps if step.get('id') == 'cache-target')['run']
                with tempfile.TemporaryDirectory() as temp:
                    temp = os.path.realpath(temp)
                    workspace = Path(temp, 'work', 'app', 'app')
                    runner_temp = Path(temp, 'work', '_temp')
                    workspace.mkdir(parents=True)
                    runner_temp.mkdir()
                    output = Path(temp, 'output')
                    subprocess.run(['bash', '-c', script], cwd=workspace, check=True,
                                   env={**os.environ, 'RUNNER_TEMP': str(runner_temp), 'GITHUB_OUTPUT': str(output)})
                    lines = output.read_text().splitlines()
                    self.assertEqual(len(lines), 1)
                    key, value = lines[0].split('=', 1)
                    self.assertEqual(key, 'workspaces')
                    root, target = (part.strip() for part in value.split('->'))
                    # rust-cache resolves the root and joins the target to it with Node's path.join
                    # (src/config.ts), which appends an absolute target instead of taking it as is.
                    cached = os.path.normpath(os.path.normpath(os.path.join(workspace, root)) + '/' + target)
                    self.assertEqual(cached, str(runner_temp / 'nightly-targets'))
                checked += 1
        self.assertGreater(checked, 0)


if __name__ == '__main__':
    unittest.main()

"""The shared dependency cache: one key for every job that builds the same workspace."""
from pathlib import Path
from unittest import mock
import contextlib
import errno
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gnu_tools  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ACTION = yaml.load((ROOT / 'actions/rust-cache/action.yml').read_text(), Loader=yaml.BaseLoader)
INPUTS = ACTION['inputs']
STEPS = ACTION['runs']['steps']
GATE = yaml.load((ROOT / '.github/workflows/gate.yml').read_text(), Loader=yaml.BaseLoader)
OWN_ACTION = re.compile(r'^storytold/craft-common-actions/actions/[a-z0-9-]+@main$')
PINNED = re.compile(r'^[A-Za-z0-9-]+/[A-Za-z0-9._-]+@[0-9a-f]{40}$')
CACHES = [s for s in STEPS if 'rust-cache' in s.get('uses', '')]
# The fixed-key entry (plain and aligned), and cache-workspace-crates' rolling entry: the newest
# entry's restore (plain and aligned) and the run's own save (plain and on the runner's cargo home).
PLAIN, ALIGNED, NEWEST, NEWEST_ALIGNED, RUN_ENTRY, RUN_ENTRY_RUNNER = CACHES
# The saving steps' save-if, which the runner evaluates again when the post step runs.
APPROVED = "(inputs.save-mode != 'approved' || env.CRAFT_CACHE_SAVE_APPROVED == 'true')"


def step(name):
    return next(s for s in STEPS if s.get('name') == name)


def environment(directory, extra):
    """The caller's environment, plus a `python` for the key step when this machine has none."""
    path = os.environ['PATH']
    if shutil.which('python') is None:
        Path(directory, 'bin').mkdir()
        Path(directory, 'bin', 'python').symlink_to(os.sys.executable)
        path = f"{directory}/bin:{path}"
    return {**os.environ, 'PATH': path, **extra}


class DefinitionTests(unittest.TestCase):
    def restore_digest(self, target):
        script = step('Record the dependency cache restore')['run'].split("<<'PYTHON'\n", 1)[1].split('\nPYTHON', 1)[0]
        output = io.StringIO()
        with mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': str(target)}), contextlib.redirect_stdout(output):
            exec(compile(script, '<restore-digest>', 'exec'), {})
        return output.getvalue().strip()

    def test_dependency_digest_treats_a_missing_target_as_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp, 'target')
            missing = self.restore_digest(target)
            target.mkdir()
            self.assertEqual(missing, self.restore_digest(target))

    def test_dependency_digest_propagates_scan_errors(self):
        scandir = os.scandir
        for code in (errno.EACCES, errno.EIO, errno.ENOENT):
            for nested in (False, True):
                if code == errno.ENOENT and not nested:
                    continue
                with self.subTest(code=code, nested=nested), tempfile.TemporaryDirectory() as temp:
                    target = Path(temp, 'target')
                    child = target / 'debug'
                    child.mkdir(parents=True)
                    blocked = child if nested else target
                    error = OSError(code, os.strerror(code), str(blocked))

                    def scan(path):
                        if Path(path) == blocked:
                            raise error
                        return scandir(path)

                    with mock.patch('os.scandir', side_effect=scan), self.assertRaises(OSError) as raised:
                        self.restore_digest(target)
                    self.assertIs(raised.exception, error)

    def test_dependency_digest_ignores_link_mtimes_but_records_link_targets(self):
        digests, mtimes = [], []
        with tempfile.TemporaryDirectory() as temp:
            for name, timestamp in (('first', 1), ('second', 2)):
                target = Path(temp, name)
                target.mkdir()
                link = target / 'link'
                try:
                    link.symlink_to('a')
                    os.utime(link, ns=(timestamp * 10**9, timestamp * 10**9), follow_symlinks=False)
                except (OSError, NotImplementedError) as error:
                    self.skipTest(f'Symlink mtimes are unsupported: {error}')
                mtimes.append(link.lstat().st_mtime_ns)
                digests.append(self.restore_digest(target))
            self.assertNotEqual(mtimes[0], mtimes[1])
            self.assertEqual(digests[0], digests[1])
            link.unlink()
            link.symlink_to('z')
            os.utime(link, ns=(2 * 10**9, 2 * 10**9), follow_symlinks=False)
            self.assertNotEqual(digests[1], self.restore_digest(target))

    def test_dependency_digest_records_hard_link_groups_without_inode_numbers(self):
        digests = []
        with tempfile.TemporaryDirectory() as temp:
            for kind in ('copies', 'linked', 'recreated', 'external'):
                target = Path(temp, kind)
                target.mkdir()
                first, second = target / 'a', target / 'z'
                if kind == 'recreated':
                    first, second = second, first
                first.write_bytes(b'unit')
                if kind == 'copies':
                    second.write_bytes(b'unit')
                else:
                    os.link(first, second)
                if kind == 'external':
                    os.link(first, Path(temp, 'outside'))
                for path in (first, second):
                    os.chmod(path, 0o644)
                    os.utime(path, ns=(7, 7))
                digests.append(self.restore_digest(target))
        self.assertNotEqual(digests[0], digests[1])
        self.assertEqual(digests[1], digests[2])
        self.assertEqual(digests[1], digests[3])

    def test_dependency_cache_restore_identity_distinguishes_hits_and_misses(self):
        record = step('Record the dependency cache restore')
        self.assertIn("inputs.cache-workspace-crates != 'true'", record['if'])
        self.assertEqual(record['env']['KEY'], '${{ steps.entry.outputs.key }}')
        for cache in (PLAIN, ALIGNED):
            self.assertIn(f"steps.{cache['id']}.outputs.cache-hit", record['env']['HIT'])
        values = {}
        for hit in ('true', 'false', ''):
            with self.subTest(hit=hit), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                env = environment(temp, {'HIT': hit, 'KEY': 'a' * 64 + '-gate', 'GITHUB_ENV': str(root / 'env')})
                subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=root, env=env, check=True)
                values[hit] = (root / 'env').read_text().strip()
                self.assertIn('deps-true-' if hit == 'true' else 'deps-false-', values[hit])
                self.assertFalse((root / '.ci-cache-meta').exists())
        self.assertNotEqual(values['true'], values['false'])
        self.assertEqual(values['false'], values[''])
        fallbacks = []
        cases = ((b'one', 7, 0o644, 'true'), (b'three', 7, 0o644, 'true'), (b'three', 7, 0o644, 'true'),
                 (b'thrEE', 7, 0o644, 'true'), (b'three', 8, 0o644, 'true'), (b'three', 7, 0o755, 'true'),
                 (b'three', 7, 0o644, ''))
        for contents, mtime, mode, flag in cases:
            with self.subTest(contents=contents, mtime=mtime, mode=mode, flag=flag), \
                    tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / 'target/debug').mkdir(parents=True)
                (root / 'target/debug/unit').write_bytes(contents)
                os.chmod(root / 'target/debug/unit', mode)
                os.utime(root / 'target/debug/unit', (mtime, mtime))
                env = environment(temp, {'HIT': 'false', 'KEY': 'a' * 64 + '-gate', 'GITHUB_ENV': str(root / 'env'),
                                         'CARGO_TARGET_DIR': '', 'CRAFT_CACHE_RESTORE_DIGEST': flag})
                subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=root, env=env, check=True)
                fallbacks.append((root / 'env').read_text().strip())
        # Where the digest is on, fallback restores of different entries, and a fallback and a miss, differ.
        self.assertNotEqual(fallbacks[0], fallbacks[1])
        self.assertNotEqual(fallbacks[1], values['false'])
        self.assertEqual(fallbacks[1], fallbacks[2])
        self.assertNotEqual(fallbacks[1], fallbacks[3])
        self.assertNotEqual(fallbacks[1], fallbacks[4])
        if os.name != 'nt':
            self.assertNotEqual(fallbacks[1], fallbacks[5])
        # Without it, a fallback restore keeps the miss's identity.
        self.assertEqual(fallbacks[6], values['false'])
        extras = {}
        for extra in ('empty-dir', 'fifo', 'dir-mode'):
            if extra == 'dir-mode' and os.name == 'nt':
                continue
            if extra == 'fifo' and not hasattr(os, 'mkfifo'):
                continue
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / 'target/debug').mkdir(parents=True)
                (root / 'target/debug/unit').write_bytes(b'three')
                os.chmod(root / 'target/debug/unit', 0o644)
                os.utime(root / 'target/debug/unit', (7, 7))
                if extra == 'empty-dir':
                    (root / 'target/debug/out').mkdir()
                elif extra == 'dir-mode':
                    os.chmod(root / 'target/debug', 0o555)
                else:
                    os.mkfifo(root / 'target/debug/pipe')
                env = environment(temp, {'HIT': 'false', 'KEY': 'a' * 64 + '-gate', 'GITHUB_ENV': str(root / 'env'),
                                         'CARGO_TARGET_DIR': '', 'CRAFT_CACHE_RESTORE_DIGEST': 'true'})
                # A pipe is recorded without being opened, so the step does not wait for a writer.
                subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=root, env=env, check=True,
                               timeout=60)
                extras[extra] = (root / 'env').read_text().strip()
                os.chmod(root / 'target/debug', 0o755)
                self.assertNotEqual(extras[extra], fallbacks[1])
        # A miss leaves only the files git checked out, whose mtimes differ between legs.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'target').mkdir()
            env = environment(temp, {'HIT': 'false', 'KEY': 'a' * 64 + '-gate', 'GITHUB_ENV': str(root / 'env'),
                                     'CARGO_TARGET_DIR': '', 'CRAFT_CACHE_RESTORE_DIGEST': 'true'})
            subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=root, env=env, check=True)
            empty = (root / 'env').read_text().strip()
        checkouts = {}
        cases = ('tracked-7', 'tracked-8', 'restored', 'edited') + (('linked',) if os.name != 'nt' else ())
        if hasattr(os, 'link'):
            cases += ('hard-linked',)
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / 'target').mkdir()
                (root / 'target/.gitkeep').write_bytes(b'')
                if case == 'linked':
                    (root / 'target/link').symlink_to('.', target_is_directory=True)
                git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false']
                subprocess.run(git + ['init', '-q'], cwd=root, check=True)
                subprocess.run(git + ['add', 'target'], cwd=root, check=True)
                subprocess.run(git + ['commit', '-qm', 'keep'], cwd=root, check=True)
                stamp = 8 if case == 'tracked-8' else 7
                os.utime(root / 'target/.gitkeep', (stamp, stamp))
                if case == 'restored':
                    (root / 'target/debug').mkdir()
                    (root / 'target/debug/unit').write_bytes(b'three')
                elif case == 'edited':
                    (root / 'target/.gitkeep').write_bytes(b'unit')
                elif case == 'hard-linked':
                    (root / 'outside').write_bytes(b'')
                    (root / 'target/.gitkeep').unlink()
                    os.link(root / 'outside', root / 'target/.gitkeep')
                env = environment(temp, {'HIT': 'false', 'KEY': 'a' * 64 + '-gate', 'GITHUB_ENV': str(root / 'env'),
                                         'CARGO_TARGET_DIR': '', 'CRAFT_CACHE_RESTORE_DIGEST': 'true'})
                subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=root, env=env, check=True)
                checkouts[case] = (root / 'env').read_text().strip()
        self.assertEqual(checkouts['tracked-7'], empty)
        self.assertEqual(checkouts['tracked-8'], empty)
        if 'linked' in checkouts:
            self.assertEqual(checkouts['linked'], empty)
        self.assertNotEqual(checkouts['restored'], empty)
        self.assertNotEqual(checkouts['edited'], empty)
        if 'hard-linked' in checkouts:
            self.assertNotEqual(checkouts['hard-linked'], empty)

    def test_dependency_caches_keep_the_existing_cached_path_list(self):
        for cache in (PLAIN, ALIGNED):
            self.assertNotIn('cache-directories', cache['with'])

    def test_third_party_actions_are_pinned_to_a_commit(self):
        for s in STEPS:
            if 'uses' in s:
                with self.subTest(uses=s['uses']):
                    if not OWN_ACTION.match(s['uses']):
                        self.assertRegex(s['uses'], PINNED)

    def test_every_cache_step_runs_the_same_pinned_action(self):
        self.assertEqual([s['uses'] for s in CACHES],
                         ['Swatinem/rust-cache@d1527c8f67ef9af357290475d4af4b0fab8f12e0'] * 6)

    def test_every_rust_cache_pin_is_the_actions(self):
        # StepSecurity's v2.9.1 (851174d9) prunes Cargo's new build-dir layout, its v2.9.2
        # (8871c8ba) matches no cache path on Windows (#249); v2.9.3 has both fixes.
        pinned = CACHES[0]['uses']
        files = sorted((ROOT / '.github/workflows').glob('*.yml')) + sorted((ROOT / 'actions').glob('*/action.yml'))
        uses = [(path.relative_to(ROOT), line.strip()) for path in files
                for line in path.read_text().splitlines() if re.search(r'uses: [^ ]*/rust-cache@', line)
                and 'craft-common-actions/actions/rust-cache@' not in line]
        self.assertTrue(uses)
        for path, line in uses:
            with self.subTest(path=str(path), line=line):
                self.assertIn(f'uses: {pinned} # v2.9.3', line)

    def test_restore_only_unless_the_caller_saves(self):
        # rust-cache trims this input and reads what is left as "true" when empty, so the action
        # must pass one canonical word rather than whatever the caller sent.
        self.assertEqual(INPUTS['save-if']['default'], 'false')
        for s in (PLAIN, ALIGNED):
            self.assertEqual(s['with']['save-if'], '${{ ' + APPROVED + " && steps.save.outputs.save || 'false' }}")
        for s in (NEWEST, NEWEST_ALIGNED):
            self.assertEqual(s['with']['save-if'], 'false')
        for s in (RUN_ENTRY, RUN_ENTRY_RUNNER):
            self.assertEqual(s['with']['save-if'], '${{ ' + APPROVED + " && 'true' || 'false' }}")
            self.assertIn("steps.save.outputs.save == 'true'", s['if'])
        policy = step('Cache save policy')
        self.assertEqual(policy['env'], {'SAVE': '${{ inputs.save-if }}', 'SAVE_MODE': '${{ inputs.save-mode }}'})
        self.assertEqual(policy['shell'], 'bash')
        self.assertNotIn('${{', policy['run'])

    def test_the_key_names_one_job_and_the_gate_cache_version(self):
        self.assertEqual(INPUTS['job']['default'], '')
        self.assertEqual(INPUTS['cache-version']['default'], 'v2')
        for s in CACHES:
            self.assertEqual(s['with']['prefix-key'], '${{ inputs.cache-version }}-rust')
        for s in (PLAIN, ALIGNED):
            self.assertEqual(s['with']['shared-key'], '${{ steps.entry.outputs.key }}')
        entry = step('Cache entry')
        self.assertEqual(entry['env'], {'PROFILE': '${{ steps.cache-profile.outputs.key }}',
                                        'JOB': '${{ inputs.job || github.job }}',
                                        'CRATES': '${{ inputs.cache-workspace-crates }}'})
        self.assertNotIn('${{', entry['run'])

    def test_a_failed_job_saves_nothing_by_default(self):
        self.assertEqual(INPUTS['cache-on-failure']['default'], 'false')
        for s in (PLAIN, ALIGNED, RUN_ENTRY, RUN_ENTRY_RUNNER):
            self.assertEqual(s['with']['cache-on-failure'], '${{ inputs.cache-on-failure }}')

    def test_the_aligned_cache_steps_differ_only_in_cargo_home(self):
        shared = "steps.shared.outputs.cargo-home"
        pairs = ((PLAIN, ALIGNED, "steps.cargo-home.outputs.mode == ''", "steps.cargo-home.outputs.mode != ''",
                  '${{ steps.cargo-home.outputs.cargo-home }}'),
                 # The rolling entry's steps also take the cargo home from the shared cache paths.
                 (NEWEST, NEWEST_ALIGNED, f"steps.cargo-home.outputs.mode == '' && {shared} == ''",
                  f"(steps.cargo-home.outputs.mode != '' || {shared} != '')",
                  '${{ steps.shared.outputs.cargo-home || steps.cargo-home.outputs.cargo-home }}'),
                 (RUN_ENTRY, RUN_ENTRY_RUNNER, f"steps.cargo-home.outputs.mode != 'runner' && {shared} == ''",
                  f"(steps.cargo-home.outputs.mode == 'runner' || {shared} != '')",
                  '${{ steps.shared.outputs.cargo-home || steps.cargo-home.outputs.cargo-home }}'))
        for plain, aligned, plain_mode, aligned_mode, cargo_home in pairs:
            with self.subTest(step=plain['name']):
                self.assertIn(plain_mode, plain['if'])
                self.assertIn(aligned_mode, aligned['if'])
                self.assertEqual(plain['if'].replace(plain_mode, ''), aligned['if'].replace(aligned_mode, ''))
                self.assertEqual(plain['with'], aligned['with'])
                self.assertEqual(plain.get('env'), None)
                self.assertEqual(aligned['env'], {'CARGO_HOME': cargo_home})

    def test_save_mode_is_post_or_approved(self):
        # tests/test_gate.py evaluates the save-if expressions for both modes.
        self.assertEqual(INPUTS['save-mode']['default'], 'post')
        policy = step('Cache save policy')['run']
        self.assertIn('post|approved) ;;', policy)

    def test_workspace_crates_switch_from_the_fixed_entry_to_the_rolling_one(self):
        self.assertEqual(INPUTS['cache-workspace-crates']['default'], 'false')
        self.assertEqual(INPUTS['restore']['default'], 'true')
        for s in (PLAIN, ALIGNED):
            self.assertIn("inputs.cache-workspace-crates != 'true'", s['if'])
        for s in (NEWEST, NEWEST_ALIGNED):
            self.assertIn("inputs.cache-workspace-crates == 'true' && inputs.restore != 'false'", s['if'])
            self.assertEqual(s['with']['shared-key'], '${{ steps.entry.outputs.crates }}')
            # Without the environment and lockfile hashes, rust-cache's key is the restore prefix.
            self.assertEqual(s['with']['add-rust-environment-hash-key'], 'false')
        self.assertIn("inputs.cache-workspace-crates == 'true'", RUN_ENTRY['if'])
        self.assertEqual(RUN_ENTRY['with']['shared-key'], '${{ steps.run-entry.outputs.key }}')
        # The run's key is named after the restored entry, so the restore has to come first.
        names = [s.get('name') for s in STEPS]
        self.assertLess(names.index(NEWEST_ALIGNED['name']), names.index('Run entry'))
        self.assertLess(names.index('Run entry'), names.index(RUN_ENTRY['name']))
        self.assertEqual(step('Run entry')['if']
                         + " && steps.cargo-home.outputs.mode != 'runner' && steps.shared.outputs.cargo-home == ''",
                         RUN_ENTRY['if'])
        self.assertEqual(RUN_ENTRY['with']['cache-workspace-crates'], 'true')
        # The same paths, so the saved entries match the restore's cache version.
        for s in (NEWEST, NEWEST_ALIGNED, RUN_ENTRY, RUN_ENTRY_RUNNER):
            self.assertEqual(s['with']['cache-directories'], '.ci-cache-meta')
            self.assertNotIn('cache-bin', s['with'])
            self.assertNotIn('cache-targets', s['with'])


class CacheEntryTests(unittest.TestCase):
    STEP = step('Cache entry')

    def run_step(self, profile, job, **extra):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'Cargo.toml').write_text('[profile.dev]\nopt-level = 1\n')
            output = Path(directory, 'output')
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                cwd=directory, capture_output=True, text=True,
                env=environment(directory, {'PROFILE': profile, 'JOB': job, 'GITHUB_OUTPUT': str(output), **extra}))
            written = output.read_text() if output.exists() else ''
            return result.returncode, written, result.stdout + result.stderr

    def test_names_the_profile_and_the_entry_job(self):
        self.assertEqual(self.run_step('a' * 64, 'gate'), (0, f"key={'a' * 64}-gate\n", ''))

    def test_workspace_crates_name_the_rolling_entry_and_its_runner_prefix(self):
        status, written, _ = self.run_step('p', 'gate', CRATES='true', RUNNER_OS='Linux', RUNNER_ARCH='X64')
        self.assertEqual((status, written), (0, 'key=p-gate\ncrates=p-gate-crates\ncrates-os=p-gate-crates-Linux-x64\n'))
        status, written, _ = self.run_step('p', 'gate', CRATES='true', RUNNER_OS='Windows', RUNNER_ARCH='X64')
        self.assertIn('crates-os=p-gate-crates-Windows_NT-x64\n', written)
        status, _, out = self.run_step('p', 'gate', CRATES='true', RUNNER_OS='Plan9', RUNNER_ARCH='X64')
        self.assertEqual(status, 1)
        self.assertIn('::error::', out)

    def test_refuses_an_empty_half(self):
        # A silent miss would cost every run; an empty job id must fail the job instead.
        for profile, job in (('a' * 64, ''), ('', 'gate'), ('', '')):
            with self.subTest(profile=profile, job=job):
                status, written, out = self.run_step(profile, job)
                self.assertEqual(status, 1)
                self.assertEqual(written, '')
                self.assertIn('::error::', out)


class RunEntryTests(unittest.TestCase):
    """The run's own entry is named after the restored one, so a second child of it is refused."""
    STEP = step('Run entry')

    def run_step(self, meta, restore='true'):
        with tempfile.TemporaryDirectory() as directory:
            for name, text in meta.items():
                Path(directory, '.ci-cache-meta').mkdir(exist_ok=True)
                Path(directory, '.ci-cache-meta', name).write_text(text)
            output = Path(directory, 'output')
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-c', self.STEP['run']], cwd=directory, capture_output=True, text=True,
                env={**os.environ, 'PREFIX': 'p-gate-crates-Linux-x64', 'RESTORE': restore, 'RUN_ID': '900',
                     'RUN': '900-2', 'GITHUB_OUTPUT': str(output)})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            record = step('Record the restored cache entry')
            subprocess.run(['bash', '-euo', 'pipefail', '-c', record['run']], cwd=directory, check=True,
                           env={**os.environ, 'SAVE': 'true', 'RUN_ID': '900', 'RUN': '900-2',
                                'GITHUB_ENV': str(Path(directory, 'env'))})
            return output.read_text(), Path(directory, '.ci-cache-meta', 'entry').read_text()

    def test_a_child_is_named_after_the_run_that_saved_its_parent(self):
        self.assertEqual(self.run_step({'commit': 'abc\n', 'entry': '812\n'}), ('key=p-gate-crates-Linux-x64-812-0\n', '900\n'))

    def test_nothing_restored_names_one_shared_first_entry(self):
        self.assertEqual(self.run_step({})[0], 'key=p-gate-crates-Linux-x64-0-0\n')

    def test_a_cold_build_and_an_entry_without_the_record_save_their_own(self):
        self.assertEqual(self.run_step({}, restore='false')[0], 'key=p-gate-crates-Linux-x64-900-2\n')
        self.assertEqual(self.run_step({'commit': 'abc\n'})[0], 'key=p-gate-crates-Linux-x64-900-2\n')
        self.assertEqual(self.run_step({'commit': 'abc\n', 'entry': 'x'})[0], 'key=p-gate-crates-Linux-x64-900-2\n')

    def test_a_child_key_never_equals_a_run_s_own_and_old_prunes_still_match(self):
        # Attempts start at 1. The `<digits>-<digits>-` shape is what callers' prune jobs parse.
        child = self.run_step({'commit': 'abc', 'entry': '812'})[0].split('=', 1)[1].strip()
        self.assertRegex(child + '-Linux-x64-d843ffbc-3e8a8849', r'-crates-[A-Za-z_]+-[a-z0-9]+-[0-9]+-0-')


class RestoredRecordTests(unittest.TestCase):
    """A restore-only leg exports the restored identity and leaves the checkout's metadata alone."""
    STEP = step('Record the restored cache entry')

    def run_step(self, save, meta):
        with tempfile.TemporaryDirectory() as directory:
            meta_dir = Path(directory, '.ci-cache-meta')
            for name, text in meta.items():
                meta_dir.mkdir(exist_ok=True)
                Path(meta_dir, name).write_text(text)
            subprocess.run(['bash', '-euo', 'pipefail', '-c', self.STEP['run']], cwd=directory, check=True,
                           env={**os.environ, 'SAVE': save, 'RUN_ID': '900', 'RUN': '900-2',
                                'GITHUB_ENV': str(Path(directory, 'env'))})
            files = sorted(p.name for p in meta_dir.glob('*')) if meta_dir.exists() else None
            contents = {p.name: p.read_text() for p in meta_dir.glob('*')} if meta_dir.exists() else None
            return Path(directory, 'env').read_text(), files, contents

    def test_a_restore_only_leg_on_a_cold_cache_creates_no_metadata(self):
        self.assertEqual(self.run_step('false', {})[:2], ('CRAFT_CACHE_RESTORED_ENTRY=\n', None))

    def test_a_restore_only_leg_exports_the_restored_identity_unchanged(self):
        env, files, contents = self.run_step('false', {'entry': '812\n', 'identity': '812-1\n'})
        self.assertEqual(env, 'CRAFT_CACHE_RESTORED_ENTRY=812-1\n')
        self.assertEqual(contents, {'entry': '812\n', 'identity': '812-1\n'})

    def test_a_saving_leg_records_this_run(self):
        self.assertEqual(self.run_step('true', {})[2], {'entry': '900\n', 'identity': '900-2\n'})


class UnitRecordTests(unittest.TestCase):
    STEP = step('Unit record')

    def test_only_a_saving_leg_records(self):
        self.assertEqual(self.STEP['if'], "steps.save.outputs.save == 'true'")
        self.assertEqual(STEPS[-1], self.STEP)

    def test_the_record_and_the_start_time_land_where_the_trim_reads_them(self):
        with tempfile.TemporaryDirectory() as directory:
            env = environment(directory, {'RUNNER_TEMP': directory, 'GITHUB_ENV': str(Path(directory, 'env'))})
            before = int(time.time())
            subprocess.run(['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                           cwd=directory, env=env, check=True)
            record = Path(directory, 'env').read_text().strip().removeprefix('CRAFT_CACHE_UNITS=')
            self.assertEqual(Path(record).parent, Path(directory))
            # actions/cache-trim reads `<record stem>.start`.
            start = int(Path(record).with_suffix('.start').read_text())
            self.assertTrue(before <= start <= time.time())

    def test_the_variable_name_is_outside_the_hashed_prefixes(self):
        # rust-cache hashes every CARGO*, CC*, CFLAGS*, CXX*, CMAKE* and RUST* variable. Only saving
        # legs set this one, so a hashed name would split main's key from every pull request's. (The
        # step runs after both restores, so it cannot change this job's key; it guards the name for
        # a later step that calls rust-cache.)
        name = re.search(r'echo "([A-Z_]+)=', self.STEP['run']).group(1)
        self.assertEqual(name, 'CRAFT_CACHE_UNITS')
        self.assertEqual(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV + [f'{name}=/home/runner/work/_temp/x.jsonl']),
                         HOSTED_GATE)


class TargetDirectoryTests(unittest.TestCase):
    STEP = step('Cache target directory')

    def resolve(self, target):
        with tempfile.TemporaryDirectory() as temporary:
            directory = os.path.realpath(temporary)
            checkout = Path(directory, 'a', 'app', 'app')
            checkout.mkdir(parents=True)
            output = Path(directory, 'output')
            env = environment(directory, {'GITHUB_OUTPUT': str(output)})
            env.pop('CARGO_TARGET_DIR', None)  # the machine running the tests may set one
            if target is not None:
                env['CARGO_TARGET_DIR'] = target.replace('$ROOT', directory)
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                cwd=checkout, capture_output=True, text=True, env=env)
            return result.returncode, output.read_text() if output.exists() else ''

    def test_unset_is_rust_caches_default(self):
        self.assertEqual(self.resolve(None), (0, 'workspaces=. -> target\n'))
        self.assertEqual(self.resolve(''), (0, 'workspaces=. -> target\n'))

    def test_a_target_outside_the_checkout_is_reached_relatively(self):
        # The photocraft Windows layout: checkout D:\a\app\app, target D:\t.
        self.assertEqual(self.resolve('$ROOT/t'), (0, 'workspaces=. -> ../../../t\n'))

    def test_a_relative_target_stays_relative(self):
        self.assertEqual(self.resolve('build/out'), (0, 'workspaces=. -> build/out\n'))

    def test_every_cache_step_uses_it(self):
        for s in (PLAIN, ALIGNED):
            self.assertEqual(s['with']['workspaces'], '${{ steps.target.outputs.workspaces }}')
        # The rolling entry reaches the same target through the shared cache paths when they apply.
        for s in (NEWEST, NEWEST_ALIGNED, RUN_ENTRY, RUN_ENTRY_RUNNER):
            self.assertEqual(s['with']['workspaces'],
                             '${{ steps.shared.outputs.workspaces || steps.target.outputs.workspaces }}')


class SavePolicyTests(unittest.TestCase):
    """The action hands rust-cache one canonical word: rust-cache trims its input and reads what is
    left as `true` when empty, so anything it does not recognize must arrive as `false`."""
    STEP = step('Cache save policy')

    def run_step(self, directory, save, mode='post'):
        output = Path(directory, 'output')
        if output.exists():
            output.unlink()
        extra = {'GITHUB_OUTPUT': str(output), 'SAVE_MODE': mode,
                 'GITHUB_ENV': str(Path(directory, 'env')), 'CRAFT_CACHE_SAVE_APPROVED': 'true'}
        env = environment(directory, extra)
        if save is not None:
            env['SAVE'] = save
        else:
            env.pop('SAVE', None)
        result = subprocess.run(
            ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
            cwd=directory, capture_output=True, text=True, env=env)
        return result.returncode, output.read_text() if output.exists() else '', result.stdout + result.stderr

    def resolve(self, save):
        with tempfile.TemporaryDirectory() as directory:
            return self.run_step(directory, save)

    def test_a_blank_or_whitespace_only_input_never_saves(self):
        # rust-cache turns a trimmed-to-empty input into `true`: a caller passing a blank variable
        # to mean "no decision" would otherwise save, so every blank shape must say false.
        for save in ('', ' ', '\t', '\n', '\r\n', ' \t\r\n '):
            with self.subTest(save=save):
                self.assertEqual(self.resolve(save), (0, 'save=false\n', ''))

    def test_an_unset_input_never_saves(self):
        self.assertEqual(self.resolve(None), (0, 'save=false\n', ''))

    def test_approved_mode_clears_inherited_save_approval(self):
        for mode in ('approved', 'post'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(self.run_step(directory, 'true', mode), (0, 'save=true\n', ''))
                env = Path(directory, 'env')
                self.assertEqual(env.read_text() if env.exists() else '',
                                 'CRAFT_CACHE_SAVE_APPROVED=\n' if mode == 'approved' else '')

    def test_an_empty_save_mode_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            status, written, output = self.run_step(directory, 'true', '')
            self.assertEqual((status, written), (1, ''))
            self.assertIn('::error::save-mode must be post or approved', output)

    def test_true_and_false_remain_decisions(self):
        for save in ('true', 'TRUE', 'True', ' true ', '\ttrue\r\n'):
            with self.subTest(save=save):
                self.assertEqual(self.resolve(save), (0, 'save=true\n', ''))
        # A newline is whitespace to rust-cache's trim as well, so `false` there means false.
        for save in ('false', 'FALSE', 'False', ' false ', '\tfalse\r\n', 'false\n'):
            with self.subTest(save=save):
                self.assertEqual(self.resolve(save), (0, 'save=false\n', ''))

    def test_anything_else_fails_closed(self):
        # Actions evaluates `${{ ... }}` before this action sees an input, so the text of an
        # expression is not a decision and must not become one. Nor is any other spelling. The two
        # Unicode wrappers differ in kind and are both refused: rust-cache's trim leaves U+0085
        # (NEL) in place, so it refuses that value too, while U+00A0 (NBSP) and U+3000 are
        # whitespace to its trim, so refusing them is this wrapper's deliberately narrower choice.
        for save in ("github.event_name != 'pull_request'", 'yes', '1', 'on', 'off', 'TRUE!',
                     '\u0085true\u0085', '\u00a0true\u00a0', '\u3000true'):
            with self.subTest(save=save):
                status, written, output = self.resolve(save)
                self.assertEqual((status, written), (0, 'save=false\n'))
                self.assertIn('::warning::', output)

    def test_the_unrecognized_value_is_never_echoed(self):
        # A configuration value can be a misdirected secret; the warning names the policy, not the
        # value, so nothing a caller passes as save-if reaches the log.
        sentinel = 'SYNTHETIC-SENTINEL-c0ffee-not-a-real-secret'
        status, written, output = self.resolve(sentinel)
        self.assertEqual((status, written), (0, 'save=false\n'))
        self.assertIn('::warning::', output)
        self.assertNotIn(sentinel, output)

    def test_a_newline_cannot_add_a_second_output_record(self):
        # rust-cache saves when its trimmed, lowercased input is exactly `true`, so a second
        # GITHUB_OUTPUT record could override the decision. The output is one canonical line.
        for save in ('false\nsave=true', 'true\nsave=false', '\nsave=true', ' save=true\n'):
            with self.subTest(save=save):
                status, written, _ = self.resolve(save)
                self.assertEqual((status, written), (0, 'save=false\n'))
                self.assertEqual(written.count('\n'), 1)
                self.assertNotIn('save=true', written)

    def test_the_input_is_never_run_as_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            save = '$(touch OWNED); `touch OWNED2`'
            self.assertEqual(self.run_step(directory, save)[:2], (0, 'save=false\n'))
            self.assertFalse(Path(directory, 'OWNED').exists())
            self.assertFalse(Path(directory, 'OWNED2').exists())


class ProfileKeyTests(unittest.TestCase):
    """Root workspace profiles are not among rust-cache's member manifests: hash only those."""

    def key(self, manifest):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'Cargo.toml').write_text(manifest)
            output = Path(directory, 'output')
            subprocess.run(['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c',
                            step('Cache profile key')['run']], cwd=directory, check=True,
                           capture_output=True,
                           env=environment(directory, {'GITHUB_OUTPUT': str(output)}))
            return output.read_text()

    def test_dependency_revision_does_not_discard_fallback(self):
        profile = '[profile.dev]\nopt-level = 1\n'
        self.assertEqual(self.key('[workspace.dependencies]\na = "1"\n' + profile),
                         self.key('[workspace.dependencies]\na = "2"\n' + profile))

    def test_profile_changes_invalidate(self):
        self.assertNotEqual(self.key('[profile.dev]\nopt-level = 1'),
                            self.key('[profile.dev]\nopt-level = 2'))
        self.assertNotEqual(self.key('[profile.dev.package.foo]\nopt-level = 1'),
                            self.key('[profile.dev.package.foo]\nopt-level = 2'))

    def test_wasm_only_profiles_do_not_invalidate(self):
        native = '[profile.dev]\nopt-level = 1\n'
        for name in ('web', 'web-release', 'wasm-release'):
            with self.subTest(name=name):
                self.assertEqual(
                    self.key(native + f'[profile.{name}]\nlto = "thin"\n[profile.{name}.package.foo]\nopt-level = 1\n'),
                    self.key(native + f'[profile.{name}]\nlto = "fat"\n'))
                self.assertEqual(self.key(native + f'[profile.{name}]\nlto = "fat"\n'), self.key(native))

    def test_native_profiles_with_similar_names_invalidate(self):
        self.assertNotEqual(self.key('[profile.webkit]\nopt-level = 1'), self.key('[profile.webkit]\nopt-level = 2'))
        self.assertNotEqual(self.key('[profile.dist]\nlto = "thin"'), self.key('[profile.dist]\nlto = "fat"'))

    def test_order_and_comments_do_not_invalidate(self):
        self.assertEqual(self.key('[profile.dev]\ndebug = false\nopt-level = 1'),
                         self.key('# comment\n[profile.dev]\nopt-level = 1\ndebug = false'))

    def test_no_profiles_is_supported(self):
        self.assertRegex(self.key('[workspace]\nmembers = []'), r'^key=[a-f0-9]{64}\n$')

    def test_the_key_is_not_the_manifests_hash(self):
        # A hand-copied key hashed the whole manifest (GitHub's hashFiles), so a dependency edit
        # changed the key too: that is the drift this action removes.
        manifest = '# comment\n[workspace.dependencies]\na = "1"\n[profile.dev]\nopt-level = 1\n'
        profiles_only = self.key(manifest).removeprefix('key=').strip()
        whole_file = hashlib.sha256(hashlib.sha256(manifest.encode()).digest()).hexdigest()
        self.assertNotEqual(profiles_only, whole_file)


# rust-cache's key, as src/config.ts at d1527c8 (v2.9.3; that file is StepSecurity's 8871c8b's apart
# from one log level) builds it: prefix, the shared-key fragment, the OS and architecture, then the
# environment and the lockfile hashes.
OS_ARCH = 'Linux-x64'
RUST = '1.99.1 x86_64-unknown-linux-gnu 58cf8f9c35b355199727627d07ae34a4e2846d67'
HOSTED_ENV = ['CARGO_INCREMENTAL=0', 'CARGO_NET_RETRY=10', 'CARGO_TERM_COLOR=always', 'RUST_BACKTRACE=1']
# Recorded in run 43259488164 at head ebdf906eb561a6d129fbe686fdbc260828ae8f26, jobs "gate / gate
# (ubuntu-24.04)" and "test (without heif)": the two legs that must share one entry. Their lock hash
# agreed; the profile fragment and the environment hash did not. Changing any part of this layout
# orphans every caller's dependency cache, so these literals are the regression vector.
HOSTED_GATE = 'v1-rust-133a530327fd50970e187efbd0c6976d175319b8511aed506db5f52db749b9b0-gate-Linux-x64-95e50156-d7643e46'
HOSTED_WITHOUT_HEIF = ('v1-rust-7dbd81dc4c6a93e1ed78c223cb5c03727fada07a1106dd0a8cab53e7e29bfe76'
                       '-gate-Linux-x64-79b1c3ad-d7643e46')
GATE_PROFILE = '133a530327fd50970e187efbd0c6976d175319b8511aed506db5f52db749b9b0'
FILE_HASH = '7dbd81dc4c6a93e1ed78c223cb5c03727fada07a1106dd0a8cab53e7e29bfe76'


def cache_key(profile, job, variables, lock='d7643e46', prefix='v1-rust', os_arch=OS_ARCH):
    """The key these inputs produce, following src/config.ts rather than guessing."""
    hasher = hashlib.sha1()
    hasher.update(RUST.encode())
    for variable in sorted(variables):
        name, _, value = variable.partition('=')
        if value and name.startswith(('CARGO', 'CC', 'CFLAGS', 'CXX', 'CMAKE', 'RUST')):
            hasher.update(variable.encode())
    return f"{prefix}-{profile}-{job}-{os_arch}-{hasher.hexdigest()[:8]}-{lock}"


class KeyLayoutTests(unittest.TestCase):
    def test_the_layout_reproduces_both_hosted_legs(self):
        self.assertEqual(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV), HOSTED_GATE)
        self.assertEqual(cache_key(FILE_HASH, 'gate', HOSTED_ENV + ['CARGO_HOME=/home/runner/.cargo']),
                         HOSTED_WITHOUT_HEIF)

    def test_the_gate_version_and_job_select_the_gate_entry(self):
        # `job: gate` is how an app job restores the gate leg's entry: rust-cache appends the job id
        # to `key`, and naming it in the shared key builds the same string.
        self.assertNotEqual(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV),
                            cache_key(GATE_PROFILE, 'test-without-heif', HOSTED_ENV))
        self.assertNotEqual(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV),
                            cache_key(GATE_PROFILE, 'gate', HOSTED_ENV, prefix='v1-web-rust'))

    def test_every_run_entry_starts_with_the_restore_key(self):
        # rust-cache's restore key for the newest entry (no environment or lockfile hash) must be a
        # prefix of each run's saved key, or the restore finds nothing; and the prefix must not
        # reach another OS's entries or the fixed-key entry.
        restore = f'v2-rust-{GATE_PROFILE}-gate-crates-{OS_ARCH}'
        saved = cache_key(GATE_PROFILE, f'gate-crates-{OS_ARCH}-44460709974-1', HOSTED_ENV, prefix='v2-rust')
        self.assertTrue(saved.startswith(restore + '-'), saved)
        windows = cache_key(GATE_PROFILE, 'gate-crates-Windows_NT-x64-44460709974-1', HOSTED_ENV,
                            prefix='v2-rust', os_arch='Windows_NT-x64')
        self.assertFalse(windows.startswith(restore))
        self.assertFalse(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV, prefix='v2-rust').startswith(restore))

    def test_an_exported_cargo_home_splits_the_key(self):
        self.assertNotEqual(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV + ['CARGO_HOME=/home/runner/.cargo']),
                            cache_key(GATE_PROFILE, 'gate', HOSTED_ENV))
        # An empty value is falsy to rust-cache, which is what `align-environment` relies on.
        self.assertEqual(cache_key(GATE_PROFILE, 'gate', HOSTED_ENV + ['CARGO_HOME=']),
                         cache_key(GATE_PROFILE, 'gate', HOSTED_ENV))


class AlignEnvironmentTests(unittest.TestCase):
    STEP = step('Align the cache environment')

    def run_step(self, cargo_home, home='/home/runner', align='true', runner_cargo_home=None):
        """The exit status and log; the step's outputs land in self.outputs."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, 'output')
            variables = {'HOME': home, 'ALIGN': align, 'RUNNER_TEMP': '/home/runner/_work/_temp',
                         'GITHUB_OUTPUT': str(output)}
            for name, value in (('CARGO_HOME', cargo_home), ('CRAFT_RUNNER_CARGO_HOME', runner_cargo_home)):
                if value is not None:
                    variables[name] = value
            env = environment(directory, variables)
            for name, value in (('CARGO_HOME', cargo_home), ('CRAFT_RUNNER_CARGO_HOME', runner_cargo_home)):
                if value is None:
                    env.pop(name, None)
            result = subprocess.run(
                ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                cwd=directory, capture_output=True, text=True, env=env)
            lines = output.read_text().splitlines() if output.exists() else []
            self.outputs = dict(line.split('=', 1) for line in lines)
            return result.returncode, result.stdout + result.stderr

    def test_accepts_the_default_and_an_unset_cargo_home(self):
        self.assertEqual(self.run_step(None), (0, ''))
        self.assertEqual(self.run_step('/home/runner/.cargo'), (0, ''))
        self.assertEqual(self.run_step('/home/runner/.cargo/'), (0, ''))

    def test_refuses_another_cargo_home(self):
        # Restoring from, and saving to, another registry directory would be a cache that never hits.
        status, out = self.run_step('/usr/local/cargo')
        self.assertEqual(status, 1)
        self.assertIn('::error::', out)
        self.assertIn('/usr/local/cargo', out)

    def test_accepts_the_windows_spelling_of_the_same_cargo_home(self):
        # A Windows runner's native CARGO_HOME and git-bash's $HOME/.cargo are one directory; the
        # drive letter's case is not significant there either. Both used to exit 1.
        for spelling in ('C:\\Users\\runneradmin\\.cargo', 'c:\\Users\\runneradmin\\.cargo',
                         'C:/Users/runneradmin/.cargo', 'C:\\Users\\runneradmin\\.cargo\\'):
            with self.subTest(cargo_home=spelling):
                self.assertEqual(self.run_step(spelling, home='/c/Users/runneradmin'), (0, ''))

    def test_still_refuses_a_different_windows_cargo_home(self):
        for spelling in ('D:\\cargo', 'C:\\Users\\someone-else\\.cargo'):
            with self.subTest(cargo_home=spelling):
                status, out = self.run_step(spelling, home='/c/Users/runneradmin')
                self.assertEqual(status, 1)
                self.assertIn('::error::', out)

    def test_accepts_two_spellings_of_one_existing_directory(self):
        # When both paths exist the comparison is physical, so a symlinked cargo home that resolves
        # to the same directory is accepted rather than refused on spelling.
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory, '.cargo')
            real.mkdir()
            Path(directory, 'link').symlink_to(real)
            self.assertEqual(self.run_step(str(Path(directory, 'link')), home=directory), (0, ''))

    def test_the_runner_s_own_cargo_home_never_reaches_rust_cache(self):
        # A cluster runner's CARGO_HOME is a crate cache other jobs share; rust-cache would restore
        # into it and prune it at save. With or without align-environment, rust-cache gets a
        # job-private directory instead.
        for align in ('true', 'false'):
            with self.subTest(align=align):
                status, _ = self.run_step('/cache/cargo', align=align, runner_cargo_home='/cache/cargo/')
                self.assertEqual(status, 0)
                self.assertEqual(self.outputs, {'mode': 'runner',
                                                'cargo-home': '/home/runner/_work/_temp/rust-cache-cargo-home'})

    def test_a_job_s_own_cargo_home_is_still_refused_on_such_a_runner(self):
        status, out = self.run_step('/work/cargo', runner_cargo_home='/cache/cargo')
        self.assertEqual(status, 1)
        self.assertIn('::error::', out)
        # Without align-environment it is the job's own cache, as on any runner.
        self.assertEqual(self.run_step('/work/cargo', align='false', runner_cargo_home='/cache/cargo'), (0, ''))
        self.assertEqual(self.outputs, {})

    def test_runs_when_asked_or_off_github_hosted_runners(self):
        self.assertEqual(self.STEP['if'], "inputs.align-environment == 'true' || runner.environment != 'github-hosted'")
        self.assertEqual(INPUTS['align-environment']['default'], 'false')
        self.assertEqual(self.run_step(None), (0, ''))
        self.assertEqual(self.outputs, {'mode': 'aligned', 'cargo-home': ''})


class SharedCachePathsTests(unittest.TestCase):
    """The rolling entry a cluster leg saves is the one a GitHub-hosted leg restores: GitHub matches
    an entry only by the same path list, and Cargo keeps a dependency fresh only when its source
    path (under CARGO_HOME) is spelled the same."""
    STEP = step('Shared cache paths')
    # The step counts the levels of the resolved checkout path, and macOS links /home to a deeper folder.
    HOME = '/home' if Path('/home').resolve() == Path('/home') else '/no-such-home'

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        tools = self.root / 'tools'
        tools.mkdir()
        gnu_tools.add_missing(tools, 'flock', 'realpath')
        self.path = f"{tools}{os.pathsep}{os.environ['PATH']}"
        self.repository = f'craft-tests/{self.root.name}'
        self.shared = Path('/tmp/craft-rust-cache', self.repository)
        self.addCleanup(shutil.rmtree, self.shared, True)

    def run_step(self, checkout, home, mode='', runner_home='', cargo_home=None, workspaces='. -> target',
                 workspace='/home/runner/work/app/app'):
        """The exit status and log; the outputs land in self.outputs, GITHUB_ENV lines in self.exported."""
        checkout = self.root / checkout
        checkout.mkdir(parents=True, exist_ok=True)
        output, exported = self.root / 'output', self.root / 'env'
        for path in (output, exported):
            path.write_text('')
        env = {**os.environ, 'PATH': self.path, 'HOME': str(home), 'MODE': mode, 'RUNNER_HOME': runner_home,
               'WORKSPACES': workspaces, 'GITHUB_REPOSITORY': self.repository,
               'GITHUB_WORKSPACE': workspace.replace('/home', self.HOME, 1),
               'GITHUB_OUTPUT': str(output), 'GITHUB_ENV': str(exported)}
        env.pop('CARGO_HOME', None)
        if cargo_home is not None:
            env['CARGO_HOME'] = str(cargo_home)
        result = subprocess.run(['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                                cwd=checkout, capture_output=True, text=True, env=env)
        self.outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
        self.exported = exported.read_text().splitlines()
        return result.returncode, result.stdout + result.stderr

    def hosted(self, checkout='work/app/app'):
        home = self.root / 'hosted-home'
        (home / '.cargo').mkdir(parents=True, exist_ok=True)
        return self.run_step(checkout, home), home

    def cluster(self, checkout='_work/app/app'):
        home, cache = self.root / 'cluster-home', self.root / 'cache/cargo'
        home.mkdir(exist_ok=True)
        cache.mkdir(parents=True, exist_ok=True)
        private = self.root / '_work/_temp/rust-cache-cargo-home'
        return self.run_step(checkout, home, mode='runner', runner_home=str(private), cargo_home=cache), home, cache

    def test_runs_for_the_rolling_entry_on_linux(self):
        self.assertEqual(self.STEP['if'], "inputs.cache-workspace-crates == 'true' && runner.os == 'Linux'")
        names = [s.get('name') for s in STEPS]
        self.assertLess(names.index('Align the cache environment'), names.index(self.STEP['name']))
        self.assertLess(names.index(self.STEP['name']), names.index(NEWEST['name']))

    def test_a_cluster_leg_and_a_hosted_leg_name_the_same_paths(self):
        (status, _), _ = self.hosted()
        self.assertEqual(status, 0)
        hosted = self.outputs
        shutil.rmtree(self.shared)  # another machine
        (status, _), _, _ = self.cluster()
        self.assertEqual(status, 0)
        self.assertEqual(self.outputs, hosted)
        self.assertEqual(hosted, {'cargo-home': f'{self.shared}/cargo-home', 'workspaces': f'{self.shared}/ws -> target'})

    def test_the_links_reach_the_checkout_and_the_cargo_home_rust_cache_would_use(self):
        (_, _), home = self.hosted()
        self.assertEqual((self.shared / 'ws').resolve(), (self.root / 'work/app/app').resolve())
        self.assertEqual((self.shared / 'cargo-home').resolve(), (home / '.cargo').resolve())
        shutil.rmtree(self.shared)
        # On a runner-provided cargo home rust-cache still gets the job-private directory.
        self.cluster()
        self.assertEqual((self.shared / 'cargo-home').resolve(), (self.root / '_work/_temp/rust-cache-cargo-home').resolve())

    def test_both_kinds_build_with_one_cargo_home_spelling(self):
        # Cargo fingerprints a dependency by its source path under CARGO_HOME, so a dependency built
        # on the cluster stays fresh on a hosted runner only when CARGO_HOME is spelled the same.
        (status, _), home = self.hosted()
        self.assertEqual((status, self.exported), (0, [f'CARGO_HOME={self.shared}/cargo']))
        self.assertEqual((self.shared / 'cargo').resolve(), (home / '.cargo').resolve())
        shutil.rmtree(self.shared)  # another machine
        (status, _), _, cache = self.cluster()
        self.assertEqual((status, self.exported), (0, [f'CARGO_HOME={self.shared}/cargo']))
        self.assertEqual((self.shared / 'cargo').resolve(), cache.resolve())
        # A second call in the same job keeps its own links.
        (status, out), _, _ = self.cluster()
        self.assertEqual((status, self.exported), (0, [f'CARGO_HOME={self.shared}/cargo']))
        self.assertNotIn('::warning::', out)

    def test_a_second_hosted_call_inherits_the_exported_cargo_home(self):
        # The first call exports CARGO_HOME=<shared>/cargo; a second call in the job sees it.
        (status, _), home = self.hosted()
        self.assertEqual(status, 0)
        status, out = self.run_step('work/app/app', home, cargo_home=f'{self.shared}/cargo')
        self.assertEqual(status, 0)
        self.assertNotIn('::warning::', out)
        self.assertEqual(self.exported, [f'CARGO_HOME={self.shared}/cargo'])
        for link in ('cargo', 'cargo-home'):
            self.assertEqual((self.shared / link).resolve(), (home / '.cargo').resolve(), link)

    def test_the_cluster_image_s_own_cargo_directory_does_not_matter(self):
        # The cluster image has a /home/runner/.cargo of its own (main run 48306319544).
        home = self.root / 'cluster-home'
        (home / '.cargo').mkdir(parents=True)
        (status, out), _, cache = self.cluster()
        self.assertEqual(status, 0)
        self.assertNotIn('::warning::', out)
        self.assertEqual(self.exported, [f'CARGO_HOME={self.shared}/cargo'])
        self.assertEqual((self.shared / 'cargo').resolve(), cache.resolve())
        self.assertTrue((home / '.cargo').is_dir() and not (home / '.cargo').is_symlink())

    def test_another_job_s_link_keeps_this_job_on_its_own_paths(self):
        self.hosted(checkout='work/other/other')
        (status, out), _ = self.hosted()
        self.assertEqual(status, 0)
        self.assertIn('::warning::', out)
        self.assertEqual(self.outputs, {})
        self.assertEqual((self.shared / 'ws').resolve(), (self.root / 'work/other/other').resolve())

    def test_an_earlier_job_s_claim_is_replaced(self):
        # A persistent runner keeps the links of a job whose checkout is gone.
        self.hosted(checkout='work/gone/gone')
        shutil.rmtree(self.root / 'work/gone')
        (status, out), _ = self.hosted()
        self.assertEqual(status, 0)
        self.assertNotIn('::warning::', out)
        self.assertEqual((self.shared / 'ws').resolve(), (self.root / 'work/app/app').resolve())

    def test_a_job_that_loses_the_claim_keeps_its_own_paths(self):
        # Jobs that start together: the claim holds one lock, so only one of them gets the links.
        home = self.root / 'hosted-home'
        (home / '.cargo').mkdir(parents=True)
        jobs = []
        for name in ('one', 'two', 'three', 'four'):
            checkout = self.root / 'work' / name / name
            checkout.mkdir(parents=True)
            output = self.root / f'output-{name}'
            output.write_text('')
            env = {**os.environ, 'PATH': self.path, 'HOME': str(home), 'MODE': '', 'RUNNER_HOME': '',
                   'WORKSPACES': '. -> target',
                   'GITHUB_REPOSITORY': self.repository, 'GITHUB_WORKSPACE': f'{self.HOME}/runner/work/{name}/{name}',
                   'GITHUB_OUTPUT': str(output),
                   'GITHUB_ENV': str(self.root / 'env')}
            env.pop('CARGO_HOME', None)
            jobs.append((checkout, output, subprocess.Popen(
                ['bash', '--noprofile', '--norc', '-euo', 'pipefail', '-c', self.STEP['run']],
                cwd=checkout, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))
        winners = []
        for checkout, output, process in jobs:
            self.assertEqual(process.wait(), 0)
            if output.read_text():
                winners.append(checkout)
        self.assertEqual(len(winners), 1)
        self.assertEqual((self.shared / 'ws').resolve(), winners[0].resolve())

    def test_a_relative_cargo_home_is_the_checkout_s(self):
        home = self.root / 'hosted-home'
        self.assertEqual(self.run_step('work/app/app', home, cargo_home='cargo-cache')[0], 0)
        self.assertEqual(os.readlink(self.shared / 'cargo-home'), str((self.root / 'work/app/app').resolve() / 'cargo-cache'))
        # An absent cargo home is created, so the exported CARGO_HOME link does not dangle.
        self.assertTrue((self.shared / 'cargo').resolve().is_dir())

    def test_a_checkout_at_another_depth_keeps_its_own_paths(self):
        # The archive is relative to the checkout, so only the depth both runner kinds share brings the
        # links back at the same place; a container job's /__w/<repo>/<repo> would unpack elsewhere.
        home = self.root / 'hosted-home'
        for workspace in ('/__w/app/app', '/home/runner/work/extra/app/app'):
            with self.subTest(workspace=workspace):
                status, out = self.run_step('work/app/app', home, workspace=workspace)
                self.assertEqual(status, 0)
                self.assertIn('::notice::', out)
                self.assertEqual(self.outputs, {})
                self.assertFalse(self.shared.exists())
        self.assertEqual(self.run_step('work/app/app', home, workspace='/home/runner/_work/app/app')[0], 0)
        self.assertIn('workspaces', self.outputs)

    def test_a_target_outside_the_checkout_keeps_its_own_paths(self):
        home = self.root / 'hosted-home'
        self.assertEqual(self.run_step('work/app/app', home, workspaces='. -> ../../../t')[0], 0)
        self.assertEqual(self.outputs, {})
        self.assertFalse(self.shared.exists())
        self.assertEqual(self.run_step('work/app/app', home, workspaces='. -> build/out')[0], 0)
        self.assertEqual(self.outputs['workspaces'], f'{self.shared}/ws -> build/out')


class GateTests(unittest.TestCase):
    """gate.yml's side of the key. gate-setup's call of this action: tests/test_gate_setup.py."""

    def test_fixed_gate_environment_is_part_of_the_restore_contract(self):
        # Callers can add build variables through env/dev-debug. Photo opts out of the debug
        # override; changing this shared fixed part still splits its restore from the gate.
        for job in ('build', 'lint'):
            self.assertEqual(GATE['jobs'][job]['env'], GATE['jobs']['gate']['env'], job)
        fixed = GATE['jobs']['gate']['env']
        hashed = {name: value for name, value in fixed.items()
                  if name.startswith(('CARGO', 'CC', 'CFLAGS', 'CXX', 'CMAKE', 'RUST'))}
        self.assertEqual(hashed, {'CARGO_TERM_COLOR': 'always', 'CARGO_INCREMENTAL': '0',
                                  'CARGO_NET_RETRY': '10', 'RUST_BACKTRACE': '1'})

    def test_gate_and_action_cache_version_defaults_agree(self):
        default = GATE['on']['workflow_call']['inputs']['cache-version']['default']
        self.assertEqual(default, INPUTS['cache-version']['default'])

    def test_no_gate_job_keys_the_cache_itself(self):
        for name, job in GATE['jobs'].items():
            for s in job['steps']:
                with self.subTest(job=name, step=s.get('name')):
                    self.assertNotRegex(s.get('uses', ''), r'/rust-cache@')


if __name__ == '__main__':
    unittest.main()

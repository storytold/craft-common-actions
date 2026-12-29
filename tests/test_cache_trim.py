"""actions/cache-trim: a saved entry keeps only the build units the run's build used."""
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest import mock
import contextlib
import io
import json
import ntpath
import os
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'actions/cache-trim'))
import trim  # noqa: E402


def unit(target, package, meta, profile='debug'):
    directory = target / profile / 'build' / package / meta
    (directory / 'out').mkdir(parents=True)
    (directory / 'fingerprint').mkdir()
    (directory / 'out' / 'artifact').write_bytes(b'x' * 100)
    return directory


class TrimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.target = self.root / 'target'
        self.record = self.root / 'units.jsonl'

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *messages, noise=()):
        lines = [json.dumps(m) for m in messages] + list(noise)
        self.record.write_text('\n'.join(lines) + '\n')

    def run_trim(self, record=None):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            removed = trim.trim(self.target, str(self.record if record is None else record))
        return removed, out.getvalue()

    def test_keeps_used_units_and_removes_older_builds_of_the_same_package(self):
        lib = unit(self.target, 'serde', '1111111111111111')
        stale = unit(self.target, 'serde', '2222222222222222')
        fresh_test = unit(self.target, 'photocraft-engine', '3333333333333333')
        script_run = unit(self.target, 'ring', '4444444444444444')
        gone = unit(self.target, 'old-dep', '5555555555555555')
        self.write(
            {'reason': 'compiler-artifact', 'fresh': True, 'filenames': [str(lib / 'out' / 'libserde.rlib')]},
            {'reason': 'compiler-artifact', 'fresh': False, 'filenames': [], 'executable': str(fresh_test / 'out' / 'engine-3333')},
            {'reason': 'build-script-executed', 'out_dir': str(script_run / 'out')},
            {'reason': 'build-finished', 'success': True},
            noise=['test foo ... ok', '{not json'])
        removed, out = self.run_trim()
        self.assertEqual(removed, 2)
        self.assertTrue(lib.is_dir() and fresh_test.is_dir() and script_run.is_dir())
        self.assertFalse(stale.exists())
        self.assertFalse(gone.parent.exists())
        self.assertIn('kept 3 units', out)
        self.assertIn('removed old-dep', out)

    def test_a_unit_reported_at_its_uplifted_copy_is_kept(self):
        # Cargo reports a unit asked for by name (a doctest's library, `cargo build -p` binaries) at
        # its hard-linked copy in the profile directory, not in the unit's out/.
        binary = unit(self.target, 'xtask', '1111111111111111')
        stale = unit(self.target, 'xtask', '2222222222222222')
        (binary / 'out' / 'xtask-1111111111111111').write_text('bin')
        (self.target / 'debug' / 'xtask').hardlink_to(binary / 'out' / 'xtask-1111111111111111')
        (self.target / 'debug' / 'copy').write_text('bin')  # same content, another file
        self.write({'reason': 'compiler-artifact', 'filenames': [str(self.target / 'debug' / 'xtask')],
                    'executable': str(self.target / 'debug' / 'xtask')},
                   {'reason': 'compiler-artifact', 'filenames': [str(self.target / 'debug' / 'copy')]})
        removed, out = self.run_trim()
        self.assertEqual(removed, 1)
        self.assertTrue(binary.is_dir())
        self.assertFalse(stale.exists())
        self.assertIn('xtask/2222222222222222', out)

    def test_a_record_can_mix_ordinary_and_extended_windows_unit_paths(self):
        # One ordinary path matches lexically, so the no-match guard cannot save the second unit.
        ordinary = PureWindowsPath(r'D:\t\debug\build\a\1111111111111111')
        script = PureWindowsPath(r'D:\t\debug\build\script\abcdef0123456789')
        alias = PureWindowsPath(r'\\?\D:\t\debug\BUILD\script\ABCDEF0123456789')
        stale = PureWindowsPath(r'D:\t\debug\build\script\3333333333333333')
        identities = {script: (1, 2), alias: (1, 2), stale: (1, 3)}
        with (
            mock.patch.object(trim, 'Path', PureWindowsPath),
            mock.patch.object(trim, 'os', SimpleNamespace(path=ntpath, walk=lambda _: ())),
            mock.patch.object(trim, 'identity', side_effect=lambda path: identities.get(PureWindowsPath(path))),
        ):
            found = [('a', ordinary), ('script', script), ('script', stale)]
            used = trim.used_units([ordinary / 'out' / 'liba.rlib', alias / 'out'], found)
            self.assertIn(trim.key(ordinary), used)
            self.assertIn(trim.key(script), used)
            self.assertNotIn(trim.key(stale), used)

    def test_target_triple_profiles_are_trimmed_too(self):
        used = unit(self.target, 'a', '1111111111111111')
        other = unit(self.target, 'b', '2222222222222222', profile='wasm32-unknown-unknown/debug')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        self.run_trim()
        self.assertFalse(other.exists())

    def test_the_old_layout_is_left_to_rust_cache(self):
        used = unit(self.target, 'a', '1111111111111111')
        old = self.target / 'debug' / 'build' / 'a-1111111111111111'
        (old / 'out').mkdir(parents=True)
        deps = self.target / 'debug' / 'deps'
        deps.mkdir()
        (deps / 'liba-1111111111111111.rlib').write_text('x')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        self.run_trim()
        self.assertTrue((old / 'out').is_dir())
        self.assertTrue((deps / 'liba-1111111111111111.rlib').is_file())

    def test_without_a_usable_record_nothing_is_deleted(self):
        kept = unit(self.target, 'a', '1111111111111111')
        self.assertEqual(self.run_trim(record='')[0], 0)
        self.assertEqual(self.run_trim(record=self.root / 'missing.jsonl')[0], 0)
        self.record.write_text('')
        self.assertEqual(self.run_trim()[0], 0)
        # A record of another target directory (a moved CARGO_TARGET_DIR) must not empty this one.
        self.write({'reason': 'compiler-artifact', 'filenames': ['/elsewhere/debug/build/a/1111111111111111/out/liba.rlib']})
        removed, out = self.run_trim()
        self.assertEqual(removed, 0)
        self.assertIn('::warning::', out)
        self.assertTrue(kept.is_dir())

    def test_an_unrecorded_unit_at_the_job_start_is_kept(self):
        used = unit(self.target, 'a', '1111111111111111')
        at_start = unit(self.target, 'b', '2222222222222222')
        older = unit(self.target, 'c', '3333333333333333')
        start = 2_000_000
        for directory, mtime in [(at_start, start), (older, start - 2)]:
            artifact = directory / 'out' / 'artifact'
            os.utime(artifact, (mtime, mtime))
            self.assertEqual(artifact.stat().st_mtime, mtime)
        self.record.with_suffix('.start').write_text(f'{start}\n', encoding='utf-8')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})

        classified_as_current = (trim.built_since(at_start, start), trim.built_since(older, start))
        removed, _ = self.run_trim()
        self.assertEqual(classified_as_current, (True, False))
        self.assertEqual(removed, 1)
        self.assertTrue(used.is_dir() and at_start.is_dir())
        self.assertFalse(older.exists())

    def test_keeps_unrecorded_units_built_this_job_while_trimming_restored_units(self):
        # A build command that does not record (a new step's `cargo build`) would otherwise lose its
        # units before every save and rebuild them every run, unnoticed.
        used = unit(self.target, 'a', '1111111111111111')
        stale = unit(self.target, 'a', '2222222222222222')
        unrecorded = unit(self.target, 'b', '3333333333333333')
        for path in (used, stale):
            os.utime(path / 'out' / 'artifact', (1_000_000, 1_000_000))  # restored: archived mtimes
        self.record.with_suffix('.start').write_text('2000000\n')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        removed, out = self.run_trim()
        self.assertEqual(removed, 1)
        self.assertTrue(used.is_dir() and unrecorded.is_dir())
        self.assertFalse(stale.exists())
        self.assertIn('kept 2 units', out)
        self.assertIn('::warning::cache-trim: 1 units built in this job are not in the record (b/3333333333333333)', out)
        # Built before the job started: only stale units are left, and they go.
        os.utime(unrecorded / 'out' / 'artifact', (1_000_000, 1_000_000))
        removed, _ = self.run_trim()
        self.assertEqual(removed, 1)
        self.assertTrue(used.is_dir())
        self.assertFalse(unrecorded.exists())

    def test_a_present_invalid_start_stamp_never_trims(self):
        used = unit(self.target, 'a', '1111111111111111')
        unrecorded = unit(self.target, 'b', '2222222222222222')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        stamp = self.record.with_suffix('.start')
        for invalid in ('not a timestamp', 'nan', 'inf'):
            with self.subTest(invalid=invalid):
                stamp.write_text(invalid, encoding='utf-8')
                removed, out = self.run_trim()
                self.assertEqual(removed, 0)
                self.assertIn('start time is unreadable or invalid', out)
                self.assertTrue(unrecorded.is_dir())

        stamp.unlink()
        stamp.mkdir()  # Present, but cannot be read as a timestamp file.
        removed, out = self.run_trim()
        self.assertEqual(removed, 0)
        self.assertIn('start time is unreadable or invalid', out)
        self.assertTrue(unrecorded.is_dir())

    def test_only_what_was_deleted_counts_as_removed(self):
        used = unit(self.target, 'a', '1111111111111111')
        locked = unit(self.target, 'a', '2222222222222222')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        remove = trim.shutil.rmtree

        def refuse_locked(path, *, ignore_errors=False):
            if path == locked:
                self.assertTrue(ignore_errors)
                return
            remove(path, ignore_errors=ignore_errors)

        with mock.patch.object(trim.shutil, 'rmtree', side_effect=refuse_locked):
            removed, out = self.run_trim()
        self.assertTrue(locked.is_dir())
        self.assertEqual(removed, 0)
        self.assertIn('removed 0 units (0.00 GB)', out)
        self.assertIn('::warning::cache-trim: 1 units could not be deleted completely: a/2222222222222222', out)

    def executable(self, package, meta, size, kind):
        directory = unit(self.target, package, meta)
        path = directory / 'out' / f'{package}-{meta}'
        path.write_bytes(b'x' * size)
        return directory, {'reason': 'compiler-artifact', 'target': {'kind': kind},
                           'filenames': [str(path)], 'executable': str(path)}

    def test_over_the_cap_integration_tests_go_before_harnesses_and_the_largest_first(self):
        lib = unit(self.target, 'engine', '1111111111111111')
        (lib / 'out' / 'libengine.rlib').write_bytes(b'x' * 5000)
        script = unit(self.target, 'engine', '2222222222222222')
        (script / 'out' / 'build-script-build').write_bytes(b'x' * 5000)
        harness, harness_message = self.executable('engine', '3333333333333333', 3000, ['lib'])
        big, big_message = self.executable('engine', '4444444444444444', 2000, ['test'])
        small, small_message = self.executable('engine', '5555555555555555', 1000, ['test'])
        self.write({'reason': 'compiler-artifact', 'target': {'kind': ['lib']},
                    'filenames': [str(lib / 'out' / 'libengine.rlib')]},
                   {'reason': 'compiler-artifact', 'target': {'kind': ['custom-build']},
                    'filenames': [str(script / 'out' / 'build-script-build')],
                    'executable': str(script / 'out' / 'build-script-build')},
                   harness_message, big_message, small_message)
        total = sum(trim.size(u) for u in (lib, script, harness, big, small))
        # Removing the larger integration test is enough; the larger harness and the smaller test stay.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            removed = trim.trim(self.target, str(self.record), total - 1500)
        self.assertEqual(removed, 1)
        self.assertFalse(big.exists())
        self.assertTrue(small.is_dir() and harness.is_dir() and lib.is_dir() and script.is_dir())
        self.assertIn('removed 1 executable units', out.getvalue())
        # A cap below everything removes every executable, then warns; the library and build script stay.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            removed = trim.trim(self.target, str(self.record), 1)
        self.assertEqual(removed, 2)
        self.assertFalse(small.exists() or harness.exists())
        self.assertTrue(lib.is_dir() and script.is_dir())
        self.assertIn('::warning::cache-trim: the kept units hold', out.getvalue())

    def test_named_packages_lose_their_executables_before_the_cap_counts(self):
        lib = unit(self.target, 'ui', '1111111111111111')
        (lib / 'out' / 'libui.rlib').write_bytes(b'x' * 5000)
        harness, harness_message = self.executable('ui', '2222222222222222', 3000, ['lib'])
        test, test_message = self.executable('ui', '3333333333333333', 2000, ['test'])
        other, other_message = self.executable('engine', '4444444444444444', 1000, ['test'])
        self.write({'reason': 'compiler-artifact', 'target': {'kind': ['lib']},
                    'filenames': [str(lib / 'out' / 'libui.rlib')]},
                   harness_message, test_message, other_message)
        left = trim.size(lib) + trim.size(other)
        # A cap the remaining units fit needs no further removal once the dropped bytes are gone.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            removed = trim.trim(self.target, str(self.record), left, trim.drop_packages('ui, absent'))
        self.assertEqual(removed, 2)
        self.assertFalse(harness.exists() or test.exists())
        self.assertTrue(lib.is_dir() and other.is_dir())
        self.assertIn('removed 2 executable units', out.getvalue())

    def test_under_the_cap_or_without_one_no_executable_is_removed(self):
        test, message = self.executable('engine', '1111111111111111', 1000, ['test'])
        self.write(message)
        for limit in (None, 10**9):
            with self.subTest(limit=limit), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(trim.trim(self.target, str(self.record), limit), 0)
            self.assertTrue(test.is_dir())

    def test_an_executable_with_another_hard_link_stays(self):
        # Removing the unit would leave the bytes in the entry through the profile directory's copy.
        binary, message = self.executable('cli', '1111111111111111', 1000, ['bin'])
        (self.target / 'debug' / 'cli').hardlink_to(binary / 'out' / 'cli-1111111111111111')
        self.write(message)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(trim.trim(self.target, str(self.record), 1), 0)
        self.assertTrue(binary.is_dir())

    def test_an_executable_recorded_under_another_spelling_of_its_unit_is_removed_for_the_cap(self):
        # The record names the unit through a link to the target directory, as a Windows extended path does.
        test, message = self.executable('engine', '1111111111111111', 1000, ['test'])
        alias = self.root / 'alias'
        alias.symlink_to(self.target, target_is_directory=True)
        spelled = str(alias / test.relative_to(self.target) / 'out' / 'engine-1111111111111111')
        self.write({**message, 'filenames': [spelled], 'executable': spelled})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(trim.trim(self.target, str(self.record), 1), 1)
        self.assertFalse(test.exists())

    def test_an_invalid_cap_is_an_error_and_trims_nothing(self):
        stale = unit(self.target, 'a', '2222222222222222')
        used = unit(self.target, 'a', '1111111111111111')
        self.write({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        for value in ('-1', '0', 'ten', 'nan', 'inf'):
            env = {'CARGO_TARGET_DIR': str(self.target), 'CRAFT_CACHE_UNITS': str(self.record), 'CRAFT_CACHE_MAX_GB': value}
            with self.subTest(value=value), mock.patch.dict(os.environ, env), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(trim.main(), 2)
                self.assertIn('::error::cache-trim: CRAFT_CACHE_MAX_GB must be a positive number', out.getvalue())
            self.assertTrue(stale.is_dir())
        self.assertIsNone(trim.max_bytes(' '))
        self.assertEqual(trim.max_bytes('1.5'), 1_500_000_000)

    def test_a_failure_is_a_warning(self):
        # gate.yml runs the step with continue-on-error: whatever was deleted was unused.
        def broken(target, record, limit, packages):
            raise PermissionError('denied')
        original, trim.trim = trim.trim, broken
        self.addCleanup(setattr, trim, 'trim', original)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(trim.main(), 1)
        self.assertIn("::warning::cache-trim stopped: PermissionError('denied')", out.getvalue())

    def test_broken_symlink_in_unit_and_non_utf8_record_bytes_do_not_crash(self):
        used = unit(self.target, 'a', '1111111111111111')
        stale = unit(self.target, 'a', '2222222222222222')
        (stale / 'out' / 'dangling').symlink_to(self.root / 'missing-target')
        valid_line = json.dumps({'reason': 'compiler-artifact', 'filenames': [str(used / 'out' / 'liba.rlib')]})
        self.record.write_bytes(b'\xff\xfe{"reason":"compiler-artifact"}\n' + valid_line.encode('utf-8') + b'\n')
        removed, _ = self.run_trim()
        self.assertEqual(removed, 1)
        self.assertTrue(used.is_dir())
        self.assertFalse(stale.exists())

    def test_missing_target_directory_is_a_no_op(self):
        self.write({'reason': 'compiler-artifact', 'filenames': ['/nonexistent/liba.rlib']})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            removed = trim.trim(self.root / 'no-such-target', str(self.record))
        self.assertEqual(removed, 0)
        self.assertIn('no target directory', out.getvalue())


if __name__ == '__main__':
    unittest.main()

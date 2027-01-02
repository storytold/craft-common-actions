"""actions/restore-mtimes: after a restore, only the files that changed since the recorded commit
look new to Cargo, and the external checkouts look old only while they are at the recorded
commits."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'actions/restore-mtimes/restore_mtimes.py'
OLD = 978307200


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'init.defaultBranch=main',
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, text):
    Path(repo, name).write_text(text)
    git(repo, 'add', name)
    git(repo, 'commit', '-qm', name)


class RestoreMtimesTests(unittest.TestCase):
    def run_step(self, cwd, *arguments):
        result = subprocess.run([sys.executable, '-I', str(SCRIPT), *arguments], cwd=cwd, capture_output=True,
                                encoding='utf-8', errors='replace')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_moved_deleted_and_specially_named_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            Path(app, 'src/gone').mkdir(parents=True)
            Path(app, 'src/kept').mkdir()
            commit(app, 'src/kept/lib.rs', 'k')
            commit(app, 'src/gone/only.rs', 'd')
            commit(app, 'src/-n \u00e9\u65e5.rs', 'n')
            commit(app, 'src/from.rs', 'a file long enough for git to detect its move as a rename')
            Path(app, 'src/unstaged/sub').mkdir(parents=True)
            commit(app, 'src/unstaged/sub/only.rs', 'u')
            commit(app, 'unstaged.rs', 'u')
            Path(app, 'src/staged').mkdir()
            commit(app, 'src/staged/lib.rs', 's')
            commit(app, 'src/staged/gone.rs', 's')
            Path(app, 'src/edited').mkdir()
            commit(app, 'src/edited/staged.rs', 'before')
            commit(app, 'src/edited/edited.rs', 'before')
            Path(app, '.git/info/exclude').write_text('.ci-cache-meta\n')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')
            commit(app, 'src/-n \u00e9\u65e5.rs', 'changed')
            git(app, 'mv', 'src/from.rs', 'to.rs')
            git(app, 'rm', '-q', 'src/gone/only.rs')
            git(app, 'commit', '-qm', 'move and delete')
            Path(app, 'unstaged.rs').unlink()
            Path(app, 'src/unstaged/sub/only.rs').unlink()
            Path(app, 'src/unstaged/sub').rmdir()
            # Changes that are in no commit.
            git(app, 'rm', '-q', 'src/staged/gone.rs')
            Path(app, 'src/staged/added.rs').write_text('a')
            git(app, 'add', 'src/staged/added.rs')
            Path(app, 'src/edited/staged.rs').write_text('after, staged')
            git(app, 'add', 'src/edited/staged.rs')
            Path(app, 'src/edited/edited.rs').write_text('after, not staged')
            for path in app.glob('src/**/*'):
                os.utime(path, (OLD, OLD))
            os.utime(app, (OLD + 100, OLD + 100))
            root_mtime = app.stat().st_mtime

            out = self.run_step(app, 'restore')
            self.assertIn('\n- src/-n \u00e9\u65e5.rs\n', out)
            # The directory of the deleted file is gone too, so the one above it is the trace.
            for name in ('src/-n \u00e9\u65e5.rs', 'to.rs', 'src', 'src/unstaged', 'src/staged',
                         'src/staged/added.rs', 'src/edited/staged.rs', 'src/edited/edited.rs'):
                self.assertGreater(os.stat(app / name).st_mtime, OLD, name)
            for name in ('src/kept', 'src/kept/lib.rs'):
                self.assertEqual(os.stat(app / name).st_mtime, OLD, name)
            for name in ('src/gone', 'src/from.rs', 'unstaged.rs'):
                self.assertFalse(Path(app, name).exists(), name)
            self.assertEqual(app.stat().st_mtime, root_mtime)

    def test_links_do_not_reach_past_themselves_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, app, outside = Path(tmp, 'origin.git'), Path(tmp, 'app'), Path(tmp, 'outside')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            outside.write_text('o')
            try:
                Path(app, 'link').symlink_to(outside)
                Path(app, 'dangling').symlink_to('missing')
            except OSError as error:
                self.skipTest(f'symbolic links are unsupported: {error}')
            git(app, 'add', 'link', 'dangling')
            git(app, 'commit', '-qm', 'links')
            # A checkout that other jobs share.
            shared = Path(tmp, 'shared')
            git(tmp, 'init', '-q', str(shared))
            commit(shared, 'font.ttf', 'f')
            commit(shared, 'absent.ttf', 'a')
            (shared / 'absent.ttf').unlink()
            os.utime(shared, (OLD, OLD))
            Path(app, 'craft-fonts').symlink_to(shared, target_is_directory=True)
            Path(app, '.git/info/exclude').write_text('craft-fonts\n.ci-cache-meta\n')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')

            summary = self.run_step(app, 'restore').splitlines()[-1]
            self.assertEqual(summary, 'external checkouts: left as checked out for craft-fonts')
            self.assertGreater(outside.stat().st_mtime, OLD)
            self.assertGreater(os.stat(shared / 'font.ttf').st_mtime, OLD)
            self.assertEqual(shared.stat().st_mtime, OLD)
            self.assertFalse(Path(app, 'missing').exists())
            if os.utime in os.supports_follow_symlinks:
                self.assertEqual(os.lstat(app / 'link').st_mtime, OLD)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory junctions only')
    def test_external_junction_leaves_shared_checkout_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, shared = Path(tmp, 'app'), Path(tmp, 'shared')
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', '.')
            commit(app, 'kept.rs', 'a')
            git(tmp, 'init', '-q', str(shared))
            commit(shared, 'font.ttf', 'f')
            subprocess.run(['cmd', '/c', 'mklink', '/J', 'craft-fonts', str(shared)],
                           cwd=app, check=True, capture_output=True)
            self.run_step(app, 'record')

            summary = self.run_step(app, 'restore').splitlines()[-1]
            self.assertEqual(summary, 'external checkouts: left as checked out for craft-fonts')
            self.assertGreater(shared.stat().st_mtime, OLD)
            self.assertGreater((shared / 'font.ttf').stat().st_mtime, OLD)

    def test_changed_links_look_new_without_creating_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            git(app, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', '.')
            commit(app, 'before', 'b')
            commit(app, 'target', 't')
            link, dangling = app / 'link', app / 'dangling'
            try:
                link.symlink_to('before')
                dangling.symlink_to('missing-before')
            except OSError as error:
                self.skipTest(f'symbolic links are unsupported: {error}')
            git(app, 'add', 'link', 'dangling')
            git(app, 'commit', '-qm', 'links')
            self.run_step(app, 'record')
            for path, target in ((link, 'target'), (dangling, 'missing-after')):
                path.unlink()
                path.symlink_to(target)
                if os.utime in os.supports_follow_symlinks:
                    os.utime(path, (OLD, OLD), follow_symlinks=False)
            git(app, 'add', 'link', 'dangling')
            git(app, 'commit', '-qm', 'change links')
            os.utime(app / 'target', (OLD, OLD))

            self.run_step(app, 'restore')
            self.assertGreater((app / 'target').stat().st_mtime, OLD)
            for path in (link, dangling):
                self.assertTrue(path.is_symlink())
                if os.utime in os.supports_follow_symlinks:
                    self.assertGreater(path.lstat().st_mtime, OLD)
            for name in ('missing-before', 'missing-after'):
                self.assertFalse(os.path.lexists(app / name))

    @unittest.skipIf(os.name == 'nt', 'Windows does not allow line breaks in file names')
    def test_a_line_break_in_a_file_name_is_logged_as_one_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, 'init', '-q', tmp)
            git(tmp, 'remote', 'add', 'origin', '.')
            name = 'line\n::error::break.rs'
            commit(tmp, name, 'before')
            self.run_step(tmp, 'record')
            commit(tmp, name, 'after')

            lines = self.run_step(tmp, 'restore').splitlines()
            self.assertEqual(lines[1:], [f'- {ascii(name)}', 'external checkouts: none'])

    def test_an_external_folder_without_a_commit_stays_new(self):
        # No recorded commit says that these files are the ones the entry was built from.
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            commit(app, 'kept.rs', 'a')
            Path(app, '.git/info/exclude').write_text('craft-fonts\n.ci-cache-meta\n')
            Path(app, 'craft-fonts').mkdir()
            Path(app, 'craft-fonts/font.ttf').write_text('f')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')

            out = self.run_step(app, 'restore')
            self.assertEqual(out.splitlines()[-1], 'external checkouts: left as checked out for craft-fonts')
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, OLD)
            self.assertGreater(os.stat(app / 'craft-fonts/font.ttf').st_mtime, OLD)

    def test_an_external_checkout_that_cannot_be_listed_is_left_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            git(app, 'init', '-q', tmp)
            git(app, 'remote', 'add', 'origin', '.')
            commit(app, 'kept.rs', 'a')
            fonts, i18n = app / 'craft-fonts', app / 'craft-i18n'
            for checkout, name in ((fonts, 'font.ttf'), (i18n, 'strings.txt')):
                git(app, 'init', '-q', str(checkout))
                commit(checkout, name, 'a')
            self.run_step(app, 'record')
            # The commit can still be read, but its files cannot be listed.
            tree = git(fonts, 'rev-parse', 'HEAD^{tree}')
            missing = fonts / '.git/objects' / tree[:2] / tree[2:]
            missing.chmod(0o600)
            missing.unlink()
            paths = [fonts, fonts / 'font.ttf']
            before = [path.stat().st_mtime_ns for path in paths]

            lines = self.run_step(app, 'restore').splitlines()
            warnings = [line for line in lines if line.startswith('::warning::')]
            self.assertEqual(len(warnings), 1)
            self.assertIn('craft-fonts', warnings[0])
            self.assertEqual(lines[-1], 'external checkouts: pins unchanged, old mtimes set for craft-i18n, '
                             'left as checked out for craft-fonts')
            self.assertEqual([path.stat().st_mtime_ns for path in paths], before)
            self.assertEqual((i18n / 'strings.txt').stat().st_mtime, OLD)

    def test_only_changed_files_look_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            commit(app, 'kept.rs', 'a')
            commit(app, 'changed.rs', 'b')
            fonts = app / 'craft-fonts'
            git(tmp, 'init', '-q', str(fonts))
            commit(fonts, 'font.ttf', 'f')
            git(tmp, 'init', '-q', str(app / 'craft-i18n'))
            Path(app, '.git/info/exclude').write_text('craft-fonts\n.ci-cache-meta\n')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')
            commit(app, 'changed.rs', 'c')

            summary = self.run_step(app, 'restore').splitlines()[-1]
            self.assertIn('old mtimes set for craft-fonts', summary)
            self.assertIn('left as checked out for craft-i18n', summary)
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, OLD)
            self.assertGreater(os.stat(app / 'changed.rs').st_mtime, OLD)
            self.assertEqual(os.stat(fonts / 'font.ttf').st_mtime, OLD)

            # A pin marker that cannot be read leaves the checkout new and does not fail the step.
            pins = app / '.ci-cache-meta/pins'
            recorded = pins.read_bytes()
            pins.unlink()
            pins.mkdir()
            os.utime(fonts / 'font.ttf')
            self.assertIn('pins differ or absent', self.run_step(app, 'restore'))
            self.assertGreater(os.stat(fonts / 'font.ttf').st_mtime, OLD)
            pins.rmdir()
            pins.write_bytes(recorded)

            # The commit covers neither an untracked file nor an edit.
            Path(fonts, 'untracked.ttf').write_text('u')
            self.run_step(app, 'restore')
            self.assertEqual(os.stat(fonts / 'font.ttf').st_mtime, OLD)
            self.assertGreater(os.stat(fonts / 'untracked.ttf').st_mtime, OLD)
            Path(fonts, 'font.ttf').write_text('edited')
            self.run_step(app, 'restore')
            self.assertGreater(os.stat(fonts / 'font.ttf').st_mtime, OLD)

            # A new craft-fonts commit under the same pin text leaves its files new.
            commit(fonts, 'font.ttf', 'g')
            self.run_step(app, 'restore')
            self.assertGreater(os.stat(fonts / 'font.ttf').st_mtime, OLD)

    def test_directories_look_old_unless_a_file_in_them_changed(self):
        # A build script that watches a directory (cargo::rerun-if-changed=<dir>) reruns when the
        # directory or anything under it is newer than its last run, the directory's own mtime included.
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            for d in ('crates/kept', 'crates/changed', 'crates/deleted/sub', 'crates/moved', 'crates/target'):
                Path(app, d).mkdir(parents=True)
            commit(app, 'crates/kept/lib.rs', 'a')
            commit(app, 'crates/changed/lib.rs', 'b')
            commit(app, 'crates/deleted/lib.rs', 'c')
            commit(app, 'crates/deleted/sub/gone.rs', 'd')
            commit(app, 'crates/moved/lib.rs', 'g')
            commit(app, 'crates/moved/data.txt', 'a file long enough for git to detect its move as a rename')
            commit(app, 'crates/target/lib.rs', 'h')
            fonts = app / 'craft-fonts'
            Path(fonts, 'fonts/family').mkdir(parents=True)
            git(tmp, 'init', '-q', str(fonts))
            commit(fonts, 'fonts/family/font.ttf', 'f')
            Path(app, '.git/info/exclude').write_text('craft-fonts\n.ci-cache-meta\n')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')
            commit(app, 'crates/changed/lib.rs', 'e')
            git(app, 'rm', '-q', 'crates/deleted/sub/gone.rs')
            git(app, 'mv', 'crates/moved/data.txt', 'crates/target/data.txt')
            git(app, 'commit', '-qm', 'delete and move')

            self.run_step(app, 'restore')
            for d in ('crates', 'crates/kept'):
                self.assertEqual(os.stat(app / d).st_mtime, OLD, d)
            for d in ('crates/changed', 'crates/deleted', 'crates/moved', 'crates/target'):
                self.assertGreater(os.stat(app / d).st_mtime, OLD, d)
            for d in ('', 'fonts', 'fonts/family'):
                self.assertEqual(os.stat(fonts / d).st_mtime, OLD, f'craft-fonts/{d}')

            (fonts / 'fonts/family/font.ttf').unlink()
            os.utime(fonts / 'fonts/family', (OLD, OLD))
            self.assertIn('pins unchanged', self.run_step(app, 'restore'))
            self.assertGreater((fonts / 'fonts/family').stat().st_mtime, OLD)
            self.assertEqual((fonts / 'fonts').stat().st_mtime, OLD)

    def test_files_below_a_changed_gitattributes_look_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            git(app, 'init', '-q', tmp)
            git(app, 'remote', 'add', 'origin', '.')
            for folder in ('one/sub', 'one-more', 'two'):
                Path(app, folder).mkdir(parents=True)
            names = ('one/sub/data.txt', 'one-more/data.txt', 'two/data.txt', 'data.txt')
            for name in names:
                commit(app, name, 'a')
            commit(app, 'one/.gitattributes', '*.txt text eol=lf\n')
            commit(app, 'two/not.gitattributes', 'a')
            self.run_step(app, 'record')

            commit(app, 'one/.gitattributes', '*.txt text eol=crlf\n')
            commit(app, 'two/not.gitattributes', 'b')
            self.run_step(app, 'restore')
            self.assertGreater((app / 'one/sub/data.txt').stat().st_mtime, OLD)
            for name in names[1:]:
                self.assertEqual((app / name).stat().st_mtime, OLD, name)

            # A deleted file has the same effect, and the one in the root covers every folder.
            self.run_step(app, 'record')
            git(app, 'rm', '-q', 'one/.gitattributes')
            git(app, 'commit', '-qm', 'delete')
            self.run_step(app, 'restore')
            self.assertGreater((app / 'one/sub/data.txt').stat().st_mtime, OLD)
            self.assertEqual((app / 'two/data.txt').stat().st_mtime, OLD)
            self.run_step(app, 'record')
            commit(app, '.gitattributes', '*.txt -text\n')
            self.run_step(app, 'restore')
            for name in names:
                self.assertGreater((app / name).stat().st_mtime, OLD, name)

    def test_files_modified_when_the_cache_was_recorded_look_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            git(app, 'init', '-q', tmp)
            git(app, 'remote', 'add', 'origin', '.')
            fonts = app / 'craft-fonts'
            git(app, 'init', '-q', str(fonts))
            Path(app, '.git/info/exclude').write_text('craft-fonts\n.ci-cache-meta\n')
            names = ('kept.rs', 'edited.rs', 'staged \u00e9.rs', 'deleted.rs')
            for repo in (app, fonts):
                Path(repo, 'added').mkdir()
                for name in (*names, 'added/kept.rs'):
                    commit(repo, name, 'a')
                Path(repo, 'edited.rs').write_text('modified')
                Path(repo, 'staged \u00e9.rs').write_text('modified')
                Path(repo, 'added/new.rs').write_text('n')
                git(repo, 'add', 'staged \u00e9.rs', 'added/new.rs')
                Path(repo, 'deleted.rs').unlink()
            self.assertIn(', 8 modified files', self.run_step(app, 'record'))

            # The next run checks out the same commits without the modifications.
            for repo in (app, fonts):
                git(repo, 'reset', '-q', '--hard')
            self.assertIn('old mtimes set for craft-fonts', self.run_step(app, 'restore'))
            for repo in (app, fonts):
                for name in ('kept.rs', 'added/kept.rs'):
                    self.assertEqual(Path(repo, name).stat().st_mtime, OLD, name)
                for name in (*names[1:], 'added'):
                    self.assertGreater(Path(repo, name).stat().st_mtime, OLD, name)

            # An entry without the list, or with a damaged one, leaves every file as checked out.
            modified = app / '.ci-cache-meta/modified'
            modified.unlink()
            os.utime(app / 'kept.rs')
            before = (app / 'kept.rs').stat().st_mtime_ns
            self.run_step(app, 'restore')
            self.assertEqual((app / 'kept.rs').stat().st_mtime_ns, before)
            for damaged in (b'\n', b'edited.rs\0edi', b'edited.rs\0\0', b'.\0', b'./\0', b'../outside\0',
                            os.fsencode(app / 'kept.rs') + b'\0'):
                with self.subTest(damaged=damaged):
                    modified.write_bytes(damaged)
                    lines = self.run_step(app, 'restore').splitlines()
                    self.assertEqual(lines[0], f'::warning::cache marker {modified.relative_to(app)} is damaged')
                    self.assertEqual((app / 'kept.rs').stat().st_mtime_ns, before)
            modified.write_bytes(b'a' * (16 * 1024 * 1024 + 1))
            self.assertIn('exceeds 16 MiB', self.run_step(app, 'restore'))
            self.assertEqual((app / 'kept.rs').stat().st_mtime_ns, before)

            # A list over 64 KiB is still readable, including the path at the end.
            modified.write_bytes(b''.join(f'missing-file-{i:05}.rs\0'.encode() for i in range(4096)) + b'edited.rs\0')
            os.utime(app / 'edited.rs', (OLD, OLD))
            self.run_step(app, 'restore')
            self.assertEqual((app / 'kept.rs').stat().st_mtime, OLD)
            self.assertGreater((app / 'edited.rs').stat().st_mtime, OLD)

    def test_recorded_changes_to_external_gitattributes_make_files_below_it_look_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            git(app, 'init', '-q', tmp)
            git(app, 'remote', 'add', 'origin', '.')
            commit(app, 'kept.rs', 'a')
            fonts = app / 'craft-fonts'
            git(app, 'init', '-q', str(fonts))
            commit(fonts, 'font.txt', 'f')
            commit(fonts, '.gitattributes', '*.txt text eol=lf\n')
            (fonts / '.gitattributes').write_text('*.txt text eol=crlf\n')
            self.run_step(app, 'record')
            git(fonts, 'reset', '-q', '--hard')
            os.utime(fonts / 'font.txt', (OLD, OLD))

            self.run_step(app, 'restore')
            self.assertGreater((fonts / 'font.txt').stat().st_mtime, OLD)
            self.assertEqual((app / 'kept.rs').stat().st_mtime, OLD)

    def test_record_adds_the_files_that_other_jobs_modified(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, legs = Path(tmp, 'app'), Path(tmp, 'legs')
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', '.')
            for name in ('kept.rs', 'edited.rs', 'leg-1.rs', 'leg-2.rs'):
                commit(app, name, 'a')
            Path(app, '.git/info/exclude').write_text('.ci-cache-meta\n')
            for leg in ('leg-1', 'leg-2'):
                Path(app, 'edited.rs').write_text('modified in each job')
                Path(app, f'{leg}.rs').write_text('modified')
                self.run_step(app, 'record')
                Path(legs, leg).mkdir(parents=True)
                (app / '.ci-cache-meta/modified').rename(legs / leg / 'modified')
                git(app, 'reset', '-q', '--hard')
            self.assertIn(', 3 modified files', self.run_step(app, 'record', str(legs)))
            self.run_step(app, 'restore')
            self.assertEqual((app / 'kept.rs').stat().st_mtime, OLD)
            for name in ('edited.rs', 'leg-1.rs', 'leg-2.rs'):
                self.assertGreater((app / name).stat().st_mtime, OLD, name)

            # A single artifact is downloaded without a folder of its own.
            (legs / 'leg-2/build.tar').touch()
            self.run_step(app, 'record', str(legs / 'leg-2'))
            self.run_step(app, 'restore')
            self.assertEqual((app / 'leg-1.rs').stat().st_mtime, OLD)
            self.assertGreater((app / 'leg-2.rs').stat().st_mtime, OLD)

            # Without every list the entry could hold outputs of modified files that nobody recorded.
            marker = (app / '.ci-cache-meta/modified').read_bytes()
            Path(legs, 'leg-3').mkdir()
            cases = [(legs, 'missing or damaged'), (Path(tmp, 'absent'), 'no lists')]
            if hasattr(os, 'mkfifo'):
                piped = Path(tmp, 'piped', 'leg-1')
                piped.mkdir(parents=True)
                os.mkfifo(piped / 'modified')
                cases.append((piped.parent, 'missing or damaged'))
            mixed = Path(legs, 'leg-2', 'leg-3')
            mixed.mkdir()
            (mixed / 'modified').write_bytes(marker)
            cases.append((mixed.parent, 'ambiguous'))
            for directory, reason in cases:
                result = subprocess.run([sys.executable, '-I', str(SCRIPT), 'record', str(directory)], cwd=app,
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertEqual((app / '.ci-cache-meta/modified').read_bytes(), marker)

    def test_an_external_checkout_that_could_not_be_compared_stays_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            git(app, 'init', '-q', tmp)
            git(app, 'remote', 'add', 'origin', '.')
            commit(app, 'kept.rs', 'a')
            fonts = app / 'craft-fonts'
            git(app, 'init', '-q', str(fonts))
            commit(fonts, 'font.ttf', 'a')
            tree = git(fonts, 'rev-parse', 'HEAD^{tree}')
            missing = fonts / '.git/objects' / tree[:2] / tree[2:]
            missing.chmod(0o600)
            data = missing.read_bytes()
            missing.unlink()

            self.assertIn('::warning::cannot list modified paths in craft-fonts', self.run_step(app, 'record'))
            # The next run has a checkout that can be read, at the same commit.
            missing.write_bytes(data)
            self.assertIn('left as checked out for craft-fonts', self.run_step(app, 'restore'))
            self.assertEqual((app / 'kept.rs').stat().st_mtime, OLD)
            self.assertGreater((fonts / 'font.ttf').stat().st_mtime, OLD)

    def test_a_long_list_of_changed_files_is_cut_without_failing_the_step(self):
        # More output than a pipe holds: printing the first lines must not end the step
        # with SIGPIPE under pipefail (a PR far from the cache commit, e.g. one into another branch).
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            commit(app, 'kept.rs', 'a')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')
            for i in range(3000):
                Path(app, f'changed_file_with_a_long_name_{i:05}.rs').write_text('x')
            git(app, 'add', '.')
            git(app, 'commit', '-qm', 'many')

            out = self.run_step(app, 'restore')
            lines = out.splitlines()
            start = next(i for i, line in enumerate(lines) if 'changed files touched' in line)
            listed = [line for line in lines[start + 1:] if not line.startswith('external checkouts')]
            self.assertEqual(len(listed), 50)

    def test_an_entry_built_in_another_checkout_leaves_every_source_new(self):
        # A cluster entry (/home/runner/_work/...) restored on a GitHub-hosted runner
        # (/home/runner/work/...): its xtask and test binaries hold the cluster's path, so the
        # workspace crates must rebuild here (storytold/craft-common-actions#527).
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            commit(app, 'kept.rs', 'a')
            Path(app, '.git/info/exclude').write_text('.ci-cache-meta\n')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')

            self.run_step(app, 'restore')
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, OLD)
            os.utime(app / 'kept.rs')
            Path(app, '.ci-cache-meta/checkout').write_text('/home/runner/_work/app/app\n')
            self.assertIn('rebuilds the workspace crates', self.run_step(app, 'restore'))
            self.assertGreater(os.stat(app / 'kept.rs').st_mtime, OLD)
            # An entry saved before the checkout was recorded may come from either runner kind.
            Path(app, '.ci-cache-meta/checkout').unlink()
            self.run_step(app, 'restore')
            self.assertGreater(os.stat(app / 'kept.rs').st_mtime, OLD)

    def test_without_a_marker_nothing_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, 'init', '-q', tmp)
            commit(tmp, 'kept.rs', 'a')
            self.assertEqual(self.run_step(tmp, 'restore').splitlines(),
                             ['no cache marker: Cargo builds everything'])
            self.assertGreater(os.stat(Path(tmp, 'kept.rs')).st_mtime, OLD)

    def test_invalid_mode_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, 'init', '-q', tmp)
            git(tmp, 'remote', 'add', 'origin', '.')
            commit(tmp, 'kept.rs', 'a')
            self.run_step(tmp, 'record')
            source, meta = Path(tmp, 'kept.rs'), Path(tmp, '.ci-cache-meta')
            source.write_text('edited')
            os.utime(source, (OLD + 100, OLD + 100))
            markers = {path: path.read_bytes() for path in meta.iterdir()}
            paths = [source, meta, *markers]
            before = [path.stat().st_mtime_ns for path in paths]

            for args in (('invalid',), ('--help',), ('',), ('restore', tmp), ('record', str(meta), tmp)):
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, '-I', str(SCRIPT), *args], cwd=tmp,
                                            capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('invalid mode', result.stderr)
                    self.assertEqual([path.stat().st_mtime_ns for path in paths], before)
                    self.assertEqual({path: path.read_bytes() for path in meta.iterdir()}, markers)

    def test_corrupt_ci_cache_meta_does_not_fail_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, app = Path(tmp, 'origin.git'), Path(tmp, 'app')
            git(tmp, 'init', '-q', '--bare', str(origin))
            git(tmp, 'init', '-q', str(app))
            git(app, 'remote', 'add', 'origin', str(origin))
            commit(app, 'kept.rs', 'a')
            Path(app, '.git/info/exclude').write_text('.ci-cache-meta\n', encoding='utf-8')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')
            # Control: a valid marker with the same local origin succeeds and rewinds kept.rs.
            checkout = app / '.ci-cache-meta/checkout'
            checkout.write_bytes(checkout.read_bytes().ljust(64 * 1024, b'\n'))
            control_out = self.run_step(app, 'restore')
            self.assertNotIn('cannot be fetched', control_out)
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, OLD)
            # A corrupt marker leaves the current mtime untouched and prints a warning.
            fresh = Path(app, 'kept.rs').stat().st_mtime + 100
            os.utime(app / 'kept.rs', (fresh, fresh))
            before = os.stat(app / 'kept.rs').st_mtime
            marker = app / '.ci-cache-meta/commit'
            unknown_commit = '1' * len(marker.read_text().strip())
            # An existing object that is not a commit, which the origin sends when it is asked for it.
            git(origin, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
            tree = git(app, 'rev-parse', 'HEAD^{tree}')
            for corrupt in ('main', 'not-a-valid-sha\ntruncated', 'abc\x00\n::error::injected', unknown_commit, tree):
                with self.subTest(corrupt=corrupt):
                    marker.write_bytes((corrupt + '\n').encode())
                    out = self.run_step(app, 'restore')
                    self.assertEqual(os.stat(app / 'kept.rs').st_mtime, before)
                    label = corrupt if corrupt.isprintable() else ascii(corrupt)
                    self.assertEqual(out.splitlines(), [
                        f'::warning::cache commit {label} cannot be fetched: Cargo builds everything'
                    ])

            marker.write_bytes(git(app, 'rev-parse', 'HEAD').encode() + b'\n')
            checkout.write_bytes(checkout.read_bytes().ljust(64 * 1024 + 1, b'\n'))
            cases = [('exceeds 64 KiB', None), ('cannot be read', Path.mkdir)]
            if hasattr(os, 'mkfifo'):
                cases.insert(1, ('cannot be read', os.mkfifo))
            for reason, replace in cases:
                with self.subTest(reason=reason, replace=replace):
                    if replace:
                        checkout.unlink()
                        replace(checkout)
                    out = self.run_step(app, 'restore')
                    warnings = [line for line in out.splitlines() if line.startswith('::warning::')]
                    self.assertEqual(warnings, [f'::warning::cache marker {checkout.relative_to(app)} {reason}'])
                    self.assertEqual((app / 'kept.rs').stat().st_mtime, before)


if __name__ == '__main__':
    unittest.main()

"""actions/restore-mtimes: after a restore, only the files that changed since the recorded commit
look new to Cargo, and the external checkouts look old only while they are at the recorded
commits."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
STEP = yaml.load((ROOT / 'actions/restore-mtimes/action.yml').read_text(), Loader=yaml.BaseLoader)['runs']['steps'][0]
OLD = 978307200


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'init.defaultBranch=main',
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, text):
    Path(repo, name).write_text(text)
    git(repo, 'add', name)
    git(repo, 'commit', '-qm', name)


class RestoreMtimesTests(unittest.TestCase):
    def run_step(self, cwd, mode):
        result = subprocess.run(['bash', '--noprofile', '--norc', '-c', STEP['run']], cwd=cwd,
                                capture_output=True, text=True, env={**os.environ, 'MODE': mode})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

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
            Path(app, '.git/info/exclude').write_text('craft-fonts\n.ci-cache-meta\n')
            self.run_step(app, 'record')
            git(app, 'push', '-q', 'origin', 'HEAD:main')
            commit(app, 'changed.rs', 'c')

            self.run_step(app, 'restore')
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, OLD)
            self.assertGreater(os.stat(app / 'changed.rs').st_mtime, OLD)
            self.assertEqual(os.stat(fonts / 'font.ttf').st_mtime, OLD)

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
            self.assertIn('no cache marker', self.run_step(tmp, 'restore'))
            self.assertGreater(os.stat(Path(tmp, 'kept.rs')).st_mtime, OLD)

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
            control_out = self.run_step(app, 'restore')
            self.assertNotIn('cannot be fetched', control_out)
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, OLD)
            # Corrupt marker: leaves current mtime untouched and reports fetch failure.
            fresh = Path(app, 'kept.rs').stat().st_mtime + 100
            os.utime(app / 'kept.rs', (fresh, fresh))
            before = os.stat(app / 'kept.rs').st_mtime
            (app / '.ci-cache-meta' / 'commit').write_text('not-a-valid-sha\ntruncated\n', encoding='utf-8')
            out = self.run_step(app, 'restore')
            self.assertEqual(os.stat(app / 'kept.rs').st_mtime, before)
            self.assertNotIn('no cache marker', out)
            self.assertIn('cannot be fetched', out)


if __name__ == '__main__':
    unittest.main()

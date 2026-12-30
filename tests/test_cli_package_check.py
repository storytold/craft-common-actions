"""The RFC-0018 package check: completions and one man page per subcommand in a Linux or FreeBSD package."""
from pathlib import Path
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('check_cli_package', ROOT / 'actions/cli-package-check/check_cli_package.py')
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)
ACTION = yaml.load((ROOT / 'actions/cli-package-check/action.yml').read_text(), Loader=yaml.BaseLoader)

FULL = [
    'usr/bin/app-cli',
    'usr/share/bash-completion/completions/app-cli',
    'usr/share/zsh/site-functions/_app-cli',
    'usr/share/fish/vendor_completions.d/app-cli.fish',
    'usr/share/man/man1/app-cli.1.gz',
    'usr/share/man/man1/app-cli-convert.1.gz',
    'usr/share/man/man1/app-cli-info.1.gz',
]


def run(argv, listing):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = CHECK.main(argv, stdin=io.StringIO('\n'.join(listing)))
    return code, out.getvalue(), err.getvalue()


class MissingFiles(unittest.TestCase):
    def test_a_trailing_space_is_part_of_the_name(self):
        paths = [p + ' ' if p.endswith('app-cli.1.gz') else p for p in FULL]
        self.assertEqual(CHECK.missing_files(paths, 'app-cli', []),
                         ['man page man/man1/app-cli.1'])

    def test_a_complete_package_has_nothing_missing(self):
        self.assertEqual(CHECK.missing_files(FULL, 'app-cli', ['convert', 'info']), [])

    def test_each_missing_file_is_named(self):
        for dropped, text in [
            ('bash-completion', 'bash completion'),
            ('zsh/site-functions', 'zsh completion'),
            ('fish/vendor_completions.d', 'fish completion'),
            ('man1/app-cli.1', 'man page man/man1/app-cli.1'),
            ('man1/app-cli-info.1', 'man page man/man1/app-cli-info.1'),
        ]:
            with self.subTest(dropped=dropped):
                paths = [p for p in FULL if dropped not in p]
                missing = CHECK.missing_files(paths, 'app-cli', ['convert', 'info'])
                self.assertEqual(len(missing), 1)
                self.assertIn(text, missing[0])

    def test_a_subcommand_without_a_man_page_is_missing_only_when_listed(self):
        self.assertEqual(CHECK.missing_files(FULL, 'app-cli', []), [])
        self.assertEqual(len(CHECK.missing_files(FULL, 'app-cli', ['run'])), 1)

    def test_freebsd_paths_under_usr_local_and_other_compressions_match(self):
        paths = ['/usr/local/' + p.removeprefix('usr/').replace('.1.gz', '.1.zst') for p in FULL]
        self.assertEqual(CHECK.missing_files(paths, 'app-cli', ['convert', 'info']), [])

    def test_a_freebsd_tarball_keeps_man_pages_under_man_man1(self):
        paths = [p.replace('usr/share/man/', 'man/') for p in FULL]
        self.assertEqual(CHECK.missing_files(paths, 'app-cli', ['convert', 'info']), [])

    def test_another_clis_files_do_not_count(self):
        paths = [p.replace('app-cli', 'other-cli') for p in FULL]
        self.assertEqual(len(CHECK.missing_files(paths, 'app-cli', ['convert'])), 5)

    def test_a_cli_name_with_a_dot_is_not_a_pattern(self):
        paths = [p.replace('app-cli', 'appXcli') for p in FULL]
        self.assertEqual(len(CHECK.missing_files(paths, 'app.cli', [])), 4)

    def test_a_directory_entry_is_not_a_file(self):
        self.assertEqual(len(CHECK.missing_files(['usr/share/man/man1/app-cli.1/'], 'app-cli', [])), 4)


class Command(unittest.TestCase):
    def test_a_complete_list_passes(self):
        code, out, _ = run(['--cli', 'app-cli', '--subcommand', 'convert'], FULL)
        self.assertEqual(code, 0)
        self.assertIn('2 man pages', out)

    def test_a_subcommand_named_twice_counts_once(self):
        # The action joins `subcommands` with the ones `binary --help` lists, so a name can repeat.
        once = run(['--cli', 'app-cli', '--subcommand', 'convert'], FULL)
        twice = run(['--cli', 'app-cli', '--subcommand', 'convert', '--subcommand', 'convert'], FULL)
        self.assertEqual(twice, once)

    def test_a_missing_file_fails_and_is_named(self):
        code, _, err = run(['--cli', 'app-cli'], FULL[:3])
        self.assertEqual(code, 1)
        self.assertIn('fish completion', err)
        self.assertIn('man page man/man1/app-cli.1', err)

    def test_a_subcommand_without_a_man_page_fails(self):
        code, _, err = run(['--cli', 'app-cli', '--subcommand', 'info', '--subcommand', 'run'], FULL)
        self.assertEqual(code, 1)
        self.assertIn('app-cli-run.1', err)
        self.assertNotIn('app-cli-info.1', err)

    def test_an_empty_list_fails_rather_than_passing(self):
        code, _, err = run(['--cli', 'app-cli'], [])
        self.assertEqual(code, 1)
        self.assertIn('empty', err)


def run_action(package, subcommands='', path_prefix=''):
    """Run the action's shell step as CI does, with the inputs it reads from the environment."""
    env = {**os.environ,
           'CHECK_PATH': str(ROOT / 'actions/cli-package-check/check_cli_package.py'),
           'PACKAGE': package, 'CLI': 'app-cli', 'SUBCOMMANDS': subcommands, 'BINARY': ''}
    if path_prefix:
        env['PATH'] = path_prefix + os.pathsep + env['PATH']
    return subprocess.run(['bash', '-c', ACTION['runs']['steps'][0]['run']], env=env,
                          capture_output=True, text=True)


def build_deb(directory, paths):
    """A minimal .deb that installs an empty file at each path."""
    root = Path(directory) / 'root'
    (root / 'DEBIAN').mkdir(parents=True)
    (root / 'DEBIAN').chmod(0o755)  # dpkg-deb refuses a control directory that a umask has narrowed
    (root / 'DEBIAN/control').write_text(
        'Package: app-cli\nVersion: 1.0\nArchitecture: all\nMaintainer: Test <test@example.invalid>\n'
        'Description: fixture\n')
    for p in paths:
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).touch()
    deb = Path(directory) / 'app-cli.deb'
    subprocess.run(['dpkg-deb', '--build', '--root-owner-group', str(root), str(deb)],
                   check=True, capture_output=True)
    return str(deb)


def fake_rpm(directory, listing):
    """A stand-in for `rpm -qp --qf ... PACKAGE` that prints the listing in rpm's `mode path` format.
    The package file is the listing itself, so the action's own parsing is what the test checks."""
    package = Path(directory) / 'app-cli.rpm'
    package.write_text('\n'.join(listing) + '\n')
    shim = Path(directory) / 'bin' / 'rpm'
    shim.parent.mkdir(exist_ok=True)
    shim.write_text('#!/bin/sh\ncat "$4"\n')
    shim.chmod(0o755)
    return str(package), str(shim.parent)


def rpm_listing(paths):
    return [f'-rw-r--r-- 0 /{p}' for p in paths]


class DebPackage(unittest.TestCase):
    def setUp(self):
        if not shutil.which('dpkg-deb'):
            self.fail('dpkg-deb is needed for the .deb fixture')
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_a_complete_deb_passes(self):
        deb = build_deb(self.dir.name, FULL)
        result = run_action(deb, 'convert info')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('completions', result.stdout)

    def test_a_deb_missing_a_completion_fails_and_is_named(self):
        deb = build_deb(self.dir.name, [p for p in FULL if 'site-functions' not in p])
        result = run_action(deb, 'convert info')
        self.assertEqual(result.returncode, 1)
        self.assertIn('zsh completion', result.stderr)


class RpmPackage(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_a_complete_rpm_passes(self):
        package, shim = fake_rpm(self.dir.name, rpm_listing(FULL))
        result = run_action(package, 'convert info', path_prefix=shim)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_rpm_missing_a_man_page_fails_and_is_named(self):
        package, shim = fake_rpm(self.dir.name, rpm_listing([p for p in FULL if 'app-cli-info' not in p]))
        result = run_action(package, 'convert info', path_prefix=shim)
        self.assertEqual(result.returncode, 1)
        self.assertIn('man page man/man1/app-cli-info.1', result.stderr)

    def test_a_directory_named_like_a_man_page_does_not_count(self):
        listing = [p for p in rpm_listing(FULL) if 'app-cli.1' not in p]
        listing.append('drwxr-xr-x 0 /usr/share/man/man1/app-cli.1.gz')
        package, shim = fake_rpm(self.dir.name, listing)
        result = run_action(package, '', path_prefix=shim)
        self.assertEqual(result.returncode, 1)
        self.assertIn('man page man/man1/app-cli.1', result.stderr)


    def test_a_ghost_man_page_does_not_count(self):
        listing = [p for p in rpm_listing(FULL) if 'app-cli.1' not in p]
        listing.append('-rw-r--r-- 64 /usr/share/man/man1/app-cli.1.gz')
        package, shim = fake_rpm(self.dir.name, listing)
        result = run_action(package, '', path_prefix=shim)
        self.assertEqual(result.returncode, 1)
        self.assertIn('man page man/man1/app-cli.1', result.stderr)


class ActionFile(unittest.TestCase):
    def test_inputs_reach_the_script_only_through_env(self):
        for step in ACTION['runs']['steps']:
            self.assertNotIn('${{', step['run'])

    def test_every_input_is_read(self):
        env = ACTION['runs']['steps'][0]['env']
        used = ' '.join(env.values())
        for name in ACTION['inputs']:
            self.assertIn(f'inputs.{name}', used)

    def test_the_script_opens_no_file_and_starts_no_process(self):
        source = (ROOT / 'actions/cli-package-check/check_cli_package.py').read_text()
        for word in ('subprocess', 'open(', 'os.system'):
            self.assertNotIn(word, source)


if __name__ == '__main__':
    unittest.main()

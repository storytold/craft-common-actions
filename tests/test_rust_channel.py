"""actions/rust-channel: a checkout's rust-toolchain.toml decides what a job installs."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'actions/rust-channel'))
import channel  # noqa: E402

FULL = '''# the release jobs install what cargo uses
[toolchain]
channel = "1.100.0"
components = [
  "clippy",   # the lints the gate runs
  "rustfmt",
]
targets = ["wasm32-unknown-unknown", 'aarch64-apple-darwin']
profile = "minimal"

[other]
channel = "ignored"
'''


class RustChannelTests(unittest.TestCase):
    def file(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / 'rust-toolchain.toml'
        if text is not None:
            path.write_text(text)
        return path

    def test_without_a_file_the_callers_values_are_used(self):
        self.assertEqual(channel.resolve(self.file(None), 'stable', 'a, b', ''), ('stable', 'a,b', ''))

    def test_the_files_channel_wins_and_targets_and_components_merge(self):
        path = self.file('[toolchain]\nchannel = "1.100.0"\ncomponents = ["clippy", "rustfmt"]\ntargets = ["wasm32-unknown-unknown"]\n')
        self.assertEqual(
            channel.resolve(path, 'stable', 'aarch64-apple-darwin, wasm32-unknown-unknown', 'clippy'),
            ('1.100.0', 'wasm32-unknown-unknown,aarch64-apple-darwin', 'clippy,rustfmt'),
        )

    def test_the_file_is_read_as_utf_8_in_every_locale(self):
        path = self.file(None)
        path.write_text('# \u00c1\n[toolchain]\nchannel = "1.100.0"\n', encoding='utf-8')
        # Windows runners read text as cp1252, which has no character for the comment's second byte.
        with mock.patch.object(Path, 'read_text', autospec=True,
                               side_effect=lambda self, encoding='cp1252': self.read_bytes().decode(encoding)):
            self.assertEqual(channel.resolve(path, 'stable', '', '')[0], '1.100.0')

    def test_a_file_without_a_channel_keeps_the_callers_toolchain(self):
        self.assertEqual(channel.resolve(self.file('[toolchain]\nprofile = "minimal"\n'), 'stable', '', '')[0], 'stable')

    def test_the_fallback_reader_reads_a_file_spread_over_lines(self):
        # The ubuntu-22.04 runners run Python 3.10, which has no `tomllib`: the release jobs must
        # still install the file's toolchain.
        self.assertEqual(channel.parse_minimal(FULL)['channel'], '1.100.0')
        self.assertEqual(channel.parse_minimal(FULL)['components'], ['clippy', 'rustfmt'])
        self.assertEqual(channel.parse_minimal(FULL)['targets'], ['wasm32-unknown-unknown', 'aarch64-apple-darwin'])

    @unittest.skipIf(channel.tomllib is None, 'no tomllib to compare against')
    def test_the_fallback_reader_agrees_with_tomllib(self):
        expected = channel.tomllib.loads(FULL)['toolchain']
        for key in ('channel', 'components', 'targets', 'profile'):
            self.assertEqual(channel.parse_minimal(FULL)[key], expected[key], key)

    def test_without_tomllib_the_resolution_still_reads_the_file(self):
        path = self.file(FULL)
        with mock.patch.object(channel, 'tomllib', None):
            self.assertEqual(
                channel.resolve(path, 'stable', 'wasm32-unknown-unknown', ''),
                ('1.100.0', 'wasm32-unknown-unknown,aarch64-apple-darwin', 'clippy,rustfmt'),
            )

    def test_a_key_written_as_one_string_is_one_entry(self):
        path = self.file('[toolchain]\ntargets = "wasm32-unknown-unknown"\n')
        self.assertEqual(channel.resolve(path, 'stable', '', '')[1], 'wasm32-unknown-unknown')

    def test_the_table_name_may_be_spaced_or_quoted(self):
        for header in ('[ toolchain ]', '["toolchain"]', "['toolchain']"):
            self.assertEqual(channel.parse_minimal(f'{header}\nchannel = "1.100.0"\n')['channel'], '1.100.0', header)
        # A nested table and an array table are other tables.
        for header in ('[toolchain.x]', '[[toolchain]]'):
            self.assertEqual(channel.parse_minimal(f'{header}\nchannel = "1.100.0"\n'), {}, header)

    def test_a_quoted_key_is_read(self):
        self.assertEqual(channel.parse_minimal('[toolchain]\n"channel" = "1.100.0"\n')['channel'], '1.100.0')

    def test_a_multi_line_string_keeps_its_lines(self):
        # TOML writes a value over several lines like this; the reader must not store it empty.
        text = '[toolchain]\nchannel = """\nnightly-2024-01-01"""\n'
        self.assertEqual(channel.parse_minimal(text)['channel'], 'nightly-2024-01-01')
        if channel.tomllib is not None:
            self.assertEqual(channel.tomllib.loads(text)['toolchain']['channel'], 'nightly-2024-01-01')
        literal = "[toolchain]\nchannel = '''\nnightly-2024-01-01'''\n"
        self.assertEqual(channel.parse_minimal(literal)['channel'], 'nightly-2024-01-01')

    def test_a_hash_inside_a_multi_line_string_is_content(self):
        self.assertEqual(channel.parse_minimal('[toolchain]\nchannel = """\nnightly#1"""\n')['channel'], 'nightly#1')

    def test_a_multi_line_string_in_another_table_is_not_a_header(self):
        # The ignored table's string contains what looks like this table: it is content.
        text = '[toolchain]\nchannel = "stable"\n\n[other]\nnotes = \'\'\'\n[toolchain]\nchannel = "nightly"\n\'\'\'\n'
        self.assertEqual(channel.parse_minimal(text)['channel'], 'stable')

    def test_a_closing_delimiter_may_be_followed_by_a_comment(self):
        text = '[toolchain]\nchannel = """stable"""  # the release line\ntargets = ["wasm32-unknown-unknown"]\n'
        parsed = channel.parse_minimal(text)
        self.assertEqual(parsed['channel'], 'stable')
        self.assertEqual(parsed['targets'], ['wasm32-unknown-unknown'])

    def test_a_multi_line_string_that_never_closes_is_reported(self):
        with self.assertRaises(SystemExit):
            channel.parse_minimal('[toolchain]\nchannel = """stable\n')

    def test_an_unterminated_string_is_reported(self):
        # Half a value must not become a toolchain: `tomllib` rejects this file too.
        with self.assertRaises(SystemExit):
            channel.parse_minimal('[toolchain]\nchannel = "nightly\n')

    def test_a_quote_escaped_by_a_backslash_does_not_close_the_string(self):
        with self.assertRaises(SystemExit):
            channel.parse_minimal('[toolchain]\nchannel = "nightly\\"\n')
        # A literal string has no escapes, so the same shape closes it.
        self.assertEqual(channel.parse_minimal("[toolchain]\nchannel = 'nightly\\'\n")['channel'], 'nightly\\')

    def test_an_array_element_that_never_closes_is_reported(self):
        with self.assertRaises(SystemExit):
            channel.parse_minimal('[toolchain]\ntargets = ["wasm32-unknown-unknown", "aarch64-apple-darwin]\n')

    def test_an_array_may_end_with_a_comma(self):
        self.assertEqual(
            channel.parse_minimal('[toolchain]\ntargets = ["wasm32-unknown-unknown", "aarch64-apple-darwin",]\n')['targets'],
            ['wasm32-unknown-unknown', 'aarch64-apple-darwin'],
        )

    def test_an_array_element_may_hold_a_comma(self):
        self.assertEqual(channel.parse_minimal('[toolchain]\ntargets = ["a,b", "c"]\n')['targets'], ['a,b', 'c'])

    def test_an_unterminated_array_is_reported(self):
        with self.assertRaises(SystemExit):
            channel.parse_minimal('[toolchain]\ntargets = ["wasm32-unknown-unknown"\n')

    def test_the_fallback_reader_reports_a_toolchain_it_cannot_read(self):
        for text in ('toolchain = { path = "/x" }\n', 'toolchain.path = "/x"\n', '"toolchain" . channel = "beta"\n',
                     '"toolch\\u0061in".path = "/x"\n', '["toolch\\u0061in"]\npath = "/x"\n',
                     '[toolchain]\n"p\\u0061th" = "/x"\n', '1.98.0\n\n', '[toolchain]\nstable\n'):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                channel.parse_minimal(text)
        # Other tables and keys are not the toolchain's.
        text = 'toolchain-notes = "x"\n[other]\ntoolchain = { path = "/x" }\nlist = [\n  "a",\n]\n[toolchain]\nchannel = "beta"\n'
        self.assertEqual(channel.parse_minimal(text), {'channel': 'beta'})

    def test_a_release_channel_may_carry_a_date_and_a_host(self):
        for name in ('stable', 'beta', 'nightly', '1.99', '1.100.0', '1.100.0-beta.2', 'nightly-2026-12-01',
                     'stable-x86_64-pc-windows-msvc', 'nightly-2026-12-01-aarch64-apple-darwin'):
            with self.subTest(channel=name):
                self.assertEqual(channel.resolve(self.file(f'[toolchain]\nchannel = "{name}"\n'), 'other', '', '')[0], name)

    def test_a_channel_that_is_not_a_release_channel_is_refused(self):
        for value in ("''", "'/work/app/toolchain'", "'./toolchain'", "'..'", "'C:\\toolchain'", "'stable/../../app'",
                      "'stable/'", "'-stable'", "'+stable'", "'my-toolchain'", "'stable beta'", "' stable'",
                      '"stable\\n"', '"stable\\ntargets=x"', '"stable\\r"', '"stable\\u0000"', '"stable\\u2028x"', '1.99', '["stable"]'):
            for reader in {channel.tomllib, None}:
                with self.subTest(value=value, reader=reader), mock.patch.object(channel, 'tomllib', reader):
                    with self.assertRaises(SystemExit):
                        channel.resolve(self.file(f'[toolchain]\nchannel = {value}\n'), 'stable', '', '')

    def test_a_toolchain_named_by_its_path_is_refused(self):
        with self.assertRaises(SystemExit):
            channel.resolve(self.file("[toolchain]\npath = '/work/app/toolchain'\n"), 'stable', '', '')

    def test_a_target_or_component_that_is_not_a_plain_name_is_refused(self):
        for key in ('targets', 'components'):
            for value in ('["a", "b\\nc=d"]', '["a b"]', '["../a"]', '["-a"]', '"a,b"', '{ a = "b" }', '[1]', '1', 'false', '0'):
                for reader in {channel.tomllib, None}:
                    with self.subTest(key=key, value=value, reader=reader), mock.patch.object(channel, 'tomllib', reader), \
                            self.assertRaises(SystemExit):
                        channel.resolve(self.file(f'[toolchain]\n{key} = {value}\n'), 'stable', '', '')
        path = self.file('[toolchain]\ntargets = ["thumbv8m.main-none-eabi"]\ncomponents = ["rust-src"]\n')
        self.assertEqual(channel.resolve(path, 'stable', '', '')[1:], ('thumbv8m.main-none-eabi', 'rust-src'))


class StepTests(unittest.TestCase):
    """The action's script, as its step runs it."""

    def run_step(self, files, folder='.'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            output = root / 'output'
            result = subprocess.run([sys.executable, str(ROOT / 'actions/rust-channel/channel.py')], cwd=root / folder,
                                    capture_output=True, text=True,
                                    env={**os.environ, 'GITHUB_OUTPUT': str(output), 'GITHUB_ACTIONS': 'true',
                                         'INPUT_TOOLCHAIN': 'beta', 'INPUT_TARGETS': '', 'INPUT_COMPONENTS': ''})
            return result, output.read_text().splitlines() if output.exists() else []

    def test_the_file_is_chosen_and_read_as_rustup_does(self):
        toml = '[toolchain]\nchannel = "1.99.1"\n'
        cases = (
            ({'app/rust-toolchain': '1.98.0\n'}, '1.98.0'),
            ({'app/rust-toolchain': toml}, '1.99.1'),
            # The older name comes first in one folder, and a nearer folder before a farther one.
            ({'app/rust-toolchain': '1.98.0', 'app/rust-toolchain.toml': toml}, '1.98.0'),
            ({'rust-toolchain': '1.98.0\n', 'app/rust-toolchain.toml': toml}, '1.99.1'),
            ({'rust-toolchain': '1.98.0\n', 'app/main.rs': ''}, '1.98.0'),
            ({'app/main.rs': ''}, 'beta'),
        )
        for files, expected in cases:
            with self.subTest(files=files):
                result, output = self.run_step(files, 'app')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, [f'toolchain={expected}', 'targets=', 'components='])

    def test_a_refused_file_writes_no_output_and_one_line_of_log(self):
        for files in ({'rust-toolchain': '/work/app/toolchain\n'}, {'rust-toolchain': ''},
                      {'rust-toolchain.toml': 'stable\n'},
                      {'rust-toolchain.toml': 'toolchain = "stable"\n'},
                      {'rust-toolchain.toml': '[toolchain]\nchannel = "stable\\n::warning::x"\n'},
                      {'rust-toolchain.toml': '[toolchain]\ntargets = ["a\\n::warning::x"]\n'}):
            with self.subTest(files=files):
                result, output = self.run_step(files)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(output, [])
                self.assertEqual(result.stdout, '')
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertTrue(result.stderr.startswith('::error::rust-toolchain'), result.stderr)

    def test_an_error_line_keeps_what_it_quotes_on_one_line(self):
        with mock.patch.dict(os.environ, GITHUB_ACTIONS='true'):
            self.assertEqual(channel.error_line('50%\r\n::warning::x'), '::error::50%25%0D%0A::warning::x')


@unittest.skipUnless(shutil.which('bash') and shutil.which('python3'), 'requires bash and python3')
class InstallTests(unittest.TestCase):
    """install.sh, with a stand-in rustup that records its arguments."""

    def install(self, folder, files):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            tools = root / 'tools'
            tools.mkdir()
            (tools / 'rustup').write_text('#!/bin/sh\necho "$*" >> "$CALLS"\n')
            (tools / 'rustup').chmod(0o755)
            (root / folder).mkdir(parents=True, exist_ok=True)
            calls, output = root / 'calls', root / 'output'
            result = subprocess.run(
                ['bash', str(ROOT / 'actions/rust-channel/install.sh')], cwd=root / folder, capture_output=True, text=True,
                env={**os.environ, 'PATH': f'{tools}{os.pathsep}{os.environ["PATH"]}', 'CALLS': str(calls),
                     'GITHUB_OUTPUT': str(output)})
            # The calling step's outputs are its own.
            self.assertFalse(output.exists())
            return result, calls.read_text().splitlines() if calls.exists() else []

    def test_installs_the_channel_of_the_nearest_file(self):
        nested = {'rust-toolchain.toml': '[toolchain]\nchannel = "1.99.1"\n',
                  'app/rust-toolchain.toml': '[toolchain]\nchannel = "beta"\n'}
        for folder, files, expected in (('app', {}, 'stable'), ('app/crates/core', nested, 'beta'), ('other', nested, '1.99.1'),
                                        ('app', {'app/rust-toolchain': '1.98.0\n'}, '1.98.0')):
            with self.subTest(folder=folder, files=list(files)):
                result, calls = self.install(folder, files)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [f'toolchain install {expected} --profile minimal --no-self-update'])

    def test_a_file_that_cannot_be_read_installs_nothing(self):
        for channel_line in ('channel = "stable', 'channel = "/work/app/toolchain"', 'path = "/work/app/toolchain"'):
            with self.subTest(channel_line):
                result, calls = self.install('app', {'rust-toolchain.toml': f'[toolchain]\n{channel_line}\n'})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])


class InstallOrderTests(unittest.TestCase):
    """rustup does not update the stable release of a runner image, so a job that runs cargo without
    installing the channel compiles with an older release than one that installs it."""

    INSTALL = re.compile(r'rustup toolchain install|rust-channel/install\.sh')
    HOST_BUILDS = ('freebsd-host-build', 'windows-cross-build')
    INSTALL_ACTIONS = ('dtolnay-rust-toolchain@', '/actions/gate-setup', *(f'/actions/{name}' for name in HOST_BUILDS))
    # cargo or rustc at the start of a command, under `timeout` too, or in a Python argument list.
    COMMAND = re.compile(r'''(?m)(?:^|[;|&({]|\b(?:if|then|do)\b|\btimeout \S+)\s*(?:\w+=\S*\s+)*(?:cargo|rustc)\s+[-+a-z]'''
                         r'''|["'](?:cargo|rustc)["'],''')

    def test_every_job_that_runs_cargo_on_the_runner_installs_the_channel_first(self):
        jobs = {}
        for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
            workflow = yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
            jobs.update({f'{path.name} {name}': job.get('steps', []) for name, job in workflow['jobs'].items()})
        for name in self.HOST_BUILDS:
            action = yaml.load((ROOT / f'actions/{name}/action.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
            jobs[name] = action['runs']['steps']
        found = 0
        for name, steps in jobs.items():
            # The FreeBSD guests install Rust when they are made.
            script = '\n'.join(
                'rustup toolchain install' if any(action in step.get('uses', '') for action in self.INSTALL_ACTIONS)
                else re.sub(r'(?m)^\s*#.*$', '', step.get('run', ''))
                for step in steps if not step.get('shell', '').startswith('freebsd'))
            command = self.COMMAND.search(script)
            if command is None:
                continue
            found += 1
            with self.subTest(job=name, command=script[command.start():].strip().splitlines()[0]):
                install = self.INSTALL.search(script)
                self.assertIsNotNone(install, 'installs no toolchain')
                self.assertLess(install.start(), command.start())
        self.assertGreater(found, 0)


if __name__ == '__main__':
    unittest.main()

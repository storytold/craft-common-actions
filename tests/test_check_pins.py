"""The pinned-commit check, run on small checkouts with a stand-in GitHub API."""
from contextlib import redirect_stdout
from pathlib import Path
import email.message
import hashlib
import http.client
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request
import urllib.response

ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = ROOT / 'actions/check-pins'

sys.path.insert(0, str(ACTION_DIR))
import check_pins  # noqa: E402
from check_pins import ApiError, GitHub, main  # noqa: E402

MERGED = 'a' * 40
OPEN_HEAD = '2d57eb587d2aca5d58b965ff48a5a59e435f08cf'
OTHER = 'c' * 40
EMITTED = 'e' * 40


def lock(*sources):
    packages = ''.join(f'\n[[package]]\nname = "dep{i}"\nversion = "1.0.0"\nsource = "{source}"\n'
                       for i, source in enumerate(sources))
    return f'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n{packages}'


class TruncatedBody(io.RawIOBase):
    """A response body that ends before its declared length."""

    def read(self, *args):
        raise http.client.IncompleteRead(b'')


class FakeApi:
    """Answers GET paths from a table: a dict or list is the JSON answer, an int is an HTTP error
    with that status, 'rate-limited' and 'secondary-rate-limited' are GitHub's 403 rate-limit
    answers (by header and by message), 'truncated-403' is a 403 whose body cannot be read,
    'truncated' is a body that ends early, a tuple holds one such answer per request for its key in
    turn, and a path not in the table is a 404. A key matches its path without the query, or, ending
    in `/`, every path under it. Records every path asked for."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        for key, answer in self.answers.items():
            if path.split('?')[0] == key or (key.endswith('/') and path.startswith(key)):
                if isinstance(answer, tuple):
                    asked = sum(1 for c in self.calls if c.split('?')[0] == key or (key.endswith('/') and c.startswith(key)))
                    answer = answer[min(asked, len(answer)) - 1]
                if answer == 'rate-limited':
                    message = io.BytesIO(b'{"message": "API rate limit exceeded for installation."}')
                    raise urllib.error.HTTPError(path, 403, 'rate limit', {'x-ratelimit-remaining': '0'}, message)
                if answer == 'truncated':
                    raise http.client.IncompleteRead(b'{"sha"')
                if answer == 'truncated-403':
                    raise urllib.error.HTTPError(path, 403, 'Forbidden', {}, TruncatedBody())
                if answer == 'secondary-rate-limited':
                    message = io.BytesIO(b'{"message": "You have exceeded a secondary rate limit."}')
                    raise urllib.error.HTTPError(path, 403, 'Forbidden', {'x-ratelimit-remaining': '4999'}, message)
                if isinstance(answer, int):
                    raise urllib.error.HTTPError(path, answer, 'error', {}, None)
                if key == '/search/issues':
                    # The search sends one page of per_page items (GitHub's default is 30).
                    query = urllib.parse.parse_qs(path.partition('?')[2])
                    size = int(query.get('per_page', ['30'])[0])
                    page = int(query.get('page', ['1'])[0])
                    return {**answer, 'items': answer['items'][(page - 1) * size:page * size]}
                return answer
        raise urllib.error.HTTPError(path, 404, 'Not Found', {}, None)


def tip(repo, branch):
    return hashlib.sha1(f'{repo}:{branch}'.encode()).hexdigest()


def branch_answer(repo, branch):
    return {f'/repos/{repo}/branches/{urllib.parse.quote(branch, safe="")}': {'name': branch, 'commit': {'sha': tip(repo, branch)}}}


def compare(repo, branch, sha, status):
    """The branch's tip, and GitHub's compare status of the tip and sha (None: a 404)."""
    answers = branch_answer(repo, branch)
    if status:
        answers[f'/repos/{repo}/compare/{tip(repo, branch)}...{sha}'] = {'status': status}
    return answers


def open_pull(repo, number, head, base='next'):
    return {'/search/issues': {'items': [{'number': number, 'pull_request': {}}]},
            f'/repos/{repo}/pulls/{number}': {'state': 'open', 'head': {'sha': head}, 'base': {'ref': base}}}


def default_branch(repo, branch='main'):
    return {f'/repos/{repo}': {'default_branch': branch}}


class CheckPinsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sleeps = []
        environment = {key: value for key, value in os.environ.items()
                       if key not in ('GITHUB_ACTIONS', 'GITHUB_WORKSPACE', 'GITHUB_API_URL')}
        self.env = patch.dict(os.environ, environment, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def run_check(self, answers, *args):
        fake = FakeApi(answers)
        api = GitHub(opener=fake, sleep=self.sleeps.append)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(['--directory', str(self.root), *args], api=api)
        return code, output.getvalue(), fake.calls

    def test_commits_on_their_branches_pass_and_each_is_asked_about_once(self):
        source = f'git+https://github.com/storytold/craft-libs?rev={MERGED}#{MERGED}'
        self.write('Cargo.lock', lock(source, source, source))
        self.write('Cargo.toml', f'[workspace.dependencies]\ncraft-pdf = {{ git = "https://github.com/storytold/craft-libs", rev = "{MERGED}" }}\n')
        self.write('apps/web/Cargo.toml', f'[dependencies]\ncraft-web = {{ git = "https://github.com/storytold/craft-libs", rev = "{MERGED}" }}\n')
        answers = {**default_branch('storytold/craft-libs'), **compare('storytold/craft-libs', 'main', MERGED, 'behind')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)
        self.assertIn('is merged into its integration branch', output)

    def test_an_open_pull_requests_head_fails_and_names_the_pull_request(self):
        source = f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'
        self.write('Cargo.lock', lock(source, source))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), **open_pull('storytold/egui', 127, OPEN_HEAD)}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count('Cargo.lock:'), 1, output)
        self.assertIn(f'Cargo.lock: storytold/egui@{OPEN_HEAD[:10]} is not on next', output)
        self.assertIn('(head of open egui#127: merge it first, then pin its merge commit)', output)

    def test_a_pull_request_into_another_branch_is_named_without_merge_advice(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), **open_pull('storytold/egui', 128, OPEN_HEAD, 'main')}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#128, which targets main, not next)', output)
        self.assertNotIn('merge it first', output)

    def test_a_constant_built_from_more_than_a_literal_is_not_checked_as_the_literal(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + MERGED + '".split_at(1).1;\n')
        code, output, calls = self.run_check(compare('storytold/egui', 'next', MERGED, 'behind'),
                                             '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('src/fork.rs: REV is not a string literal to check', output)
        self.assertEqual(calls, [])

    def test_a_raw_identifier_declaration_is_checked(self):
        self.write('src/fork.rs', '#[cfg(windows)]\npub const REV: &str = "' + MERGED + '";\n'
                   '#[cfg(not(windows))]\npub const r#REV: &str = "' + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_a_manifest_rev_that_is_not_a_full_hash_fails_without_a_request(self):
        for rev in ('v1.0.0+patch', 'next', 'refs/heads/main', MERGED[:12], MERGED.upper(), 'HEAD~1', f'{MERGED}^{{commit}}'):
            with self.subTest(rev=rev):
                self.write('Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{rev}" }}\n')
                # GitHub would say the rev is on main; it is not asked.
                answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', urllib.parse.quote(rev, safe=''), 'behind')}
                code, output, calls = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn(f'Cargo.toml: dependencies.x has a rev that is not a full commit hash '
                              f'(40 lowercase hexadecimal digits): {rev!r}', output)
                self.assertEqual(calls, [])

    def test_a_git_dependency_with_no_rev_fails_without_a_request(self):
        for spec in ('branch = "next"', 'tag = "v1.0"', ''):
            with self.subTest(spec=spec):
                self.write('Cargo.toml', f'[patch.crates-io]\nx = {{ git = "https://github.com/storytold/x", {spec} }}\n'.replace(',  }', ' }'))
                code, output, calls = self.run_check(default_branch('storytold/x'))
                self.assertEqual(code, 1, output)
                self.assertIn('Cargo.toml: patch.crates-io.x is a git dependency with no rev; pin it with rev = a full commit hash',
                              output)
                self.assertEqual(calls, [])

    def test_a_git_value_that_is_not_a_string_is_not_quoted(self):
        self.write('Cargo.toml', f'[dependencies]\nx = {{ git = ["https://user:secret@github.com/storytold/x"], rev = "{MERGED}" }}\n')
        code, output, calls = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('from a git value that is not a URL string, which is not a GitHub repository', output)
        self.assertNotIn('secret', output)
        self.assertEqual(calls, [])

    def test_a_patch_source_url_is_shown_without_its_credentials(self):
        self.write('Cargo.toml', '[patch."https://user:secret@github.com/storytold/egui"]\n'
                   'egui = { git = "https://github.com/storytold/egui", branch = "next" }\n')
        code, output, calls = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('Cargo.toml: patch.https://github.com/storytold/egui.egui is a git dependency with no rev', output)
        self.assertNotIn('secret', output)
        self.assertEqual(calls, [])

    def test_a_full_hash_rev_is_still_compared(self):
        self.write('Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{MERGED}" }}\n')
        code, output, calls = self.run_check({**default_branch('storytold/x'), **compare('storytold/x', 'main', MERGED, 'behind')})
        self.assertEqual(code, 0, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)

    def test_a_constant_that_is_not_a_full_hash_fails_without_a_request(self):
        for value in ('next', 'v1.0', MERGED[:12], MERGED.upper()):
            with self.subTest(value=value):
                self.write('src/fork.rs', f'pub const REV: &str = "{value}";\n')
                code, output, calls = self.run_check(compare('storytold/egui', 'next', urllib.parse.quote(value, safe=''), 'behind'),
                                                     '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
                self.assertEqual(code, 1, output)
                self.assertIn(f'src/fork.rs: REV is not a full commit hash (40 lowercase hexadecimal digits): {value!r}', output)
                self.assertEqual(calls, [])

    def test_a_lockfile_commit_that_is_not_a_full_hash_fails_without_a_request(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?branch=next#{OPEN_HEAD[:12]}'))
        code, output, calls = self.run_check(compare('storytold/egui', 'next', OPEN_HEAD[:12], 'behind'))
        self.assertEqual(code, 1, output)
        self.assertIn('Cargo.lock: https://github.com/storytold/egui.git is locked to a commit that is not a full commit hash '
                      '(40 lowercase hexadecimal digits)', output)
        self.assertEqual(calls, [])
        # The fragment is not printed.
        self.write('Cargo.lock', lock('git+https://github.com/storytold/egui.git#user:secret'))
        code, output, calls = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('is locked to a commit that is not a full commit hash', output)
        self.assertNotIn('secret', output)

    def test_a_lockfile_source_with_a_line_break_is_not_a_pin(self):
        for source in (f'git+https://github.com/storytold/egui.git#{MERGED}\n',
                       f'git+https://github.com/storytold/egui.git\n#{MERGED}',
                       f'git+https://github.com/storytold/egui.git?rev=x\n#{MERGED}'):
            with self.subTest(source=source):
                escaped = source.replace('\n', '\\n')
                self.write('Cargo.lock', lock(escaped))
                code, output, calls = self.run_check(compare('storytold/egui', 'next', MERGED, 'behind'))
                self.assertEqual(code, 1, output)
                self.assertRegex(output, r'Cargo\.lock: (cannot tell which GitHub commit|.* is locked to a commit that is not a full)')
                self.assertEqual(calls, [])

    def test_require_git_fails_outside_a_checkout(self):
        self.write('Cargo.toml', '[package]\nname = "app"\n')
        code, output, _ = self.run_check({}, '--require-git')
        self.assertEqual(code, 1, output)
        self.assertIn('is not a git checkout; run actions/checkout before check-pins', output)

    def test_github_url_hosts_match_in_any_case(self):
        self.write('Cargo.toml', f'[dependencies]\negui = {{ git = "HTTPS://GitHub.com/storytold/egui", rev = "{MERGED}" }}\n')
        code, output, _ = self.run_check(compare('storytold/egui', 'next', MERGED, 'identical'))
        self.assertEqual(code, 0, output)
        # Only ASCII letters fold: a dotless i or a Kelvin sign is another host.
        for url in ('https://g\u0131thub.com/storytold/egui', 'ssh://git@github.com/storytold/\u212aegui'):
            self.assertIsNone(check_pins.repo_of(url), url)

    def test_percent_encoded_github_names_are_decoded(self):
        self.assertEqual(check_pins.repo_of('https://github.com/rust-lang/%63argo.git'), 'rust-lang/cargo')
        self.assertEqual(check_pins.repo_of('ssh://git@github.com/%53torytold/egui'), 'storytold/egui')
        for url in ('ssh://git@github.com/rust-lang/cargo%2Egit', 'https://github.com/rust-lang/cargo.GIT/'):
            self.assertEqual(check_pins.repo_of(url), 'rust-lang/cargo', url)
        for url in ('https://github.com/a/b%2Fc', 'https://github.com/a/%2E%2E', 'https://github.com/./x',
                    'https://github.com/a/b%C3%A9', 'https://github.com/a/b%2'):
            self.assertIsNone(check_pins.repo_of(url), url)

    def test_an_integer_longer_than_python_reads_fails_only_its_file(self):
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)
        long_number = '1' * 5000
        self.write('Cargo.toml', f'[package.metadata]\nn = {long_number}\n')
        self.write('Cargo.lock', f'version = 3\nn = {long_number}\n')
        self.write('crates/x/Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{OPEN_HEAD}" }}\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', OPEN_HEAD, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('Cargo.toml is not valid TOML', output)
        self.assertIn('Cargo.lock is not valid TOML', output)
        self.assertIn(f'crates/x/Cargo.toml: storytold/x@{OPEN_HEAD[:10]} is not on main', output)
        # Locating a rev's line reads past such an integer without failing.
        text = f'[package.metadata]\nn = {long_number}\n\n[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "v1" }}\n'
        self.assertEqual(check_pins.rev_lines(text, {('dependencies', 'x'): 'v1'}), {('dependencies', 'x'): 5})

    def test_a_pull_request_that_only_mentions_the_commit_is_not_named(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), **open_pull('storytold/egui', 130, OTHER)}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn(f'storytold/egui@{OPEN_HEAD[:10]} is not on next', output)
        self.assertNotIn('head of open', output)

    def test_the_matching_pull_request_is_found_after_others_that_mention_the_commit(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        others = {f'/repos/storytold/egui/pulls/{n}': {'state': 'open', 'head': {'sha': OTHER}} for n in range(1, 141)}
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), **others,
                   '/search/issues': {'items': [{'number': n, 'pull_request': {}} for n in range(1, 142)]},
                   '/repos/storytold/egui/pulls/141': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#141: merge it first', output)

    def test_every_declaration_of_a_constant_is_checked_and_raw_strings_are_read(self):
        self.write('src/fork.rs', '#[cfg(windows)]\npub const REV: &str = r"' + MERGED + '";\n'
                   '#[cfg(not(windows))]\npub const REV: &str = r#"' + OTHER + '"#;\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)
        self.assertNotIn(MERGED[:10], output)
        self.assertNotIn('no string constant', output)

    def test_a_declaration_after_an_attribute_on_the_same_line_is_checked(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + MERGED + '";\n'
                   '#[cfg(windows)] pub const REV: &str = "' + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_a_request_that_keeps_failing_is_not_tried_again_for_another_file(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}'))
        self.write('Cargo.toml', f'[dependencies]\negui = {{ git = "https://github.com/storytold/egui.git", rev = "{MERGED}" }}\n')
        code, output, calls = self.run_check({**branch_answer('storytold/egui', 'next'), '/repos/storytold/egui/compare/': 503})
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count('failed 3 times (HTTP 503)'), 2, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 3, calls)

    def test_a_rate_limited_comparison_is_reported_and_not_retried(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}',
                                      f'git+https://github.com/storytold/egui.git?rev={OTHER}#{OTHER}'))
        code, output, calls = self.run_check({**branch_answer('storytold/egui', 'next'), '/repos/storytold/egui/compare/': 'rate-limited'})
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count('GitHub rate limit'), 2, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)
        self.assertEqual(self.sleeps, [])

    def test_a_required_request_waits_for_a_rate_limit_that_resets_within_its_retries(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': '6'}, None)
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [6])

    def test_a_commit_pinned_in_two_files_gets_one_verdict(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}'))
        self.write('Cargo.toml', f'[dependencies]\negui = {{ git = "https://github.com/storytold/egui.git", rev = "{MERGED}" }}\n')
        answers = {**branch_answer('storytold/egui', 'next'),
                   '/repos/storytold/egui/compare/': ('rate-limited', {'status': 'behind'})}
        with patch.object(check_pins, 'verdict', side_effect=check_pins.verdict) as verdicts:
            code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertEqual(verdicts.call_count, 1)
        self.assertEqual(output.count('GitHub rate limit'), 2, output)

    def test_a_retry_after_date_is_waited_for(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests',
                                             {'retry-after': 'Thu, 01 Jan 1970 00:16:46 GMT'}, None)
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [6])

    def test_a_rev_that_is_not_a_string_is_reported_with_annotations_on(self):
        code, output, _ = self.parses('[dependencies]\nx = { git = "https://github.com/storytold/x", rev = ["a"] }\n', {})
        self.assertEqual(code, 1, output)
        self.assertIn("::error file=Cargo.toml::Cargo.toml: dependencies.x has a rev that is not a full commit hash (40 lowercase hexadecimal digits): ['a']", output)

    def test_failing_pins_of_one_manifest_share_its_parse_budget(self):
        metadata = ''.join(f'm{n} = "1.0.0"\n' for n in range(200))
        pins = ''.join(f'x{n} = {{ git = "https://github.com/storytold/x{n}", rev = "1.0.0" }}\n' for n in range(10))
        answers = {}
        for n in range(10):
            answers.update({**default_branch(f'storytold/x{n}'), **compare(f'storytold/x{n}', 'main', '1.0.0', 'ahead'),
                            f'/repos/storytold/x{n}/commits/1.0.0': {'sha': OPEN_HEAD}})
        answers['/search/issues'] = {'items': []}
        with patch.object(check_pins, 'LOCATE_CHARACTERS', 50_000):
            code, output, _ = self.parses(f'[package.metadata]\n{metadata}\n[dependencies]\n{pins}', answers)
        self.assertEqual(code, 1, output)
        self.assertLessEqual(self.located_characters, 50_000)

    def test_a_retry_after_date_a_fraction_of_a_second_away_is_waited_for(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests',
                                             {'retry-after': 'Thu, 01 Jan 1970 00:16:41 GMT'}, None)
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000.25)
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [0.75])

    def test_a_retry_after_date_without_a_zone_is_in_utc(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': 'Thu Jan  1 00:16:46 1970'}, None)
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        tzset = getattr(check_pins.time, 'tzset', lambda: None)
        try:
            with patch.dict(os.environ, {'TZ': 'Asia/Tokyo'}):
                tzset()
                self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        finally:
            # The environment is restored by now; read the original zone again.
            tzset()
        self.assertEqual(self.sleeps, [6])

    def test_a_rate_limit_that_has_already_reset_still_gets_the_usual_delay(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': '0'}, None)
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [5])

    def test_a_rate_limit_named_by_its_headers_is_handled_without_reading_the_body(self):
        reads = []

        class Recorded(io.RawIOBase):
            def read(self, *args):
                reads.append(args)
                return b''

        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': '2'}, Recorded())
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [2])
        self.assertEqual(reads, [])

    def test_a_rev_assignment_in_a_comment_is_not_taken_for_the_rev(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'abcdef0', 'ahead'),
                   '/repos/storytold/x/commits/abcdef0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[dependencies]\nx = { git = "https://github.com/storytold/x#a", rev = """\n'
                                      'abcdef0\\\n""" }  # was rev = "abcdef0"\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=3::', output)

    def test_another_dependencys_rev_assignment_is_not_taken_for_the_rev(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'abcdef0', 'ahead'),
                   '/repos/storytold/x/commits/abcdef0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []},
                   **default_branch('storytold/y'), **compare('storytold/y', 'main', 'abcdef0', 'behind')}
        code, output, _ = self.parses('[workspace]\ndependencies = { x = { git = "https://github.com/storytold/x", rev = """\n'
                                      'abcdef0\\\n'
                                      '""" }, y = { git = "https://github.com/storytold/y", rev = "abcdef0" } }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=3::', output)

    def test_a_rev_assignment_of_the_same_alias_in_another_table_is_not_taken_for_the_rev(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'abcdef0', 'ahead'),
                   '/repos/storytold/x/commits/abcdef0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []},
                   **default_branch('storytold/y'), **compare('storytold/y', 'main', 'abcdef0', 'behind')}
        code, output, _ = self.parses(
            'target = { unix = { dependencies = { d = { git = "https://github.com/storytold/x", rev = """\n'
            'abcdef0\\\n'
            '""" } } }, windows = { dependencies = { d = { git = "https://github.com/storytold/y", rev = "abcdef0" } } } }\n',
            answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=2::', output)

    def test_a_rev_assignment_inside_a_string_is_not_taken_for_the_rev(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'abcdef0', 'ahead'),
                   '/repos/storytold/x/commits/abcdef0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[dependencies]\nx = { "r\\u0065v" = "abcdef0", git = """\n'
                                      'rev = "abcdef0"\\\n'
                                      'https://github.com/storytold/x""" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=2::', output)

    def test_a_start_of_text_that_did_not_parse_is_not_parsed_again(self):
        inside = ''.join('1.0.0\n' for _ in range(3)) + ''.join('text\n' for _ in range(60))
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', '1.0.0', 'ahead'),
                   '/repos/storytold/x/commits/1.0.0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, parses = self.parses(f'[package]\ndescription = """\n{inside}"""\n\n[dependencies]\n'
                                           'x = { git = "https://github.com/storytold/x", rev = "1.0.0" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=69::', output)
        located = self.parsed[1:]
        self.assertEqual(len(located), len(set(located)))

    def test_two_failing_tags_with_a_long_shared_start_are_both_reported(self):
        self.write('Cargo.toml', '[dependencies]\na = { git = "https://github.com/storytold/x", rev = "refs/tags/v1" }\n'
                   'b = { git = "https://github.com/storytold/x", rev = "refs/tags/v2" }\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'refs%2Ftags%2Fv1', 'ahead'),
                   **compare('storytold/x', 'main', 'refs%2Ftags%2Fv2', 'ahead'), '/search/issues': {'items': []}}
        for annotate in ('true', 'false'):
            with self.subTest(annotate=annotate), patch.dict(os.environ, {'GITHUB_ACTIONS': annotate}):
                code, output, calls = self.run_check(answers)
                self.assertEqual(code, 1, output)
                # A tag is not a full commit hash, so neither is looked up; each is shown whole.
                self.assertIn("dependencies.a has a rev that is not a full commit hash (40 lowercase hexadecimal digits): 'refs/tags/v1'", output)
                self.assertIn("dependencies.b has a rev that is not a full commit hash (40 lowercase hexadecimal digits): 'refs/tags/v2'", output)
                self.assertEqual(calls, [])

    def test_two_failing_hashes_with_one_shown_start_are_both_reported(self):
        first, second = 'abcdef0123' + '1' * 30, 'abcdef0123' + '2' * 30
        # Written with an escape, neither rev's text is in the file, so neither gets a line.
        self.write('Cargo.toml', f'[dependencies]\na = {{ git = "https://github.com/storytold/x", rev = "\\u0061{first[1:]}" }}\n'
                   f'b = {{ git = "https://github.com/storytold/x", rev = "\\u0061{second[1:]}" }}\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', first, 'ahead'),
                   **compare('storytold/x', 'main', second, 'ahead'), '/search/issues': {'items': []}}
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count('storytold/x@abcdef0123 is not on main'), 2, output)

    def test_a_hash_is_shown_cut_to_ten_characters(self):
        self.assertEqual(check_pins.shown_rev(MERGED), MERGED[:10])

    def test_a_branch_lookup_rate_limited_on_every_attempt_is_not_asked_again_for_another_pin(self):
        self.write('Cargo.lock', lock(*(f'git+https://github.com/storytold/egui.git?rev={sha}#{sha}' for sha in (MERGED, OTHER, OPEN_HEAD))))
        calls = []

        def opener(path):
            calls.append(path)
            raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': '0'}, None)
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(['--directory', str(self.root)], api=api)
        self.assertEqual(code, 1, output.getvalue())
        self.assertEqual(len([c for c in calls if '/branches/' in c]), check_pins.ATTEMPTS, calls)

    def test_a_rate_limit_wait_counts_from_the_headers_not_from_the_body(self):
        now = [1000]

        class Slow(io.RawIOBase):
            def read(self, *args):
                now[0] += 4
                return b''

        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 403, 'Forbidden', {'retry-after': '17', 'x-ratelimit-remaining': '0'}, Slow())
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: now[0])
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [13])

    def test_every_error_response_is_closed(self):
        closed = []

        class Body(io.RawIOBase):
            def __init__(self, name):
                super().__init__()
                self.name = name

            def read(self, *args):
                return b''

            def close(self):
                closed.append(self.name)
                super().close()

        def opener(path):
            calls.append(path)
            code, headers = ((429, {'retry-after': '0'}), (503, {}), (404, {}))[min(len(calls), 3) - 1]
            # Each error is kept here, so only the code under test can close it.
            errors.append(urllib.error.HTTPError(path, code, 'error', headers, Body(f'{code}-{len(calls)}')))
            raise errors[-1]
        calls, errors = [], []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        self.assertIsNone(api.get('/repos/storytold/egui/compare/a...b'))
        for thread in threading.enumerate():
            if thread.name.endswith('(close)'):
                thread.join()
        self.assertEqual(sorted(closed), ['404-3', '429-1', '503-2'])

    def test_only_failing_pins_are_located(self):
        pins = ''.join(f'x{n} = {{ git = "https://github.com/storytold/x", rev = "{MERGED}" }}\n' for n in range(150))
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', MERGED, 'behind'),
                   **default_branch('storytold/y'), **compare('storytold/y', 'main', OTHER, 'ahead'),
                   '/search/issues': {'items': []}}
        code, output, _ = self.parses(f'[package.metadata]\nnote = "{OTHER}"\n\n[dependencies]\n{pins}'
                                      f'y = {{ git = "https://github.com/storytold/y", rev = "{OTHER}" }}\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=155::', output)

    def test_a_retry_after_with_leading_zeros_is_read(self):
        self.assertEqual(check_pins.retry_after('00000000005', 1000), 5)
        self.assertEqual(check_pins.retry_after('0', 1000), 0)

    def test_an_optional_lookup_rate_limited_on_its_last_attempt_resumes_after_the_reset(self):
        now = [1000]
        fake = FakeApi({'/repos/storytold/egui/pulls/1': (503, 503, 'rate-limited', {'state': 'open'})})
        api = GitHub(opener=fake, sleep=self.sleeps.append, clock=lambda: now[0])
        with self.assertRaises(ApiError):
            api.get('/repos/storytold/egui/pulls/1', optional=True)
        now[0] += 61
        self.assertEqual(api.get('/repos/storytold/egui/pulls/1', optional=True), {'state': 'open'})

    @unittest.skipIf(os.name == 'nt', 'the step runs in bash on Linux and macOS runners')
    def test_the_action_passes_inputs_that_start_with_a_hyphen_as_values(self):
        # The rest of this suite needs only the standard library.
        try:
            import yaml
        except ModuleNotFoundError:
            self.skipTest('PyYAML reads the action file')
        step = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)['runs']['steps'][0]
        # A stand-in for the script parses the step's arguments the way the script's parser does.
        stub = self.root / 'stub.py'
        stub.write_text('import argparse, sys\nparser = argparse.ArgumentParser()\n'
                        'parser.add_argument("--integration-branches")\nparser.add_argument("--extra-rev-files")\n'
                        'parser.add_argument("--require-git", action="store_true")\nparser.add_argument("--checkout-path")\n'
                        'print(vars(parser.parse_args(sys.argv[1:])))\n')
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'python3').write_text(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "$@"\n')
        (bin_dir / 'python3').chmod(0o755)
        env = {**os.environ, 'SCRIPT': stub.as_posix(), 'GITHUB_TOKEN': '', 'INTEGRATION_BRANCHES': '-a/b=c',
               'EXTRA_REV_FILES': '-pins.rs:REV=storytold/egui', 'CHECKOUT_DIRECTORY': '-app',
               'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'}
        result = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', step['run']],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("'extra_rev_files': '-pins.rs:REV=storytold/egui'", result.stdout)
        self.assertIn("'integration_branches': '-a/b=c'", result.stdout)
        self.assertIn("'checkout_path': '-app'", result.stdout)

    def test_lockfile_entries_that_share_an_unreadable_source_are_reported_once(self):
        self.write('Cargo.lock', lock(*['git+https://gitlab.com/x/y.git#abcdef0'] * 3))
        for annotate in ('true', 'false'):
            with self.subTest(annotate=annotate), patch.dict(os.environ, {'GITHUB_ACTIONS': annotate}):
                code, output, _ = self.run_check({})
                self.assertEqual(code, 1, output)
                self.assertEqual(output.count('cannot tell which GitHub commit'), 1, output)

    def test_lockfile_sources_that_fail_alike_on_one_line_are_reported_once(self):
        self.write('Cargo.lock', 'version = 4\npackage = [{ name = "a", version = "1.0.0", source = '
                   '"git+https://gitlab.com/x/y.git?branch=a#abcdef0" }, { name = "b", version = "1.0.0", source = '
                   '"git+https://gitlab.com/x/y.git?branch=b#abcdef0" }]\n')
        for annotate in ('true', 'false'):
            with self.subTest(annotate=annotate), patch.dict(os.environ, {'GITHUB_ACTIONS': annotate}):
                code, output, _ = self.run_check({})
                self.assertEqual(code, 1, output)
                self.assertEqual(output.count('cannot tell which GitHub commit'), 1, output)

    def test_a_lockfile_source_is_found_on_the_line_that_holds_it(self):
        sources = ["git+ssh://git@example.com/x.git?branch=o'brien#abcdef0",
                   'git+https://example.com/y.git?branch=a"b#abcdef0', "git+https://example.com/z.git?branch=o'neil#abcdef0",
                   "git+https://example.com/w.git?branch=o'hara#abcdef0", 'git+https://example.com/v.git?branch=a#b',
                   'git+https://example.com/v.git?branch=a#b-invalid']
        text = (f'version = 4\n# source = "{sources[0]}"\n[[package]]\nsource = "{sources[0]}"\n'
                f'[[package]]\nsource = \'{sources[1]}\'\n'
                f'[[package]]\nsource = """\\\n{sources[2]}\\\n"""\n'
                f"[[package]]\nsource = '''{sources[3]}'''\n[[package]]\nsource = \"{sources[5]}\"\n"
                f'[[package]]\nsource = "{sources[4]}"\n')
        self.assertEqual(check_pins.lock_pins('Cargo.lock', text)[0], [])
        self.assertEqual(check_pins.source_lines(text, sources),
                         {sources[0]: 4, sources[1]: 6, sources[2]: 9, sources[3]: 12, sources[5]: 14, sources[4]: 16})
        # A source split by a line continuation starts on its first character's line; a multiline
        # string that ends in quotes ends at its last three.
        split = f'[[package]]\nsource = """\\\n  {sources[4][:6]}\\\n  {sources[4][6:]}"""\n'
        self.assertEqual(check_pins.source_lines(split + f'[[package]]\nsource = "{sources[5]}"\n', sources), {sources[4]: 3, sources[5]: 6})
        quoted = f'a = """x"""""\npackage = [{{ c = \'\'\'y\'\'\'\', d = """z"""", source = "{sources[4]}" }}]\n'
        self.assertEqual(check_pins.tomllib.loads(quoted)['package'], [{'c': "y'", 'd': 'z"', 'source': sources[4]}])
        self.assertEqual(check_pins.source_lines(quoted, sources), {sources[4]: 2})
        # Only the value of a `source` key counts.
        other = f'[metadata]\nnote = "{sources[4]}"\n[[package]]\n"source"\t= "{sources[4]}"\n'
        self.assertEqual(check_pins.source_lines(other, sources), {sources[4]: 4})
        escaped = f'[metadata]\n"sourc\\u0065s" = "{sources[4]}"\n[[package]]\n"sourc\\u0065" = "{sources[4]}"\n'
        self.assertEqual(check_pins.tomllib.loads(escaped)['package'][0]['source'], sources[4])
        self.assertEqual(check_pins.source_lines(escaped, sources), {sources[4]: 4})
        tables = (f'[metadata]\nsource = "\\u0067{sources[4][1:]}"\n[[patch.unused]]  # x\nname = "a"\n'
                  f'source = "{sources[4]}"\n')
        self.assertEqual(check_pins.tomllib.loads(tables)['patch']['unused'][0]['source'], sources[4])
        self.assertEqual(check_pins.source_lines(tables, sources), {sources[4]: 5})
        inline = (f'[metadata]\nsource = "{sources[4]}"\n[patch]\nx = [\n  ["a"],\n  ["example"]\n]\n'
                  f'unused = [{{ name = "a", source = "{sources[4]}" }}]\n')
        self.assertEqual(check_pins.tomllib.loads(inline)['patch']['unused'][0]['source'], sources[4])
        self.assertEqual(check_pins.source_lines(inline, sources), {sources[4]: 8})
        # A dotted key that ends in `source` is not the entry's source.
        dotted = (f'[[package]]\nmetadata.source = "\\u0067{sources[4][1:]}"\n"meta"."source" = "{sources[4]}"\n'
                  f'm . source = "{sources[4]}"\nx = {{ y.source = "{sources[4]}" }}\n'
                  f'info = {{ source = "\\u0067{sources[4][1:]}" }}\nsource = "{sources[4]}"\n')
        self.assertEqual(check_pins.tomllib.loads(dotted)['package'][0]['source'], sources[4])
        self.assertEqual(check_pins.source_lines(dotted, sources), {sources[4]: 7})
        # A table under a key spelled `[]` is not an item of an array.
        bracket_key = f'[package."[]"]\nsource = "\\u0067{sources[4][1:]}"\n[[package]]\nsource = "{sources[4]}"\n'
        self.assertEqual(check_pins.source_lines(bracket_key, sources), {sources[4]: 4})
        # An entry in an array inside the package array is not a package; a dotted key that names
        # `patch.unused` is.
        nested = (f'package = [\n  [{{ source = "\\u0067{sources[4][1:]}" }}],\n  {{ name = "a", source = "{sources[4]}" }},\n]\n'
                  f'patch.unused = [{{ name = "b", source = "{sources[5]}" }}]\n')
        self.assertEqual(check_pins.tomllib.loads(nested)['patch']['unused'][0]['source'], sources[5])
        self.assertEqual(check_pins.source_lines(nested, sources), {sources[4]: 3, sources[5]: 5})
        # A value written with escapes is read as TOML reads it; a value that only starts with a
        # source is not it.
        self.assertEqual(check_pins.source_lines(f'source = "{sources[5]}x"\n[[package]]\nsource = "\\u0067{sources[4][1:]}"\n', sources),
                         {sources[4]: 3})

    def test_the_lines_of_a_lockfile_are_found_in_one_pass(self):
        sources = [f'git+https://gitlab.com/x/{name}.git#abcdef0' for name in 'abc']
        self.write('Cargo.lock', '# git+https://gitlab.com/x/a.git#abcdef0\n' + lock(*sources))
        text = (self.root / 'Cargo.lock').read_text()
        expected = [text.splitlines().index(f'source = "{source}"') + 1 for source in sources]
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertEqual([int(line) for line in re.findall(r',line=(\d+)::', output)], expected, output)

        # The text read before each value stops at the token before it, so many entries on one
        # line are read once.
        many = [f'git+https://gitlab.com/x/{n}.git#abcdef0' for n in range(300)]
        one_line = 'version = 4\npackage = [' + ', '.join(
            f'{{ name = "d{n}", version = "1.0.0", source = "{source}" }}' for n, source in enumerate(many)) + ']\n'
        read, key_path = [], check_pins.key_path
        with patch.object(check_pins, 'key_path', side_effect=lambda key: read.append(key or '') or key_path(key)):
            self.assertEqual(check_pins.source_lines(one_line, set(many)), dict.fromkeys(many, 2))
        self.assertLess(sum(map(len, read)), len(one_line))

    def test_a_blank_retry_after_is_missing(self):
        self.assertIsNone(check_pins.retry_after('  ', 1000))
        refusal = urllib.error.HTTPError('/x', 403, 'Forbidden', {'retry-after': ' ', 'x-ratelimit-remaining': '4000'},
                                         io.BytesIO(b'{"message": "Resource not accessible by integration"}'))
        self.assertIsNone(check_pins.rate_limit(refusal))

    def test_an_ambiguous_429_waits_for_the_spent_quotas_reset(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests',
                                             {'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1005'}, io.BytesIO(b''))
            return {'status': 'behind'}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        self.assertEqual(api.get('/repos/storytold/egui/compare/a...b'), {'status': 'behind'})
        self.assertEqual(self.sleeps, [5])

    def test_revs_are_looked_for_only_as_far_as_the_budget_allows_scans(self):
        text = '[dependencies]\n' + ''.join(f'x{n} = {{ rev = "v{n}" }}\n' for n in range(10))
        lines = check_pins.rev_lines(text, {('dependencies', f'x{n}'): f'v{n}' for n in range(10)}, [6 * len(text)])
        # Half the budget scans for 3 revs; the other half is left for the parses that place them.
        self.assertEqual(sorted(lines), [('dependencies', f'x{n}') for n in range(3)])

    def test_malformed_rate_limit_headers_wait_a_minute(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': '\u00b2'}, None)
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(api.limited['core'], 1060)

    def test_two_declarations_with_the_same_problem_are_both_reported_outside_ci(self):
        self.write('src/fork.rs', '#[cfg(windows)]\npub const REV: &str = concat!("a", "b");\n'
                   '#[cfg(unix)]\npub const REV: &str = concat!("c", "d");\n')
        code, output, _ = self.run_check({}, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count('REV is not a string literal to check'), 2, output)

    def test_a_spent_quota_is_waited_for_until_its_reset_even_with_a_shorter_retry_after(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {'retry-after': '2', 'x-ratelimit-remaining': '0',
                                                                 'x-ratelimit-reset': '1060'}, None)
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(self.sleeps, [])
        self.assertEqual(api.limited['core'], 1060)

    def test_a_request_waits_at_most_the_retry_delays_in_all(self):
        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'retry-after': retry}, None)
            raise urllib.error.HTTPError(path, 503, 'Unavailable', {}, None)
        # After a 12-second wait the usual 10-second delay is cut to the 3 seconds left.
        calls, retry = [], '12'
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'failed 3 times'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(self.sleeps, [12, 3])
        # A wait that uses all 15 seconds still leaves the third attempt, sent at once.
        calls, retry = [], '15'
        self.sleeps.clear()
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'failed 3 times'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(self.sleeps, [15])
        self.assertEqual(len(calls), 3, calls)

    def test_a_spent_quota_waits_for_a_retry_after_longer_than_its_reset(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {'retry-after': '60', 'x-ratelimit-remaining': '0',
                                                                 'x-ratelimit-reset': '1005'}, None)
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(self.sleeps, [])
        # Retry-After pauses the search API too: the response may be a secondary limit whose
        # message was not read.
        self.assertEqual(api.limited, {'search': 1060, 'core': 1060})

    def test_a_secondary_limit_on_a_spent_quota_waits_for_the_quota_reset(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {'retry-after': '5', 'x-ratelimit-remaining': '0',
                                                                 'x-ratelimit-reset': '1060'},
                                         io.BytesIO(b'{"message": "You have exceeded a secondary rate limit."}'))
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/pulls/1', optional=True)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(api.limited, {'search': 1005, 'core': 1060})

    def test_a_secondary_rate_limit_message_pauses_both_apis_even_with_no_requests_left(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1005'},
                                         io.BytesIO(b'{"message": "You have exceeded a secondary rate limit."}'))
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaises(ApiError):
            api.get('/repos/storytold/egui/pulls/1', optional=True)
        self.assertEqual(api.limited, {'search': 1060, 'core': 1060})

    def test_a_stalled_error_body_is_given_up_and_the_headers_decide(self):
        closed, reading, readers, pending = threading.Event(), threading.Event(), [], []
        self.addCleanup(closed.set)
        test_thread = threading.current_thread()

        class Socket:
            def shutdown(self, how):
                # Records whether the read was under way when the socket was shut down.
                pending.append(reading.is_set() and not closed.is_set())
                closed.set()

        class Stalled(io.RawIOBase):
            # The layers urllib puts over a response's socket: response.fp.raw._sock.
            fp = type('Buffered', (), {'raw': type('SocketIO', (), {'_sock': Socket()})()})()

            def read(self, *args):
                readers.append(threading.current_thread())
                reading.set()
                # A read on the test's own thread returns at once, so the assertions below report
                # it; any other read ends when the socket is shut down, or when the test ends.
                if threading.current_thread() is not test_thread:
                    closed.wait()
                return b''

        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1060'},
                                         Stalled())
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)

        def deadline_passes(thread, seconds):
            # The deadline passes once the read is under way.
            reading.wait()
        with patch.object(check_pins, 'wait_for', deadline_passes), \
                self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/compare/a...b')
        # Without its message the limit is unclear: both APIs wait for the reported reset.
        self.assertEqual(api.limited, {'search': 1060, 'core': 1060})
        self.assertEqual(pending, [True])
        self.assertNotIn(threading.current_thread(), readers)

    def test_a_secondary_limit_named_only_in_the_body_pauses_a_required_request(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {'x-ratelimit-remaining': '4000'},
                                         io.BytesIO(b'{"message": "You have exceeded a secondary rate limit."}'))
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(api.limited, {'search': 1060, 'core': 1060})

    def test_a_rev_is_annotated_where_toml_reads_it_not_where_its_text_appears(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', '1.0.0', 'ahead'),
                   '/repos/storytold/x/commits/1.0.0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        for form, manifest, line in (
                ('escaped key', '[dependencies]\nx = { git = "https://github.com/storytold/x", "r\\u0065v" = "1.0.0" }\n', 2),
                ('nested inline tables', '[workspace]\ndependencies = { x = { git = "https://github.com/storytold/x", rev = "1.0.0" } }\n', 2),
                ('a multi-line value after the rev', '[dependencies]\nx = { rev = "1.0.0", git = """\nhttps://github.com/storytold/x""" }\n', 2),
                ('a header inside a string', '[package]\ndescription = """\n[dependencies]\nx = { rev = "1.0.0" }\n"""\n\n'
                                             '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "1.0.0" }\n', 8)):
            with self.subTest(form=form):
                self.write('Cargo.toml', manifest + '\n[package.metadata.pins]\nrev = "1.0.0"\n')
                with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
                    code, output, _ = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn(f'::error file=Cargo.toml,line={line}::', output)

    def parses(self, manifest, answers):
        """(exit code, output, tomllib parses) of a run with CI annotations on the manifest; the
        characters the locator parsed (all but the manifest's own parse) go in
        self.located_characters."""
        self.write('Cargo.toml', manifest)
        loads = check_pins.tomllib.loads
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}), \
                patch.object(check_pins.tomllib, 'loads', side_effect=loads) as counted:
            code, output, _ = self.run_check(answers)
        self.located_characters = sum(len(call.args[0]) for call in counted.call_args_list) - len(manifest)
        self.parsed = [call.args[0] for call in counted.call_args_list]
        return code, output, counted.call_count

    def test_lines_are_located_only_for_annotated_failures(self):
        filler = ''.join(f'dep{n} = "1.{n}"\n' for n in range(2000))
        pins = ''.join(f'x{n} = {{ git = "https://github.com/storytold/x", rev = "{MERGED}" }}\n' for n in range(100))
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', MERGED, 'behind')}
        code, output, parses = self.parses(f'[dependencies]\n{filler}{pins}', answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(parses, 1)

    def test_a_failing_pin_in_a_long_manifest_is_located_with_bounded_parses(self):
        filler = ''.join(f'dep{n} = "1.{n}"\n' for n in range(2000))
        code, output, parses = self.parses(f'[dependencies]\n{filler}x = {{ git = "https://github.com/storytold/x", rev = "" }}\n', {})
        self.assertEqual(code, 1, output)
        self.assertIn("Cargo.toml: dependencies.x has a rev that is not a full commit hash (40 lowercase hexadecimal digits): ''", output)
        self.assertLess(parses, 10)
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', '1.0.0', 'ahead'),
                   '/repos/storytold/x/commits/1.0.0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        pin = '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "1.0.0" }\n'
        with patch.object(check_pins, 'LOCATE_CHARACTERS', 100_000):
            # Unrelated lines that hold the rev text: the parses stop at LOCATE_CHARACTERS, and the
            # pin is annotated on its file alone rather than on one of them.
            metadata = ''.join(f'm{n} = "1.0.0"\n' for n in range(2000))
            code, output, _ = self.parses(f'[package.metadata]\n{metadata}\n{pin}', answers)
            self.assertEqual(code, 1, output)
            self.assertLessEqual(self.located_characters, 100_000)
            self.assertIn("::error file=Cargo.toml::Cargo.toml: dependencies.x has a rev that is not a full commit hash "
                          "(40 lowercase hexadecimal digits): '1.0.0'", output)
            # Lines holding the text inside a long string: no start of text parses in their lookahead.
            inside = ''.join('1.0.0\n' for _ in range(500))
            code, output, _ = self.parses(f'[package]\ndescription = """\n{inside}"""\n\n{pin}', answers)
            self.assertEqual(code, 1, output)
            self.assertLessEqual(self.located_characters, 100_000)

    def test_the_failing_pins_of_a_manifest_are_located_in_one_pass(self):
        pins = ''.join(f'x{n} = {{ git = "https://github.com/storytold/x", rev = "v{n}" }}\n' for n in range(400))
        manifest = f'[dependencies]\n{pins}'
        with patch.object(check_pins, 'LOCATE_CHARACTERS', 20 * len(manifest)), \
                patch.object(check_pins, 'rev_lines', side_effect=check_pins.rev_lines) as located:
            code, output, _ = self.parses(manifest, {})
        self.assertEqual(code, 1, output)
        self.assertEqual(located.call_count, 1)
        self.assertLessEqual(self.located_characters, 20 * len(manifest))
        self.assertIn('::error file=Cargo.toml,line=2::', output)

    def test_a_rev_longer_than_a_ref_name_is_not_looked_for(self):
        rev = 'a' * 300
        lines = check_pins.rev_lines(f'[dependencies]\nx = {{ rev = "{rev}" }}\n', {('dependencies', 'x'): rev})
        self.assertEqual(lines, {})

    def test_dependencies_that_share_a_rev_are_each_located(self):
        text = '[dependencies]\n' + ''.join(f'x{n} = {{ rev = "v1" }}\n' for n in range(5))
        lines = check_pins.rev_lines(text, {('dependencies', f'x{n}'): 'v1' for n in range(5)})
        self.assertEqual(lines, {('dependencies', f'x{n}'): n + 2 for n in range(5)})

    def test_only_locate_revs_distinct_revs_are_located(self):
        lines = check_pins.rev_lines('[dependencies]\n' + ''.join(f'x{n} = {{ rev = "v{n}" }}\n' for n in range(150)),
                                     {('dependencies', f'x{n}'): f'v{n}' for n in range(150)})
        self.assertEqual(len(lines), check_pins.LOCATE_REVS)
        self.assertEqual(lines[('dependencies', 'x0')], 2)

    def test_a_rev_that_starts_another_rev_is_located_on_its_own_line(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1', 'ahead'),
                   **compare('storytold/x', 'main', 'v1%22', 'ahead'),
                   '/repos/storytold/x/commits/v1': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[dependencies]\na = { git = "https://github.com/storytold/x", rev = "v1" }\n'
                                      'b = { git = "https://github.com/storytold/x", rev = \'v1"\' }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn("::error file=Cargo.toml,line=2::Cargo.toml: dependencies.a has a rev that is not a full commit hash", output)
        self.assertIn("::error file=Cargo.toml,line=3::Cargo.toml: dependencies.b has a rev that is not a full commit hash", output)

    def test_an_ambiguous_429_with_the_quota_spent_pauses_both_apis(self):
        def opener(path):
            raise urllib.error.HTTPError(path, 429, 'Too Many Requests', {'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1060'},
                                         io.BytesIO(b''))
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: 1000)
        with self.assertRaisesRegex(ApiError, 'GitHub rate limit'):
            api.get('/repos/storytold/egui/compare/a...b')
        self.assertEqual(api.limited, {'search': 1060, 'core': 1060})

    def test_a_403_whose_body_cannot_be_read_is_an_ordinary_failure(self):
        class Overflowing(io.RawIOBase):
            def read(self, *args):
                raise OverflowError('Content-Length too large')

        def opener(path):
            raise urllib.error.HTTPError(path, 403, 'Forbidden', {}, Overflowing())
        api = GitHub(opener=opener, sleep=self.sleeps.append)
        with self.assertRaisesRegex(ApiError, 'failed 3 times'):
            api.get('/repos/storytold/egui/compare/a...b')

    def test_a_rev_with_a_line_end_is_not_annotated_on_a_line_of_another_string(self):
        self.write('Cargo.toml', '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "main\\n" }\n'
                   '\n[package]\ndescription = """\nmain\n"""\n')
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn("::error file=Cargo.toml,line=2::Cargo.toml: dependencies.x has a rev that is not a full commit hash", output)

    def test_an_empty_rev_is_not_annotated_on_another_line(self):
        self.write('Cargo.toml', 'dependencies.x.git = "https://github.com/storytold/x"\ndependencies.x."r\\u0065v" = ""\n'
                   '\n[package.metadata]\nrev = "x"\n')
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn("::error file=Cargo.toml::Cargo.toml: dependencies.x has a rev that is not a full commit hash", output)

    def test_a_rev_written_with_escapes_is_not_annotated_on_another_pins_line(self):
        self.write('Cargo.toml', '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "\\u0061bcdef0" }\n'
                   f'y = {{ git = "https://github.com/storytold/y", rev = "{MERGED}" }}\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'abcdef0', 'ahead'),
                   '/repos/storytold/x/commits/abcdef0': 404, '/search/issues': {'items': []},
                   **default_branch('storytold/y'), **compare('storytold/y', 'main', MERGED, 'behind')}
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn("::error file=Cargo.toml,line=2::Cargo.toml: dependencies.x has a rev that is not a full commit hash "
                      "(40 lowercase hexadecimal digits): 'abcdef0'", output)
        self.assertNotIn('line=3', output)

    def test_an_escaped_rev_whose_text_is_nowhere_else_is_annotated_on_its_line(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v.1', 'ahead'),
                   '/repos/storytold/x/commits/v.1': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "\\u0076.1" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=2::', output)

    def test_a_line_separator_in_a_string_does_not_move_the_annotation(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1', 'ahead'),
                   '/repos/storytold/x/commits/v1': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[package]\ndescription = "a\u2028b"\n\n[dependencies]\n'
                                      'x = { git = "https://github.com/storytold/x", rev = "v1" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=5::', output)

    def test_an_escaped_rev_after_a_multiline_url_holding_its_text_is_annotated_on_its_line(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1', 'ahead'),
                   '/repos/storytold/x/commits/v1': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[dependencies]\nx = { git = """https://github.com/storytold/x?v1\n'
                                      '""", rev = "v\\u0031" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=3::', output)

    def test_a_rev_on_the_one_line_a_parse_adds_keeps_its_line_after_an_escape_without_budget_for_a_scan(self):
        text = '[package]\nname = "app"\n\n[dependencies]\nx = { git = "https://github.com/storytold/x?v1", rev = "v\\u0031" }\n'
        wanted = {('dependencies', 'x'): 'v1'}
        # Room for the search for the rev's text and the parses of the first 4 and 5 lines, and none
        # for a scan of the whole text.
        first_four = len(''.join(text.splitlines(keepends=True)[:4]))
        budget = [len(text) + first_four + len(text)]
        self.assertEqual(check_pins.rev_lines(text, wanted, budget), {('dependencies', 'x'): 5})
        self.assertEqual(budget, [0])

    def test_a_backslash_in_a_comment_or_another_string_does_not_drop_a_rev_line_without_budget_for_a_scan(self):
        text = ('[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "v1", features = [\n'
                '  "foo\\u002Dbar",  # C:\\src\n] }\n')
        # The line is known without a scan of the whole text, which a tight budget may not allow.
        with patch.object(check_pins, 'string_lines', side_effect=AssertionError('scanned')):
            self.assertEqual(check_pins.rev_lines(text, {('dependencies', 'x'): 'v1'}), {('dependencies', 'x'): 2})

    def test_a_manifest_with_a_byte_order_mark_and_a_url_with_a_user_is_checked(self):
        (self.root / 'Cargo.toml').write_bytes(
            f'\ufeff[dependencies]\nx = {{ git = "https://git@github.com/storytold/x.git", rev = "{OPEN_HEAD}" }}\n'.encode())
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', OPEN_HEAD, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn(f'Cargo.toml: storytold/x@{OPEN_HEAD[:10]} is not on main', output)
        self.assertNotIn('git@', output)
        # A URL parser reads a backslash in an https authority as a path separator.
        self.assertIsNone(check_pins.repo_of('https://evil.example\\@github.com/storytold/x'))

    def test_an_api_other_than_github_com_fails_when_there_are_pins(self):
        self.write('Cargo.toml', '[dependencies]\n')
        with patch.dict(os.environ, {'GITHUB_API_URL': 'https://user:secret@ghes.example/api/v3'}):
            code, output, calls = self.run_check({})
        # With no pins, no API is needed.
        self.assertEqual(code, 0, output)
        self.write('Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{MERGED}" }}\n')
        with patch.dict(os.environ, {'GITHUB_API_URL': 'https://user:secret@ghes.example/api/v3'}):
            code, output, calls = self.run_check({}, '--extra-rev-files', 'missing.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        # A file's own problem is still reported.
        self.assertIn('missing.rs: cannot read it for REV', output)
        self.assertIn('needs GITHUB_API_URL to be https://api.github.com', output)
        self.assertNotIn('secret', output)
        self.assertEqual(calls, [])
        for url in ('https://api.github.com', 'https://API.github.com:443/', 'HTTPS://api.github.com/'):
            self.assertTrue(check_pins.public_api(url), url)
        for url in ('http://api.github.com', 'https://api.github.com:8443', 'https://api.github.com/v3',
                    'https://x@api.github.com', 'https://api.github.com.evil.example'):
            self.assertFalse(check_pins.public_api(url), url)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'named pipes are a POSIX feature')
    def test_a_named_pipe_is_not_opened(self):
        self.write('Cargo.toml', '[dependencies]\n')
        os.mkfifo(self.root / 'fork.rs')
        real_open = os.open

        def guarded_open(path, *args, **kwargs):
            # read_file opens every file with os.open; the pipe must be refused before that.
            if Path(path).name == 'fork.rs':
                raise AssertionError('the named pipe was opened')
            return real_open(path, *args, **kwargs)
        with patch('os.open', guarded_open):
            code, output, _ = self.run_check({}, '--extra-rev-files', 'fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('fork.rs: cannot read it for REV (fork.rs is not a regular file)', output)

    def test_a_file_replaced_by_a_named_pipe_after_the_check_is_opened_without_blocking_and_refused(self):
        self.write('fork.rs', f'pub const REV: &str = "{MERGED}";\n')
        real_open, real_fstat, flags = os.open, os.fstat, []

        def recorded_open(path, flag, *args, **kwargs):
            flags.append(flag)
            return real_open(path, flag, *args, **kwargs)

        def pipe_fstat(fd):
            # What fstat reports when a named pipe took the file's place between the check and the open.
            result = list(real_fstat(fd))
            result[0] = 0o010644
            return os.stat_result(result)
        with patch.object(check_pins.os, 'open', recorded_open), patch.object(check_pins.os, 'fstat', pipe_fstat):
            code, output, calls = self.run_check({}, '--extra-rev-files', 'fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('fork.rs: cannot read it for REV (fork.rs is not a regular file)', output)
        self.assertEqual(calls, [])
        self.assertTrue(flags and all(flag & getattr(os, 'O_NONBLOCK', 0) == getattr(os, 'O_NONBLOCK', 0) for flag in flags), flags)

    def test_a_file_whose_path_leads_outside_after_the_check_is_not_read(self):
        self.write('fork.rs', f'pub const REV: &str = "{MERGED}";\n')
        outside = Path(self.temp.name + '-outside.rs')
        outside.write_text(f'pub const REV: &str = "{OTHER}";\n', encoding='utf-8')
        self.addCleanup(outside.unlink)
        inside = (self.root / 'fork.rs').resolve()
        real_open, real_stat, swapped = os.open, os.stat, []

        def swapping_open(path, flag, *args, **kwargs):
            # A parent directory changed after the check: the path now leads to the outside file.
            swapped.append(path)
            return real_open(outside, flag, *args, **kwargs)

        def swapped_stat(path, *args, **kwargs):
            return real_stat(outside if swapped and Path(path) == inside else path, *args, **kwargs)
        with patch.object(check_pins.os, 'open', swapping_open), patch.object(check_pins.os, 'stat', swapped_stat):
            code, output, calls = self.run_check({}, '--extra-rev-files', 'fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('fork.rs: it leads outside the checkout', output)
        self.assertNotIn(OTHER[:10], output)
        self.assertEqual(calls, [])

    def test_an_extra_rev_file_path_may_hold_a_colon(self):
        self.assertEqual(check_pins.parse_extra('src/a:b.rs:REV=storytold/egui'), [('src/a:b.rs', 'REV', 'storytold/egui')])

    def test_input_repository_names_are_checked_as_ascii_before_their_case_changes(self):
        self.assertEqual(check_pins.parse_extra('a=b.rs:REV=StoryTold/Egui'), [('a=b.rs', 'REV', 'storytold/egui')])
        self.assertEqual(check_pins.parse_branches('StoryTold/Egui=next'), {'storytold/egui': 'next'})
        for repo in ('storytold/\u212aegui', 'st\u0131rytold/egui', 'storytold/..', './egui', 'storytold/egui/x'):
            with self.assertRaises(ValueError, msg=repo):
                check_pins.parse_extra(f'fork.rs:REV={repo}')
            with self.assertRaises(ValueError, msg=repo):
                check_pins.parse_branches(f'{repo}=main')

    def test_requests_and_the_token_go_only_to_github_coms_api(self):
        sent = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class Opener:
            def open(self, request, timeout):
                sent.append((request.full_url, request.get_header('Authorization')))
                return Response(b'{}')
        with patch.dict(os.environ, {'GITHUB_API_URL': 'http://ghes.example/api/v3'}), patch.object(check_pins, 'OPENER', Opener()):
            GitHub(token='secret').get('/repos/storytold/egui')
        self.assertEqual(sent, [('https://api.github.com/repos/storytold/egui', 'Bearer secret')])

    def test_a_redirect_is_followed_only_on_the_apis_origin(self):
        # The client's requests go through an opener that uses the handler.
        self.assertTrue(any(isinstance(each, check_pins.SameOriginRedirects) for each in check_pins.OPENER.handlers))
        self.assertFalse(any(type(each) is urllib.request.HTTPRedirectHandler for each in check_pins.OPENER.handlers))
        handler = check_pins.SameOriginRedirects()
        request = urllib.request.Request('https://api.github.com/repos/storytold/egui', headers={'Authorization': 'Bearer secret'})
        followed = handler.redirect_request(request, None, 301, 'Moved', {}, 'https://api.github.com/repositories/1')
        self.assertEqual(followed.full_url, 'https://api.github.com/repositories/1')
        for url in ('https://evil.example/repos/x', 'http://api.github.com/repositories/1', 'https://api.github.com:8443/x',
                    'https://api.github.com:0/x', 'https://api.github.com.evil.example/x'):
            with self.subTest(url=url), self.assertRaisesRegex(urllib.error.URLError, 'redirect away from https://api.github.com'):
                handler.redirect_request(request, None, 301, 'Moved', {}, url)

    def test_the_client_keeps_its_token_on_a_same_origin_redirect_and_sends_nothing_elsewhere(self):
        sent = []

        class Transport(urllib.request.BaseHandler):
            """Answers https requests: /old and /away redirect, anything else is JSON."""
            handler_order = 100

            def https_open(self, request):
                sent.append((request.full_url, request.get_header('Authorization')))
                path = urllib.parse.urlsplit(request.full_url).path
                headers = email.message.Message()
                if path in ('/repos/storytold/old', '/repos/storytold/away'):
                    headers['Location'] = ('https://api.github.com/repositories/1' if path.endswith('old')
                                           else 'https://evil.example/repositories/1')
                    response = urllib.response.addinfourl(io.BytesIO(b''), headers, request.full_url, 301)
                else:
                    response = urllib.response.addinfourl(io.BytesIO(b'{"ok": true}'), headers, request.full_url, 200)
                response.msg = 'Moved' if response.code == 301 else 'OK'
                return response
        with patch.object(check_pins, 'OPENER', check_pins.make_opener(Transport())):
            api = GitHub(token='secret', sleep=self.sleeps.append)
            self.assertEqual(api.get('/repos/storytold/old'), {'ok': True})
            with self.assertRaisesRegex(ApiError, r'failed 3 times \(a redirect away from https://api\.github\.com was refused\)'):
                api.get('/repos/storytold/away')
        self.assertEqual(sent[:2], [('https://api.github.com/repos/storytold/old', 'Bearer secret'),
                                    ('https://api.github.com/repositories/1', 'Bearer secret')])
        self.assertFalse([url for url, _ in sent if 'evil.example' in url], sent)

    def test_a_token_with_a_line_break_is_refused_without_being_printed(self):
        self.write('Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{MERGED}" }}\n')
        output = io.StringIO()
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'ghs_secret\nvalue'}), patch.object(check_pins, 'OPENER', None), \
                redirect_stdout(output):
            code = main(['--directory', str(self.root)])
        self.assertEqual(code, 1, output.getvalue())
        self.assertIn('GITHUB_TOKEN holds a space, a line break', output.getvalue())
        self.assertNotIn('secret', output.getvalue())
        # A checkout with no pins sends no request, so the token is not needed.
        self.write('Cargo.toml', '[dependencies]\n')
        output = io.StringIO()
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'ghs_secret\nvalue'}), patch.object(check_pins, 'OPENER', None), \
                redirect_stdout(output):
            code = main(['--directory', str(self.root)])
        self.assertEqual(code, 0, output.getvalue())

    def test_many_rev_constants_are_numbered_in_order(self):
        self.write('src/fork.rs', ''.join(f'#[cfg(feature = "f{n}")]\nconst REV: &str = "{MERGED}";\n' for n in range(3))
                   + 'const REV: &str =\n    "' + OTHER + '";\n')
        self.assertEqual([line for line, _ in check_pins.rev_constants((self.root / 'src/fork.rs').read_text(), 'REV')],
                         [2, 4, 6, 8])

    def test_the_lines_of_many_rev_constants_are_counted_in_one_pass(self):
        text = ''.join(f'#[cfg(feature = "f{n}")]\nconst REV: &str = "{MERGED}";\n' for n in range(200))
        scanned = []

        class Counted(str):
            def count(self, sub, start=0, end=None):
                scanned.append((end if end is not None else len(self)) - start)
                return str.count(self, sub, start, len(self) if end is None else end)

        blank = check_pins.blank_code
        with patch.object(check_pins, 'blank_code', side_effect=lambda code, strings=False: Counted(blank(code, strings))):
            found = check_pins.rev_constants(text, 'REV')
        self.assertEqual(found[-1][0], 400)
        self.assertLessEqual(sum(scanned), len(text))

    def test_a_rev_in_a_table_that_closes_far_below_is_annotated_on_its_line(self):
        long_url = '\\\n'.join(['https://github.com/storytold/x'] + [''] * 59 + ['?ref=1.0.0'])
        self.write('Cargo.toml', f'[dependencies]\nx = {{ rev = "1.0.0", git = """{long_url}""" }}\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', '1.0.0', 'ahead'),
                   '/repos/storytold/x/commits/1.0.0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=2::', output)

    def test_a_manifest_rev_is_annotated_on_its_own_line(self):
        for key, value, line in (('rev', '"1.0.0"', 6), ('"rev"', '"1.0.0"', 6), ('rev', "'''1.0.0'''", 6),
                                 ('rev', '"""\n1.0.0"""', 7)):
            with self.subTest(key=key, value=value):
                self.write('Cargo.toml', '[package]\nname = "app"\nversion = "1.0.0"\n\n'
                           f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", {key} = {value} }}\n'
                           f'\n[package.metadata.pins]\nrev = "1.0.0"\n')
                answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', '1.0.0', 'ahead'),
                           '/repos/storytold/x/commits/1.0.0': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
                with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
                    code, output, _ = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn(f'::error file=Cargo.toml,line={line}::', output)
        for form, manifest in (('table', '[dependencies.x]\ngit = "https://github.com/storytold/x"\nrev = "1.0.0"\n'),
                               ('root dotted keys', 'dependencies.x.git = "https://github.com/storytold/x"\n\ndependencies.x.rev = "1.0.0"\n'),
                               ('escaped target key', '[target."cfg(target_os = \\"linux\\")".dependencies]\n\n'
                                                      'x = { git = "https://github.com/storytold/x", rev = "1.0.0" }\n')):
            with self.subTest(form=form):
                self.write('Cargo.toml', manifest + '\n[package]\nname = "app"\nversion = "1.0.0"\n')
                with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
                    code, output, _ = self.run_check(answers)
                self.assertIn('::error file=Cargo.toml,line=3::', output)

    def test_an_extra_rev_file_that_is_not_utf8_is_reported(self):
        (self.root / 'src').mkdir()
        (self.root / 'src/fork.rs').write_bytes(b'pub const REV: &str = "\xff";\n')
        code, output, _ = self.run_check({}, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('src/fork.rs: cannot read it for REV', output)

    def test_a_pull_request_into_the_branch_later_on_the_page_is_preferred(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': ({'items': []}, {'items': [{'number': 7, 'pull_request': {}}, {'number': 8, 'pull_request': {}}]}),
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_a_branch_name_git_allows_is_accepted(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}'))
        answers = compare('storytold/egui', 'release/v1+patch', MERGED, 'behind')
        code, output, _ = self.run_check(answers, '--integration-branches', 'storytold/egui=release/v1+patch')
        self.assertEqual(code, 0, output)

    def test_annotations_escape_the_file_and_the_message(self):
        self.write('a,b%c/Cargo.toml', f'[dependencies]\nx = {{ git = "https://gitlab.com/someone/x", rev = "{MERGED}" }}\n')
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=a%2Cb%25c/Cargo.toml,line=2::a,b%25c/Cargo.toml: dependencies.x pins', output)

    def commit_all(self):
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'init.defaultBranch=main',
               '-c', 'core.quotepath=false']
        subprocess.run([*git, 'init', '-q', str(self.root)], check=True)
        subprocess.run([*git, '-C', str(self.root), 'add', '.'], check=True)
        subprocess.run([*git, '-C', str(self.root), 'commit', '-q', '-m', 'x'], check=True)

    def test_a_tracked_manifest_missing_from_the_checkout_fails(self):
        self.write('Cargo.toml', '[package]\nname = "app"\n')
        self.write('crates/x/Cargo.toml', '[package]\nname = "x"\n')
        self.commit_all()
        (self.root / 'crates/x/Cargo.toml').unlink()
        code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('crates/x/Cargo.toml: cannot read it', output)

    def test_nested_manifests_are_found_whatever_the_pathspec_settings(self):
        self.write('Cargo.toml', '[package]\nname = "app"\n')
        self.write('crates/editor/x/Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{OPEN_HEAD}" }}\n')
        self.commit_all()
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', OPEN_HEAD, 'ahead'), '/search/issues': {'items': []}}
        for setting in ('GIT_GLOB_PATHSPECS', 'GIT_LITERAL_PATHSPECS', 'GIT_ICASE_PATHSPECS'):
            with self.subTest(setting=setting), patch.dict(os.environ, {setting: '1'}):
                code, output, _ = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn(f'crates/editor/x/Cargo.toml: storytold/x@{OPEN_HEAD[:10]} is not on main', output)

    def test_a_tracked_manifest_under_a_non_ascii_directory_is_read(self):
        self.write('crates/café/Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com:443/storytold/x", rev = "{MERGED}" }}\n')
        self.commit_all()
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', MERGED, 'identical')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)

    def test_a_git_checkout_git_cannot_list_fails(self):
        self.write('.git', 'gitdir: does-not-exist\n')
        self.write('Cargo.toml', '[package]\nname = "app"\n')
        code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('cannot list the tracked Cargo.toml files: git ls-files failed', output)

    def test_a_rejected_url_is_shown_without_credentials(self):
        self.write('Cargo.toml', '[dependencies]\n'
                   f'x = {{ git = "https://user:s3cret@gitlab.com/someone/x?token=t0k", rev = "{MERGED}" }}\n')
        code, output, _ = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('from https://gitlab.com/someone/x, which is not a GitHub repository', output)
        self.assertNotIn('s3cret', output)
        self.assertNotIn('t0k', output)

    def test_a_raw_c_string_with_quotes_inside_is_skipped(self):
        self.write('src/fork.rs', 'const C: &core::ffi::CStr = cr#"one " pub const REV: &str = "' + MERGED + '";"#;\n'
                   'pub const REV: &str = "' + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_a_directory_that_does_not_exist_fails(self):
        with redirect_stdout(io.StringIO()), patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as stop:
            main(['--directory', str(self.root / 'missing')], api=GitHub(opener=FakeApi({})))
        self.assertNotEqual(stop.exception.code, 0)

    def test_a_rev_constant_quoted_inside_a_string_is_skipped(self):
        self.write('src/fork.rs', 'const HELP: &str = r#"\npub const REV: &str = "' + MERGED + '";\n"#;\n'
                   'pub const REV: &str = "' + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_git_and_rev_outside_the_dependency_tables_are_not_pins(self):
        self.write('Cargo.toml', '[package]\nname = "app"\n\n[package.metadata.release]\n'
                   f'git = "https://gitlab.com/someone/x"\nrev = "{OTHER}"\n\n'
                   f'[target.\'cfg(windows)\'.dependencies]\nwp = {{ git = "ssh://git@ssh.github.com:443/storytold/winprint.rs.git", rev = "{MERGED}" }}\n')
        answers = {**default_branch('storytold/winprint.rs'), **compare('storytold/winprint.rs', 'main', MERGED, 'behind')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)

    def test_single_quoted_lockfile_sources_are_read(self):
        self.write('Cargo.lock', 'version = 4\n\n[[package]]\nname = "egui"\nversion = "0.1.0"\n'
                   f"source = 'git+https://github.com/storytold/egui.git?branch=feature#{OTHER}'\n")
        answers = {**compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn(f'Cargo.lock: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_unused_lockfile_patches_are_checked(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/craft-libs?rev={MERGED}#{MERGED}')
                   + '\n[[patch.unused]]\nname = "egui"\nversion = "0.33.0"\n'
                   f'source = "git+https://github.com/storytold/egui.git?branch=feature#{OTHER}"\n')
        answers = {**default_branch('storytold/craft-libs'), **compare('storytold/craft-libs', 'main', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn(f'Cargo.lock: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_a_rev_constant_with_rust_escapes_is_decoded(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + OTHER[:20] + '\\\n    ' + OTHER[20:38] + '\\x63\\u{6_3}";\n')
        answers = {**compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)
        self.assertNotIn('is not a string literal', output)

    def test_a_rev_that_ends_in_an_escaped_newline_is_not_a_commit(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + OTHER + '\\n";\n')
        self.write('Cargo.toml', f'[dependencies]\negui = {{ git = "https://github.com/storytold/egui", rev = "{OTHER}\\n" }}\n')
        code, output, calls = self.run_check({}, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f"src/fork.rs: REV is not a full commit hash (40 lowercase hexadecimal digits): '{OTHER}\\n'", output)
        self.assertIn(f"Cargo.toml: dependencies.egui has a rev that is not a full commit hash (40 lowercase hexadecimal digits): "
                      f"'{OTHER}\\n'", output)
        self.assertEqual(calls, [])

    def test_a_rev_constant_typed_by_the_str_path_is_checked(self):
        # Same-named constants of other types, and a trait's declaration with no value, are not pins.
        self.write('src/fork.rs', '#[cfg(windows)]\npub const REV: &str = "' + MERGED + '";\n'
                   "#[cfg(not(windows))]\npub const REV: &'static core::primitive::str = \"" + OTHER + '";\n'
                   'struct Cache<T, const REV: usize = 0>(T);\nmod bytes { pub const REV: &[u8; 4] = b"abcd"; }\n'
                   "trait Pinned { const REV: &'static str; }\n")
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)
        self.assertNotIn('is not a string literal', output)

    def test_a_rev_constant_with_a_parenthesized_type_is_checked(self):
        self.write('src/fork.rs', '#[cfg(windows)]\npub const REV: &str = "' + MERGED + '";\n'
                   "#[cfg(not(windows))]\npub const REV: (&'static (str)) = \"" + OTHER + '";\n'
                   # A macro's delimiter after the type is not part of it.
                   'macro_rules! pin { ((const REV: &str) = "example";) => {}; }\n'
                   # A macro's pattern or template that takes the value from the macro's input holds
                   # no pin; a template with a literal does.
                   "macro_rules! pinned { (const REV: (&str) = $rev:literal;) => { const REV: &str = $rev; }; ('}') => {}; }\n"
                   'macro_rules! π { ($rev:literal) => { const REV: &str = $ /* gap */ rev ; }; }\n'
                   # A definition a template holds has matchers of its own.
                   'macro_rules! outer { () => { macro_rules! inner { (const REV: (&str) = "example";) => {}; } }; }\n'
                   'macro_rules! q\u0301 { ($q\u0301:literal) => { const REV: (&str) = $q\u0301; }; }\n'
                   'macro_rules! wp { ($\u2118:literal) => { const REV: (&str) = $\u2118; }; }\n'
                   # A template of a definition inside a matcher is part of that matcher.
                   'macro_rules! wraps { (macro_rules! inner { () => { const REV: &str = "example"; } }) => {}; }\n'
                   'macro_rules! emitted { () => { const REV: (&str) = "' + EMITTED + '"; }; }\n'
                   'macro_rules! matched { (const REV: (&str) = "example";) => {}; [x] => {} }\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'),
                   **compare('storytold/egui', 'next', EMITTED, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)
        self.assertIn(f'src/fork.rs: storytold/egui@{EMITTED[:10]} is not on next', output)
        self.assertNotIn('example', output)
        self.assertNotIn('is not a string literal', output)

    def test_a_computed_rev_in_a_macro_template_is_reported(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + MERGED + '";\n'
                   'macro_rules! pinned { () => { const REV: &str = concat!("a", "b"); }; }\n'
                   'macro_rules! rev { () => { const REV: &str = $crate::REV; }; }\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind')}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count('src/fork.rs: REV is not a string literal to check'), 2, output)

    def test_a_checkout_other_than_the_workspace_is_reported_without_file_annotations(self):
        self.write('app/Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{OPEN_HEAD}" }}\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', OPEN_HEAD, 'ahead'), '/search/issues': {'items': []}}
        output = io.StringIO()
        subprocess.run(['git', 'init', '-q'], cwd=self.root / 'app', check=True)
        subprocess.run(['git', 'add', 'Cargo.toml'], cwd=self.root / 'app', check=True)
        # The action's path is normalized as actions/checkout normalizes its own, and starts at the
        # workspace whatever the current directory is.
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'GITHUB_WORKSPACE': str(self.root)}), redirect_stdout(output):
            code = main(['--require-git', '--checkout-path', ' missing/../app\n'],
                        api=GitHub(opener=FakeApi(answers), sleep=self.sleeps.append))
        self.assertEqual(code, 1, output.getvalue())
        self.assertIn(f'::error::Cargo.toml: storytold/x@{OPEN_HEAD[:10]} is not on main', output.getvalue())
        self.assertNotIn('::error file', output.getvalue())

    def test_a_directory_outside_the_workspace_is_rejected_in_a_workflow(self):
        (self.root / 'workspace').mkdir()
        (self.root / 'other' / '.git').mkdir(parents=True)
        error = io.StringIO()
        with patch.dict(os.environ, {'GITHUB_WORKSPACE': str(self.root / 'workspace')}), patch('sys.stderr', error), \
                self.assertRaises(SystemExit) as raised:
            main(['--require-git', '--directory', str(self.root / 'other')], api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('--directory is not inside the workspace', error.getvalue())

    def test_the_checkout_path_is_trimmed_as_actions_checkout_trims_it(self):
        # An empty path is the workspace; a file separator (U+001C), which JavaScript does not trim, stays.
        self.write('Cargo.toml', '[dependencies]\n')
        for path, code in (('', 0), (' \u3000', 0), ('\u001c', 2)):
            with self.subTest(path=path):
                cwd = os.getcwd()
                os.chdir(self.root)
                try:
                    with patch('sys.stderr', io.StringIO()), redirect_stdout(io.StringIO()):
                        try:
                            result = main(['--checkout-path', path], api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
                        except SystemExit as exit_:
                            result = exit_.code
                finally:
                    os.chdir(cwd)
                self.assertEqual(result, code)

    def test_a_directory_with_a_broken_git_inside_another_work_tree_is_not_a_checkout(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        (self.root / 'app' / '.git').mkdir(parents=True)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(['--require-git', '--directory', str(self.root / 'app')],
                        api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
        self.assertEqual(code, 1, output.getvalue())
        self.assertIn('is not a git checkout', output.getvalue())

    def test_a_git_failure_on_the_checkout_is_reported_with_its_message(self):
        (self.root / '.git').mkdir()
        failed = subprocess.CalledProcessError(128, ['git'], stderr=b'fatal: detected dubious ownership')
        output = io.StringIO()
        with patch('subprocess.run', side_effect=failed), redirect_stdout(output):
            code = main(['--require-git', '--directory', str(self.root)], api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
        self.assertEqual(code, 1, output.getvalue())
        self.assertIn('git rev-parse failed: fatal: detected dubious ownership', output.getvalue())

    def test_a_line_break_in_the_checkout_path_is_printed_quoted(self):
        error = io.StringIO()
        with patch('sys.stderr', error), self.assertRaises(SystemExit):
            main(['--directory', 'missing\n::error::injected'], api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
        self.assertNotIn('\n::error::injected', error.getvalue())
        self.assertIn("'missing\\n::error::injected'", error.getvalue())

    def test_a_directory_and_a_checkout_path_together_are_rejected(self):
        with patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as raised:
            main(['--directory', str(self.root), '--checkout-path', '.'], api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
        self.assertEqual(raised.exception.code, 2)

    def test_an_empty_directory_is_rejected(self):
        error = io.StringIO()
        with patch('sys.stderr', error), self.assertRaises(SystemExit) as raised:
            main(['--directory='], api=GitHub(opener=FakeApi({}), sleep=self.sleeps.append))
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('--directory is empty', error.getvalue())

    def test_two_branches_for_one_repository_are_rejected(self):
        error = io.StringIO()
        with patch('sys.stderr', error), self.assertRaises(SystemExit) as raised:
            self.run_check({}, '--integration-branches', 'storytold/egui=missing,Storytold/EGUI=next')
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('integration-branches names two branches for storytold/egui: missing and next', error.getvalue())

    def test_a_file_larger_than_the_limit_is_reported_and_not_checked(self):
        filler = '#' * (1024 * 1024) + '\n'
        self.write('Cargo.toml', f'[dependencies]\nx = {{ git = "https://github.com/storytold/x", rev = "{OTHER}" }}\n{filler}')
        self.write('src/fork.rs', 'pub const REV: &str = "' + OTHER + '";\n//' + filler)
        with patch.object(check_pins, 'MAX_FILE_BYTES', 1024 * 1024):
            code, output, calls = self.run_check({}, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('Cargo.toml: it is larger than 1 MiB, which check-pins does not read', output)
        self.assertIn('src/fork.rs: it is larger than 1 MiB, which check-pins does not read for REV', output)
        self.assertEqual(calls, [])

    def test_a_renamed_integration_branch_fails(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui?branch=next#{MERGED}'))
        # GitHub follows the old name of a renamed branch to the branch's new name.
        answers = {'/repos/storytold/egui/branches/next': {'name': 'main', 'commit': {'sha': tip('storytold/egui', 'main')}},
                   f'/repos/storytold/egui/compare/{tip("storytold/egui", "main")}...{MERGED}': {'status': 'behind'}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('storytold/egui has no branch next (set it in integration-branches)', output)

    def test_a_file_outside_the_checkout_is_not_read(self):
        outside = Path(self.temp.name).parent / f'{Path(self.temp.name).name}-outside.rs'
        outside.write_text('pub const REV: &str = "' + OTHER + '";\n', encoding='utf-8')
        self.addCleanup(outside.unlink)
        self.write('Cargo.toml', '[dependencies]\n')
        try:
            os.symlink(outside, self.root / 'linked.rs')
        except OSError:
            linked = False
        else:
            linked = True
        extra = f'../{outside.name}:REV=storytold/egui' + ('\nlinked.rs:REV=storytold/egui' if linked else '')
        code, output, calls = self.run_check({}, '--extra-rev-files', extra)
        self.assertEqual(code, 1, output)
        self.assertIn(f'../{outside.name}: it leads outside the checkout, which check-pins does not read for REV', output)
        if linked:
            self.assertIn('linked.rs: it leads outside the checkout, which check-pins does not read for REV', output)
        self.assertEqual(calls, [])

    @unittest.skipUnless(os.name == 'posix', 'Windows paths drop `missing/..` before the file is opened')
    def test_a_path_through_a_missing_directory_is_not_read(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + MERGED + '";\n')
        self.write('README.md', 'text\n')
        code, output, calls = self.run_check({}, '--extra-rev-files', 'missing/../src/fork.rs:REV=storytold/egui\n'
                                             'README.md/../src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('missing/../src/fork.rs: cannot read it for REV', output)
        # Nor does a path through a regular file.
        self.assertIn('README.md/../src/fork.rs: cannot read it for REV', output)
        self.assertEqual(calls, [])

    def test_an_escaped_rev_is_annotated_on_its_assignment_not_on_the_same_text_elsewhere(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1234', 'ahead'),
                   '/repos/storytold/x/commits/v1234': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[package.metadata]\nv = "v1234"\n\n[dependencies]\n'
                                      'x = { git = "https://github.com/storytold/x", rev = "v12\\u00334" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=5::', output)

    def test_a_rev_split_by_a_line_continuation_is_annotated_on_its_line_not_on_a_url_holding_its_text(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1234', 'ahead'),
                   '/repos/storytold/x/commits/v1234': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        for key in ('rev', '"rev"', "'rev'", '"r\\u0065v"'):
            with self.subTest(key=key):
                code, output, _ = self.parses('[dependencies]\nx = { git = """https://github.com/storytold/x?v1234\n'
                                              f'""", {key} = """v12\\\n    34""" }}\n', answers)
                self.assertEqual(code, 1, output)
                self.assertIn('::error file=Cargo.toml,line=3::', output)

    def test_a_line_continuation_in_another_string_does_not_drop_a_rev_line_without_budget_for_a_scan(self):
        text = '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "v1", features = ["""v\\\n  1"""] }\n'
        self.assertEqual(check_pins.tomllib.loads(text)['dependencies']['x']['features'], ['v1'])
        # The line is known without a scan of the whole text, which a tight budget may not allow.
        with patch.object(check_pins, 'string_lines', side_effect=AssertionError('scanned')):
            self.assertEqual(check_pins.rev_lines(text, {('dependencies', 'x'): 'v1'}), {('dependencies', 'x'): 2})

    def test_a_rev_whose_text_follows_a_line_continuation_keeps_the_line_holding_it_without_a_scan(self):
        text = '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = """\\\n    v1""" }\n'
        self.assertEqual(check_pins.tomllib.loads(text)['dependencies']['x']['rev'], 'v1')
        with patch.object(check_pins, 'string_lines', side_effect=AssertionError('scanned')):
            self.assertEqual(check_pins.rev_lines(text, {('dependencies', 'x'): 'v1'}), {('dependencies', 'x'): 3})
        # Text inside another escape is not the rev's text: the rev starts on line 2.
        text = '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = """\\u0033\\\n    \\u0031""" }\n'
        self.assertEqual(check_pins.tomllib.loads(text)['dependencies']['x']['rev'], '31')
        self.assertEqual(check_pins.rev_lines(text, {('dependencies', 'x'): '31'}), {('dependencies', 'x'): 2})
        # The search for the revs' text skips a line that starts with `#`, so the rev's value is found
        # on line 4, not on the URL's line 2.
        for rev in ('"""\\\n#v1"""', '"""\n#v1"""', "'''\n#v1'''"):
            with self.subTest(rev=rev):
                text = f'[dependencies]\nx = {{ git = """https://github.com/storytold/x?#v1\n""", rev = {rev} }}\n'
                self.assertEqual(check_pins.tomllib.loads(text)['dependencies']['x']['rev'], '#v1')
                self.assertEqual(check_pins.rev_lines(text, {('dependencies', 'x'): '#v1'}), {('dependencies', 'x'): 4})

    def test_an_escaped_rev_does_not_send_another_pin_with_the_same_rev_to_a_scan_of_the_whole_text(self):
        text = ('cargo-features = []\n\ndependencies = { x = { git = "https://github.com/storytold/x", rev = "v1" }, '
                'y = { git = "https://github.com/storytold/y", rev = """v\\\n  1""" } }\n\n[package]\nname = "app"\n')
        self.assertEqual(check_pins.tomllib.loads(text)['dependencies']['y']['rev'], 'v1')
        real_string_lines, parts = check_pins.string_lines, []

        def lines_of_part(part, wanted):
            parts.append(part)
            return real_string_lines(part, wanted)
        wanted = {('dependencies', 'x'): 'v1', ('dependencies', 'y'): 'v1'}
        with patch.object(check_pins, 'string_lines', side_effect=lines_of_part):
            self.assertEqual(check_pins.rev_lines(text, wanted), {('dependencies', 'x'): 3, ('dependencies', 'y'): 3})
        # A tight budget may not allow a scan of the whole text; the lines the parse read are enough.
        self.assertEqual(parts, [text[:text.index('\n\n[package]') + 1]])
        # Without room for that scan, only y's rev is escaped, so x keeps its line.
        budget = [10 ** 6]
        check_pins.rev_lines(text, wanted, budget)
        needed = 10 ** 6 - budget[0]
        self.assertEqual(check_pins.rev_lines(text, wanted, [needed - 1]), {('dependencies', 'x'): 3})
        y_first = text.replace('x = {', 'z = {').replace('y = {', 'x = {').replace('z = {', 'y = {')
        self.assertEqual(check_pins.rev_lines(y_first, wanted, [needed - 1]), {('dependencies', 'y'): 3})

    def test_escaped_rev_key_paths_are_kept_only_up_to_the_deepest_wanted_path(self):
        text = '[package.metadata.a.b.c]\nrev = "v\\u0031"\n'
        marked = [(text.index('"v'), text.index('"\n') + 1, 'v1')]
        budget = [10 ** 6]
        self.assertEqual(check_pins.escaped_keys(text, 0, len(text), marked, 6, budget),
                         {'v1': {('package', 'metadata', 'a', 'b', 'c', 'rev')}})
        # The parse takes the length of the text it reads, with the marker and the table its keys
        # start in, from the budget.
        self.assertEqual(budget, [10 ** 6 - len('["\\u0000"]\n' + text.replace('"v\\u0031"', '"\\u00000"'))])
        # Keys before the first table header get their path in the table the text starts in.
        inherited = 'x.rev = "v\\u0031"\n'
        token = [(inherited.index('"'), len(inherited) - 1, 'v1')]
        self.assertEqual(check_pins.escaped_keys(inherited, 0, len(inherited), token, 2, [10 ** 6]),
                         {'v1': {(check_pins.INHERITED, 'x', 'rev')}})
        self.assertEqual(check_pins.escaped_keys(text, 0, len(text), marked, 3, [10 ** 6]), {'v1': set()})
        # Without room in the budget, text that does not parse, or a string that reads as the marker,
        # the value's paths are unknown.
        self.assertEqual(check_pins.escaped_keys(text, 0, len(text), marked, 6, [len(text) - 1]), {'v1': {None}})
        self.assertEqual(check_pins.escaped_keys(text + '[', 0, len(text) + 1, marked, 6, [10 ** 6]), {'v1': {None}})
        text += 'other = "\\u00000"\n'
        self.assertEqual(check_pins.escaped_keys(text, 0, len(text), marked, 6, [10 ** 6]),
                         {'v1': {('package', 'metadata', 'a', 'b', 'c', 'rev'), ('package', 'metadata', 'a', 'b', 'c', 'other'), None}})

    def test_escaped_revs_in_two_tables_are_each_annotated_on_their_own_line(self):
        text = ('[workspace.dependencies.x]\ngit = "https://github.com/storytold/x"\nrev = "v\\u0031"\n\n'
                '[dependencies.x]\ngit = "https://github.com/storytold/x"\nrev = """v\\\n  1"""\n\n[package]\nname = "app"\n')
        wanted = {('workspace', 'dependencies', 'x'): 'v1', ('dependencies', 'x'): 'v1'}
        self.assertEqual(check_pins.rev_lines(text, wanted), {('workspace', 'dependencies', 'x'): 3, ('dependencies', 'x'): 7})

    def test_a_rev_after_a_multiline_url_holding_its_text_is_annotated_on_its_line(self):
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1', 'ahead'),
                   '/repos/storytold/x/commits/v1': {'sha': OPEN_HEAD}, '/search/issues': {'items': []}}
        code, output, _ = self.parses('[dependencies]\nx = { git = """https://github.com/storytold/x?v1\\\n'
                                      '    """, rev = "v1" }\n', answers)
        self.assertEqual(code, 1, output)
        self.assertIn('::error file=Cargo.toml,line=3::', output)

    def test_a_rev_before_a_multiline_url_holding_its_text_keeps_its_line_without_budget_for_a_scan(self):
        text = '[dependencies]\nx = { rev = "1.0.0", git = """https://github.com/storytold/x\\\n?1.0.0""" }\n'
        wanted = {('dependencies', 'x'): '1.0.0'}
        budget = [10 ** 9]
        self.assertEqual(check_pins.rev_lines(text, wanted, budget), {('dependencies', 'x'): 2})
        # The same budget less one character has no room left for the scan of the whole text.
        self.assertEqual(check_pins.rev_lines(text, wanted, [10 ** 9 - budget[0] - 1]), {('dependencies', 'x'): 2})

    def test_the_scan_for_an_ambiguous_rev_line_does_not_take_the_budget_of_later_revs(self):
        filler = ''.join(f'dep{n} = "1.{n}"\n' for n in range(200))
        text = ('[dependencies]\nx = { rev = "1.0.0", git = """https://github.com/storytold/x\\\n?1.0.0""" }\n'
                f'{filler}y = {{ git = "https://github.com/storytold/y", rev = "2.0.0" }}\n')
        wanted = {('dependencies', 'x'): '1.0.0', ('dependencies', 'y'): '2.0.0'}
        budget = [10 ** 9]
        self.assertEqual(check_pins.rev_lines(text, wanted, budget), {('dependencies', 'x'): 2, ('dependencies', 'y'): 204})
        # Less one character, the budget has no room for the scan, which comes after y is located.
        tight = [10 ** 9 - budget[0] - 1]
        self.assertEqual(check_pins.rev_lines(text, wanted, tight), {('dependencies', 'x'): 2, ('dependencies', 'y'): 204})

    def test_a_rev_constant_with_static_before_a_path_is_checked(self):
        self.write('src/fork.rs', "pub const REV: &'static::r#core::primitive::r#str = \"" + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_the_pull_request_search_is_for_the_full_hash_and_resolves_nothing(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), **open_pull('storytold/egui', 9, OPEN_HEAD)}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#9: merge it first, then pin its merge commit)', output)
        self.assertEqual([c for c in calls if '/commits/' in c], [])
        searches = [urllib.parse.parse_qs(c.partition('?')[2])['q'][0] for c in calls if c.startswith('/search/')]
        self.assertTrue(searches and all(q.startswith(f'{OPEN_HEAD} ') for q in searches), searches)

    def test_a_rate_limited_search_is_not_retried(self):
        self.write('Cargo.toml', f'[dependencies]\ny = {{ git = "https://github.com/storytold/y", rev = "{OPEN_HEAD}" }}\n')
        answers = {**default_branch('storytold/y'), **compare('storytold/y', 'main', OPEN_HEAD, 'ahead'),
                   '/search/issues': 'rate-limited'}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertEqual(len([c for c in calls if c.startswith('/search/')]), 1, calls)

    def test_a_failed_pull_request_lookup_does_not_end_the_search(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': {'items': [{'number': 6, 'pull_request': {}}, {'number': 7, 'pull_request': {}},
                                                {'number': 8, 'pull_request': {}}]},
                   '/repos/storytold/egui/pulls/6': 503,
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_a_rate_limited_pull_request_lookup_ends_the_search(self):
        for limit in (429, 'secondary-rate-limited'):
            with self.subTest(limit=limit):
                self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
                answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                           '/search/issues': {'items': [{'number': 6, 'pull_request': {}}, {'number': 7, 'pull_request': {}}]},
                           '/repos/storytold/egui/pulls/6': limit,
                           '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
                code, output, calls = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn(f'storytold/egui@{OPEN_HEAD[:10]} is not on next', output)
                self.assertEqual(calls.count('/repos/storytold/egui/pulls/6'), 1, calls)
                self.assertNotIn('/repos/storytold/egui/pulls/7', calls)

    def test_a_rate_limited_search_is_not_asked_again_for_another_pin(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}',
                                      f'git+https://github.com/storytold/winit.git?rev={OTHER}#{OTHER}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   **compare('storytold/winit', 'craft/0.30.13', OTHER, 'ahead'), '/search/issues': 'rate-limited'}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count(' is not on '), 2, output)
        self.assertEqual(len([c for c in calls if c.startswith('/search/')]), 1, calls)

    def test_every_pin_is_checked_before_pull_requests_are_looked_up(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}',
                                      f'git+https://github.com/storytold/winit.git?rev={MERGED}#{MERGED}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   **compare('storytold/winit', 'craft/0.30.13', MERGED, 'behind'), **open_pull('storytold/egui', 127, OPEN_HEAD)}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#127: merge it first', output)
        first_search = next(i for i, c in enumerate(calls) if c.startswith('/search/'))
        self.assertFalse([c for c in calls[first_search:] if '/compare/' in c], calls)

    def test_requests_resume_after_the_rate_limit_resets(self):
        now = [1000]
        fake = FakeApi({'/search/issues': ('rate-limited', {'items': []})})
        api = GitHub(opener=fake, sleep=self.sleeps.append, clock=lambda: now[0])
        with self.assertRaises(ApiError):
            api.get('/search/issues?q=a')
        with self.assertRaises(ApiError):
            api.get('/search/issues?q=b')
        self.assertEqual(len(fake.calls), 1, fake.calls)
        now[0] += 61
        self.assertEqual(api.get('/search/issues?q=a'), {'items': []})

    def test_a_secondary_rate_limit_pauses_every_request_for_a_minute(self):
        now = [1000]
        message = b'{"message": "You have exceeded a secondary rate limit."}'

        def opener(path):
            calls.append(path)
            if len(calls) == 1:
                headers = {'x-ratelimit-remaining': '4000', 'x-ratelimit-reset': '1005'}
                raise urllib.error.HTTPError(path, 403, 'Forbidden', headers, io.BytesIO(message))
            return {'sha': OPEN_HEAD}
        calls = []
        api = GitHub(opener=opener, sleep=self.sleeps.append, clock=lambda: now[0])
        with self.assertRaises(ApiError):
            api.get('/search/issues?q=a', optional=True)
        now[0] += 30
        with self.assertRaises(ApiError):
            api.get('/repos/storytold/x/commits/v1.0')
        self.assertEqual(len(calls), 1, calls)
        now[0] += 31
        self.assertEqual(api.get('/repos/storytold/x/commits/v1.0'), {'sha': OPEN_HEAD})

    def test_a_pull_request_lookup_that_fails_once_is_tried_again(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': {'items': [{'number': 7, 'pull_request': {}}]},
                   '/repos/storytold/egui/pulls/7': (503, {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}})}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#7: merge it first, then pin its merge commit)', output)

    def test_a_pull_request_that_failed_in_both_searches_counts_once(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': {'items': [{'number': 6, 'pull_request': {}}, {'number': 7, 'pull_request': {}}]},
                   '/repos/storytold/egui/pulls/6': 503,
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#7, which targets main, not next)', output)

    def test_a_failed_branch_search_falls_back_to_the_search_of_every_branch(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': (503, 503, 503, {'items': [{'number': 7, 'pull_request': {}}]}),
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#7, which targets main, not next)', output)

    def test_after_a_failed_branch_search_a_pull_request_into_the_branch_is_still_preferred(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': (503, 503, 503, {'items': [{'number': 7, 'pull_request': {}}, {'number': 8, 'pull_request': {}}]}),
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_after_a_failed_branch_search_a_pull_request_into_the_branch_on_a_later_page_is_preferred(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        items = [{'number': 7, 'pull_request': {}}] + [{'number': 100 + n} for n in range(99)] + [{'number': 8, 'pull_request': {}}]
        # The stand-in API serves the items 100 to a page.
        # The last: the search for next lists a pull request GitHub then does not answer for.
        unread = {'items': [{'number': 9, 'pull_request': {}}]}
        for failed in ((503, 503, 503), ({'items': [], 'incomplete_results': True},), (422,), (unread,)):
            with self.subTest(branch_search=failed):
                answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), '/search/issues': (*failed, {'items': items}),
                           '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                           '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
                code, output, _ = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_after_an_incomplete_or_refused_branch_search_a_pull_request_into_the_branch_is_still_preferred(self):
        both = {'items': [{'number': 7, 'pull_request': {}}, {'number': 8, 'pull_request': {}}]}
        for first in ({'items': [], 'incomplete_results': True}, 422):
            with self.subTest(first=first):
                self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
                answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'), '/search/issues': (first, both),
                           '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                           '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
                code, output, _ = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_a_retargeted_pull_request_from_the_branch_search_is_named_when_the_next_search_fails(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': ({'items': [{'number': 7, 'pull_request': {}}]}, 429),
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#7, which targets main, not next)', output)

    def test_a_branch_search_result_now_into_another_branch_keeps_the_preference(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': ({'items': [{'number': 7, 'pull_request': {}}]},
                                      {'items': [{'number': 7, 'pull_request': {}}, {'number': 8, 'pull_request': {}}]}),
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_a_retargeted_branch_search_result_does_not_stop_the_search_of_every_branch_early(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        others = [{'number': n, 'pull_request': {}} for n in range(100, 200)]
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': ({'items': [{'number': 7, 'pull_request': {}}]},
                                      {'items': others + [{'number': 8, 'pull_request': {}}]}),
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)

    def test_repeated_pull_request_lookup_failures_end_the_search(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': {'items': [{'number': n, 'pull_request': {}} for n in (6, 7, 8)]},
                   '/repos/storytold/egui/pulls/6': 503, '/repos/storytold/egui/pulls/7': 503,
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertNotIn('/repos/storytold/egui/pulls/8', calls)

    def test_a_pull_request_into_the_integration_branch_is_named_first(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD}#{OPEN_HEAD}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD, 'ahead'),
                   '/search/issues': {'items': [{'number': 7, 'pull_request': {}}, {'number': 8, 'pull_request': {}}]},
                   '/repos/storytold/egui/pulls/7': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'main'}},
                   '/repos/storytold/egui/pulls/8': {'state': 'open', 'head': {'sha': OPEN_HEAD}, 'base': {'ref': 'next'}}}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#8: merge it first, then pin its merge commit)', output)
        searches = [urllib.parse.parse_qs(c.partition('?')[2])['q'][0] for c in calls if c.startswith('/search/')]
        self.assertEqual(searches, [f'{OPEN_HEAD} repo:storytold/egui is:pr is:open base:next'], calls)

    def test_a_rev_constant_with_an_escape_rust_rejects_is_not_checked(self):
        self.write('src/fork.rs', 'pub const REV: &str = "' + OTHER[:39] + '\\q";\n')
        code, output, calls = self.run_check({}, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('src/fork.rs: REV is not a string literal to check', output)
        self.assertEqual(calls, [])

    def test_a_rev_constant_inside_a_block_comment_is_skipped(self):
        self.write('src/fork.rs', '/* The old pin:\npub const REV: &str = "' + MERGED + '";\n*/\n'
                   'pub const REV: &str = "' + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'behind'),
                   **compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_a_next_branch_repository_is_compared_with_next_not_its_default_branch(self):
        self.write('Cargo.toml', f'[patch.crates-io]\negui = {{ git = "https://github.com/storytold/egui.git", rev = "{MERGED}" }}\n'
                   f'winit = {{ git = "https://github.com/storytold/winit.git", rev = "{OTHER}" }}\n')
        answers = {**compare('storytold/egui', 'next', MERGED, 'identical'),
                   **compare('storytold/winit', 'craft/0.30.13', OTHER, 'behind')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 0, output)
        self.assertNotIn('/repos/storytold/egui', calls)
        self.assertNotIn('/repos/storytold/winit', calls)

    def test_a_named_branch_the_repository_does_not_have_fails(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/winit.git?rev={MERGED}#{MERGED}'))
        # A tag called next would compare as identical; the branch is looked up first.
        tag = {f'/repos/storytold/winit/compare/next...{MERGED}': {'status': 'identical'}}
        code, output, calls = self.run_check(tag, '--integration-branches', 'storytold/winit=next')
        self.assertEqual(code, 1, output)
        self.assertIn('storytold/winit has no branch next (set it in integration-branches)', output)
        self.assertFalse([c for c in calls if '/compare/' in c], calls)

    def test_a_rev_constant_with_its_literal_on_the_next_line_is_checked(self):
        self.write('src/fork.rs', '// pub const REV: &str = "' + MERGED + '";\n'
                   'pub const REV: &str =\n    // the egui commit\n    "' + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', OTHER, 'diverged'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)
        self.assertNotIn('head of open', output)

    def test_a_rev_constant_after_a_shebang_line_is_checked(self):
        answers = {**compare('storytold/egui', 'next', OTHER, 'diverged'), '/search/issues': {'items': []}}
        for first in ('#!/usr/bin/env -S cargo +nightly -Zscript \'say "hi\'\n', '#!/bin/x\r\'a"b\'\n', '#![allow(dead_code)]\n',
                      '#!\n[allow(dead_code)]\n'):
            with self.subTest(first=first):
                self.write('src/fork.rs', first + 'pub const REV: &str = "' + OTHER + '";\n')
                code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
                self.assertEqual(code, 1, output)
                self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)
        self.assertEqual(check_pins.without_shebang('#! /* x */ [a]\n'), '#! /* x */ [a]\n')
        # Rust's white space includes U+200E and leaves out U+00A0.
        self.assertEqual(check_pins.without_shebang('#!\u200e[a]\n'), '#!\u200e[a]\n')
        self.assertEqual(check_pins.without_shebang('#!\u00a0[a]\nx'), '      \nx')
        # Doc comments are not skipped; ordinary ones, nested ones included, are.
        for kept in ('#! // x\n[a]\n', '#! /* a /* b */ c */ [a]\n', '#!/**/[a]\n', '#!/*** x */[a]\n', '#!////x\n[a]\n'):
            self.assertEqual(check_pins.without_shebang(kept), kept, kept)
        for doc in ('#!/** x */[a]\n', '#!/*! x */[a]\n', '#!/// x\n[a]\n', '#!//! x\n[a]\n'):
            line = doc.split('\n')[0]
            self.assertEqual(check_pins.without_shebang(doc), ' ' * len(line) + doc[len(line):], doc)
        self.assertEqual(check_pins.without_shebang('#!/bin/sh "\nx'), '           \nx')

    def test_rust_white_space_marks_separate_the_parts_of_a_rev_constant(self):
        # rustc reads U+200E and U+200F as white space.
        text = 'pub const\u200eREV\u200f: &\u200e\'static\u200estr =\u200e"' + OTHER + '"\u200f;\n'
        self.assertEqual(check_pins.rev_constants(text, 'REV'), [(1, OTHER)])
        text = 'macro_rules!\u200em { ($rev:expr) => { const REV: &str = $\u200erev\u200e; } }\n'
        self.assertEqual(check_pins.rev_constants(text, 'REV'), [])

    def test_a_named_constant_missing_from_its_file_fails(self):
        self.write('src/fork.rs', 'pub const GIT: &str = "https://github.com/storytold/egui.git";\n')
        code, output, _ = self.run_check({}, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn('src/fork.rs: no string constant REV to check', output)

    def test_single_quoted_manifest_values_are_read_and_commented_ones_are_not(self):
        self.write('Cargo.toml', '[dependencies]\n'
                   f"# old = {{ git = 'https://github.com/storytold/indd-utils', rev = '{MERGED}' }}\n"
                   f"indd = {{ git = 'https://github.com/storytold/indd-utils', rev = '{OTHER}' }}\n")
        answers = {**default_branch('storytold/indd-utils'), **compare('storytold/indd-utils', 'main', OTHER, 'ahead'),
                   '/search/issues': {'items': []}}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn(f'Cargo.toml: storytold/indd-utils@{OTHER[:10]} is not on main', output)
        self.assertFalse([c for c in calls if MERGED in c], calls)

    def test_ssh_sources_name_their_github_repository(self):
        self.write('Cargo.lock', lock(f'git+ssh://git@github.com/Storytold/Acadrust.git#{MERGED}'))
        self.write('Cargo.toml', f'[dependencies]\nacad = {{ git = "ssh://git@github.com/storytold/acadrust.git", rev = "{MERGED}" }}\n')
        answers = {**default_branch('storytold/acadrust'), **compare('storytold/acadrust', 'main', MERGED, 'behind')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)

    def test_a_rev_from_a_repository_outside_github_fails(self):
        self.write('Cargo.toml', f'[dependencies]\nx = {{ git = "https://gitlab.com/someone/x", rev = "{MERGED}" }}\n')
        self.write('Cargo.lock', lock(f'git+https://gitlab.com/someone/x?rev={MERGED}#{MERGED}'))
        code, output, calls = self.run_check({})
        self.assertEqual(code, 1, output)
        self.assertIn('which is not a GitHub repository', output)
        self.assertIn('Cargo.lock: cannot tell which GitHub commit', output)
        self.assertEqual(calls, [])

    def test_an_api_error_is_tried_three_times_then_fails(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}'))
        code, output, calls = self.run_check({**branch_answer('storytold/egui', 'next'), '/repos/storytold/egui/compare/': 502})
        self.assertEqual(code, 1, output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 3, calls)
        self.assertEqual(len(self.sleeps), 2)
        self.assertIn('cannot be checked against its branch', output)
        self.assertIn('failed 3 times (HTTP 502)', output)

    def test_a_commit_github_does_not_know_fails(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}'))
        code, output, calls = self.run_check({'/search/issues': {'items': []}, **compare('storytold/egui', 'next', MERGED, None)})
        self.assertEqual(code, 1, output)
        self.assertIn('GitHub does not find the commit in storytold/egui', output)
        self.assertEqual(len([c for c in calls if '/compare/' in c]), 1, calls)


if __name__ == '__main__':
    unittest.main()

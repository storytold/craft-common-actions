"""The pinned-commit check, run on small checkouts with a stand-in GitHub API."""
from contextlib import redirect_stdout
from pathlib import Path
import hashlib
import http.client
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = ROOT / 'actions/check-pins'

sys.path.insert(0, str(ACTION_DIR))
from check_pins import ApiError, GitHub, main  # noqa: E402

MERGED = 'a' * 40
OPEN_HEAD = '2d57eb587d2aca5d58b965ff48a5a59e435f08cf'
OTHER = 'c' * 40


def lock(*sources):
    packages = ''.join(f'\n[[package]]\nname = "dep{i}"\nversion = "1.0.0"\nsource = "{source}"\n'
                       for i, source in enumerate(sources))
    return f'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n{packages}'


class TruncatedBody(io.RawIOBase):
    """A response body that ends before its declared length."""

    def read(self, *args):
        raise http.client.IncompleteRead(b'')


class UnreadBody(io.RawIOBase):
    """A response body that must not be read."""

    def read(self, *args):
        raise AssertionError('the body of a required request was read')


class FakeApi:
    """Answers GET paths from a table: a dict or list is the JSON answer, an int is an HTTP error
    with that status, 'rate-limited' and 'secondary-rate-limited' are GitHub's 403 rate-limit
    answers (by header and by message), 'truncated-403' is a 403 whose body cannot be read,
    'truncated' is a body that ends early, 'unread-403' is a 403 whose body fails the test when
    read, a tuple holds one such answer per request for its key in turn, and a path not in the table
    is a 404. A key matches its path without the query, or, ending in `/`, every path under it.
    Records every path asked for."""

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
                    raise urllib.error.HTTPError(path, 403, 'rate limit', {'x-ratelimit-remaining': '0'}, None)
                if answer == 'truncated':
                    raise http.client.IncompleteRead(b'{"sha"')
                if answer == 'truncated-403':
                    raise urllib.error.HTTPError(path, 403, 'Forbidden', {}, TruncatedBody())
                if answer == 'unread-403':
                    raise urllib.error.HTTPError(path, 403, 'Forbidden', {}, UnreadBody())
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
    return {f'/repos/{repo}/branches/{urllib.parse.quote(branch, safe="")}': {'commit': {'sha': tip(repo, branch)}}}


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
        environment = {key: value for key, value in os.environ.items() if key != 'GITHUB_ACTIONS'}
        self.env = patch.dict(os.environ, environment, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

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

    def test_a_manifest_rev_that_is_a_tag_is_compared(self):
        self.write('Cargo.toml', '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "v1.0.0+patch" }\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1.0.0%2Bpatch', 'behind')}
        code, output, _ = self.run_check(answers)
        self.assertEqual(code, 0, output)

    def test_require_git_fails_outside_a_checkout(self):
        self.write('Cargo.toml', '[package]\nname = "app"\n')
        code, output, _ = self.run_check({}, '--require-git')
        self.assertEqual(code, 1, output)
        self.assertIn('is not a git checkout; run actions/checkout before check-pins', output)

    def test_github_url_hosts_match_in_any_case(self):
        self.write('Cargo.toml', f'[dependencies]\negui = {{ git = "HTTPS://GitHub.com/storytold/egui", rev = "{MERGED}" }}\n')
        code, output, _ = self.run_check(compare('storytold/egui', 'next', MERGED, 'identical'))
        self.assertEqual(code, 0, output)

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

    def test_a_refused_required_request_is_retried_without_reading_its_body(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={MERGED}#{MERGED}'))
        code, output, calls = self.run_check({**branch_answer('storytold/egui', 'next'), '/repos/storytold/egui/compare/': 'unread-403'})
        self.assertEqual(code, 1, output)
        self.assertIn('failed 3 times (HTTP 403)', output)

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
        self.assertIn(f"src/fork.rs: REV is not a commit: '{OTHER}\\n'", output)
        self.assertIn(f"Cargo.toml: dependencies.egui has a rev that is not a commit: '{OTHER}\\n'", output)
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

    def test_a_rev_constant_with_static_before_a_path_is_checked(self):
        self.write('src/fork.rs', "pub const REV: &'static::r#core::primitive::r#str = \"" + OTHER + '";\n')
        answers = {**compare('storytold/egui', 'next', OTHER, 'ahead'), '/search/issues': {'items': []}}
        code, output, _ = self.run_check(answers, '--extra-rev-files', 'src/fork.rs:REV=storytold/egui')
        self.assertEqual(code, 1, output)
        self.assertIn(f'src/fork.rs: storytold/egui@{OTHER[:10]} is not on next', output)

    def test_a_tag_rev_is_resolved_before_its_pull_request_is_looked_up(self):
        self.write('Cargo.toml', '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "v1.0" }\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1.0', 'ahead'),
                   '/repos/storytold/x/commits/v1.0': {'sha': OPEN_HEAD}, **open_pull('storytold/x', 5, OPEN_HEAD, 'main')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('storytold/x@v1.0 is not on main (head of open x#5: merge it first, then pin its merge commit)', output)
        self.assertTrue(all(OPEN_HEAD in c for c in calls if c.startswith('/search/')), calls)

    def test_a_tag_of_hex_digits_is_resolved_before_its_pull_request_is_looked_up(self):
        self.write('Cargo.toml', '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "20261217" }\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', '20261217', 'ahead'),
                   '/repos/storytold/x/commits/20261217': {'sha': OPEN_HEAD}, **open_pull('storytold/x', 5, OPEN_HEAD, 'main')}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open x#5: merge it first, then pin its merge commit)', output)
        self.assertTrue(all(OPEN_HEAD in c for c in calls if c.startswith('/search/')), calls)

    def test_an_abbreviated_hash_github_does_not_resolve_is_searched_for_as_it_is(self):
        # A 403 without GitHub's rate-limit headers is a refusal, not a rate limit.
        for refusal in (503, 403, 'truncated-403', 'truncated'):
            with self.subTest(refusal=refusal):
                self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD[:12]}#{OPEN_HEAD[:12]}'))
                answers = {**compare('storytold/egui', 'next', OPEN_HEAD[:12], 'ahead'),
                           f'/repos/storytold/egui/commits/{OPEN_HEAD[:12]}': refusal, **open_pull('storytold/egui', 9, OPEN_HEAD)}
                code, output, _ = self.run_check(answers)
                self.assertEqual(code, 1, output)
                self.assertIn('(head of open egui#9: merge it first, then pin its merge commit)', output)

    def test_an_abbreviated_hash_is_searched_for_as_written(self):
        self.write('Cargo.lock', lock(f'git+https://github.com/storytold/egui.git?rev={OPEN_HEAD[:12]}#{OPEN_HEAD[:12]}'))
        answers = {**compare('storytold/egui', 'next', OPEN_HEAD[:12], 'ahead'),
                   f'/repos/storytold/egui/commits/{OPEN_HEAD[:12]}': {'sha': OPEN_HEAD}, **open_pull('storytold/egui', 9, OPEN_HEAD)}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertIn('(head of open egui#9: merge it first, then pin its merge commit)', output)
        searches = [urllib.parse.parse_qs(c.partition('?')[2])['q'][0] for c in calls if c.startswith('/search/')]
        self.assertTrue(searches and all(q.startswith(f'{OPEN_HEAD[:12]} ') for q in searches), searches)

    def test_a_rate_limited_search_or_tag_lookup_is_not_retried(self):
        self.write('Cargo.toml', '[dependencies]\nx = { git = "https://github.com/storytold/x", rev = "v1.0" }\n'
                   f'y = {{ git = "https://github.com/storytold/y", rev = "{OPEN_HEAD}" }}\n')
        answers = {**default_branch('storytold/x'), **compare('storytold/x', 'main', 'v1.0', 'ahead'),
                   **default_branch('storytold/y'), **compare('storytold/y', 'main', OPEN_HEAD, 'ahead'),
                   '/repos/storytold/x/commits/v1.0': 'rate-limited', '/search/issues': 'rate-limited'}
        code, output, calls = self.run_check(answers)
        self.assertEqual(code, 1, output)
        self.assertEqual(len([c for c in calls if '/commits/' in c]), 1, calls)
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

    def test_optional_requests_resume_after_the_rate_limit_resets(self):
        now = [1000]
        fake = FakeApi({'/search/issues': ('rate-limited', {'items': []})})
        api = GitHub(opener=fake, sleep=self.sleeps.append, clock=lambda: now[0])
        with self.assertRaises(ApiError):
            api.get('/search/issues?q=a', stop_at_rate_limit=True)
        with self.assertRaises(ApiError):
            api.get('/search/issues?q=b', stop_at_rate_limit=True)
        self.assertEqual(len(fake.calls), 1, fake.calls)
        now[0] += 61
        self.assertEqual(api.get('/search/issues?q=a', stop_at_rate_limit=True), {'items': []})

    def test_a_secondary_rate_limit_pauses_every_optional_request_for_a_minute(self):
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
            api.get('/search/issues?q=a', stop_at_rate_limit=True)
        now[0] += 30
        with self.assertRaises(ApiError):
            api.get('/repos/storytold/x/commits/v1.0', stop_at_rate_limit=True)
        self.assertEqual(len(calls), 1, calls)
        now[0] += 31
        self.assertEqual(api.get('/repos/storytold/x/commits/v1.0', stop_at_rate_limit=True), {'sha': OPEN_HEAD})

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

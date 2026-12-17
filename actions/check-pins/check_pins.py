#!/usr/bin/env python3
"""Fail when a git dependency commit the repository pins is not merged into that dependency's
integration branch.

The pins are read from the checked-out tree:
  - every Cargo.lock: `source = "git+<url>[?query]#<sha>"` (https or ssh GitHub URLs) in
    [[package]] and [[patch.unused]];
  - every Cargo.toml: each dependency with a `git` URL and a `rev` in [dependencies],
    [dev-dependencies], [build-dependencies], their [target.<cfg>.*] forms,
    [workspace.dependencies], [patch.<source>] and [replace];
  - the Rust string constants named by --extra-rev-files, one `path:CONSTANT=owner/repo` per line,
    for a commit a source file holds with no URL beside it. The literal may be on a later line than
    the declaration. Declarations inside comments and string literals are skipped.

For each distinct repository and commit, the branch's tip is read and the GitHub compare API is
asked for `<tip>...<commit>`: `identical` or `behind` means the branch contains the commit, and
anything else fails. The branch is the one --integration-branches names for the repository (default
storytold/egui=next, storytold/winit=craft/0.30.13 and storytold/harfbuzz=rust-subset-15.0.0), or
else the repository's default branch; a named branch the repository does not have fails. A failing
commit that is the head of an open pull request in its repository is reported with that pull
request's number. A pin whose GitHub repository cannot be told from its URL fails, and so does a
named constant that is not in its file. A GitHub request that fails is tried three times, then the
step fails. Each answer is kept for the rest of the run.

Usage: check_pins.py [--directory DIR] [--integration-branches LIST] [--extra-rev-files LINES] [--require-git]
--require-git (the action passes it) fails when DIR is not a git checkout.
It needs Python 3.11 or newer (tomllib).
The token is $GITHUB_TOKEN (optional), the API is $GITHUB_API_URL (default https://api.github.com).
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 and older
    tomllib = None
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BRANCHES = 'storytold/egui=next,storytold/winit=craft/0.30.13,storytold/harfbuzz=rust-subset-15.0.0'
ATTEMPTS = 3
# A GitHub repository URL as Cargo takes it (https, ssh, or ssh over port 443), with an optional
# .git and trailing slash.
GITHUB_URL = re.compile(
    r'^(?:https://github\.com(?::443)?|ssh://git@github\.com(?::22)?|ssh://git@ssh\.github\.com:443)/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$',
    re.IGNORECASE)
LOCK_SOURCE = re.compile(r'^git\+([^?#]+)(?:\?[^#]*)?#(.*)$')
CHAR_LITERAL = re.compile(r"'(?:\\(?:x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f]{1,6}\}|.)|[^\\'\n])'")
# A ref name (a rev, a branch): no whitespace, control characters or the characters git refuses in
# a ref name (`~ ^ : ? * [ \`). A branch in integration-branches also has no comma or `=`, which
# separate the input's items.
REV_TEXT = re.compile(r'^[^\s\x00-\x1f\x7f~^:?*\[\\]{1,255}$')
BRANCH_NAME = re.compile(r'^[^\s\x00-\x1f\x7f~^:?*\[\\,=]{1,255}$')
REPO_NAME = re.compile(r'^[\w.-]+/[\w.-]+$')
SKIP_DIRS = {'target', 'node_modules'}
# The manifest tables whose entries are dependencies, at the top level and under [target.<cfg>].
DEPENDENCY_TABLES = ('dependencies', 'dev-dependencies', 'dev_dependencies', 'build-dependencies',
                     'build_dependencies')
RAW_STRING = re.compile(r'[bc]?r(#*)"')


class Pin:
    def __init__(self, file, line, repo, rev):
        self.file, self.line, self.repo, self.rev = file, line, repo, rev


def repo_of(url):
    """owner/repo, lowercased, for a GitHub https or ssh URL; None for anything else."""
    match = GITHUB_URL.match(re.sub(r'[?#].*$', '', url.strip()))
    return f'{match[1]}/{match[2]}'.lower() if match else None


def tracked(root, name):
    """The repository paths of the files called `name` under root: git's tracked files in a work
    tree, otherwise a walk that skips hidden, target and node_modules directories. Raises
    RuntimeError when the directory is a git work tree and git cannot list its files."""
    if (root / '.git').exists():
        try:
            result = subprocess.run(['git', 'ls-files', '-z', '--', name, f'*/{name}'], cwd=root,
                                    capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            detail = getattr(error, 'stderr', None) or b''
            raise RuntimeError(f'git ls-files failed: {detail.decode(errors="replace").strip() or error}') from error
        return sorted(path.decode('utf-8', 'surrogateescape') for path in result.stdout.split(b'\0') if path)
    found = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(d for d in subdirectories if not d.startswith('.') and d not in SKIP_DIRS)
        if name in files:
            found.append(Path(directory, name).relative_to(root).as_posix())
    return sorted(found)


def shown(url):
    """url for a log line: scheme, host and path, without a user name, password, query or fragment."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ''
        port = f':{parts.port}' if parts.port else ''
    except ValueError:
        return '(a URL that cannot be read)'
    return urllib.parse.urlunsplit((parts.scheme, host + port, parts.path, '', ''))


def line_of(text, needle):
    """The first line number holding needle that is not a `#` comment line, or None."""
    for number, line in enumerate(text.splitlines(), 1):
        if needle in line and not line.lstrip().startswith('#'):
            return number
    return None


def lock_pins(path, text):
    pins, problems = [], []
    try:
        lock = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [], [(path, None, f'{path} is not valid TOML: {error}')]
    packages = lock.get('package', [])
    patch = lock.get('patch')
    unused = patch.get('unused', []) if isinstance(patch, dict) else []
    entries = (packages if isinstance(packages, list) else []) + (unused if isinstance(unused, list) else [])
    for package in entries:
        source = package.get('source') if isinstance(package, dict) else None
        if not isinstance(source, str) or not source.startswith('git+'):
            continue
        match = LOCK_SOURCE.match(source)
        line = line_of(text, source)
        repo = repo_of(match[1]) if match else None
        if repo and re.fullmatch(r'[0-9a-f]{7,40}', match[2]):
            pins.append(Pin(path, line, repo, match[2]))
        else:
            problems.append((path, line, f'{path}: cannot tell which GitHub commit {shown(source)} is'))
    return pins, problems


def manifest_pins(path, text):
    pins, problems = [], []
    try:
        manifest = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [], [(path, None, f'{path} is not valid TOML: {error}')]

    def entry(where, dependency):
        git = dependency.get('git') if isinstance(dependency, dict) else None
        if not isinstance(git, str) or 'rev' not in dependency:
            return
        rev = dependency['rev']
        repo = repo_of(git)
        line = line_of(text, rev) if isinstance(rev, str) else None
        if not isinstance(rev, str) or not REV_TEXT.fullmatch(rev):
            problems.append((path, line, f'{path}: {where} has a rev that is not a commit: {rev!r}'))
        elif not repo:
            problems.append((path, line, f'{path}: {where} pins {rev[:10]} from {shown(git)}, which is not a GitHub repository'))
        else:
            pins.append(Pin(path, line, repo, rev))

    def table(where, dependencies):
        if isinstance(dependencies, dict):
            for name, dependency in dependencies.items():
                entry(f'{where}.{name}', dependency)

    def sections(where, owner):
        """The dependency tables of a manifest or of one of its target tables."""
        for key in DEPENDENCY_TABLES:
            table(f'{where}{key}', owner.get(key))

    def tables(key):
        value = manifest.get(key)
        return value.items() if isinstance(value, dict) else ()

    sections('', manifest)
    for cfg, target in tables('target'):
        if isinstance(target, dict):
            sections(f'target.{cfg}.', target)
    for key, value in tables('workspace'):
        if key == 'dependencies':
            table('workspace.dependencies', value)
    for source, patches in tables('patch'):
        table(f'patch.{source}', patches)
    table('replace', manifest.get('replace'))
    return pins, problems


def blank_code(code, strings=False):
    """code with every `//` and (nested) `/* */` comment replaced by spaces, newlines kept. With
    strings, the contents of string literals (raw strings included) are blanked too, their quotes
    kept; otherwise string and character literals are left as they are."""
    out = list(code)
    i, depth, n = 0, 0, len(code)

    def blank(start, end):
        for k in range(start, end):
            if code[k] != '\n':
                out[k] = ' '

    while i < n:
        raw = RAW_STRING.match(code, i) if not depth and (i == 0 or not (code[i - 1].isalnum() or code[i - 1] == '_')) else None
        if raw:
            close = code.find('"' + raw[1], raw.end())
            end = n if close < 0 else close
            if strings:
                blank(raw.end(), end)
            i = n if close < 0 else close + 1 + len(raw[1])
            continue
        pair = code[i:i + 2]
        if depth:
            if pair == '/*':
                depth += 1
            elif pair == '*/':
                depth -= 1
            else:
                out[i] = code[i] if code[i] == '\n' else ' '
                i += 1
                continue
            out[i] = out[i + 1] = ' '
            i += 2
        elif pair == '/*':
            depth = 1
            out[i] = out[i + 1] = ' '
            i += 2
        elif pair == '//':
            while i < n and code[i] != '\n':
                out[i] = ' '
                i += 1
        elif code[i] == '"':
            start = i = i + 1
            while i < n and code[i] != '"':
                i += 2 if code[i] == '\\' else 1
            if strings:
                blank(start, min(i, n))
            i += 1
        elif code[i] == "'" and CHAR_LITERAL.match(code, i):
            i = CHAR_LITERAL.match(code, i).end()
        else:
            i += 1
    return ''.join(out)


def rev_constants(text, constant):
    """[(line, literal)] for every `const CONSTANT: &str = "<literal>";` outside comments and string
    literals (one per cfg branch, say), the literal on the same line or a later one, plain or raw;
    literal is None when the initializer is anything but one string literal."""
    declaration = re.compile(rf'(?<![\w$])const\s+(?:r#)?{re.escape(constant)}\s*:\s*&\s*(?:\'static\s+)?str\s*=\s*')
    literal = re.compile(r'(?:"((?:[^"\\]|\\.)*)"|r(#*)"(.*?)"\2)(?=\s*;)', re.S)
    code = blank_code(text)
    found = []
    for match in declaration.finditer(blank_code(text, strings=True)):
        value = literal.match(code, match.end())
        number = code.count('\n', 0, value.start() if value else match.start()) + 1
        found.append((number, None if not value else unescape(value[1]) if value[1] is not None else value[3]))
    return found


RUST_ESCAPE = re.compile(r'\\(?:([nrt\\0\'"])|x([0-7][0-9A-Fa-f])|u\{([0-9A-Fa-f][0-9A-Fa-f_]*)\}|(\r?\n)[ \t\r\n]*|(.?))', re.S)
SIMPLE_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', '\\': '\\', '0': '\0', "'": "'", '"': '"'}


def unescape(body):
    """The value of a Rust string literal's body with its escapes decoded, a backslash before a line
    end removing the line end and the whitespace after it; None when an escape is not valid Rust."""
    invalid = False

    def decode(match):
        nonlocal invalid
        simple, byte, code, line_end, other = match.groups()
        if simple:
            return SIMPLE_ESCAPES[simple]
        if byte:
            return chr(int(byte, 16))
        if code:
            digits = code.replace('_', '')
            value = int(digits, 16) if len(digits) <= 6 else -1
            if 0 <= value <= 0x10FFFF and not 0xD800 <= value <= 0xDFFF:
                return chr(value)
        elif line_end:
            return ''
        invalid = True
        return other or ''

    value = RUST_ESCAPE.sub(decode, body)
    return None if invalid else value


def parse_extra(lines):
    """[(path, constant, owner/repo)] from `path:CONSTANT=owner/repo` lines; raises ValueError."""
    entries = []
    for line in lines.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.fullmatch(r'([^:]+):([A-Za-z_][A-Za-z0-9_]*)=([\w.-]+/[\w.-]+)', line)
        if not match:
            raise ValueError(f'extra-rev-files line is not path:CONSTANT=owner/repo: {line}')
        entries.append((match[1].strip(), match[2], match[3].lower()))
    return entries


def parse_branches(text):
    """{owner/repo: branch} from `owner/repo=branch` items separated by commas or newlines."""
    branches = {}
    for item in re.split(r'[,\n]', text):
        item = item.strip()
        if not item:
            continue
        repo, _, branch = item.partition('=')
        repo, branch = repo.strip().lower(), branch.strip()
        if not REPO_NAME.fullmatch(repo) or not BRANCH_NAME.fullmatch(branch):
            raise ValueError(f'integration-branches item is not owner/repo=branch: {item}')
        branches[repo] = branch
    return branches


def collect(root, extra):
    """(pins, problems) for the tree at root. A problem is (file, line, message)."""
    pins, problems = [], []
    for name, reader in (('Cargo.lock', lock_pins), ('Cargo.toml', manifest_pins)):
        try:
            paths = tracked(root, name)
        except RuntimeError as error:
            problems.append((name, None, f'cannot list the tracked {name} files: {error}'))
            continue
        for path in paths:
            try:
                text = (root / path).read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError) as error:
                problems.append((path, None, f'{path}: cannot read it ({getattr(error, "strerror", None) or error}); '
                                             'check-pins needs a full checkout'))
                continue
            found, wrong = reader(path, text)
            pins += found
            problems += wrong
    for path, constant, repo in extra:
        try:
            text = (root / path).read_text(encoding='utf-8')
        except OSError as error:
            problems.append((path, None, f'{path}: cannot read it for {constant} ({error.strerror or error})'))
            continue
        found = rev_constants(text, constant)
        if not found:
            problems.append((path, None, f'{path}: no string constant {constant} to check'))
        for line, value in found:
            if value is None:
                problems.append((path, line, f'{path}: {constant} is not a string literal to check'))
            elif not REV_TEXT.fullmatch(value):
                problems.append((path, line, f'{path}: {constant} is not a commit: {value!r}'))
            else:
                pins.append(Pin(path, line, repo, value))
    return pins, problems


class ApiError(Exception):
    pass


class GitHub:
    """GET requests to the REST API, each tried ATTEMPTS times; answers are cached for the run."""

    def __init__(self, token=None, url=None, opener=None, sleep=time.sleep):
        self.token = token
        self.url = (url or os.environ.get('GITHUB_API_URL') or 'https://api.github.com').rstrip('/')
        self.opener = opener or self._open
        self.sleep = sleep
        self.cache = {}

    def _open(self, path):
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        request = urllib.request.Request(f'{self.url}{path}', headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b'null')

    def get(self, path):
        """The JSON answer; None for 404 and 422 (no such repository or commit); raises ApiError
        after ATTEMPTS failures of any other kind, and again for every later call with the path."""
        if path in self.cache:
            if isinstance(self.cache[path], ApiError):
                raise self.cache[path]
            return self.cache[path]
        last = None
        for attempt in range(ATTEMPTS):
            try:
                answer = self.opener(path)
                break
            except urllib.error.HTTPError as error:
                if error.code in (404, 422):
                    answer = None
                    break
                last = f'HTTP {error.code}'
            except (urllib.error.URLError, OSError, ValueError) as error:
                last = str(getattr(error, 'reason', None) or error)
            if attempt + 1 < ATTEMPTS:
                self.sleep(5 * (attempt + 1))
        else:
            self.cache[path] = ApiError(f'GET {path} failed {ATTEMPTS} times ({last})')
            raise self.cache[path]
        self.cache[path] = answer
        return answer


def check(pins, api, branches):
    """[(pin, message)] for the pins whose commit is not on their repository's integration branch,
    one per file and commit (a lockfile repeats a commit for each package it builds)."""
    failures = []
    reported = set()
    for pin in pins:
        if (pin.file, pin.repo, pin.rev) in reported:
            continue
        reported.add((pin.file, pin.repo, pin.rev))
        why = verdict(pin.repo, pin.rev, api, branches)
        if why:
            failures.append((pin, f'{pin.file}: {why}'))
    return failures


def verdict(repo, rev, api, branches):
    """None when rev is on repo's integration branch, else why not. The branch is resolved to its
    tip commit first, so a tag with the same name is never compared instead."""
    quoted = urllib.parse.quote
    try:
        branch = branches.get(repo)
        if not branch:
            info = api.get(f'/repos/{repo}')
            if not info or not info.get('default_branch'):
                return f'{repo}@{rev[:10]} cannot be checked: GitHub has no repository {repo}'
            branch = info['default_branch']
        tip = ((api.get(f'/repos/{repo}/branches/{quoted(branch, safe="")}') or {}).get('commit') or {}).get('sha')
        if not isinstance(tip, str) or not re.fullmatch(r'[0-9a-f]{40}', tip):
            return f'{repo}@{rev[:10]} cannot be checked: {repo} has no branch {branch} (set it in integration-branches)'
        compare = api.get(f'/repos/{repo}/compare/{tip}...{quoted(rev, safe="")}?per_page=1')
    except ApiError as error:
        return f'{repo}@{rev[:10]} cannot be checked against its branch: {error}'
    if compare and compare.get('status') in ('identical', 'behind'):
        return None
    if compare is None:
        message = f'{repo}@{rev[:10]} is not on {branch} (GitHub does not find the commit in {repo})'
    else:
        message = f'{repo}@{rev[:10]} is not on {branch}'
    number, base = open_pull_request(repo, rev, api) or (None, None)
    name = repo.split('/', 1)[1]
    if number and base == branch:
        message += f' (head of open {name}#{number}: merge it first, then pin its merge commit)'
    elif number:
        message += f' (head of open {name}#{number}, which targets {base}, not {branch})'
    return message


def open_pull_request(repo, rev, api):
    """(number, base branch) of an open pull request in repo whose head is rev, or None. The search
    also finds pull requests that only mention the commit or hold it below their head, so each
    candidate's head is read and compared. A failed request only leaves the pull request out."""
    if not re.fullmatch(r'[0-9a-f]{7,40}', rev):
        return None
    try:
        # The search API returns at most 1,000 results, in pages of up to 100.
        for page in range(1, 11):
            query = urllib.parse.urlencode({'q': f'{rev} repo:{repo} is:pr is:open', 'per_page': '100', 'page': str(page)})
            items = (api.get(f'/search/issues?{query}') or {}).get('items') or []
            for item in items:
                number = item.get('number')
                if 'pull_request' not in item or not isinstance(number, int):
                    continue
                pull = api.get(f'/repos/{repo}/pulls/{number}') or {}
                head = (pull.get('head') or {}).get('sha')
                if pull.get('state') == 'open' and isinstance(head, str) and head.startswith(rev):
                    return number, (pull.get('base') or {}).get('ref')
            if len(items) < 100:
                break
    except ApiError:
        return None
    return None


def escape(text, property_value=False):
    """text escaped for a GitHub Actions workflow command: its message, or with property_value a
    property such as file=."""
    text = text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    return text.replace(':', '%3A').replace(',', '%2C') if property_value else text


def main(argv=None, api=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--directory', default='.', help='the checkout to read (default: .)')
    parser.add_argument('--integration-branches', default=DEFAULT_BRANCHES,
                        help=f'owner/repo=branch items, comma- or newline-separated (default: {DEFAULT_BRANCHES})')
    parser.add_argument('--extra-rev-files', default='', help='path:CONSTANT=owner/repo lines')
    parser.add_argument('--require-git', action='store_true', help='fail unless the directory is a git checkout')
    args = parser.parse_args(argv)
    try:
        branches = parse_branches(args.integration_branches)
        extra = parse_extra(args.extra_rev_files)
    except ValueError as error:
        parser.error(str(error))
    root = Path(args.directory)
    if not root.is_dir():
        parser.error(f'--directory is not a directory: {root}')
    if args.require_git and not (root / '.git').exists():
        print(f'error: {root.resolve()} is not a git checkout; run actions/checkout before check-pins')
        return 1
    if tomllib is None:
        print(f'error: check-pins needs Python 3.11 or newer; {sys.executable} is {sys.version.split()[0]}')
        return 1
    api = api or GitHub(token=os.environ.get('GITHUB_TOKEN') or None)

    pins, problems = collect(root, extra)
    failures = problems + [(pin.file, pin.line, message) for pin, message in check(pins, api, branches)]
    annotate = os.environ.get('GITHUB_ACTIONS') == 'true'
    for file, line, message in sorted(set(failures), key=lambda f: (f[0], f[1] or 0, f[2])):
        if annotate:
            where = f'file={escape(file, True)}' + (f',line={line}' if line else '')
            print(f'::error {where}::{escape(message)}')
        else:
            print(f'error: {message}')
    distinct = sorted({(pin.repo, pin.rev) for pin in pins})
    if failures:
        return 1
    for repo, rev in distinct:
        print(f'{repo}@{rev[:10]} is on {branches.get(repo) or "the default branch"}')
    print(f'Every pinned git dependency commit ({len(distinct)}) is merged into its integration branch')
    return 0


if __name__ == '__main__':
    sys.exit(main())

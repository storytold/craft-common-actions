#!/usr/bin/env python3
"""Fail when a git dependency commit the repository pins is not merged into that dependency's
integration branch.

The pins are read from the checked-out tree:
  - every Cargo.lock: `source = "git+<url>[?query]#<sha>"` (https or ssh GitHub URLs) in
    [[package]] and [[patch.unused]];
  - every Cargo.toml: each dependency with a `git` URL in [dependencies], [dev-dependencies],
    [build-dependencies], their [target.<cfg>.*] forms, [workspace.dependencies],
    [patch.<source>] and [replace];
  - the Rust string constants named by --extra-rev-files, one `path:CONSTANT=owner/repo` per line,
    for a commit a source file holds with no URL beside it: constants typed `&str` or
    `&'static str`, `str` also written as a `core::primitive` or `std::primitive` path, the type or
    `str` also in parentheses, the literal
    plain (with its escapes decoded) or raw. The literal may be on a later line than the
    declaration. Declarations inside comments and string literals, declarations with no value,
    declarations in a `macro_rules!` rule's matcher or with a metavariable (`$rev`) as the value in
    its template, and constants of other types are skipped.

Every pin must be a full commit hash: 40 lowercase hexadecimal digits. Anything else fails without
being looked up: a manifest `rev` that is a branch, a tag, an abbreviated hash or any other text, a
git dependency in a manifest with no `rev` (a `branch`, a `tag` or the default branch), a lockfile
source whose commit is not a full hash, and a constant whose value is not one.

For each distinct repository and commit, the branch's tip is read and the GitHub compare API is
asked for `<tip>...<commit>`: `identical` or `behind` means the branch contains the commit, and
anything else fails. The branch is the one --integration-branches names for the repository (default
storytold/egui=next, storytold/winit=craft/0.30.13 and storytold/harfbuzz=rust-subset-15.0.0), or
else the repository's default branch; a named branch the repository does not have fails. A failing
commit that is the head of an open pull request in its repository is reported with that pull
request's number, once every pin has been compared. A pin whose GitHub repository cannot be told
from its URL fails, and so do a named constant that is not in its file and a file larger than
MAX_FILE_BYTES (16 MiB) or leading outside the directory, which is not read. A GitHub request that
fails is tried three times, sleeping at most 15 seconds in all between attempts, then the step
fails; so does a request GitHub rate-limits for longer than that sleep. After a rate limit, a
branch or compare request to the same GitHub API sleeps until the limit resets when that fits in
the request's 15 seconds and fails without being sent otherwise, and a pull request lookup is
skipped until the limit resets. Each answer is kept for the rest of the run.

Usage: check_pins.py [--directory DIR | --checkout-path PATH] [--integration-branches LIST]
                     [--extra-rev-files LINES] [--require-git]
--require-git (the action passes it) fails when DIR is not a git checkout, or, in a workflow, not
inside the workspace. --checkout-path (the action passes it) is read as actions/checkout reads its
`path`: trimmed and normalized.
It needs Python 3.11 or newer (tomllib).
The token is $GITHUB_TOKEN (optional), the API is $GITHUB_API_URL (default https://api.github.com);
any other API fails, since the pins read are of github.com repositories.
"""
import argparse
import bisect
import datetime
import email.utils
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import threading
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
LOOKUP_FAILURES = 2
# Lines past a line holding a rev that the locator reads to close the table or string around it.
LOCATE_LINES = 50
# Characters of a manifest the locator parses at most, over all its parses; past them a failing pin
# is annotated on its file alone.
LOCATE_CHARACTERS = 2_000_000
# Distinct revs of one manifest the locator looks for in one pass at most.
LOCATE_REVS = 100
# Bytes of a manifest, lockfile or Rust source the check reads at most; a larger file is reported
# without being read.
MAX_FILE_BYTES = 16 * 1024 * 1024
# The characters JavaScript's String.prototype.trim removes: white space and line terminators.
JS_WHITESPACE = ' \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
# Seconds a request's retries wait in all (5, then 10).
RETRY_DELAYS = 15
# Bytes of a 403 answer read to find a secondary rate limit's message, and the seconds the read
# may take.
RATE_LIMIT_BODY = 4096
RATE_LIMIT_BODY_SECONDS = 5
# A GitHub repository URL as Cargo takes it (https, with or without user information, ssh, or ssh
# over port 443), with an optional trailing slash; repo_of decodes and checks the owner and
# repository segments.
GITHUB_URL = re.compile(
    r'^(?:https://(?:[^@/?#\\]*@)?github\.com(?::443)?|ssh://git@github\.com(?::22)?|ssh://git@ssh\.github\.com:443)'
    r'/([^/]+)/([^/]+)/?$',
    re.IGNORECASE | re.ASCII)
# An owner or repository name, after percent-decoding (and, for a repository, after its .git).
GITHUB_NAME = re.compile(r'[\w.-]+', re.ASCII)
# A lockfile's git source: the URL, an optional query and the commit, with no line break in the URL
# or the query (matched against the whole value).
LOCK_SOURCE = re.compile(r'git\+([^?#\r\n]+)(?:\?[^#\r\n]*)?#(.*)', re.S)
# A full commit hash, the only form of pin the check accepts.
FULL_SHA = re.compile(r'[0-9a-f]{40}')
NOT_FULL_SHA = 'not a full commit hash (40 lowercase hexadecimal digits)'
# A bracket or a brace, a TOML comment, or a string of any of the four kinds (multiline basic,
# basic, multiline literal, literal), each to its closing delimiter; a multiline string's value may
# end in one or two quotes before it.
TOML_TOKEN = re.compile(r'''[\[\]{}]|#[^\n]*|"""(?:[^"\\]|\\.|"(?!""))*"{3,5}|"(?:[^"\\\n]|\\.)*"|'{3}(?:[^']|'(?!''))*'{3,5}|'[^'\n]*\'''', re.S)
# What a multiline string drops before its value's first character: the newline right after the
# opening delimiter, and (in a basic string) each line-ending `\` with the whitespace after it.
ML_BASIC_LEAD = re.compile(r'(?:\r?\n)?(?:\\[ \t]*\r?\n[ \t\r\n]*)*')
ML_LITERAL_LEAD = re.compile(r'(?:\r?\n)?')
# The characters Rust reads as white space (Unicode Pattern_White_Space).
RUST_WHITESPACE = '\t\n\x0b\x0c\r \x85\u200e\u200f\u2028\u2029'
# The key escaped_keys puts first in a path that is relative to the table its text starts in.
INHERITED = '\0'
# A line continuation in a multiline basic string: a `\` at a line's end, white space after it
# included.
LINE_CONTINUATION = re.compile(r'\\[ \t]*\r?\n[ \t\r\n]*')
# The key paths of the sources lock_pins reads, None (which no key is) standing for an item of an
# array.
SOURCE_PATHS = {('package', None, 'source'), ('patch', 'unused', None, 'source')}
CHAR_LITERAL = re.compile(r"'(?:\\(?:x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f]{1,6}\}|.)|[^\\'\n])'")
# A branch in integration-branches: no whitespace, control characters or the characters git refuses
# in a ref name (`~ ^ : ? * [ \`), and no comma or `=`, which separate the input's items.
BRANCH_NAME = re.compile(r'^[^\s\x00-\x1f\x7f~^:?*\[\\,=]{1,255}$')
REPO_NAME = re.compile(r'^[\w.-]+/[\w.-]+$', re.ASCII)
SKIP_DIRS = {'target', 'node_modules'}
# The manifest tables whose entries are dependencies, at the top level and under [target.<cfg>].
DEPENDENCY_TABLES = ('dependencies', 'dev-dependencies', 'dev_dependencies', 'build-dependencies',
                     'build_dependencies')
RAW_STRING = re.compile(r'[bc]?r(#*)"')
# White space in a Rust declaration: Python's \s, and the two marks rustc also reads as white space.
RS = r'[\s\u200e\u200f]'
# The type of a string slice constant: `&str` or `&'static str`, with str optionally spelled by its
# path in core or std, and either the whole type or str in parentheses.
STR_TYPE = re.compile(rf"(?:\({RS}*)*&{RS}*(?:'static(?:{RS}+|(?=::|\()))?(?:\({RS}*)*"
                      rf"(?:(?:::{RS}*)?(?:r#)?(?:core|std){RS}*::{RS}*(?:r#)?primitive{RS}*::{RS}*)?(?:r#)?str(?![\w$])"
                      rf"(?:{RS}*\))*")


class Pin:
    """A pinned commit; line is its line number, None, or a function that returns one of them."""

    def __init__(self, file, line, repo, rev):
        self.file, self.line, self.repo, self.rev = file, line, repo, rev


def repo_of(url):
    """owner/repo, percent-decoded and lowercased, for a GitHub https or ssh URL; None for anything
    else."""
    match = GITHUB_URL.match(re.sub(r'[?#].*$', '', url.strip()))
    if not match:
        return None
    owner, repo = urllib.parse.unquote(match[1]), urllib.parse.unquote(match[2])
    if repo[-4:].lower() == '.git':
        repo = repo[:-4]
    if not all(GITHUB_NAME.fullmatch(name) and name not in ('.', '..') for name in (owner, repo)):
        return None
    return f'{owner}/{repo}'.lower()


def shown_rev(rev):
    """A pin's full commit hash for a message, cut to 10 characters."""
    return rev[:10]


def tracked(root, name):
    """The repository paths of the files called `name` under root: git's tracked files in a work
    tree, otherwise a walk that skips hidden, target and node_modules directories. Raises
    RuntimeError when the directory is a git work tree and git cannot list its files."""
    if (root / '.git').exists():
        try:
            # Every tracked file is listed and matched by its name here, so pathspec settings
            # (GIT_GLOB_PATHSPECS, GIT_LITERAL_PATHSPECS and others) do not change the list.
            result = subprocess.run(['git', 'ls-files', '-z'], cwd=root, capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            detail = getattr(error, 'stderr', None) or b''
            raise RuntimeError(f'git ls-files failed: {detail.decode(errors="replace").strip() or error}') from error
        wanted = os.fsencode(name)
        return sorted(path.decode('utf-8', 'surrogateescape') for path in result.stdout.split(b'\0')
                      if path.rsplit(b'/', 1)[-1] == wanted)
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


def toml_path(document):
    """The key path of the one value in a TOML document of one key (a header line, or a key
    expression with `= 0`), None standing for the last item of an array; None when it does not
    parse."""
    try:
        node = tomllib.loads(document + '\n')
    except tomllib.TOMLDecodeError:
        return None
    path = []
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        path.append(key)
        if isinstance(node, list) and node:
            path.append(None)
            node = node[-1]
    return tuple(path)


def key_path(key):
    """The key path of a TOML key expression (dotted, with quoted parts as TOML reads them): () for
    None (no key), and ('?',) for text that is not a key."""
    if key is None:
        return ()
    return toml_path(f'{key}= 0') or ('?',)


def rev_value(gap, last):
    """Whether a TOML value is at a key whose last part is `rev`, from gap (the text between the
    value and the token before it) and last (that token, None at the start)."""
    if '=' not in gap:
        return False
    key = gap[:gap.rindex('=')].rstrip()
    part = re.split(r'[\s,{.]', key)[-1]
    if part:
        return part == 'rev'
    # The key's last part is a quoted string, the token before the value.
    return last is not None and last[:1] in '"\'' and key_path(last) == ('rev',)


def escaped_keys(text, start, end, marked, depth, budget):
    """{value: the set of key paths, of depth keys at most, of the strings in marked ((start, end,
    value) for each, in order)}, the paths read from text[start:end] (TOML from its start) with each
    of those strings replaced by a marker (None in a path standing for an item of an array). A
    string under a table header in that text gets its whole path; a string before the first one
    gets its path in the table that text starts in, after INHERITED. The parse takes the length of
    the text it reads from the budget. A value's set holds None when the budget has no room for the
    parse, when the text does not parse, or when one of its markers is not found once; it is empty
    when each of its strings' paths is longer than depth."""
    if not marked:
        return {}
    unknown = {value: {None} for *_, value in marked}
    markers, pieces, position = {}, [], start
    for number, (first, last, value) in enumerate(marked):
        # A NUL character starts each marker, so only a string written with a `\u0000` escape can
        # read as one.
        markers[f'\0{number}'] = value
        pieces += [text[position:first], f'"\\u0000{number}"']
        position = last
    pieces.append(text[position:end])
    # The keys before the first table header go into the INHERITED table.
    document = '["\\u0000"]\n' + ''.join(pieces)
    if budget[0] < len(document):
        return unknown
    budget[0] -= len(document)
    try:
        data = tomllib.loads(document)
    except ValueError:  # TOMLDecodeError, or an integer longer than Python converts
        return unknown
    # Each node's path is a link (its key, its parent's link), made into a tuple only for a marker.
    keys, stack, seen = {value: set() for value in unknown}, [(None, data)], {}
    while stack:
        link, node = stack.pop()
        if isinstance(node, dict):
            stack += [((key, link), item) for key, item in node.items()]
        elif isinstance(node, list):
            stack += [((None, link), item) for item in node]
        elif isinstance(node, str) and node in markers:
            seen[node] = seen.get(node, 0) + 1
            path = []
            while link is not None and len(path) <= depth + 1:
                key, link = link
                path.append(key)
            path.reverse()
            # A path longer than depth (after INHERITED) is the end of no wanted path's `rev` key.
            if len(path) - (path[:1] == [INHERITED]) <= depth:
                keys[markers[node]].add(tuple(path))
    # A marker the parse did not return once (another string with the same value, say) leaves its
    # value unknown.
    for marker, value in markers.items():
        if seen.get(marker) != 1:
            keys[value].add(None)
    return keys


def source_lines(text, sources):
    """{source: the line its text starts on} for each of sources (git sources) that the TOML string
    of a package's `source` key holds whole, as TOML reads it, the first such string for each (the
    key and its `=` on the line the string opens on). A string counts at the key path
    `package.[].source` or `patch.unused.[].source` (`[]` an item of an array, None in the path)."""
    return string_lines(text, {source: dict.fromkeys(SOURCE_PATHS, source) for source in sources})


def string_lines(text, wanted):
    """{name: the line its value starts on} for the names in wanted ({value: {key path: name}}):
    the first TOML string of text whose value, as TOML reads it, is a value of wanted at one of its
    key paths, from one pass over the brackets, braces, strings and comments of text. A string's
    key path is made of its table header, the keys of the inline tables and arrays around it
    (None for an item of an array) and its own key; a `[` that opens a line outside any array or
    inline table starts a table header, read to the line's end."""
    lines, line, counted = {}, 1, 0
    # table: the key path of the table header the token is under (None for a header that does not
    # parse); nesting: the key paths the inline tables and arrays open around it add; key_start:
    # where the key the next `=` closes starts.
    previous_end, table, nesting, key_start, position = 0, (), [], 0, 0
    while token := TOML_TOKEN.search(text, position):
        body, position = token[0], token.end()
        # The text between this token and the one before it, from the start of its line.
        newline = text.rfind('\n', previous_end, token.start())
        base = max(newline + 1, previous_end)
        before = text[base:token.start()]
        first = (newline >= 0 or previous_end == 0) and not before.strip()
        if newline >= 0:
            key_start = base
        if ',' in before:
            key_start = base + before.rindex(',') + 1
        # The key whose value this token is, or None when no `=` comes right before it (an item of
        # an array, or a key).
        equals = before.rfind('=')
        key = text[key_start:base + equals] if equals >= 0 and not before[equals + 1:].strip() else None
        previous_end = token.end()
        if body[0] in '#[]{}':
            if body[0] == '#':
                pass
            elif body in ']}':
                nesting = nesting[:-1]
            elif body == '[' and not nesting and first:
                end = text.find('\n', token.start())
                position = previous_end = len(text) if end < 0 else end
                table = toml_path(text[token.start():position])
            else:
                # An array adds an item to the path; an inline table that is an item adds nothing.
                nesting = [*nesting, key_path(key) + ((None,) if body == '[' else ())]
                key_start = token.end()
            continue
        delimiter = 3 if body[:3] in ('"""', "'''") else 1
        value, lead = body[delimiter:-3 if delimiter == 3 else -1], 0
        if delimiter == 3:
            lead = (ML_BASIC_LEAD if body[0] == '"' else ML_LITERAL_LEAD).match(value).end()
            value = value[lead:]
        if body[0] == '"' and '\\' in body:
            try:
                value = tomllib.loads(f'v = {body}')['v']
            except tomllib.TOMLDecodeError:
                continue
        if value in wanted and table is not None and key is not None:
            name = wanted[value].get((*table, *(part for keys in nesting for part in keys), *key_path(key)))
            if name is not None and name not in lines:
                start = token.start() + delimiter + lead
                line += text.count('\n', counted, start)
                counted = start
                lines[name] = line
    return lines


def rev_lines(text, wanted, budget=None):
    """{key path: line number} for each dependency key path in wanted ({key path: rev}): the line
    holding the rev text where TOML reads that rev in place; an empty rev gets no line. The
    lines holding any wanted text are taken in order, and for each the start of text that ends on
    it, or on one of the LOCATE_LINES lines after it, is parsed while budget (a one-item list of
    characters, LOCATE_CHARACTERS when not given) has room for it; each parse takes its length. A
    path a parse places for the first time gets the line holding the text after the previous
    successful parse when there is exactly one; when there are several (a multiline string in the
    same table holds the text too), the one where the string at its `rev` key starts, from one scan
    of the text after every other path is located that takes the text's length from the budget (or,
    when every path is placed, the length of the text up to the end of the last parse that placed
    one), or the first of them when the budget has no room for the scan; no line when there is none
    (a rev written with escapes) or the scan does not find it among them. Without room for the scan,
    a path whose rev text is on one line, beside an escaped string with the same value, gets that
    line when a parse of the lines since the previous one (taking their length from the budget)
    shows that no such string is at its `rev` key. A path no parse places gets the
    line where the string at its `rev` key starts, from the same scan, unless the budget ran out
    first, when it gets no line. Finding the lines that hold the revs' text is one scan, which
    takes the text's length for each rev from the budget too; a rev it has no room for is not located. Only the paths each
    parse places are kept, not the parse."""
    budget = [LOCATE_CHARACTERS] if budget is None else budget
    # A rev longer than any ref name (which the check rejects anyway) is not looked for.
    wanted = {path: rev for path, rev in wanted.items() if 0 < len(rev) <= 255}
    if not wanted:
        return {}
    # The scan below tries every rev at every character, so it costs the text's length for each
    # rev: the revs half the budget can afford (LOCATE_REVS at most) are looked for, leaving the
    # rest for parses, and the others are not located (their pins are annotated on the file
    # alone).
    affordable = min(LOCATE_REVS, budget[0] // 2 // max(len(text), 1))
    revs = list(dict.fromkeys(wanted.values()))[:affordable]
    if not revs:
        budget[0] = 0
        return {}
    budget[0] -= len(text) * len(revs)
    # Lines end at `\n` only, as in TOML (splitlines would also end one at U+2028 and others).
    lines, found = [line + '\n' for line in text.split('\n')], {}
    lines[-1] = lines[-1][:-1]
    if not lines[-1]:
        lines.pop()
    # ends[count]: the characters in the first count lines.
    ends = [0]
    for line in lines:
        ends.append(ends[-1] + len(line))
    # One list of lines per distinct rev, shared by the paths pinned to it, from one scan of the
    # text for all of them: at each place the longest rev starting there is found, and with it
    # every rev that is a start of that one.
    revs.sort(key=len, reverse=True)
    wanted = {path: rev for path, rev in wanted.items() if rev in revs}
    any_rev = re.compile('(?=(' + '|'.join(map(re.escape, revs)) + '))')
    starts = {rev: [other for other in revs if rev.startswith(other)] for rev in revs}
    by_rev = {rev: [] for rev in revs}
    for number, line in enumerate(lines, 1):
        if not line.lstrip().startswith('#'):
            longest = {match.group(1) for match in any_rev.finditer(line.rstrip('\r\n'))}
            held = {start for rev in longest for start in starts[rev]}
            for rev in held:
                by_rev[rev].append(number)
    holding = {path: by_rev[rev] for path, rev in wanted.items()}

    def placed(count):
        """The wanted paths whose rev is in place in the first count lines; None when they do not
        parse."""
        try:
            data = tomllib.loads(''.join(lines[:count]))
        except ValueError:  # TOMLDecodeError, or an integer longer than Python converts
            return None
        result = set()
        for path, rev in wanted.items():
            node = data
            for key in path:
                node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, dict) and node.get('rev') == rev:
                result.add(path)
        return result

    # spans: the escaped strings at `rev` keys in the lines a parse read since the previous one,
    # by the offsets of those lines, for the paths in rescue.
    assigned, scope, placed_by, rescue, spans, rescued = [], [len(text)], {}, {}, {}, {}
    # The most keys a wanted path's `rev` key has.
    depth = max((len(path) + 1 for path in wanted), default=1)

    def assignment(path, unscanned):
        """The line where the string at path's `rev` key starts, from one scan of the first scope
        characters of the text for every wanted path (taking their number from the budget); None
        when there is no such string, and unscanned when the budget has no room for the scan."""
        if not assigned:
            if budget[0] < scope[0]:
                assigned.append(None)
            else:
                budget[0] -= scope[0]
                by_value = {}
                for each, rev in wanted.items():
                    by_value.setdefault(rev, {})[(*each, 'rev')] = each
                assigned.append(string_lines(text[:scope[0]], by_value))
        return unscanned if assigned[0] is None else assigned[0].get(path)

    previous, done, unparsed, spent, ambiguous = 0, set(), set(), False, {}
    for number in sorted({number for numbers in by_rev.values() for number in numbers}):
        if len(done) == len(wanted) or spent:
            break
        # The line before the candidate comes first: a parse that ends there moves `previous` past
        # the lines holding the text that come before it.
        for end in range(max(number - 1, previous + 1), min(number + LOCATE_LINES, len(lines)) + 1):
            if end in unparsed:
                continue
            if budget[0] < ends[end]:
                spent = True
                break
            budget[0] -= ends[end]
            paths = placed(end)
            if paths is None:
                unparsed.add(end)
                continue
            # A path placed now got its rev after the previous parse that did not place it, on the
            # one line holding the text since then. With more than one such line (a multiline
            # string in the same table), or a basic string since then written with escapes whose
            # value is the rev (its text may be elsewhere), it gets the line where the string at
            # its `rev` key starts, found once every other path is located; without room for that
            # scan, the first such line, or no line for an escaped rev. The lines since then parse
            # as TOML from their start, so their tokens are whole.
            marked, gap_start, last = [], ends[previous], None
            for token in TOML_TOKEN.finditer(text, ends[previous], ends[end]):
                gap, gap_start = text[gap_start:token.start()], token.end()
                # A string at a `rev` key that holds a backslash (a line continuation included) or a
                # line break counts, unless its value is in its text as written (in a basic string,
                # with line continuations as its only escapes) on a line the search for the revs'
                # text read (one starting with `#` inside a multiline string is not).
                body = token[0]
                if body[0] in '"\'' and ('\\' in body or '\n' in body) and rev_value(gap, last):
                    try:
                        value = tomllib.loads(f'v = {body}')['v']
                    except tomllib.TOMLDecodeError:
                        value = None
                    unescaped = body[0] == "'" or '\\' not in LINE_CONTINUATION.sub('', body)
                    literal = value is not None and unescaped and value in body
                    if literal:
                        holder = bisect.bisect_right(ends, token.start() + body.index(value))
                        numbers = by_rev.get(value, [])
                        index = bisect.bisect_left(numbers, holder)
                        literal = index < len(numbers) and numbers[index] == holder
                    if value is not None and not literal:
                        marked.append((token.start(), token.end(), value))
                last = token[0]
            escaped = {value for *_, value in marked}
            for path in paths - done:
                numbers = holding[path]
                after = bisect.bisect_right(numbers, previous)
                stop = bisect.bisect_right(numbers, end)
                escapes = wanted[path] in escaped
                # A parse that adds one line holding the text placed the rev on that line.
                if stop - after == 1 and (not escapes or numbers[after] == end == previous + 1):
                    found[path] = numbers[after]
                elif stop > after or escapes:
                    ambiguous[path] = None if escapes or stop == after else numbers[after]
                    # The string at its `rev` key is in the text this parse read.
                    placed_by[path] = ends[end]
                    if escapes and stop - after == 1:
                        # The one line holding the text is path's when no escaped string there can
                        # be at its `rev` key.
                        rescue[path] = numbers[after], (ends[previous], ends[end])
                        spans[ends[previous], ends[end]] = marked
                done.add(path)
            previous = end
            if end >= number:
                break
    # A path no parse placed (its rev written with escapes, say, whether or not its text is also
    # elsewhere) gets the line where the string at its `rev` key starts, when the scan has room in
    # the budget. When every path left was placed by a parse, the scan reads only the text the last
    # of those parses read.
    if spent or all(path in done for path in holding):
        scope[0] = max(placed_by.values(), default=len(text))
    for path in holding:
        if path not in done and not spent:
            line = assignment(path, None)
            if line is not None:
                found[path] = line
    # The scan reads each string at its key, so the line it finds is the rev's own. Without room
    # for it, the key paths of the escaped strings in the lines a parse read can still show that
    # the one line holding a rev's text is its own.
    for path, unscanned in ambiguous.items():
        line = assignment(path, unscanned)
        if line is None and assigned[0] is None and path in rescue:
            line, span = rescue[path]
            if span not in rescued:
                rescued[span] = escaped_keys(text, *span, spans[span], depth, budget)
            keys, own = rescued[span].get(wanted[path], {None}), (*path, 'rev')
            # A whole path is path's when it is equal; a path in the table the lines start in can
            # be path's when it is an end of path's.
            if None in keys or own in keys or any((INHERITED, *own[start:]) in keys for start in range(len(own))):
                line = None
        if line is not None:
            found[path] = line
    return found


class Locator:
    """The lines of one manifest's revs, located only for pins whose annotations need them: each
    such pin's line is requested first, and the first line read locates every requested one in a
    single pass of rev_lines, with one LOCATE_CHARACTERS budget for the manifest."""

    def __init__(self, text):
        self.text, self.budget, self.requested, self.found = text, [LOCATE_CHARACTERS], {}, {}

    def line(self, key, rev):
        return Line(self, key, rev)

    def locate(self, key):
        if self.requested:
            located = rev_lines(self.text, self.requested, self.budget)
            # A key the pass leaves out is not located again.
            self.found.update({key: located.get(key) for key in self.requested})
            self.requested = {}
        return self.found.get(key)


class Line:
    """The line of one rev in a manifest: request() asks for it, and calling it returns it."""

    def __init__(self, locator, key, rev):
        self.locator, self.key, self.rev = locator, key, rev

    def request(self):
        if self.key not in self.locator.found:
            self.locator.requested[self.key] = self.rev

    def __call__(self):
        self.request()
        return self.locator.locate(self.key)


def lock_pins(path, text):
    pins, problems = [], []
    try:
        lock = tomllib.loads(text)
    except ValueError as error:  # TOMLDecodeError, or an integer longer than Python converts
        return [], [(path, None, f'{path} is not valid TOML: {error}')]
    packages = lock.get('package', [])
    patch = lock.get('patch')
    unused = patch.get('unused', []) if isinstance(patch, dict) else []
    entries = (packages if isinstance(packages, list) else []) + (unused if isinstance(unused, list) else [])
    sources = [package.get('source') if isinstance(package, dict) else None for package in entries]
    sources = [source for source in sources if isinstance(source, str) and source.startswith('git+')]
    lines = source_lines(text, set(sources)) if sources else {}
    for source in sources:
        match = LOCK_SOURCE.fullmatch(source)
        line = lines.get(source)
        repo = repo_of(match[1]) if match else None
        if not repo:
            problems.append((path, line, f'{path}: cannot tell which GitHub commit {shown(source)} is'))
        elif not FULL_SHA.fullmatch(match[2]):
            # The fragment is not printed: like the rest of a URL, it may hold credentials.
            problems.append((path, line, f'{path}: {shown(match[1])} is locked to a commit that is {NOT_FULL_SHA}'))
        else:
            pins.append(Pin(path, line, repo, match[2]))
    return pins, problems


def manifest_pins(path, text):
    pins, problems = [], []
    try:
        manifest = tomllib.loads(text)
    except ValueError as error:  # TOMLDecodeError, or an integer longer than Python converts
        return [], [(path, None, f'{path} is not valid TOML: {error}')]

    entries = []

    def table(where, dependencies):
        if isinstance(dependencies, dict):
            for name, dependency in dependencies.items():
                git = dependency.get('git') if isinstance(dependency, dict) else None
                if git is not None:
                    entries.append(((*where, name), git, dependency.get('rev')))

    def sections(where, owner):
        """The dependency tables of a manifest or of one of its target tables; where is the key
        path of owner."""
        for key in DEPENDENCY_TABLES:
            table((*where, key), owner.get(key))

    def tables(key):
        value = manifest.get(key)
        return value.items() if isinstance(value, dict) else ()

    sections((), manifest)
    for cfg, target in tables('target'):
        if isinstance(target, dict):
            sections(('target', cfg), target)
    for key, value in tables('workspace'):
        if key == 'dependencies':
            table(('workspace', 'dependencies'), value)
    for source, patches in tables('patch'):
        table(('patch', source), patches)
    table(('replace',), manifest.get('replace'))

    locator = Locator(text)
    for key, git, rev in entries:
        # A [patch] table's source may be a URL with credentials, shown without them.
        where = '.'.join(shown(part) if key[0] == 'patch' and index == 1 else part for index, part in enumerate(key))
        repo = repo_of(git) if isinstance(git, str) else None
        line = locator.line(key, rev) if isinstance(rev, str) else None
        if rev is None:
            # A branch, a tag or the default branch: the commit is chosen when Cargo resolves it.
            problems.append((path, None, f'{path}: {where} is a git dependency with no rev; pin it with rev = '
                                         'a full commit hash'))
        elif not isinstance(rev, str) or not FULL_SHA.fullmatch(rev):
            problems.append((path, line, f'{path}: {where} has a rev that is {NOT_FULL_SHA}: {rev!r}'))
        elif not repo:
            # A value that is not a string is not quoted: it may hold a URL with credentials.
            url = shown(git) if isinstance(git, str) else 'a git value that is not a URL string'
            problems.append((path, line, f'{path}: {where} pins {shown_rev(rev)} from {url}, which is not a GitHub repository'))
        else:
            pins.append(Pin(path, line, repo, rev))
    return pins, problems


def without_shebang(text):
    """text with a leading shebang line replaced by spaces, its newline kept, as rustc skips it: a
    `#!` at the start that is not followed by a `[` (an inner attribute, which is kept) past white
    space and comments that are not doc comments."""
    if not text.startswith('#!'):
        return text
    i, n = 2, len(text)
    while True:
        while i < n and text[i] in RUST_WHITESPACE:
            i += 1
        doc_line = text.startswith(('//!', '///'), i) and not text.startswith('////', i)
        doc_block = text.startswith(('/*!', '/**'), i) and not text.startswith(('/**/', '/***'), i)
        if text.startswith('//', i) and not doc_line:
            end = text.find('\n', i)
            i = n if end < 0 else end
        elif text.startswith('/*', i) and not doc_block:
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith('/*', i):
                    depth, i = depth + 1, i + 2
                elif text.startswith('*/', i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            break
    if text.startswith('[', i):
        return text
    end = text.find('\n')
    end = len(text) if end < 0 else end
    return ' ' * end + text[end:]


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


# A `macro_rules!` definition's start: its name (any run of characters that are not whitespace,
# brackets or punctuation that ends a name) and the bracket that opens its body.
MACRO_RULES = re.compile(rf'(?<![\w$])macro_rules{RS}*!{RS}*[^\s\u200e\u200f(){{}}\[\]!;,=]+{RS}*([({{\[])')
CLOSING = {'(': ')', '{': '}', '[': ']'}
# A macro template's value that is one metavariable and nothing else: `$` and a name (any run of
# characters that are not whitespace or punctuation), then `;`, in code whose comments are blanked.
METAVARIABLE = re.compile(rf'\${RS}*(?:r#)?[^\s\u200e\u200f;:.,+\-*/%&|^!<>=?@#$"\'`~(){{}}\[\]]+{RS}*;')


def macro_spans(code):
    """[(start, end, matcher)] of the arms' groups of each `macro_rules!` definition in code
    (comments and string contents already blanked), definitions inside a template included, sorted
    by start, from one pass over code's brackets: matcher is True for a rule's matcher and for any
    group inside one, False for a template. A group runs to its matching bracket or the end of
    code."""
    bodies = {match.start(1) for match in MACRO_RULES.finditer(code)}
    if not bodies:
        return []
    spans = []
    # One frame per open bracket: [start, is a rule's group, inside a matcher, whether the next
    # group of a definition's body is a matcher (None for a bracket that is not a body)].
    frames = []
    index = min(bodies)
    while index < len(code):
        char = code[index]
        if char in CLOSING:
            parent = frames[-1] if frames else None
            inherited = bool(parent and parent[2])
            if index in bodies:
                frames.append([index, False, inherited, True])
            elif parent and parent[3] is not None:
                frames.append([index, True, inherited or parent[3], None])
                parent[3] = not parent[3]
            else:
                frames.append([index, False, inherited, None])
        elif char in ')}]' and frames:
            start, group, matcher, _ = frames.pop()
            if group:
                spans.append((start, index + 1, matcher))
        elif char == "'" and CHAR_LITERAL.match(code, index):
            index = CHAR_LITERAL.match(code, index).end()
            continue
        index += 1
    spans += [(start, len(code), matcher) for start, group, matcher, _ in frames if group]
    return sorted(spans)


def rev_constants(text, constant):
    """[(line, literal)] for every `const CONSTANT: &str = "<literal>";` outside comments and string
    literals (one per cfg branch, say), the literal on the same line or a later one, plain or raw;
    the type is `&str`, `&'static str` or either with str spelled `core::primitive::str` or
    `std::primitive::str`, the type or str also in parentheses; literal is None when the
    initializer is anything but one string literal. Constants of other types and declarations with
    no value (in a trait) are not read, and neither are declarations in a `macro_rules!` rule's
    matcher or in its template when the value is a metavariable (`$rev`); any other declaration in
    a template is read like one outside a macro."""
    declaration = re.compile(rf'(?<![\w$])const{RS}+(?:r#)?{re.escape(constant)}{RS}*:{RS}*{STR_TYPE.pattern}{RS}*={RS}*')
    literal = re.compile(rf'(?:"((?:[^"\\]|\\.)*)"|r(#*)"(.*?)"\2)(?={RS}*;)', re.S)
    text = without_shebang(text)
    code = blank_code(text)
    blanked = blank_code(text, strings=True)
    # The groups are sorted by start and nest without crossing, and the declarations come in order:
    # one sweep keeps the groups open at the declaration on a stack, the innermost on top.
    macros = macro_spans(blanked)
    following, open_groups = 0, []
    found, number, counted = [], 1, 0
    for match in declaration.finditer(blanked):
        if match[0].count('(') != match[0].count(')'):
            # Parentheses that do not pair up are not a type's (a macro's delimiters, say).
            continue
        while following < len(macros) and macros[following][0] <= match.start():
            while open_groups and open_groups[-1][1] <= macros[following][0]:
                open_groups.pop()
            open_groups.append(macros[following])
            following += 1
        while open_groups and open_groups[-1][1] <= match.start():
            open_groups.pop()
        if open_groups and (open_groups[-1][2] or METAVARIABLE.match(blanked, match.end())):
            # A rule's matcher, or a template that takes the value from the macro's input.
            continue
        value = literal.match(code, match.end())
        # Declarations come in order, so the newlines are counted on from the previous one.
        position = value.start() if value else match.start()
        number += code.count('\n', counted, position)
        counted = position
        found.append((number, None if not value else unescape(value[1]) if value[1] is not None else value[3]))
    return found


RUST_ESCAPE = re.compile(r'\\(?:([nrt\\0\'"])|x([0-7][0-9A-Fa-f])|u\{([0-9A-Fa-f][0-9A-Fa-f_]*)\}|(\r?\n)[ \t\r\n]*|(.?))', re.S)
SIMPLE_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', '\\': '\\', '0': '\0', "'": "'", '"': '"'}


def unescape(body):
    """The value of a Rust string literal's body with its escapes decoded, a backslash before a line
    end removing the line end and the whitespace after it; None when an escape is not valid Rust."""
    invalid = [False]

    def decode(match):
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
        invalid[0] = True
        return other or ''

    value = RUST_ESCAPE.sub(decode, body)
    return None if invalid[0] else value


def valid_repo(name):
    """Whether name is owner/repo in ASCII word characters, dots and hyphens, neither part `.` or
    `..`, before any change of case."""
    return bool(REPO_NAME.fullmatch(name)) and not {'.', '..'} & set(name.split('/'))


def parse_extra(lines):
    """[(path, constant, owner/repo)] from `path:CONSTANT=owner/repo` lines; raises ValueError."""
    entries = []
    for line in lines.splitlines():
        line = line.strip()
        if not line:
            continue
        # The path is everything before the last `:`, so a path may hold a colon.
        match = re.fullmatch(r'(.+):([A-Za-z_][A-Za-z0-9_]*)=([^=]+)', line)
        if not match or not valid_repo(match[3]):
            raise ValueError(f'extra-rev-files line is not path:CONSTANT=owner/repo: {line}')
        entries.append((match[1].strip(), match[2], match[3].lower()))
    return entries


def parse_branches(text):
    """{owner/repo: branch} from `owner/repo=branch` items separated by commas or newlines; raises
    ValueError for an item that does not parse and for two different branches named for one
    repository (repository names compare without case)."""
    branches = {}
    for item in re.split(r'[,\n]', text):
        item = item.strip()
        if not item:
            continue
        repo, _, branch = item.partition('=')
        repo, branch = repo.strip(), branch.strip()
        if not valid_repo(repo) or not BRANCH_NAME.fullmatch(branch):
            raise ValueError(f'integration-branches item is not owner/repo=branch: {item}')
        repo = repo.lower()
        if branches.get(repo, branch) != branch:
            raise ValueError(f'integration-branches names two branches for {repo}: {branches[repo]} and {branch}')
        branches[repo] = branch
    return branches


class FileTooLarge(Exception):
    pass


class OutsideCheckout(Exception):
    pass


def read_file(root, path, rust=False):
    """The UTF-8 text of root/path, its line ends read as `\\n` (with rust, after without_shebang
    blanks a leading shebang line, which ends at the first `\\n`); raises OutsideCheckout, before
    reading it, when the path (its links followed) leads outside root, OSError or
    UnicodeDecodeError when it cannot be read, and FileTooLarge, before reading it, when it holds
    more than MAX_FILE_BYTES bytes."""
    try:
        file, top = (root / path).resolve(strict=True), root.resolve(strict=True)
    except RuntimeError as error:  # a symbolic link loop, before Python 3.13
        raise OSError(str(error)) from error
    # The checkout is matched by its file system identity, not by name (two directories' names may
    # differ only in case).
    top_stat = os.stat(top)
    if not any(os.path.samestat(os.stat(parent), top_stat) for parent in file.parents):
        raise OutsideCheckout()
    # A named pipe or a device could block the open or the read.
    checked = os.stat(file)
    if not stat.S_ISREG(checked.st_mode):
        raise OSError(f'{path} is not a regular file')
    # The path is opened as given, so a path the system does not follow (through a regular file,
    # say) still fails. The file opened must be the one checked above, compared with what was read
    # then (a path read again could lead elsewhere by now). The open does not block (a named pipe
    # put in the file's place opens at once), and what it opened is checked again.
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    with open(os.open(root / path, flags), 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f'{path} is not a regular file')
        if not os.path.samestat(opened, checked):
            raise OutsideCheckout()
        if opened.st_size > MAX_FILE_BYTES:
            raise FileTooLarge()
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise FileTooLarge()
    # Cargo and rustc accept a leading byte order mark, and so does the check.
    text = data.decode('utf-8-sig')
    if rust:
        text = without_shebang(text)
    return text.replace('\r\n', '\n').replace('\r', '\n')


def collect(root, extra):
    """(pins, problems) for the tree at root. A problem is (file, line, message)."""
    pins, problems = [], []
    too_large = f'it is larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB, which check-pins does not read'
    outside = 'it leads outside the checkout, which check-pins does not read'
    for name, reader in (('Cargo.lock', lock_pins), ('Cargo.toml', manifest_pins)):
        try:
            paths = tracked(root, name)
        except RuntimeError as error:
            problems.append((name, None, f'cannot list the tracked {name} files: {error}'))
            continue
        for path in paths:
            try:
                text = read_file(root, path)
            except FileTooLarge:
                problems.append((path, None, f'{path}: {too_large}'))
                continue
            except OutsideCheckout:
                problems.append((path, None, f'{path}: {outside}'))
                continue
            except (OSError, UnicodeDecodeError) as error:
                problems.append((path, None, f'{path}: cannot read it ({getattr(error, "strerror", None) or error}); '
                                             'check-pins needs a full checkout'))
                continue
            found, wrong = reader(path, text)
            pins += found
            problems += wrong
    for path, constant, repo in extra:
        try:
            text = read_file(root, path, rust=True)
        except FileTooLarge:
            problems.append((path, None, f'{path}: {too_large} for {constant}'))
            continue
        except OutsideCheckout:
            problems.append((path, None, f'{path}: {outside} for {constant}'))
            continue
        except (OSError, UnicodeDecodeError) as error:
            problems.append((path, None, f'{path}: cannot read it for {constant} ({getattr(error, "strerror", None) or error})'))
            continue
        found = rev_constants(text, constant)
        if not found:
            problems.append((path, None, f'{path}: no string constant {constant} to check'))
        for line, value in found:
            if value is None:
                problems.append((path, line, f'{path}: {constant} is not a string literal to check'))
            elif not FULL_SHA.fullmatch(value):
                problems.append((path, line, f'{path}: {constant} is {NOT_FULL_SHA}: {value!r}'))
            else:
                pins.append(Pin(path, line, repo, value))
    return pins, problems


class ApiError(Exception):
    def __init__(self, message, rate_limited=False):
        super().__init__(message)
        self.rate_limited = rate_limited


def error_body(error):
    """Up to RATE_LIMIT_BODY bytes of an HTTP error's body, lowercased; b'' when it cannot be read
    or does not arrive within RATE_LIMIT_BODY_SECONDS, and then the read is interrupted."""
    result = []

    def read():
        try:
            result.append(error.read(RATE_LIMIT_BODY) or b'')
        except Exception:  # noqa: BLE001 - any failure leaves the body unread
            pass
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    wait_for(reader, RATE_LIMIT_BODY_SECONDS)
    if reader.is_alive():
        interrupt(error)
    return result[0].lower() if result else b''


def wait_for(thread, seconds):
    """Wait for thread to end, at most seconds."""
    thread.join(seconds)


def interrupt(error):
    """Stop a stalled read of an HTTP error's body by shutting down the socket under the response
    (the caller closes the response). A read the shutdown does not end (on Windows, a blocked
    receive can stay blocked) ends at the request's 60-second socket timeout."""
    sock = getattr(getattr(getattr(getattr(error, 'fp', None), 'fp', None), 'raw', None), '_sock', None)
    try:
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def close_in_background(response):
    """Close a response on a thread of its own, so a close that waits for a read does not hold up
    the caller."""
    def close():
        try:
            response.close()
        except Exception:  # noqa: BLE001 - the response is done with either way
            pass
    threading.Thread(target=close, daemon=True).start()


def rate_limit(error):
    """The kind of GitHub rate limit an HTTP error is: 'secondary' (it applies to every request)
    when its message names a secondary rate limit, 'primary' (one API's quota is spent) when no
    requests are left and its message says the API rate limit was exceeded, 'unclear' when no
    requests are left and the message does not say which (it may be either), 'secondary' for any
    other 429, Retry-After or message naming a rate limit, else None."""
    if error.code not in (403, 429):
        return None
    headers = error.headers or {}
    spent = headers.get('x-ratelimit-remaining') == '0'
    # A blank Retry-After counts as absent.
    if not spent and (error.code == 429 or (headers.get('retry-after') or '').strip()):
        return 'secondary'
    # Only the message can tell a secondary limit from a spent quota, or a refusal from a limit.
    body = error_body(error)
    if b'secondary rate limit' in body:
        return 'secondary'
    if spent:
        return 'primary' if b'api rate limit exceeded' in body else 'unclear'
    return 'secondary' if b'rate limit' in body else None


def retry_after(value, now):
    """Seconds a Retry-After header value asks to wait, given as seconds or as an HTTP date; None
    when it is missing or cannot be read."""
    if value is None or not value.strip():
        return None
    digits = value.strip().lstrip('0') or '0'
    if re.fullmatch(r'[0-9]{1,10}', digits):
        return int(digits)
    try:
        when = email.utils.parsedate_to_datetime(value)
        if when.tzinfo is None:
            # An HTTP date without a zone (the asctime form) is in UTC.
            when = when.replace(tzinfo=datetime.timezone.utc)
        return max(0, when.timestamp() - now)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def rate_limit_pauses(error, kind, quota, now):
    """{API: seconds} each API (search, or core for the rest) waits after a rate limit of kind on
    quota: Retry-After pauses both, and so does a secondary limit without it (for one minute) and
    an unclear one (until the spent quota's x-ratelimit-reset when it reports one, else for one
    minute); a spent quota pauses quota until the later of x-ratelimit-reset (epoch seconds) and
    Retry-After, or for one minute when neither is given. Both apply when a response reports
    both."""
    headers = error.headers or {}
    retry = retry_after(headers.get('retry-after'), now)
    reset = headers.get('x-ratelimit-reset')
    reset = max(0, int(reset) - now) if reset is not None and re.fullmatch(r'[0-9]{1,12}', reset.strip()) else None
    spent = headers.get('x-ratelimit-remaining') == '0'
    pauses = {}
    if kind in ('secondary', 'unclear') or retry is not None:
        # A Retry-After may come with a secondary limit whose message was not read.
        both = retry if retry is not None else reset if kind == 'unclear' and reset is not None else 60
        pauses = {'search': both, 'core': both}
    if spent:
        known = [wait for wait in (reset, retry) if wait is not None]
        pauses[quota] = max(pauses.get(quota, 0), max(known) if known else 60)
    return pauses


API_URL = 'https://api.github.com'
# The characters a token may hold: printable ASCII without spaces.
TOKEN_TEXT = re.compile(r'[\x21-\x7e]+')
REDIRECT_REFUSED = f'a redirect away from {API_URL} was refused'


class SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to API_URL's origin, so the token is not sent anywhere else; any
    other redirect raises URLError with REDIRECT_REFUSED as its reason."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target, origin = urllib.parse.urlsplit(newurl), urllib.parse.urlsplit(API_URL)
            same = (target.scheme.lower() == origin.scheme and target.hostname == origin.hostname and target.port in (None, 443))
        except ValueError:
            same = False
        if not same:
            raise urllib.error.URLError(REDIRECT_REFUSED)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def make_opener(*handlers):
    """The opener the client's requests go through: SameOriginRedirects in place of urllib's
    redirect handler, and handlers."""
    return urllib.request.build_opener(SameOriginRedirects, *handlers)


OPENER = make_opener()


class GitHub:
    """GET requests to the REST API, each tried ATTEMPTS times; answers are cached for the run."""

    # The only API the requests (and the token) go to.
    URL = API_URL

    def __init__(self, token=None, opener=None, sleep=time.sleep, clock=time.time):
        self.token = token
        self.opener = opener or self._open
        self.sleep = sleep
        self.clock = clock
        self.cache = {}
        # {quota: the time its rate limit resets}
        self.limited = {}

    def _open(self, path):
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        request = urllib.request.Request(f'{self.URL}{path}', headers=headers)
        with OPENER.open(request, timeout=60) as response:
            return json.loads(response.read() or b'null')

    def get(self, path, optional=False):
        """The JSON answer; None for 404 and 422 (no such repository or commit); raises ApiError
        after ATTEMPTS failures of any other kind, and again for every later call with the path.
        A request waits at most RETRY_DELAYS seconds in all. A rate limit pauses its quota (search,
        or the rest of the API; both for a secondary limit) until it resets. An optional request
        raises at a rate limit, or during a pause without being sent. A required one waits for a
        limit that resets within the seconds it has left, else raises."""
        if path in self.cache:
            if isinstance(self.cache[path], ApiError):
                raise self.cache[path]
            return self.cache[path]
        quota = 'search' if path.startswith('/search/') else 'core'
        pause = max(0, self.limited.get(quota, 0) - self.clock())
        if pause:
            if optional or pause > RETRY_DELAYS:
                raise ApiError(f'GET {path} not sent: GitHub rate limit for the {quota} API', True)
            self.sleep(pause)
        last, waited = None, pause
        for attempt in range(ATTEMPTS):
            try:
                answer = self.opener(path)
                break
            except urllib.error.HTTPError as error:
                if error.code in (404, 422):
                    close_in_background(error)
                    answer = None
                    break
                last = f'HTTP {error.code}'
                # The headers' waits count from their arrival, before any time spent on the body.
                arrived = self.clock()
                kind = rate_limit(error)
                # Done with the response: a cached failure keeps the error, not its connection.
                close_in_background(error)
                if kind:
                    for api, pause in rate_limit_pauses(error, kind, quota, arrived).items():
                        self.limited[api] = max(self.limited.get(api, 0), arrived + pause)
                    # A limit that has already reset still gets the usual delay.
                    wait = self.limited.get(quota, 0) - self.clock()
                    if wait <= 0:
                        wait = max(0, min(5 * (attempt + 1), RETRY_DELAYS - waited))
                    if optional or attempt + 1 == ATTEMPTS or wait > RETRY_DELAYS - waited:
                        failure = ApiError(f'GET {path} failed: GitHub rate limit ({last})', True)
                        if attempt + 1 == ATTEMPTS and not optional:
                            # Every attempt was used, as for any other failure: kept for the run.
                            # An optional lookup is left to the quota's pause instead.
                            self.cache[path] = failure
                        raise failure
                    self.sleep(wait)
                    waited += wait
                    continue
            except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
                last = str(getattr(error, 'reason', None) or error) or type(error).__name__
            if attempt + 1 == ATTEMPTS:
                self.cache[path] = ApiError(f'GET {path} failed {ATTEMPTS} times ({last})')
                raise self.cache[path]
            # The usual delay, cut to what is left of RETRY_DELAYS (none when it is spent).
            delay = max(0, min(5 * (attempt + 1), RETRY_DELAYS - waited))
            if delay:
                self.sleep(delay)
                waited += delay
        self.cache[path] = answer
        return answer


def check(pins, api, branches):
    """[(pin, message)] for the pins whose commit is not on their repository's integration branch,
    one per file and commit (a lockfile repeats a commit for each package it builds). Each
    repository and commit is checked once, and every one before any open pull request is looked up
    for a failing one."""
    failing, reported, verdicts, hints = [], set(), {}, {}
    for pin in pins:
        if (pin.file, pin.repo, pin.rev) in reported:
            continue
        reported.add((pin.file, pin.repo, pin.rev))
        if (pin.repo, pin.rev) not in verdicts:
            verdicts[pin.repo, pin.rev] = verdict(pin.repo, pin.rev, api, branches)
        if verdicts[pin.repo, pin.rev]:
            failing.append((pin, *verdicts[pin.repo, pin.rev]))
    result = []
    for pin, message, branch in failing:
        if branch and (pin.repo, pin.rev) not in hints:
            hints[pin.repo, pin.rev] = hint(pin.repo, pin.rev, api, branch)
        result.append((pin, f'{pin.file}: {message}{hints.get((pin.repo, pin.rev), "") if branch else ""}'))
    return result


def verdict(repo, rev, api, branches):
    """None when rev is on repo's integration branch, else (why not, the branch when an open pull
    request may be named). The branch is resolved to its tip commit first, so a tag with the same
    name is never compared instead."""
    quoted = urllib.parse.quote
    try:
        branch = branches.get(repo)
        if not branch:
            info = api.get(f'/repos/{repo}')
            if not info or not info.get('default_branch'):
                return f'{repo}@{shown_rev(rev)} cannot be checked: GitHub has no repository {repo}', None
            branch = info['default_branch']
        found = api.get(f'/repos/{repo}/branches/{quoted(branch, safe="")}')
        found = found if isinstance(found, dict) else {}
        tip = (found.get('commit') or {}).get('sha')
        # GitHub answers for a renamed branch with the branch under its new name.
        if found.get('name') != branch or not isinstance(tip, str) or not re.fullmatch(r'[0-9a-f]{40}', tip):
            return f'{repo}@{shown_rev(rev)} cannot be checked: {repo} has no branch {branch} (set it in integration-branches)', None
        compare = api.get(f'/repos/{repo}/compare/{tip}...{rev}?per_page=1')
    except ApiError as error:
        return f'{repo}@{shown_rev(rev)} cannot be checked against its branch: {error}', None
    if compare and compare.get('status') in ('identical', 'behind'):
        return None
    if compare is None:
        return f'{repo}@{shown_rev(rev)} is not on {branch} (GitHub does not find the commit in {repo})', branch
    return f'{repo}@{shown_rev(rev)} is not on {branch}', branch


def hint(repo, rev, api, branch):
    """The text naming the open pull request whose head is rev, or ''."""
    number, base = open_pull_request(repo, rev, api, branch) or (None, None)
    name = repo.split('/', 1)[1]
    if number and base == branch:
        return f' (head of open {name}#{number}: merge it first, then pin its merge commit)'
    if number:
        return f' (head of open {name}#{number}, which targets {base}, not {branch})'
    return ''


def open_pull_request(repo, rev, api, branch):
    """(number, base branch) of an open pull request in repo whose head is rev (a full commit hash),
    or None. The search also finds pull requests that only mention the commit or hold it below their head, so each
    candidate's head is read and compared. Pull requests into branch are searched for first, then
    any; a failed search moves on to the next. The first pull request found into another branch is
    named only when the rest of its search page holds none into branch, and, when the search for
    branch failed, stopped at ten pages or left out a pull request it could not read, only when no
    later page of the search for any holds one either. A failed request only
    leaves the pull request out. A rate-limited request is not retried and ends the lookup, and so
    do failed lookups of LOOKUP_FAILURES pull requests."""
    # branch_searched: the search for pull requests into branch ran to its last page.
    failed, fallback, found_on_page, branch_searched = set(), None, False, True
    try:
        for qualifier in (f' base:{branch}', ''):
            # The search API returns at most 1,000 results, in pages of up to 100.
            for page in range(1, 11):
                query = urllib.parse.urlencode({'q': f'{rev} repo:{repo} is:pr is:open{qualifier}',
                                                'per_page': '100', 'page': str(page)})
                try:
                    result = api.get(f'/search/issues?{query}', optional=True)
                    # A refused search (None) or a partial one leaves the search for branch incomplete.
                    if not isinstance(result, dict) or result.get('incomplete_results'):
                        branch_searched = branch_searched and not qualifier
                    items = (result if isinstance(result, dict) else {}).get('items') or []
                except ApiError as error:
                    if error.rate_limited:
                        return fallback
                    branch_searched = False
                    break
                for item in items:
                    number = item.get('number')
                    if 'pull_request' not in item or not isinstance(number, int):
                        continue
                    try:
                        pull = api.get(f'/repos/{repo}/pulls/{number}', optional=True)
                        if not isinstance(pull, dict):
                            # A pull request GitHub does not answer for (404, 422) is left out too.
                            branch_searched = branch_searched and not qualifier
                            pull = {}
                    except ApiError as error:
                        failed.add(number)
                        # A pull request the search for branch leaves out may be one into branch.
                        branch_searched = branch_searched and not qualifier
                        if error.rate_limited or len(failed) >= LOOKUP_FAILURES:
                            return fallback
                        continue
                    head = (pull.get('head') or {}).get('sha')
                    base = (pull.get('base') or {}).get('ref')
                    if pull.get('state') != 'open' or not isinstance(head, str) or head != rev:
                        continue
                    if base == branch:
                        return number, base
                    # The search for branch can list a pull request since moved to another base.
                    fallback = fallback or (number, base)
                    # After a complete search for branch, no later page holds one into branch.
                    found_on_page = found_on_page or (not qualifier and branch_searched)
                if found_on_page or len(items) < 100:
                    break
            else:
                # Ten pages did not end the search, so it is not complete.
                branch_searched = False
    except ApiError:
        return fallback
    return fallback


def escape(text, property_value=False):
    """text escaped for a GitHub Actions workflow command: its message, or with property_value a
    property such as file=."""
    text = text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    return text.replace(':', '%3A').replace(',', '%2C') if property_value else text


def public_api(url):
    """Whether url is github.com's REST API: https://api.github.com, port 443 written or not, with no
    user information and no path but `/`."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme.lower() == 'https' and (parts.hostname or '') == 'api.github.com' and port in (None, 443)
            and '@' not in parts.netloc and parts.path in ('', '/') and not parts.query and not parts.fragment)


def work_tree_root(root):
    """Whether root holds `.git` and is the top of the work tree git finds there (not a directory of
    an enclosing repository's work tree). Raises RuntimeError, with git's message, when git cannot
    tell."""
    if not (root / '.git').exists():
        return False
    # At the top of a work tree, git prints `true` and an empty prefix.
    try:
        lines = subprocess.run(['git', 'rev-parse', '--is-inside-work-tree', '--show-prefix'], cwd=root,
                               capture_output=True, check=True).stdout.split(b'\n')
    except (OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, 'stderr', None) or b''
        raise RuntimeError(f'git rev-parse failed: {detail.decode(errors="replace").strip() or error}') from error
    return lines[:2] == [b'true', b'']


def main(argv=None, api=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    where = parser.add_mutually_exclusive_group()
    where.add_argument('--directory', default='.', help='the checkout to read (default: .)')
    where.add_argument('--checkout-path', help='the checkout to read, as actions/checkout reads its path: '
                        'trimmed and normalized (link/../app is app); in place of --directory')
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
    if args.checkout_path is not None:
        # The action's input, read as actions/checkout reads `path`: trimmed as JavaScript trims, an
        # empty path the workspace, then normalized before the system follows any link.
        # A relative path starts at the workspace, as it does for actions/checkout.
        path = args.checkout_path.strip(JS_WHITESPACE) or '.'
        root = Path(os.path.normpath(os.path.join(os.environ.get('GITHUB_WORKSPACE') or '.', path)))
    elif not args.directory:
        parser.error('--directory is empty')
    else:
        root = Path(args.directory)
    if not root.is_dir():
        # Paths are quoted, so a line break in one is printed as `\n` and starts no workflow command.
        parser.error(f'--directory is not a directory: {str(root)!r}')
    workspace = os.environ.get('GITHUB_WORKSPACE')
    # In a workflow, the checkout read is the workspace or a directory inside it, matched by file
    # system identity.
    if args.require_git and workspace:
        try:
            top = os.stat(workspace)
            resolved = root.resolve()
            inside = any(os.path.samestat(os.stat(each), top) for each in (resolved, *resolved.parents))
        except OSError:
            inside = False
        if not inside:
            parser.error(f'--directory is not inside the workspace: {str(root)!r}')
    if args.require_git:
        try:
            checkout = work_tree_root(root)
        except RuntimeError as error:
            print(f'error: cannot tell whether {str(root.resolve())!r} is a git checkout: {str(error)!r}')
            return 1
        if not checkout:
            print(f'error: {str(root.resolve())!r} is not a git checkout; run actions/checkout before check-pins')
            return 1
    if tomllib is None:
        print(f'error: check-pins needs Python 3.11 or newer; {sys.executable} is {sys.version.split()[0]}')
        return 1
    pins, problems = collect(root, extra)
    # The pins it reads are on github.com, so another API (GitHub Enterprise Server's) cannot answer
    # for them; a checkout with no pins needs no API.
    # The files' own problems are still reported.
    refused = bool(pins) and not public_api(os.environ.get('GITHUB_API_URL') or 'https://api.github.com')
    if refused:
        print('error: check-pins reads pins of github.com repositories and needs GITHUB_API_URL to be '
              'https://api.github.com')
    token = os.environ.get('GITHUB_TOKEN') or None
    # A token the requests would send is checked first; it is not printed, as a header error would.
    if pins and not refused and api is None and token is not None and not TOKEN_TEXT.fullmatch(token):
        print('error: GITHUB_TOKEN holds a space, a line break or another character a token does not hold')
        refused = True
    api = api or GitHub(token=token)
    # (file, line, message, the pin's repository and rev, or None for a problem).
    failures = [(*problem, None) for problem in problems]
    failures += [(pin.file, pin.line, message, (pin.repo, pin.rev))
                 for pin, message in check([] if refused else pins, api, branches)]
    # Annotations name files of the workflow's repository, so a checkout other than the workspace
    # (another repository, say) is reported in annotations without a file.
    try:
        at_workspace = not workspace or os.path.samefile(root, workspace)
    except OSError:
        at_workspace = False
    in_workflow = os.environ.get('GITHUB_ACTIONS') == 'true'
    annotate = in_workflow and at_workspace
    # A manifest line is a Line, located only for an annotation, the lines of one manifest together
    # in one pass. Each failure is then kept once by its file, line, message and pin.
    if annotate:
        for _, line, _, _ in failures:
            if isinstance(line, Line):
                line.request()

    def located(line):
        if not isinstance(line, Line):
            return line
        return line() if annotate else None
    failures = list(dict.fromkeys((file, located(line), message, pin) for file, line, message, pin in failures))
    # An annotation names the file by its path in the repository, wherever the checkout is.
    for file, line, message, _ in sorted(failures, key=lambda f: (f[0], f[1] or 0, f[2], str(f[3]))):
        if annotate:
            where = f'file={escape(file, True)}' + (f',line={line}' if line else '')
            print(f'::error {where}::{escape(message)}')
        elif in_workflow:
            print(f'::error::{escape(message)}')
        else:
            print(f'error: {message}')
    distinct = sorted({(pin.repo, pin.rev) for pin in pins})
    if failures or refused:
        return 1
    for repo, rev in distinct:
        print(f'{repo}@{shown_rev(rev)} is on {branches.get(repo) or "the default branch"}')
    print(f'Every pinned git dependency commit ({len(distinct)}) is merged into its integration branch')
    return 0


if __name__ == '__main__':
    sys.exit(main())

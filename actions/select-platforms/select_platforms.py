#!/usr/bin/env python3
"""Pick the gate legs, and with --select-tests the tests, a pull request needs.

Legs: a pull request runs the legs in `--select-os` (macOS, Windows) only when it can change what
they test: a change to a crate with platform-specific code or to a crate that depends on one, to the
build setup (workflows, lockfile, root manifest, toolchain, cargo config), to `--paths`, or to a
file outside every workspace member that is not documentation.

Tests (`--select-tests`): a pull request runs the tests of the members that own a changed file, of
the members that declare a read of a changed file (`[package.metadata.craft] reads`), and of every
member that depends on those by any dependency kind; a change in any member also runs the tests of
the members with `reads-every-member = true`, without their dependents. It runs every test when the
build setup, `--paths`, a member's own Cargo.toml (its features and dependencies reach every crate
of a feature-unified build) or a non-documentation file outside every member changed, and otherwise
none when only documentation outside every member changed. The same pass fails when a member
compiles a source that names a path into another member's directory that the member's `reads` does
not declare, so the declarations stay complete. A member compiles its own sources, its crate roots
wherever its targets put them, the files its `#[path]` modules and literal `include!` calls name,
and the modules those files declare, wherever they are. The job log lists the members whose tests
do not run. With `--shard-members` (one line per test shard: the members it tests, `(rest)` or
`(always)`), it also picks the shards that run: those that test a selected member, and the
`(always)` ones; the log lists the others with the reason.

A pull request labelled `--label`, and every other event, runs every leg and every test.

Writes `os` (a JSON array for the matrix), `platform` (true/false), `reason`, `tests`
(all/some/none), `filter` (a nextest filterset), `skip` (the members whose tests do not run),
`tests-reason` and `shards` (a JSON array of shard numbers, empty without `--shard-members`) to
GITHUB_OUTPUT.
"""
import argparse
import bisect
import fnmatch
import functools
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

# Changes that reach every crate's build. `*` also matches `/`, as in changed-paths.yml.
BUILD_SETUP = ('.github/*', 'Cargo.lock', 'Cargo.toml', 'rust-toolchain', 'rust-toolchain.toml',
               '.cargo/*', '.config/*')
# Files outside every workspace member that no build reads.
DOCUMENTATION = ('*.md', 'docs/*', 'LICENSE*')

CFG = re.compile(r'\bcfg(?:_attr)?!?\s*\(')
# Any cfg word, before comments are blanked: a comment can sit between `cfg` and its parenthesis.
CFG_WORD = re.compile(r'\bcfg(?:_attr)?\b')
# A predicate that differs between Linux, macOS and Windows. Any target_os or target_vendor
# counts: a Linux-only branch has an alternative that runs on the other systems.
PLATFORM = re.compile(r'\b(?:windows|unix|target_os|target_vendor)\b|\btarget_family\s*=\s*"(?:windows|unix)"')

# A decoded string literal that climbs out of its directory: `"../x"`, or `"/../x"` as concat!'ed
# onto CARGO_MANIFEST_DIR.
RELATIVE = re.compile(r'/?(?:\.\./)+[^\n]*\Z')
# A path segment other than `.` or `..`: a literal without one names no file.
NAMED_SEGMENT = re.compile(r'(?:\A|/)(?!\.\.?(?:/|\Z))[^/]')
# Prefix tests and repeats of literals of `..` steps alone do not name directories.
PREFIX_TEST_BEFORE = re.compile(r'\b(?:starts_with|ends_with|strip_prefix|strip_suffix|trim_start_matches'
                                r'|trim_end_matches)\s*\(\s*&?\s*\Z')
NOT_A_READ_AFTER = re.compile(r'\s*\.\s*repeat\s*\(')
REPEAT_BINDING = re.compile(r'\blet\s+(?:mut\s+)?(?P<name>\w+)\s*(?::[^=;]+)?=\s*\Z')
# A `let` of the member's directory joined with the literal that follows.
MANIFEST_JOIN_BINDING = re.compile(
    r'\blet\s+(?:mut\s+)?(?P<name>\w+)\s*(?::[^=;{}]+)?=\s*(?:(?:std\s*::\s*)?path\s*::\s*)?'
    r'(?:Path\s*::\s*new|PathBuf\s*::\s*from)\s*\(\s*env!\s*\(\s*"CARGO_MANIFEST_DIR"\s*\)\s*\)'
    r'\s*\.\s*join\s*\(\s*\Z')
JOIN_AFTER = re.compile(r'\s*,?\s*\)\s*\.\s*(?:join|push)\s*\(\s*')
# A method on a joined path that can move it out of the directory it names.
PATH_CHANGE_AFTER = re.compile(r'\s*,?\s*\)\s*\.\s*(?:parent|ancestors|pop|set_file_name|set_extension'
                               r'|with_file_name|with_extension|with_added_extension|components|iter'
                               r'|canonicalize|read_link|to_string_lossy|to_str|to_string|display'
                               r'|into_os_string|as_os_str|as_str)\b')
# Path-to-string conversions, and the calls after one that leave its text unchanged.
PATH_CONVERSIONS = {'to_string_lossy', 'to_str', 'to_string', 'display', 'into_os_string', 'as_os_str', 'as_str'}
TEXT_KEEPING_CALLS = PATH_CONVERSIONS | {'unwrap', 'expect', 'to_owned', 'into', 'clone', 'as_ref', 'as_path',
                                         'to_path_buf', 'into_owned', 'as_deref', 'ok', 'unwrap_or_default',
                                         'as_bytes', 'as_encoded_bytes', 'into_bytes', 'into_string'}
# Methods a helper may call on the path it was given without reaching another directory.
HELPER_PATH_METHODS = {'join', 'push', 'display', 'exists', 'try_exists', 'is_dir', 'is_file', 'is_symlink',
                       'to_str', 'to_string_lossy', 'to_path_buf', 'as_path', 'as_ref', 'as_os_str', 'file_name',
                       'file_stem', 'extension', 'strip_prefix', 'starts_with', 'ends_with', 'clone', 'to_owned',
                       'is_absolute', 'is_relative', 'has_root', 'with_extension', 'with_file_name', 'read_dir',
                       'metadata', 'symlink_metadata', 'capacity', 'into_os_string', 'into_boxed_path',
                       # Methods of a local collection that holds the path.
                       'insert', 'contains', 'contains_key', 'get', 'len', 'is_empty', 'iter', 'remove'}
# Queries of a path's text whose result is not a path.
TEXT_QUERIES = {'len', 'is_empty', 'starts_with', 'ends_with', 'contains', 'eq', 'ne', 'cmp', 'is_ascii',
                'is_some', 'is_none', 'is_ok', 'is_err', 'eq_ignore_ascii_case'}
PATH_QUERIES = {'exists', 'try_exists', 'is_dir', 'is_file', 'is_absolute', 'is_relative', 'has_root',
                'starts_with', 'ends_with', 'file_name', 'file_stem', 'extension', 'display', 'to_str',
                'to_string_lossy', 'metadata', 'symlink_metadata'}
# A string literal in source with literal contents blanked: raw (group 1 holds its hashes) or not,
# each plain, byte (`b`) or C (`c`).
STRING_LITERAL = re.compile(r'(?<![\w#])(?:[bc]?r(\#*)"[^"]*"\1|[bc]?"[^"]*")')
# Arrays used for prefix tests, and candidate arrays of literal test-data tuples.
_DATA_LITERAL = r'(?:[bc]?r\#*"[^"]*"\#*|[bc]?"[^"]*")'
_LITERAL_LIST = _DATA_LITERAL + r'(?:\s*,\s*' + _DATA_LITERAL + r')*\s*,?'
PREFIX_TEST_LIST = re.compile(r'\[\s*' + _LITERAL_LIST + r'\s*\]\s*\.\s*iter\s*\(\s*\)'
                              r'\s*\.\s*any\s*\(\s*\|\s*(?P<parameter>\w+)\s*\|\s*'
                              r'\w+\s*\.\s*(?:starts_with|ends_with|strip_prefix|strip_suffix)'
                              r'\s*\(\s*(?P=parameter)\s*\)\s*\)')
TUPLE_DATA_LIST = re.compile(r'\[\s*(?:\(\s*' + _DATA_LITERAL + r'\s*,\s*' + _LITERAL_LIST
                             + r'\s*\)\s*,?\s*)+\]')
LOOP_BODY = re.compile(r'\s*\{')
TUPLE_FOR = re.compile(r'\bfor\s*\(\s*(?P<names>\w+(?:\s*,\s*\w+)+)\s*,?\s*\)\s+in\s*\Z')
PATH_CALL = re.compile(r'\b(?:read_dir|read|read_to_string|open|metadata|canonicalize|join|push'
                       r'|(?:Path|WalkDir)\s*::\s*new|PathBuf\s*::\s*from)\Z')
FILESYSTEM_READ_CALL = re.compile(r'\b(?:read_dir|read|read_to_string|open|metadata|canonicalize'
                                  r'|WalkDir\s*::\s*new)\Z')
# A call may give explicit type arguments (`read_dir::<&str>(p)`) before its parentheses, tuple and
# function types (`consume::<(u8, u16)>(p)`, `run::<fn(&str) -> u8>(p)`) among them. The arguments
# end at their matching `>`, up to four levels of nested `<>` and `()`.
_TYPE_ATOM = r'(?:->|[^;{}()<>])'
_TYPE_ARGUMENTS = r'<' + _TYPE_ATOM + r'*>'
for _ in range(3):
    _TYPE_ARGUMENTS = (r'<(?:' + _TYPE_ATOM + '|' + _TYPE_ARGUMENTS + r'|\((?:' + _TYPE_ATOM + '|'
                       + _TYPE_ARGUMENTS + r')*\))*>')
CALL_ARGUMENTS = re.compile(r'(?<!\w)(?<!::)(?P<call>(?:::\s*)?\w+(?:\s*::\s*\w+)*)'
                            r'(?:\s*::\s*' + _TYPE_ARGUMENTS + r')?\s*(?P<macro>!)?\s*'
                            r'(?P<open>[(\[{])')
DATA_MACROS = frozenset(('assert_eq', 'assert_ne', 'debug_assert_eq', 'debug_assert_ne',
                         'print', 'println', 'eprint', 'eprintln'))
STANDARD_MACROS = frozenset((
    'env', 'option_env', 'concat', 'stringify', 'line', 'column', 'file', 'module_path',
    'cfg', 'include_str', 'include_bytes', 'format', 'format_args', 'print', 'println',
    'eprint', 'eprintln', 'write', 'writeln', 'assert', 'assert_eq', 'assert_ne',
    'debug_assert', 'debug_assert_eq', 'debug_assert_ne', 'panic', 'unreachable', 'todo',
    'unimplemented', 'vec', 'matches', 'dbg'))
# An escape that can spell `.` or `/`, or a line continuation after a dot.
PATH_ESCAPE = re.compile(r'\\(?:x2[eEfF]|u\{(?:0[0_]*)?2_*[eEfF]_*\})|\.\\\r?\n')
# TOML strings and comments, for toml_code. A multi-line string may end with one or two quotes of
# its own before the closing three.
TOML_LEXEMES = re.compile(r'"""(?:[^"\\]|\\.|"(?!""))*"""(?:""?(?!"))?|\'\'\'.*?\'\'\'(?:\'\'?(?!\'))?'
                          r'|"(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\'|#[^\n]*', re.S)
# A string literal in source with literal contents blanked, for the patterns below.
_LITERAL = r'(?P<literal>r(?P<hashes>\#*)"[^"]*"(?P=hashes)|"[^"]*")'
# An include_str!/include_bytes! call, with any macro delimiter, in source with comments and literal
# contents blanked.
INCLUDE_CALL = re.compile(r'\binclude_(?:str|bytes)\s*!\s*[(\[{]\s*' + _LITERAL)
# A literal include! call, bare or as std::include!/core::include!: the named file compiles as part
# of the including file. Other paths name other macros.
INCLUDE_SOURCE = re.compile(r'(?<![\w:])(?:::\s*)?(?:(?:std|core)\s*::\s*)?include\s*!\s*[(\[{]\s*' + _LITERAL)
# A test function or test module: test code runs from its member's directory.
TEST_ATTRIBUTE = re.compile(r'#\s*\[\s*(?:(?:\w+\s*::\s*)*test\b|cfg\s*\(\s*test\s*\))')
# A `#[cfg(test)]` outline module declaration, with any other attributes after the cfg, in source
# with comments and literal contents blanked: the module's file compiles only for tests.
TEST_MODULE = re.compile(r'#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\](?P<attributes>(?:\s*#\s*\[[^\]]*\])*)'
                         r'\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(?:r#)?(?P<name>\w+)\s*;')


# Keywords that can stand before an expression path such as `::std::include!`.
RUST_KEYWORDS = frozenset(('as', 'box', 'break', 'const', 'else', 'if', 'in', 'let', 'match', 'move', 'mut',
                           'ref', 'return', 'static', 'unsafe', 'where', 'while', 'yield'))


def source_includes(code):
    """The INCLUDE_SOURCE matches in `code` (comments and literal contents blanked) that are not
    qualified by another path, such as `fixtures :: include!`."""
    for match in INCLUDE_SOURCE.finditer(code):
        before = code[:match.start()].rstrip()
        if before.endswith('::'):
            continue
        # A leading `::` after an identifier continues that identifier's path. A loop label such as
        # `'done` does not.
        word = re.search(r'\w+\Z', before)
        label = word and before[word.start() - 1:word.start()] == "'"
        if match[0].startswith('::') and word and not label and word[0] not in RUST_KEYWORDS:
            continue
        yield match
# A `#[path = ...]` attribute in source with comments and literal contents blanked.
PATH_ATTRIBUTE = re.compile(r'#\s*\[\s*(?:r#)?path\s*=\s*' + _LITERAL)
# The start of a `#[cfg_attr(...)]` attribute, and a `path = ...` item inside one.
CFG_ATTR = re.compile(r'#\s*\[\s*(?:r#)?cfg_attr\s*\(')
CFG_ATTR_PATH_ITEM = re.compile(r'\s*(?:r#)?path\s*=\s*' + _LITERAL + r'\s*\Z')
NESTED_CFG_ATTR = re.compile(r'\s*(?:r#)?cfg_attr\s*\(')
# What may follow an attribute before the module it applies to: other attributes, then the module.
NEXT_ATTRIBUTE = re.compile(r'\s*#\s*\[')
ATTRIBUTED_MODULE = re.compile(r'\s*(?:pub(?:\s*\([^)]*\)\s*|\s+))?mod\s+(?:r#)?\w+\s*(?P<kind>[{;])')


def _closing(code, start, opening, closing):
    """The index just past the bracket that closes the one before `start`, or None."""
    depth = 1
    for index in range(start, len(code)):
        character = code[index]
        if character == opening:
            depth += 1
        elif character == closing:
            depth -= 1
            if not depth:
                return index + 1
    return None


def _closing_type_path(code, start):
    depth = 1
    index = start
    while index < len(code):
        character = code[index]
        if code.startswith('::', index):
            index += 2
            continue
        if not (character.isalnum() or character == '_'
                or character.isspace() or character in "<>,&'"):
            return None
        if character == '<':
            depth += 1
        elif character == '>':
            depth -= 1
            if not depth:
                return index + 1
        index += 1
    return None


@functools.lru_cache(maxsize=256)
def _prefix_attributes(code, position, boundary=None):
    if boundary is None:
        boundary = position
        while boundary:
            character = code[boundary - 1]
            if character == ']':
                depth = 1
                boundary -= 1
                while boundary and depth:
                    boundary -= 1
                    depth += {'[': -1, ']': 1}.get(code[boundary], 0)
            elif character in ';{}':
                break
            else:
                boundary -= 1
    code = code[boundary:position]
    end = len(code.rstrip())
    modifiers = re.search(
        r'(?:\b(?:pub(?:\s*\([^)]*\))?|unsafe|async|const|default|extern(?:\s*"[^"]*")?)\s*)+\Z',
        code[:end])
    if modifiers:
        end = modifiers.start()
        while end and code[end - 1].isspace():
            end -= 1
    attributes = []
    while end and code[end - 1] == ']':
        depth, start = 1, end - 2
        while start >= 0 and depth:
            depth += {'[': -1, ']': 1}.get(code[start], 0)
            start -= 1
        if depth:
            break
        marker = start
        while marker >= 0 and code[marker].isspace():
            marker -= 1
        if marker < 0 or code[marker] != '#':
            break
        attributes.append(code[marker:end])
        end = marker
        while end and code[end - 1].isspace():
            end -= 1
    return tuple(reversed(attributes))


def _conditional_prefix(code, position):
    return any(re.match(r'#\s*\[\s*cfg(?:_attr)?\s*\(', attribute)
               for attribute in _prefix_attributes(code, position))


def _attributed_module(code, position):
    """The module after the attributes at `position`, or None."""
    while (attribute := NEXT_ATTRIBUTE.match(code, position)) is not None:
        position = _closing(code, attribute.end(), '[', ']')
        if position is None:
            return None
    return ATTRIBUTED_MODULE.match(code, position)


def _cfg_attr_literals(code, start, end, predicates=()):
    """The (start, end, predicate spans) of each `path = ...` literal in the cfg_attr arguments
    in code[start:end], nested cfg_attr attributes included."""
    # Split the arguments at top-level commas; the first is the predicate.
    items, depth, item_start = [], 0, start
    for index in range(start, end):
        character = code[index]
        if character in '([{':
            depth += 1
        elif character in ')]}':
            depth -= 1
        elif character == ',' and not depth:
            items.append((item_start, index))
            item_start = index + 1
    items.append((item_start, end))
    predicates += (items[0],)
    for item_start, item_end in items[1:]:
        item = CFG_ATTR_PATH_ITEM.match(code, item_start, item_end)
        if item:
            yield item.start('literal'), item.end('literal'), predicates
            continue
        nested = NESTED_CFG_ATTR.match(code, item_start, item_end)
        if nested:
            close = _closing(code, nested.end(), '(', ')')
            if close is not None and close <= item_end:
                yield from _cfg_attr_literals(code, nested.end(), close - 1, predicates)


def cfg_attr_paths(code, text=None, predicate_keys=None):
    """(attribute start, literal start, literal end, module kind `{` or `;`, kind position) for each
    `path = ...` item of a `#[cfg_attr(<predicate>, ...)]` attribute on a module, nested cfg_attr
    included, in source with comments and literal contents blanked. The predicate may be false, so
    the module's default file or directory stays a candidate too. With `predicate_keys`, record
    each literal's normalized predicates using the original literals in `text`."""
    for match in CFG_ATTR.finditer(code):
        end = _closing(code, match.end(), '(', ')')
        if end is None:
            continue
        literals = list(_cfg_attr_literals(code, match.end(), end - 1))
        if not literals:
            continue
        close = re.compile(r'\s*\]').match(code, end)
        if not close:
            continue
        module = _attributed_module(code, close.end())
        if module:
            for start, stop, predicates in literals:
                if predicate_keys is not None:
                    predicate_keys[start] = tuple(_predicate_key(code, text, a, b) for a, b in predicates)
                yield match.start(), start, stop, module['kind'], module.start('kind')


def _predicate_key(code, text, start, end):
    """The predicate text without comments or whitespace outside string literals."""
    parts = []
    for literal in STRING_LITERAL.finditer(code, start, end):
        parts.extend((re.sub(r'\s+', '', code[start:literal.start()]),
                      text[literal.start():literal.end()]))
        start = literal.end()
    parts.append(re.sub(r'\s+', '', code[start:end]))
    return ''.join(parts)


# A quick test for any `mod` keyword, before a file is scanned for module declarations.
MODULE_CANDIDATE = re.compile(r"mod(?:\W|b')")
# An out-of-line module declaration (group 1 is its name).
OUTLINE_MODULE = re.compile(r'mod\s+(?:r#)?(\w+)\s*;')
# An inline module's opening brace (group 1 is its name).
INLINE_MODULE = re.compile(r'mod\s+(?:r#)?(\w+)\s*\{')
# Source files whose inline modules' `#[path]` files sit in the file's own directory: crate roots and
# mod.rs. Other files add their own name as a directory first.
MOD_RS = re.compile(r'(?:^|/)(?:(?:lib|main|mod|build)\.rs|(?:tests|benches|examples|bin)/[^/]+\.rs)$')
# Comments and string or character literals, for blank_literals.
LEXEMES = re.compile(r'//[^\n]*|/\*|(?:br|r)(#*)"|(?:b"|")[^"\\]*(?:\\.[^"\\]*)*"'
                     r"|(?:b'|')(?:[^'\\\n]|\\.[^']*)'", re.S)
BLOCK_COMMENT = re.compile(r'/\*|\*/')


def git(*args):
    return subprocess.run(['git', *args], check=True, capture_output=True).stdout


def split_lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def matches(path, patterns):
    return next((p for p in patterns if fnmatch.fnmatchcase(path, p)), None)


def covers(declared, path):
    """Whether `declared`, a repository path or `.` for the repository root, covers `path`."""
    return declared == '.' or path == declared or path.startswith(declared + '/')


def test_module_targets(code, targets):
    """The files among `targets` (a source's module targets) that the source's `#[cfg(test)]`
    outline module declarations name by module name (`name.rs` or `name/mod.rs`). `code` is the
    source with comments and literal contents blanked."""
    found = set()
    for match in TEST_MODULE.finditer(code):
        name = match.group('name')
        for target in targets:
            file = PurePosixPath(target)
            if file.stem == name or (file.name == 'mod.rs' and file.parent.name == name):
                found.add(target)
    return found


def has_platform_cfg(text, manifest=False):
    """Whether `text`, Rust source or with `manifest` a Cargo.toml, has a platform cfg outside its
    comments. Rust doc comments count, since their code blocks compile as doc tests."""
    if not CFG_WORD.search(text) or not PLATFORM.search(text):
        return False
    text = toml_code(text) if manifest else blank_literals(text, comments_only=True)
    for match in CFG.finditer(text):
        depth, end = 1, match.end()
        while end < len(text) and depth:
            depth += {'(': 1, ')': -1}.get(text[end], 0)
            end += 1
        if PLATFORM.search(text, match.end(), end):
            return True
    return False


def may_climb(text):
    """Whether a string literal in `text` can spell `../`."""
    if '../' in text:
        return True
    if not any(s in text for s in ('\\x2', '\\u{', '.\\\n', '.\\\r\n')):
        return False
    return PATH_ESCAPE.search(text) is not None


def toml_code(text):
    """`text`, a TOML file, with its comments replaced by spaces."""
    return TOML_LEXEMES.sub(lambda m: ' ' * len(m[0]) if m[0].startswith('#') else m[0], text)


def call_arguments(code, with_call=False):
    """Call names, macro flags and argument spans in blanked source."""
    for call in CALL_ARGUMENTS.finditer(code):
        opening = call['open']
        if not call['macro'] and (opening != '(' or call['call'] in RUST_KEYWORDS
                                  or call['call'] in ('if', 'for', 'loop', 'match', 'fn')):
            continue
        closing = {'(': ')', '[': ']', '{': '}'}[opening]
        end = _closing(code, call.end(), opening, closing)
        if end is None:
            continue
        start, stack = call.end(), []
        for index in range(start, end):
            character = code[index]
            if character in '([{':
                stack.append(character)
            elif character in ')]}' and stack:
                stack.pop()
            elif (character == ',' and not stack) or index == end - 1:
                argument = (call['call'], bool(call['macro']), start, index)
                yield argument + (call,) if with_call else argument
                start = index + 1


def path_reader_names(code, position=None):
    """Aliases of path calls and local helpers that read paths, with the `let` closures that read
    paths and are in scope at `position`."""
    names, closures = _readers_at(code, position)
    return set(names) | set(closures)


def _use_bindings(imported):
    """The (path, name) pairs that the tree of one `use` declaration brings into scope."""
    imported = re.sub(r'\br#', '', imported.strip())
    group = re.fullmatch(r'(.*?)\{(.*)\}', imported, re.S)
    if group:
        prefix, items, depth, item = group[1], [], 0, ''
        for character in group[2]:
            depth += {'{': 1, '}': -1}.get(character, 0)
            if character == ',' and not depth:
                items.append(item)
                item = ''
            else:
                item += character
        items.append(item)
        return [binding for item in items if item.strip()
                for binding in _use_bindings(prefix + item.strip())]
    renamed = re.fullmatch(r'(.*?)\s+as\s+(\w+)', imported, re.S)
    path, name = (renamed[1], renamed[2]) if renamed else (imported, imported.split('::')[-1].strip())
    if re.fullmatch(r'(.*?)::\s*self', path, re.S):
        path = re.sub(r'::\s*self\Z', '', path)
        name = renamed[2] if renamed else path.split('::')[-1].strip()
    return [(path, name)]


@functools.lru_cache(maxsize=256)
def _root_crate_aliases(code, token_spans):
    aliases, depth = set(), 0
    for token in re.finditer(r'[{}]|\bextern\s+crate\s+(?:r#)?(\w+)\s+as\s+(?:r#)?(std|core|alloc)\b', code):
        if token[0] == '{':
            depth += 1
        elif token[0] == '}':
            depth = max(0, depth - 1)
        elif (depth == 0 and token[1] != token[2]
              and not any(low <= token.start() < high for low, high in token_spans)
              and not any(re.fullmatch(r'#\s*\[\s*cfg\s*\(\s*any\s*\(\s*\)\s*\)\s*\]', attribute)
                          for attribute in _prefix_attributes(code, token.start()))):
            aliases.add(token[2])
    return frozenset(aliases)


def _absolute_crate_shadowed(code, name):
    return name in _root_crate_aliases(code, _token_only_macro_spans(code))


@functools.lru_cache(maxsize=256)
def _token_only_macro_spans(code):
    uses = [(re.sub(r'\s+', '', path), bound)
            for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
            for path, bound in _use_bindings(use[1])]
    rebound = {bound for _, bound in uses}
    rebound.update(re.findall(r'\bmacro_rules\s*!\s*(?:r#)?(\w+)\b', code))
    spans = []
    for call, macro, first, last in call_arguments(code):
        compact = re.sub(r'\s+', '', call)
        name = compact.split('::')[-1]
        if (not macro or name not in ('stringify', 'concat', 'include_str', 'line', 'file',
                                      'column', 'module_path', 'cfg', 'env', 'option_env')
                or name in rebound
                or compact not in (name, 'std::' + name, 'core::' + name,
                                    '::std::' + name, '::core::' + name)):
            continue
        if not compact.startswith('::') and '*' in rebound:
            continue
        spans.append((compact, first, last))
    while True:
        crates = {item[1] for item in re.finditer(r'\bmod\s+(?:r#)?(std|core)\b', code)
                  if not any(first <= item.start() < last for _, first, last in spans)}
        crates.update(crate[2] for crate in re.finditer(
            r'\bextern\s+crate\s+(?:r#)?(\w+)\s+as\s+(?:r#)?(std|core)\b', code)
                      if crate[1] != crate[2]
                      and not any(first <= crate.start() < last for _, first, last in spans))
        crates.update(bound for path, bound in uses
                      if bound in ('std', 'core') and path not in (bound, '::' + bound))
        root_aliases = _root_crate_aliases(code, tuple((first, last) for _, first, last in spans))
        retained = [(compact, first, last) for compact, first, last in spans
                    if (compact.split('::')[1] not in root_aliases if compact.startswith('::')
                        else compact.split('::')[0] not in crates)]
        if retained == spans:
            return tuple((first, last) for _, first, last in spans)
        spans = retained


@functools.lru_cache(maxsize=256)
def _shadowing_macro_spans(code):
    return tuple((first, last) for call, macro, first, last in call_arguments(code)
                 if macro and re.sub(r'\A(?:::)?(?:std|core)::', '', re.sub(r'\s+', '', call)) not in
                 ('assert', 'assert_eq', 'assert_ne', 'debug_assert', 'debug_assert_eq', 'debug_assert_ne'))


@functools.lru_cache(maxsize=256)
def _binding_index(code):
    scope_at = _shadow_index(code)[0]
    macro_spans = _shadowing_macro_spans(code)
    scoped, local = [], []
    for binding in re.finditer(r'\bfor\s+([^;{}]*?)\s+in\b'
                               r'|\b(?:if|while)\s+let\s+([^;{}]*?)=(?!=)'
                               r'|\|([^|;{}]*)\|'
                               r'|[{,]\s*([^;{}]*?)=>'
                               r'|&&\s*let\s+([^;{}]*?)=(?!=)', code):
        pattern_group = next(index for index, group in enumerate(binding.groups(), 1) if group is not None)
        if any(first <= binding.start(pattern_group) < last for first, last in macro_spans):
            continue
        pattern = next(group for group in binding.groups() if group is not None)
        # Closure parameters can have type annotations.
        pattern = re.sub(r'(?<!:):(?!:)[^,]*', '', pattern) if binding[3] is not None else pattern
        start, chain = binding.end(), None
        if binding[1] is not None or binding[2] is not None or binding[5] is not None:
            segment_start = start
            iterator_value, iterator_control = False, False
            uncertain, previous_control = False, None
            control_word = re.compile(r'\b(?:if|else|match)\b')
            while start < len(code):
                character = code[start]
                control = control_word.match(code, start) if binding[1] is not None else None
                if control:
                    uncertain = uncertain or (iterator_control and previous_control != 'else')
                    iterator_control = True
                    previous_control = control[0]
                if character == '{' and (iterator_value if binding[1] is not None
                                         else code[segment_start:start].strip()):
                    if binding[1] is None or not iterator_control:
                        break
                    end = _closing(code, start + 1, '{', '}')
                    if end is None:
                        start = None
                        break
                    start = segment_start = end
                    iterator_value, iterator_control = True, False
                    continue
                # In a let chain, each `let` operand binds from the condition after its own
                # initializer.
                if (binding[1] is None and chain is None and code.startswith('&&', start)
                        and code[segment_start:start].strip()):
                    chain = start + 2
                    start += 2
                    continue
                if character in '([{':
                    start = _closing(code, start + 1, character, {'(': ')', '[': ']', '{': '}'}[character])
                    if start is None:
                        break
                    iterator_value = True
                elif character in ';}':
                    break
                else:
                    iterator_value = iterator_value or not character.isspace()
                    start += 1
            if uncertain or start is None or code[start:start + 1] != '{':
                if binding[1] is not None:
                    scope = scope_at(binding.start())
                    end = _closing(code, scope[-1] + 1, '{', '}') if scope else len(code)
                    scoped.append((pattern, binding.end(), end or len(code)))
                continue
        else:
            while start < len(code) and code[start].isspace():
                start += 1
        if code[start:start + 1] == '{':
            end = _closing(code, start + 1, '{', '}')
            start += 1
        else:
            end = start
            while end < len(code) and code[end] not in ',;)]}':
                if code[end] in '([{':
                    end = _closing(code, end + 1, code[end], {'(': ')', '[': ']', '{': '}'}[code[end]])
                    if end is None:
                        break
                else:
                    end += 1
        if chain is not None:
            start = chain
        scoped.append((pattern, start, end if end is not None else len(code)))
    for binding in re.finditer(r'\blet\s+', code):
        if any(first <= binding.start() < last for first, last in macro_spans):
            continue
        if any(re.fullmatch(r'#\s*\[\s*cfg\s*\(\s*any\s*\(\s*\)\s*\)\s*\]', attribute)
               for attribute in _prefix_attributes(code, binding.start())):
            continue
        depth, pattern_end = 0, binding.end()
        for index in range(binding.end(), len(code)):
            character = code[index]
            if depth == 0 and (character in '=;'
                               or (character == ':' and code[index - 1] != ':'
                                   and code[index + 1:index + 2] != ':')):
                pattern_end = index
                break
            depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(character, 0)
        before = code[:binding.start()]
        if re.search(r'(?:\b(?:if|while)|&&)\s*\Z', before):
            continue
        declaration_scope = list(scope_at(binding.start()))
        # Tokens inside a macro's or a call's parentheses, as in `stringify!(let x = 0;)`, bind nothing.
        statement = code[declaration_scope[-1] + 1 if declaration_scope else 0:binding.start()]
        if statement.count('(') - statement.count(')') > 0 or statement.count('[') - statement.count(']') > 0:
            continue
        # The binding takes effect after its statement, not inside its own initializer.
        depth, end = 0, None
        for index in range(binding.end(), len(code)):
            character = code[index]
            if character in '([{':
                depth += 1
            elif character in ')]}':
                depth -= 1
                if depth < 0:
                    break
            elif character == ';' and depth == 0:
                end = index
                break
        if end is None:
            continue
        local.append((binding, pattern_end, end))
    pattern_names = re.compile(r'(?<![\w:])(?:r#)?(\w+)\b(?!\s*(?::[^:]|::|[({]))')
    scoped_by_name, local_by_name, imports_by_name = {}, {}, {}
    for pattern, start, end in scoped:
        for name in {item[1] for item in pattern_names.finditer(pattern)}:
            scoped_by_name.setdefault(name, []).append((start, end))
    for binding, pattern_end, end in local:
        for name in {item[1] for item in pattern_names.finditer(code[binding.end():pattern_end])}:
            local_by_name.setdefault(name, []).append((binding, pattern_end, end))
    for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code):
        if not _prefix_attributes(code, use.start()):
            for _, name in _use_bindings(use[1]):
                imports_by_name.setdefault(name, []).append(use)
    return scoped_by_name, local_by_name, imports_by_name


@functools.lru_cache(maxsize=256)
def _let_shadowed(code, name, position):
    """Whether a local binding or function parameter shadows the imported `name` at `position`.
    Inner explicit imports take precedence over outer bindings. Bindings outside the enclosing
    function are not counted."""
    scope_at = _shadow_index(code)[0]
    call_scope = list(scope_at(position))

    def visible(declaration_scope):
        return (call_scope[:len(declaration_scope)] == declaration_scope
                and not any(re.search(r'\b(?:fn|mod)\s+(?:r#)?\w+[^{}]*\Z', code[:brace])
                            for brace in call_scope[len(declaration_scope):]))

    scoped, local, uses = _binding_index(code)
    imports = [len(scope) for use in uses.get(name, ())
               if (scope := list(scope_at(use.start()))) == call_scope[:len(scope)]
               and not any(re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', code[:brace])
                           for brace in call_scope[len(scope):])]
    import_depth = max(imports, default=-1)
    word = r'\b(?:r#)?' + re.escape(name) + r'\b'
    for start, end in scoped.get(name, ()):
        if start <= position < end:
            declaration_scope = list(scope_at(start))
            if visible(declaration_scope) and len(declaration_scope) >= import_depth:
                return True
    parameters = _function_parameter_spans(code)
    for brace in call_scope:
        if brace not in parameters:
            continue
        start, end = parameters[brace]
        declaration_scope = list(scope_at(brace + 1))
        if (visible(declaration_scope) and len(declaration_scope) >= import_depth
                and re.search(r'(?:\A|,)\s*(?:mut\s+)?' + word + r'\s*:(?!:)',
                              code[start:end - 1])):
            return True
    for binding, pattern_end, end in reversed(local.get(name, ())):
        if end >= position:
            continue
        declaration_scope = list(scope_at(binding.start()))
        if not visible(declaration_scope) or len(declaration_scope) < import_depth:
            continue
        if (re.fullmatch(r'\s*=\s*(?:::)?std\s*::\s*fs\s*::\s*'
                                 r'(?:read|read_to_string|metadata)\s*', code[pattern_end:end])
                and not _shadowed(code, 'std', 'std', binding.start())):
            if _prefix_attributes(code, binding.start()):
                continue
            uses = [(re.sub(r'\s+', '', path), bound)
                    for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
                    for path, bound in _use_bindings(use[1])]
            rebound = {bound for _, bound in uses}
            rebound.update(re.findall(r'\bmacro_rules\s*!\s*(?:r#)?(\w+)\b', code))
            uncertain_glob = any(bound == '*' and not re.match(r'(?:::)?(?:std|core|alloc)::', path)
                                 for path, bound in uses)

            def standard_macro(call):
                compact = re.sub(r'\s+', '', call['call'])
                macro_name = compact.split('::')[-1]
                if macro_name not in STANDARD_MACROS or macro_name in rebound:
                    return False
                if compact == macro_name:
                    return not uncertain_glob
                if compact not in ('std::' + macro_name, 'core::' + macro_name,
                                   '::std::' + macro_name, '::core::' + macro_name):
                    return False
                crate = compact.lstrip(':').split('::')[0]
                return (not _absolute_crate_shadowed(code, crate) if compact.startswith('::')
                        else not _shadowed(code, crate, crate, call.start()))

            if any(call['macro'] and not standard_macro(call)
                   and (scope := list(scope_at(call.start()))) == call_scope[:len(scope)]
                   for call in CALL_ARGUMENTS.finditer(code, 0, position)):
                continue
            return False
        return True
    return False


@functools.lru_cache(maxsize=64)
def _shadow_index(code):
    positions, scopes, blocks = [-1], [()], []
    prefixes, headers, boundary = {}, {}, 0
    attribute_end = 0
    for token in re.finditer(r'#\s*\[|[;{}]|\b(?:use|const|static|fn|struct|enum|type|trait|union|mod|extern)\b', code):
        if token.start() < attribute_end:
            continue
        if token[0].startswith('#'):
            attribute_end = _closing(code, token.end(), '[', ']') or token.end()
            continue
        if token[0] not in (';', '{', '}'):
            prefixes[token.start()] = (boundary, scopes[-1])
            continue
        if token[0] == '{':
            headers[token.start()] = bool(re.search(
                r'(?:\A|[\s>])(?:impl|trait)\b(?![^<]*\bfn\b)', code[boundary:token.start()]))
            blocks.append(token.start())
        elif token[0] == '}' and blocks:
            blocks.pop()
        if token[0] != ';':
            positions.append(token.start() + 1)
            scopes.append(tuple(blocks))
        boundary = token.end()

    def scope(at):
        if at in prefixes:
            return prefixes[at][1]
        return scopes[bisect.bisect_right(positions, at) - 1]

    def attributes(at):
        return _prefix_attributes(code, at, prefixes[at][0])

    def conditional(at):
        return any(re.match(r'#\s*\[\s*cfg(?:_attr)?\s*\(', attribute)
                   for attribute in attributes(at))

    def disabled_cfg(at):
        return any(re.fullmatch(r'#\s*\[\s*cfg\s*\(\s*any\s*\(\s*\)\s*\)\s*\]', attribute)
                   for attribute in attributes(at))

    uses, modules, value_items = {}, {}, {}
    token_spans = _token_only_macro_spans(code)
    for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code):
        if use.start() not in prefixes or disabled_cfg(use.start()):
            continue
        use_scope = scope(use.start())
        uses.setdefault(use_scope, []).extend(
            (len(use_scope), re.sub(r'\s+', '', path), bound, conditional(use.start()))
            for path, bound in _use_bindings(use[1]))
    for item in re.finditer(
        r'(?<![<,]\s)(?<![<,])\b(?:const|static|fn)\s+(?:r#)?(?!fn\b)(?P<value>\w+)'
        r'\b(?!\s*:\s*\w+\s*[,>])|\bstruct\s+(?:r#)?'
        r'(?P<struct>\w+)\s*(?:<[^>{]*>\s*)?[(;]', code):
        if (item.start() in prefixes and not disabled_cfg(item.start())
                and not any(low <= item.start() < high for low, high in token_spans)
                and not (scope(item.start()) and headers[scope(item.start())[-1]])):
            item_scope = scope(item.start())
            value_items.setdefault(item_scope, {}).setdefault(item['value'] or item['struct'], []).append(
                len(item_scope))
    for module in re.finditer(r'\b(?:mod|struct|enum|type|trait|union)\s+(?:r#)?(\w+)\b', code):
        if (module.start() in prefixes and not disabled_cfg(module.start())
                and not any(low <= module.start() < high for low, high in token_spans)):
            module_scope = scope(module.start())
            modules.setdefault(module_scope, []).append(
                (len(module_scope), None, module[1], conditional(module.start())))
    for crate in re.finditer(
            r'\bextern\s+crate\s+(?:r#)?(\w+)\s+as\s+(?:r#)?(std|core|alloc)\b', code):
        if (crate.start() in prefixes and crate[1] != crate[2] and not disabled_cfg(crate.start())
                and not any(low <= crate.start() < high for low, high in token_spans)):
            crate_scope = scope(crate.start())
            modules.setdefault(crate_scope, []).append(
                (len(crate_scope), None, crate[2], conditional(crate.start())))
    module_blocks = {module.end() - 1 for module in
                     re.finditer(r'\bmod\s+(?:r#)?\w+\s*\{', code)}
    return scope, uses, modules, value_items, module_blocks


@functools.lru_cache(maxsize=64)
def _inline_modules(code):
    scope, _, modules, _, _ = _shadow_index(code)
    bodies = {}
    for module in re.finditer(r'\bmod\s+(?:r#)?(\w+)\s*([;{])', code):
        outer = scope(module.start())
        attributes = _prefix_attributes(code, module.start())
        if (any(bound == module[1] for _, _, bound, _ in modules.get(outer, ()))
                or attributes):
            uncertain = any(not re.match(
                r'#\s*\[\s*(?:(?:doc|allow|warn|deny|forbid|expect|path)\s*(?:\(|=|\])'
                r'|(?:rustfmt|clippy)\s*::)', attribute) for attribute in attributes)
            bodies.setdefault((outer, module[1]), []).append(
                module.end() - 1 if module[2] == '{' and not uncertain else None)
    return bodies


@functools.lru_cache(maxsize=64)
def _extern_crate_bindings(code):
    scope = _shadow_index(code)[0]
    return tuple((scope(crate.start()), crate[1], crate[2]) for crate in re.finditer(
        r'\bextern\s+crate\s+(?:r#)?(\w+)(?:\s+as\s+(?:r#)?(\w+))?\s*;', code))


@functools.lru_cache(maxsize=512)
def _scope_glob_supplies(code, scope, globs, name, crate_root):
    return frozenset((level, path) for level, path in globs
                     if _inline_glob_supplies_cached(code, path, scope[:level], name, crate_root))


def _inline_glob_supplies(code, path, origin, name):
    return _inline_glob_supplies_cached(code, path, origin, name, _crate_root)


@functools.lru_cache(maxsize=512)
def _inline_glob_supplies_cached(code, path, origin, name, crate_root):
    _, uses, modules, _, module_blocks = _shadow_index(code)
    externs = _extern_crate_bindings(code)

    def imported(blocks, part):
        return (any(bound == part for block in blocks for _, _, bound, _ in uses.get(block, ()))
                or any(block in blocks and (alias or crate) == part
                       for block, crate, alias in externs))

    parts = path.removesuffix('::*').split('::')
    blocks = origin
    if parts[0] == '':
        return (len(parts) < 2 or parts[1] not in ('std', 'core', 'alloc')
                or any(alias == parts[1] for _, _, alias in externs))
    if parts[0] == 'crate':
        if not crate_root:
            return True
        blocks = ()
        parts.pop(0)
    elif parts[0] == 'self':
        blocks = blocks[:next((index + 1 for index in range(len(blocks) - 1, -1, -1)
                              if blocks[index] in module_blocks), 0)]
        parts.pop(0)
    elif parts[0] not in ('super',):
        visible = []
        for depth in range(len(blocks), -1, -1):
            visible.append(blocks[:depth])
            if depth and blocks[depth - 1] in module_blocks:
                break
        if imported(visible, parts[0]):
            return True
        if parts[0] in ('std', 'core', 'alloc') and not any(
                bound == parts[0] for block in visible
                for _, _, bound, _ in list(uses.get(block, ())) + list(modules.get(block, ()))):
            return False
        blocks = next((block for block in visible
                       if (block, parts[0]) in _inline_modules(code)), None)
        if blocks is None:
            return True
    while parts and parts[0] == 'super':
        parents = [brace for brace in blocks if brace in module_blocks]
        if not parents:
            return True
        blocks = blocks[:blocks.index(parents[-1])]
        parts.pop(0)
    for part in parts:
        if imported((blocks,), part):
            return True
        bodies = _inline_modules(code).get((blocks, part), ())
        if len(bodies) != 1 or bodies[0] is None:
            return True
        blocks = blocks + (bodies[0],)
    start = blocks[-1] + 1 if blocks else 0
    stop = _closing(code, start, '{', '}') if blocks else len(code)
    if stop is None:
        return True
    body = code[start:stop]
    if ('!' in body or re.search(r'#\s*\[', body)
            or any(bound == '*' for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', body)
                   for _, bound in _use_bindings(use[1]))):
        return True
    if any(bound == name for _, _, bound, _ in modules.get(blocks, ())):
        return True
    return imported((blocks,), name)


@functools.lru_cache(maxsize=512)
def _unrelated_local_glob(code, call_scope, name, path, depth, crate_root):
    if (not re.fullmatch(r'(?:(?:super::)+|(?:self|crate)::)\*', path)
            or re.search(r'#\s*!?\s*\[\s*(?!cfg\s*\(|test\b)', code)):
        return False
    module_scope = [brace for brace in call_scope[:depth]
                    if re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', code[:brace])]
    if path == 'crate::*':
        if not crate_root:
            return False
        module_scope = []
    for _ in range(path.split('::').count('super')):
        if not module_scope:
            return False
        module_scope.pop()
    start = module_scope[-1] + 1 if module_scope else 0
    stop = _closing(code, start, '{', '}') if module_scope else len(code)
    if stop is None:
        return False
    declarations = []
    while start < stop:
        opening = code.find('{', start, stop)
        if opening < 0:
            declarations.append(code[start:stop])
            break
        if re.search(r'\buse\b(?!\s*<)[^;{}]*\Z', code[start:opening]):
            end = code.find(';', opening, stop)
            if end < 0:
                return False
            declarations.append(code[start:end + 1])
            start = end + 1
            continue
        declarations.append(code[start:opening])
        end = _closing(code, opening + 1, '{', '}')
        if end is None:
            return False
        start = end
    declarations = ' '.join(declarations)
    if any(bound in (name, '*')
           for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', declarations)
           for _, bound in _use_bindings(use[1])):
        return False
    declarations = re.sub(r'\buse\b(?!\s*<)[^;]*;', '', declarations)
    return not re.search(r'\b' + re.escape(name) + r'\b|!', declarations)


def _shadowed(code, name, standard, position):
    """Whether `code` declares `name` as something other than the standard item `standard`: a
    `mod` of that name, a `use` that binds the name to another path, or, for a reader function
    called by its bare name, a local `let` of that name."""
    if (standard.startswith('std::fs::') and FILESYSTEM_READ_CALL.fullmatch(standard[len('std::fs::'):])
            and _let_shadowed(code, name, position)):
        return True
    scope, indexed_uses, indexed_modules, indexed_values, module_blocks = _shadow_index(code)
    call_scope = scope(position)
    visible_scopes = []
    for depth in range(len(call_scope), -1, -1):
        visible_scopes.append(call_scope[:depth])
        if depth and call_scope[depth - 1] in module_blocks:
            break
    uses = [item for block in visible_scopes for item in indexed_uses.get(block, ())]
    modules = [item for block in visible_scopes for item in indexed_modules.get(block, ())]
    value_items = [depth for block in visible_scopes
                   for depth in indexed_values.get(block, {}).get(name, ())]
    if (standard.startswith('std::fs::') and FILESYSTEM_READ_CALL.fullmatch(standard[len('std::fs::'):])
            and any(depth > max((level for level, _, bound, maybe in uses
                                 if bound == name and not maybe), default=-1) for depth in value_items)):
        return True
    def candidates(bound, depth, with_modules=True):
        # A module is a candidate only for a path prefix; it is in another namespace than a function.
        # `use std;` or `use std::{self}` binds the crate itself.
        declarations = [(level, path, maybe) for level, path, name, maybe in uses + (modules if with_modules else [])
                        if name == bound and level <= depth and path != bound]
        for level in sorted({level for level, _, _ in declarations}, reverse=True):
            bindings = [(path, maybe) for other_level, path, maybe in declarations if other_level == level]
            for path, _ in bindings:
                yield level, path
            if not all(maybe for _, maybe in bindings):
                return
        if not declarations or any(bound == '*' and level <= depth for level, _, bound, _ in uses):
            yield None, bound

    def resolved(path, depth, seen=frozenset()):
        if path is None or (path, depth) in seen:
            return {None}
        if path.startswith('::'):
            return {None} if _absolute_crate_shadowed(code, path[2:].split('::')[0]) else {path[2:]}
        first, _, rest = path.partition('::')
        targets = set()
        for other_depth, target in candidates(first, depth):
            prefixes = {first} if other_depth is None else resolved(target, other_depth, seen | {(path, depth)})
            targets.update(prefix + ('::' + rest if rest else '') if prefix is not None else None
                           for prefix in prefixes)
        return targets

    def other(target):
        if target is None:
            return True
        if target == standard:
            return False
        # Any standard reader of one path stands for another, as `use std::fs::read_to_string as read`.
        parent, _, item = target.rpartition('::')
        return not (standard.startswith('std::fs::') and parent == 'std::fs'
                    and FILESYSTEM_READ_CALL.fullmatch(standard[len('std::fs::'):])
                    and item != 'canonicalize' and FILESYSTEM_READ_CALL.search(item))

    supplying_globs = (_scope_glob_supplies(
        code, call_scope, tuple((level, path) for level, path, bound, _ in uses if bound == '*'),
        name, _crate_root) if standard == name == 'std' else frozenset())
    if ((standard.startswith('std::fs') or standard == 'std')
            # A glob of std::fs supplies the standard item under its own name.
            # A glob of a standard module binds no other `std`; `std::*` imports `fs`.
            and any(bound == '*' and not (standard == name == 'std'
                             and (level, glob_path) not in supplying_globs)
                    and not _unrelated_local_glob(code, call_scope, name, glob_path, level, _crate_root)
                    and not (standard in ('std', 'std::fs')
                                          and all(target is not None and target.startswith(('std::', 'core::'))
                                                  for target in resolved(glob_path, level))
                                          and (standard == 'std' or resolved(glob_path, level) == {'std::*'})
                                          and not re.search(r'\bextern\s+crate\s+\w+\s+as\s+(?:r#)?(?:std|fs|core)\b', code))
                    and not (standard == 'std::fs::' + name
                                          and resolved(glob_path, level) == {'std::fs::*'}
                                          and not re.search(r'\b(?:const|static|fn|struct)\s+(?:r#)?'
                                                            + re.escape(name) + r'\b', code)
                                          and not re.search(r'\b(?!(?:assert|assert_eq|assert_ne|debug_assert|debug_assert_eq|debug_assert_ne)\s*!)'
                                                            r'\w+!\s*[(\[{][^)\]}]*\b'
                                                            + re.escape(name) + r'\b', code))
                    for level, glob_path, bound, _ in uses)
            and not any(bound == name and not maybe
                        # An explicit import wins over a glob only in the glob's block or a deeper one.
                        and depth >= max((level for level, glob_path, other_bound, _ in uses
                                          if other_bound == '*'
                                          and resolved(glob_path, level) != {'std::fs::*'}), default=-1)
                        # A local value item of the name in a deeper block hides the import.
                        # A braced struct adds no value of its name.
                        and not any(level > depth for level in value_items)
                        and (targets := resolved(path, depth))
                        # A read_dir reached under another name is not confirmed: its iterator checks
                        # follow only the names they record.
                        and all(target == standard or (target != 'std::fs::read_dir' and not other(target))
                                for target in targets)
                        for depth, path, bound, maybe in uses)):
        return True

    return any(other(target) for depth, path in candidates(name, len(call_scope), not standard.startswith('std::fs::'))
               if depth is not None
               for target in resolved(path, depth))


@functools.lru_cache(maxsize=64)
def _function_parameter_spans(code):
    parameters = {}
    for function in re.finditer(r'\bfn\s+(?:r#)?\w+\s*(?:<[^;{}]*?>\s*)?\(', code):
        end = _closing(code, function.end(), '(', ')')
        body = re.compile(r'[^;{}]*\{').match(code, end) if end is not None else None
        if body is not None:
            parameters[body.end() - 1] = (function.end(), end)
    return parameters


def _block_scopes(code, at):
    """The offsets of the `{` of every block open at `at`, outermost first."""
    blocks = []
    for brace in re.finditer(r'[{}]', code[:at]):
        if brace[0] == '{':
            blocks.append(brace.start())
        elif blocks:
            blocks.pop()
    return blocks


@functools.lru_cache(maxsize=256)
def _local_function_binds(code, name, position):
    """Whether a `fn name` that `code` declares is the item an unqualified call of `name` at
    `position` names: the function is in scope there, in a block nested deeper than every `use`
    in scope that binds `name`. A function in another module, or beside such an import, is not."""
    call_scope = _block_scopes(code, position)

    def depth_in_scope(at):
        scope = _block_scopes(code, at)
        if call_scope[:len(scope)] != scope or any(re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', code[:brace])
                                                   for brace in call_scope[len(scope):]):
            return None
        return len(scope)

    token_spans = _token_only_macro_spans(code)
    functions = [depth for function in re.finditer(r'\bfn\s+(?:r#)?' + re.escape(name) + r'\b', code)
                 if not any(low <= function.start() < high for low, high in token_spans)
                 and (depth := depth_in_scope(function.start())) is not None]
    imports = [depth for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
               if (depth := depth_in_scope(use.start())) is not None
               and any(bound == name for _, bound in _use_bindings(use[1]))]
    return bool(functions) and max(functions) > max(imports, default=-1)


def _is_read_dir_call(code, call, position):
    scope_at, uses, modules, _, module_blocks = _shadow_index(code)

    def resolves(path, scope, seen=frozenset()):
        if path is None:
            return True
        if path.lstrip(':').startswith('std::'):
            return path.lstrip(':') == 'std::fs::read_dir'
        if path.startswith('::'):
            return path.split('::')[-1] == 'read_dir'
        path = path.removeprefix('self::')
        first, _, rest = path.partition('::')
        if (first, scope) in seen:
            return True
        for depth in range(len(scope), -1, -1):
            block = scope[:depth]
            bindings = [(target, maybe) for _, target, bound, maybe in
                        (*uses.get(block, ()), *modules.get(block, ())) if bound == first]
            if bindings:
                if any(resolves(target + ('::' + rest if rest else '') if target is not None else None,
                                block, seen | {(first, scope)}) for target, _ in bindings):
                    return True
                if not all(maybe for _, maybe in bindings):
                    return False
            if depth and scope[depth - 1] in module_blocks:
                break
        return path.split('::')[-1] == 'read_dir'

    return resolves(re.sub(r'\s+', '', call), scope_at(position))


def is_path_reader(code, call, position=None):
    """Whether `call` names a reader of paths at `position`. A qualified call never resolves to a
    `let` closure."""
    names, closures = _readers_at(code, position)
    helper = call.split('::')[-1].strip()
    return helper in names or (call.strip() == helper and helper in closures)


def _visible(closures, flags, position):
    """The names of the reading closures in scope at `position`; a later binding shadows."""
    visible = {}
    for (name, start, end, scope_end, body), flag in zip(closures, flags):
        if end <= position < scope_end:
            visible[name] = flag
    return {name for name, flag in visible.items() if flag}


@functools.lru_cache(maxsize=64)
def _closure_flags(code):
    """Whether each `let` binding of `code` defines a reading closure, in source order."""
    names, closures = _file_readers(code)
    flags = []
    for index, (name, start, end, scope_end, body) in enumerate(closures):
        if body is None:
            flags.append(False)
            continue
        earlier = _visible(closures[:index], flags, start)
        params = set(re.findall(r'\b\w+\b', re.sub(r':[^,|]*', '', code[code.index('|', start) + 1:body - 1])))
        inner = code[body:end]

        def split_top(text):
            """The comma-separated parts of `text` outside brackets, without a trailing empty one."""
            parts, depth, angles, part = [], 0, 0, ''
            for offset, character in enumerate(text):
                depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(character, 0)
                # The generic arguments of a turbofish (`::<A, B<C>>`) are one element.
                if character == '<' and (angles or text[:offset].rstrip().endswith('::')):
                    angles += 1
                elif character == '>' and angles and text[offset - 1:offset] != '-':
                    angles -= 1
                if character == ',' and not depth and not angles:
                    parts.append(part)
                    part = ''
                else:
                    part += character
            parts.append(part)
            if len(parts) > 1 and not parts[-1].strip():
                parts.pop()
            return parts

        def tuple_targets(text):
            return [re.sub(r'\A(?:(?:mut|ref)\s+)*', '', part.strip()) for part in split_top(text)]

        def pattern_pairs(pattern, value, depth=0):
            """The (name, value text) pairs a destructuring pattern binds. A tuple or slice
            pattern binds each element by position. Matching constructors bind fields by name or
            position. Other patterns and nesting at depth 32 bind each name to the whole value.
            A struct field label before `:` binds nothing."""
            pattern, value = pattern.strip(), (value or '').strip()
            identifier = r'(?:r#)?[^\W\d]\w*'
            path = r'(?:::)?' + identifier + r'(?:\s*::\s*' + identifier + r')*'
            constructor = re.fullmatch(r'(' + path + r')\s*([({])(.*)[)}]', pattern, re.S)
            initializer = re.fullmatch(r'(' + path + r')\s*([({])(.*)[)}]', value, re.S)
            if (depth < 32 and constructor and initializer
                    and re.sub(r'\s+|r#', '', constructor[1]) == re.sub(r'\s+|r#', '', initializer[1])
                    and constructor[2] == initializer[2]
                    and all(_closing(text, match.start(3), match[2], {'(': ')', '{': '}'}[match[2]]) == len(text)
                            for match, text in ((constructor, pattern), (initializer, value)))):
                if constructor[2] == '(':
                    pattern, value = '(' + constructor[3] + ')', '(' + initializer[3] + ')'
                else:
                    def field(part):
                        label = re.match(r'\s*(' + identifier + r')\s*:(?!:)', part)
                        if label:
                            return label[1].removeprefix('r#'), part[label.end():]
                        target = re.sub(r'\A(?:(?:mut|ref)\s+)*', '', part.strip())
                        return target.removeprefix('r#'), part

                    fields = dict(field(part) for part in split_top(initializer[3]))
                    parts = [field(part) for part in split_top(constructor[3]) if part.strip() != '..']
                    if all(name in fields for name, _ in parts):
                        return [pair for name, part in parts
                                for pair in pattern_pairs(part, fields[name], depth + 1)]
            for opening, closing in ('()', '[]'):
                if depth < 32 and pattern[:1] == opening and pattern[-1:] == closing:
                    parts = split_top(pattern[1:-1])
                    if (value[:1] == opening and value[-1:] == closing
                            and _closing(value, 1, opening, closing) == len(value)):
                        elements = split_top(value[1:-1])
                        rests = [index for index, part in enumerate(parts) if part.strip() == '..']
                        if not rests and len(elements) == len(parts):
                            return [pair for part, element in zip(parts, elements)
                                    for pair in pattern_pairs(part, element, depth + 1)]
                        # One rest pattern: the parts before it match the first elements and the
                        # parts after it the last ones.
                        if len(rests) == 1 and len(elements) >= len(parts) - 1:
                            head, tail = parts[:rests[0]], parts[rests[0] + 1:]
                            matched = list(zip(head, elements)) + list(zip(tail, elements[len(elements) - len(tail):]))
                            return [pair for part, element in matched
                                    for pair in pattern_pairs(part, element, depth + 1)]
                    break
            names = [token[0].removeprefix('r#') for token in re.finditer(path, pattern)
                     if '::' not in token[0] and token[0] not in ('mut', 'ref', '_')
                     and not re.match(r'\s*[:({]', pattern[token.end():])]
            return [(name, value) for name in dict.fromkeys(names)]

        bindings = [(binding.start(), binding.end(), [binding[1]], binding[2], True) for binding in re.finditer(
            r'\blet\s+(?:mut\s+)?(\w+)\s*(?::[^=;]+)?(?:=([^;]*))?', inner)]
        bindings += [(binding.start(), binding.end(), tuple_targets(binding[1]), binding[2], True)
                     for binding in re.finditer(r'\blet\s+\(([\w\s,.]*)\)\s*(?::[^=;]+)?(?:=([^;]*))?', inner)]
        bindings += [(assignment.start(), assignment.end(), [assignment[1]], assignment[2], False)
                     for assignment in re.finditer(r'(?:\A|(?<=[;{}]))\s*(\w+)\s*=(?![=>])([^;]*)', inner)]
        bindings += [(assignment.start(), assignment.end(), tuple_targets(assignment[1]), assignment[2], False)
                     for assignment in re.finditer(r'(?:\A|(?<=[;{}]))\s*\(([\w\s,.]*)\)\s*=(?![=>])([^;]*)', inner)]
        # Any other destructuring `let` (nested tuples, slices, structs) is resolved by
        # `pattern_pairs` when its value is known. An `if let`, `while let` or `&& let` binds only
        # inside its branch.
        macro_spans = [(first, last) for call, macro, first, last in call_arguments(inner)
                       if macro and call.split('::')[-1].strip()
                       not in DATA_MACROS | {'assert', 'debug_assert', 'panic'}]
        conditional_scopes = {}
        identifier = r'(?:r#)?[^\W\d]\w*'
        path = r'(?:::)?' + identifier + r'(?:\s*::\s*' + identifier + r')*'
        for binding in re.finditer(r'\blet\s+(?:mut\s+)?((?:' + path + r'\s*)?[(\[{])', inner):
            if any(first <= binding.start() < last for first, last in macro_spans):
                continue
            opening = inner[binding.end() - 1]
            pattern_end = _closing(inner, binding.end(), opening, {'(': ')', '[': ']', '{': '}'}[opening])
            if pattern_end is None:
                continue
            pattern = inner[binding.start(1):pattern_end]
            conditional = re.search(r'(?:\b(?:if|while)|&&)\s*\Z', inner[:binding.start()])
            if not conditional and re.fullmatch(r'\(([\w\s,.]*)\)', pattern):
                continue
            offset = pattern_end
            while offset < len(inner) and inner[offset].isspace():
                offset += 1
            if inner[offset:offset + 1] == ':':
                offset += 1
                while offset < len(inner) and inner[offset] not in '=;':
                    if inner[offset] in '([{':
                        offset = _closing(inner, offset + 1, inner[offset],
                                          {'(': ')', '[': ']', '{': '}'}[inner[offset]])
                        if offset is None:
                            break
                    else:
                        offset += 1
            if offset is None or inner[offset:offset + 1] != '=':
                continue
            value_start = offset + 1
            if conditional:
                offset = value_start
                value_end = None
                segment_start = value_start
                while offset < len(inner):
                    character = inner[offset]
                    if character == '{' and inner[segment_start:offset].strip():
                        break
                    if character in '([{':
                        offset = _closing(inner, offset + 1, character, {'(': ')', '[': ']', '{': '}'}[character])
                        if offset is None:
                            break
                    elif inner[offset:offset + 2] == '&&':
                        if value_end is None:
                            value_end = offset
                        offset += 2
                        segment_start = offset
                    else:
                        offset += 1
                if offset is None or offset == len(inner):
                    continue
                scope_end = _closing(inner, offset + 1, '{', '}')
                if scope_end is None:
                    continue
                conditional_scopes[binding.start()] = (offset + 1, scope_end)
                value = inner[value_start:value_end if value_end is not None else offset]
                end = offset
            else:
                end = inner.find(';', value_start)
                end = len(inner) if end < 0 else end
                value = inner[value_start:end]
            bindings = [item for item in bindings if item[0] != binding.start()]
            bindings.append((binding.start(), end, ['\0' + pattern], value, True))
        # Each value runs to the end of its statement, past the semicolons of blocks inside it.
        for binding_index, (start, end, targets, value, declaration) in enumerate(bindings):
            if start in conditional_scopes:
                bindings[binding_index] = (start, conditional_scopes[start][0], targets, value, declaration)
                continue
            depth, finish = 0, len(inner)
            for offset in range(start, len(inner)):
                character = inner[offset]
                depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(character, 0)
                if character == ';' and not depth:
                    finish = offset + 1
                    break
            value = inner[end - len(value):finish - 1] if value is not None else None
            bindings[binding_index] = (start, finish, targets, value, declaration)
        bindings.sort(key=lambda item: item[0])

        def block_end(at):
            """The offset in `inner` where the block holding `at` closes."""
            depth = 0
            for offset in range(at, len(inner)):
                depth += {'{': 1, '}': -1}.get(inner[offset], 0)
                if depth < 0:
                    return offset
            return len(inner)

        def carried(position):
            """The names that may hold a parameter at `position`: the parameters and the bindings
            whose value named a name that held one when the binding ran. A `let` shadows the name
            until its block ends. An assignment at the top of the closure's body replaces the
            name's value; a nested one may not run, so it can only add the parameter."""
            # Each name maps to its stack of (scope end, holds a parameter) entries.
            stacks = {name: [(len(inner) + 1, True)] for name in params}

            def expire(at):
                for stack in stacks.values():
                    while stack and stack[-1][0] < at:
                        stack.pop()

            def names_held(text):
                return any(stack and stack[-1][1] and re.search(r'\b' + re.escape(name) + r'\b', text)
                           for name, stack in stacks.items())

            for start, end, targets, value, declaration in bindings:
                if start >= position:
                    break
                # A binding takes effect after its value has run.
                if end > position:
                    continue
                expire(start)
                # A tuple of the same length binds each target to its own element.
                tuple_value = re.fullmatch(r'\s*\((.*)\)\s*', value or '', re.S)
                elements = split_top(tuple_value[1]) if len(targets) > 1 and tuple_value else None
                if elements is None or len(elements) != len(targets):
                    elements = [value or ''] * len(targets)
                # A rest pattern (`..`) binds no name; with as many elements as targets it stands
                # for exactly one, so the other targets keep their positions.
                bound = [(target, bool(element) and names_held(element))
                         for target, element in zip(targets, elements) if target != '..']
                if targets[0].startswith('\0'):
                    bound = [(target, bool(element.strip()) and names_held(element))
                             for target, element in pattern_pairs(targets[0][1:], value)]
                if declaration:
                    scope_end = conditional_scopes[start][1] if start in conditional_scopes else block_end(start)
                    for target, state in bound:
                        stacks.setdefault(target, []).append((scope_end, state))
                    continue
                depth = sum({'{': 1, '}': -1}.get(character, 0) for character in inner[:start])
                top_level = depth == (1 if inner.lstrip().startswith('{') else 0)
                for target, state in bound:
                    stack = stacks.setdefault(target, [])
                    if not stack:
                        stack.append((len(inner) + 1, state))
                    elif state or top_level:
                        stack[-1] = (stack[-1][0], state)
            expire(position)
            return {name for name, stack in stacks.items() if stack and stack[-1][1]}

        # The reading call must take one of the closure's parameters.
        flags.append(any(
            (FILESYSTEM_READ_CALL.search(call) or call.split('::')[-1].strip() in names
             or (call.strip() in earlier))
            and carried(first) & set(re.findall(r'\b\w+\b', inner[first:last]))
            for call, macro, first, last in call_arguments(inner) if not macro))
    return tuple(flags)


@functools.lru_cache(maxsize=4096)
def _readers_at(code, position):
    names, closures = _file_readers(code)
    if position is None:
        return names, frozenset()
    return names, frozenset(_visible(closures, _closure_flags(code), position))


@functools.lru_cache(maxsize=64)
def _function_calls(code):
    """The calls in each function body of `code`, keyed by the function's path through the
    inline modules around it (`m::scan`)."""
    modules = []
    for module in re.finditer(r'\bmod\s+(\w+)\s*\{', code):
        end = _closing(code, module.end(), '{', '}')
        if end is not None:
            modules.append((module[1], module.end(), end))
    functions = {}
    for function in re.finditer(r'\bfn\s+(\w+)\b[^{;]*\{', code):
        end = _closing(code, function.end(), '{', '}')
        if end is not None:
            path = '::'.join([name for name, low, high in modules if low <= function.start() < high]
                             + [function[1]])
            functions.setdefault(path, []).extend(
                call for call, macro, _, _ in call_arguments(code[function.end():end - 1]) if not macro)
    return functions


def _function_targets(code, call, position):
    """The keys of _function_calls that the path `call` names at `position`, resolved through
    `crate::`, `self::`, `super::` and the inline modules open there; none for a `::` path."""
    call = re.sub(r'\s+', '', call)
    scope = _block_scopes(code, position)
    modules = [module[1] for module in re.finditer(r'\bmod\s+(\w+)\s*\{', code[:position])
               if module.end() - 1 in scope]
    if call.startswith('::'):
        return []
    if call.startswith('crate::'):
        return [call[7:]]
    if call.startswith('self::'):
        call = call[6:]
    while call.startswith('super::'):
        modules = modules[:-1]
        call = call[7:]
    return ['::'.join(modules + [call])]


@functools.lru_cache(maxsize=64)
def _file_readers(code):
    """The file-wide reader names and `let` bindings of `code` as (name, start, end, scope end,
    body start). Non-closure bindings have no body start. A name a `use` gives a reader reads in
    the whole file."""
    renames, scopes, blocks = [], {}, []
    uses = list(re.finditer(r'\buse\b(?!\s*<)([^;]*);', code))
    modules = list(re.finditer(r'\bmod\s+(?:r#)?(\w+)\b', code))
    braces = iter(re.finditer(r'[{}]', code))
    brace = next(braces, None)
    for declaration in sorted(uses + modules, key=lambda match: match.start()):
        while brace is not None and brace.start() < declaration.start():
            if brace[0] == '{':
                blocks.append(brace.start())
            elif blocks:
                blocks.pop()
            brace = next(braces, None)
        scopes[declaration.start()] = tuple(blocks)
    for use in uses:
        renames.extend((re.sub(r'\s+', '', path), bound, use.start())
                       for path, bound in _use_bindings(use[1]))
    standard_scopes = {}

    def standard_import(original, at):
        if original.startswith(('::std::', '::core::', '::alloc::')):
            return not _absolute_crate_shadowed(code, original.split('::')[1])
        if not original.startswith(('std::', 'core::', 'alloc::')):
            return False
        name = original.split('::')[0]
        key = (scopes[at], name)
        if key not in standard_scopes:
            standard_scopes[key] = not _shadowed(code, name, name, at)
        return standard_scopes[key]

    # An import from the standard library is a reader only by its own path, unless the file binds
    # `std` (or `core`, `alloc`) to something else.
    renames_by_name = {}
    for original, alias, at in renames:
        renames_by_name.setdefault(alias, {}).setdefault(scopes[at], []).append((original, at))
    renames = [(original, alias, at) for original, alias, at in renames
               if not standard_import(original, at)
               or (re.fullmatch(r'(?:::)?std::fs::(?:File::)?\w+', original)
                   and FILESYSTEM_READ_CALL.search(original))]
    modules_by_name = {}
    module_bodies = {}
    module_opening = re.compile(r'\s*\{')
    for module in modules:
        modules_by_name.setdefault(module[1], set()).add(scopes[module.start()])
        opening = module_opening.match(code, module.end())
        body = opening.end() if opening else None
        module_bodies.setdefault((scopes[module.start()], module[1]), []).append(body)
        if body is not None:
            scopes[body] = scopes[module.start()] + (body - 1,)
    module_blocks = {module.end() for module in
                     re.finditer(r'\bmod\s+(?:r#)?\w+\s*(?=\{)', code)}

    def visible_scopes(import_scope):
        for depth in range(len(import_scope), -1, -1):
            yield import_scope[:depth]
            if depth and import_scope[depth - 1] in module_blocks:
                break

    aliases = {alias for original, alias, _ in renames if PATH_CALL.search(original)}
    path_names = set(aliases)
    helpers = _function_calls(code)
    reading_functions = set()
    closures = []
    for binding in re.finditer(r'\blet\s+(?:mut\s+)?(\w+)\s*(?::[^=;]+)?=\s*', code):
        closure = re.match(r'(?:move\s+)?\|[^|]*\|', code[binding.end():])
        body = binding.end() + closure.end() if closure else None
        end, depth = body if body is not None else binding.end(), 0
        while end < len(code) and (depth or code[end] != ';'):
            depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(code[end], 0)
            if depth < 0:
                break
            end += 1
        blocks = []
        for brace in re.finditer(r'[{}]', code[:binding.start()]):
            if brace[0] == '{':
                blocks.append(brace.end())
            elif blocks:
                blocks.pop()
        scope_end = _closing(code, blocks[-1], '{', '}') if blocks else len(code)
        closures.append((binding[1], binding.start(), end, scope_end or len(code), body))
    while True:
        reading_functions |= {name for name, calls in helpers.items()
                              if any(FILESYSTEM_READ_CALL.search(call)
                                     or call.split('::')[-1].strip() in path_names for call in calls)}
        readers = {name.split('::')[-1] for name in reading_functions}
        # A reader imported under another name reads under that name too.
        for original, alias, at in renames:
            # A path through a renamed module (`use files as active; use active::scan;`) names the
            # module's own function.
            # Only a rename in scope where the previous name was declared counts (the import first,
            # then each alias in turn), and a nearer `mod` of the name hides it.
            pending = [(original, at, frozenset())]
            visited = set()
            terminals = []
            while pending:
                original, declared_at, followed = pending.pop()
                if (original, declared_at) in visited:
                    continue
                visited.add((original, declared_at))
                local = original
                import_scope = scopes[declared_at]
                explicit = local.startswith(('crate::', 'self::', 'super::'))
                if explicit:
                    module_scopes = [import_scope[:depth + 1] for depth, block in enumerate(import_scope)
                                     if block in module_blocks]
                    import_scope = module_scopes[-1] if module_scopes else ()
                    if local.startswith('crate::'):
                        import_scope, local = (), local[7:]
                    elif local.startswith('self::'):
                        local = local[6:]
                    while local.startswith('super::'):
                        module_scopes = module_scopes[:-1]
                        import_scope = module_scopes[-1] if module_scopes else ()
                        local = local[7:]
                head, _, rest = local.partition('::')
                import_scopes = (import_scope,) if explicit else tuple(visible_scopes(import_scope))
                by_scope = renames_by_name.get(head, {})
                candidates = [(len(scope), path, other_at)
                              for scope in import_scopes for path, other_at in by_scope.get(scope, ())
                              if path != head]
                module_depths = [len(scope) for scope in import_scopes
                                 if scope in modules_by_name.get(head, ())]
                depth = max((depth for depth, _, _ in candidates), default=-1)
                if not candidates or max(module_depths, default=-1) >= depth:
                    selected_modules = [body for scope in import_scopes
                                        if len(scope) == max(module_depths, default=-1)
                                        for body in module_bodies.get((scope, head), ())]
                    if rest and selected_modules:
                        for body in selected_modules:
                            if body is None:
                                terminals.append((original, declared_at, True))
                            else:
                                pending.append(('self::' + rest, body, followed))
                    else:
                        terminals.append((original, declared_at, False))
                    continue
                for level, selected, other_at in candidates:
                    edge = (selected, other_at)
                    if level == depth and edge not in followed:
                        pending.append((selected + ('::' + rest if rest else ''), other_at,
                                        followed | {edge}))
            for original, declared_at, unreadable_module in terminals:
                targets = _function_targets(code, original, declared_at)
                resolved = [target for target in targets if target in helpers]
                same_named = {target for target in helpers if target.split('::')[-1] == original.split('::')[-1]}
                if ((standard_import(original, declared_at)
                     and original.lstrip(':').startswith('std::fs::')
                     and FILESYSTEM_READ_CALL.search(original))
                        or (resolved and any(target in reading_functions for target in resolved))
                        or (not resolved and (unreadable_module
                                              or '::' not in original and same_named <= reading_functions)
                            and original.split('::')[-1] in readers | path_names)):
                    readers.add(alias)
                    break
        if readers <= path_names:
            break
        path_names.update(readers)
    return frozenset(path_names | reading_functions), tuple(closures)


@functools.lru_cache(maxsize=256)
def _format_bindings(code):
    uses = tuple((use.start(), re.sub(r'\s+', '', path), bound)
                 for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
                 for path, bound in _use_bindings(use[1]))
    items = tuple((item.start(), None, item[1] or item[2]) for item in re.finditer(
        r'\b(?:mod\s+(?:r#)?(std|core)|extern\s+crate\s+\w+\s+as\s+(std|core))\b', code))
    return uses, items


def format_captures(code, text, binding_code=None, offset=None):
    """Names and positions of implicit captures in the literal format arguments of macros: the
    first argument, or the second of `write!` and `writeln!`, whose first is the writer. `code`
    may be a slice of `binding_code` that starts at `offset`."""
    if binding_code is None:
        binding_code, offset = code, 0

    def visible(at, call_at, textual=False):
        # A declaration is visible from its own block and the blocks inside it, up to an inline
        # `mod`. Without the slice's offset, every declaration counts as visible.
        if offset is None:
            return True
        declaration_scope = _block_scopes(binding_code, at)
        call_scope = _block_scopes(binding_code, offset + call_at)
        return (call_scope[:len(declaration_scope)] == declaration_scope
                and (textual or not any(re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', binding_code[:brace])
                                       for brace in call_scope[len(declaration_scope):])))

    def conditional(at):
        return _conditional_prefix(binding_code, at)

    position, crate_overrides = {}, {}
    arguments = list(call_arguments(code, with_call=True))
    explicit_names = {}
    for call, macro, first, last, site in arguments:
        named = re.match(r'\s*(?:r#)?(\w+)\s*=(?![=>])', code[first:last])
        if macro and named:
            explicit_names.setdefault(site.start(), set()).add(named[1])
    for call, macro, first, last, site in arguments:
        if not macro:
            continue
        # A first argument follows the opening delimiter; later ones follow a comma.
        index = 0 if code[first - 1] in '([{' else position.get((call, first), 1)
        position[(call, last + 1)] = index + 1
        name = call.split('::')[-1].strip()
        compact = re.sub(r'\s+', '', call)
        crate = compact.split('::')[0] if compact.count('::') == 1 else None
        # `std::write!` is the standard macro only while `std` names the standard crate; under a
        # cfg-gated rebinding, either argument may be the format string.
        overrides = []
        if name in ('write', 'writeln'):
            uses, items = _format_bindings(binding_code)
            if compact.startswith(('::std::', '::core::')) and _absolute_crate_shadowed(
                    binding_code, compact.split('::')[1]):
                overrides = [True]
            elif crate in ('std', 'core'):
                scope = tuple(_block_scopes(binding_code, offset + first)) if offset is not None else ()
                key = crate, scope
                if key not in crate_overrides:
                    bindings = [(len(_block_scopes(binding_code, at)), path, conditional(at))
                                for at, path, bound in uses + items
                                if bound == crate and visible(at, first)]
                    depth = max((level for level, _, _ in bindings), default=-1)
                    crate_overrides[key] = [maybe for level, path, maybe in bindings
                                            if level == depth and path not in (crate, '::' + crate)]
                    if any(bound == '*' and visible(at, first) for at, _, bound in uses):
                        crate_overrides[key].append(True)
                overrides = crate_overrides[key]
            # A glob in scope, or an import of `write` from outside std and core, may supply another
            # bare write!, so either argument may be the format string. An import of the standard
            # macro, or of a std or core item below the crate root such as the function
            # `std::fs::write`, leaves the standard macro in place while `std` and `core` name the
            # standard crates.
            elif compact == name and (any(visible(at, first) and (
                    bound == '*' or bound == name and not (
                        re.match(r'(?:::)?(?:std|core)::(?:(?:r#)?\w+::|' + name + r'\Z)', re.sub(r'\s+', '', path))
                        and (not _absolute_crate_shadowed(binding_code, re.sub(r'\s+', '', path).split('::')[1])
                             if re.match(r'\s*::', path) else not re.search(
                                 r'\bmod\s+(?:r#)?(?:std|core)\b|\bas\s+(?:r#)?(?:std|core)\b', binding_code))))
                    for at, path, bound in uses)
                                      or re.search(r'#\s*\[\s*macro_use\b', binding_code)):
                overrides = [True]
        standard_import = (name in ('write', 'writeln') and any(
            bound == name and visible(at, first) and not conditional(at)
            and re.fullmatch(r'(?:::)?(?:std|core)::(?:(?:fmt|io)::)?' + name, path)
            and (not path.startswith('::') or not _absolute_crate_shadowed(binding_code, path.split('::')[1]))
            for at, path, bound in _format_bindings(binding_code)[0])
                           and not re.search(r'\bmacro_rules\s*!\s*(?:r#)?' + name + r'\b', binding_code))
        uncertain_write = (name in ('write', 'writeln') and compact == name
                           and (overrides or (not _crate_root and not standard_import) or any(
                               (offset is None or declaration.start() < offset + first)
                               and visible(declaration.start(), first, textual=True)
                               for declaration in re.finditer(
                                   r'\bmacro_rules\s*!\s*(?:r#)?' + name + r'\b', binding_code))))
        format_index = (1 if name in ('write', 'writeln')
                        and compact in (name, 'std::' + name, 'core::' + name,
                                        '::std::' + name, '::core::' + name)
                        and all(overrides) else 0)
        if (not uncertain_write and index != format_index
                and not (overrides and format_index == 1 and index == 0)):
            continue
        start = first + len(code[first:last]) - len(code[first:last].lstrip())
        literal = STRING_LITERAL.match(code, start, last)
        if literal is None or code[literal.end():last].strip():
            continue
        for capture in re.finditer(r'\{\{|\}\}|\{(?P<name>\w+)(?:\}|:)',
                                   text[literal.start():literal.end()]):
            if capture['name'] is not None and capture['name'] not in explicit_names.get(site.start(), ()):
                yield capture['name'], literal.start() + capture.start('name')


def repeat_is_data(code, text, name, after):
    """Whether every use of `name` after `after` is known data: its `len()` or `is_empty()`, the
    whole argument of an assert or print macro, a capture in such a macro's format string, or the
    whole argument of a `let` closure in scope that reads no path, called outside every function
    call's arguments."""
    arguments = list(call_arguments(code, with_call=True))
    _, bindings = _file_readers(code)

    def non_reading_closure(call, first, opening):
        if '::' in call:
            return False
        visible = {}
        for binding, start, end, scope_end, body in bindings:
            if end <= first < scope_end:
                visible[binding] = (start, end, body) if body is not None else None
        binding = visible.get(call)
        parameter = re.search(r'\|\s*(\w+)\s*(?::[^|]*)?\|\s*\Z', code[binding[0]:binding[2]]) if binding else None
        measured_body = code[binding[2]:binding[1]].strip() if binding else ''
        if measured_body.startswith('{') and measured_body.endswith('}'):
            measured_body = measured_body[1:-1]
        measured = bool(parameter and re.fullmatch(
            r'\s*' + re.escape(parameter[1]) + r'\s*\.\s*(?:len|is_empty)\s*\(\s*\)\s*',
            measured_body))
        # The closure's result may carry the path, so it must be discarded or only shown: the call
        # starts a statement or is the whole argument of an assert or print macro.
        if code[:opening.start()].rstrip().endswith('.'):
            return False
        discarded = (re.search(r'(?:\A|[;{}])\s*\Z', code[:opening.start()]) is not None
                     and re.match(r'\s*;', code[_closing(code, opening.end(), '(', ')') or len(code):]) is not None)
        shown = any(macro and low <= opening.start() < high
                    and macro_name.split('::')[-1].strip() in DATA_MACROS | {'assert', 'debug_assert'}
                    for macro_name, macro, low, high, _ in arguments)
        # A discarded or shown result hides nothing only when the body hands no parameter to a call.
        if (discarded or shown) and not measured and binding:
            head = re.search(r'\|([^|]*)\|\s*\Z', code[binding[0]:binding[2]])
            names = re.findall(r'(?:\A|,)\s*(?:mut\s+)?&?\s*(\w+)', head[1]) if head else []
            body = code[binding[2]:binding[1]]
            # Path reads in the body are left to is_path_reader, which follows rebindings.
            if not names or any(
                    not macro and not PATH_CALL.search(callee)
                    # A tuple struct or variant constructor only holds the value, and drop reads nothing.
                    and not callee.split('::')[-1].strip()[:1].isupper()
                    and callee.split('::')[-1].strip() not in TEXT_QUERIES
                    and (re.sub(r'\s+', '', callee) not in (
                        'drop', 'mem::drop', 'std::mem::drop', '::std::mem::drop',
                        'core::mem::drop', '::core::mem::drop',
                        'str::len', 'str::is_empty', 'String::len', 'String::is_empty')
                         or (re.sub(r'\s+', '', callee).startswith(('::std::', '::core::'))
                             and _absolute_crate_shadowed(code, re.sub(r'\s+', '', callee).split('::')[1])))
                    and (argument := re.fullmatch(r'\s*&?\s*(?:mut\s+)?(\w+)\s*', body[low:high]))
                    and argument[1] in names
                    # A `let` of the name before the call rebinds it.
                    and not re.search(r'\blet\s[^=;]*\b' + re.escape(argument[1]) + r'\b', body[:low])
                    for callee, macro, low, high, _ in call_arguments(body, with_call=True)):
                return False
        return (bool(binding) and not is_path_reader(code, call, first)
                and (measured or discarded or shown)
                and not any(not macro and low <= opening.start() < high
                            for _, macro, low, high, _ in arguments))

    for use in re.finditer(r'(?<![.\w])' + re.escape(name) + r'\b', code[after:]):
        position = after + use.start()
        if re.match(r'\s*\.\s*(?:len|is_empty)\s*\(\s*\)', code[position + len(name):]):
            continue
        if any(first <= position < last
               and re.fullmatch(r'\s*&?\s*' + re.escape(name) + r'\s*', code[first:last])
               and ((macro and call.split('::')[-1].strip() in DATA_MACROS)
                    or (not macro and non_reading_closure(call.strip(), first, opening)))
               for call, macro, first, last, opening in arguments):
            continue
        return False
    for captured, position in format_captures(code, text):
        if captured != name or position < after:
            continue
        # The innermost call or macro around the capture must be an assert or print macro.
        around = [(last - first, call, macro) for call, macro, first, last, _ in arguments
                  if first <= position < last]
        if not around:
            return False
        _, call, macro = min(around)
        if not (macro and call.split('::')[-1].strip() in DATA_MACROS):
            return False
    return True


def tuple_data_literals(code, text):
    """Literal positions whose tuple-loop names have only recognized data uses."""
    for data in TUPLE_DATA_LIST.finditer(code):
        loop = TUPLE_FOR.search(code, max(0, data.start() - 200), data.start())
        body = LOOP_BODY.match(code, data.end())
        if loop is None or body is None:
            continue
        start = body.end()
        end = _closing(code, start, '{', '}')
        if end is None:
            continue
        names = [name.strip() for name in loop.group('names').split(',')]
        body_code = code[start:end - 1]
        safe_uses = set()
        calls = list(call_arguments(body_code, with_call=True))
        arguments = [argument[:4] for argument in calls]
        # Arguments of a call with explicit type arguments stay possible path reads.
        generic = {(first, last) for _, _, first, last, call in calls if '<' in call[0]}
        data_spans = [(first, last) for call, macro, first, last in arguments
                      if macro and call.split('::')[-1].strip() in DATA_MACROS]
        # Argument spans of path calls: a capture inside one is a read even within a data macro.
        path_spans = [(first, last) for call, macro, first, last in arguments
                      if not macro and (PATH_CALL.search(call) or is_path_reader(code, call, start + first)
                                        or (first, last) in generic)]
        captures = list(format_captures(body_code, text[start:end - 1], code, start))
        for call, macro, first, last in arguments:
            if macro and call.split('::')[-1].strip() not in DATA_MACROS:
                continue
            # A function's own argument is data only inside a data macro's argument, since an
            # unknown function (an alias or a helper) may read the path.
            if not macro and (PATH_CALL.search(call) or is_path_reader(code, call, start + first)
                              or (first, last) in generic
                              or not any(low <= first and last <= high for low, high in data_spans)):
                continue
            argument = re.fullmatch(r'\s*&?\s*(?:mut\s+)?(?P<name>\w+)\s*', body_code[first:last])
            if argument:
                safe_uses.add(first + argument.start('name'))
        data_names = {name for name in names
                      if all(use.start() in safe_uses
                             for use in re.finditer(r'\b' + re.escape(name) + r'\b', body_code))
                      and all(any(low <= position < high for low, high in data_spans)
                              and not any(low <= position < high for low, high in path_spans)
                              for captured, position in captures if captured == name)}
        array = code[data.start():data.end()]
        rows = [list(STRING_LITERAL.finditer(array, row.start(), row.end()))
                for row in re.finditer(r'\([^)]*\)', array)]
        # Row offsets are relative to the array.
        if any(len(row) != len(names) for row in rows):
            continue
        for row in rows:
            for name, literal in zip(names, row):
                if name in data_names:
                    yield data.start() + literal.start()


# Whether the file being read is a crate root, where `crate::*` names the file's own items.
_crate_root = True


def _is_crate_root(path):
    location = PurePosixPath(path)
    return (location.name in ('lib.rs', 'main.rs', 'build.rs')
            or location.parent.name in ('tests', 'examples', 'benches', 'bin'))


@functools.lru_cache(maxsize=64)
def _filesystem_argument_index(code, imported=False):
    readers = (r'(?:::)?(?:std::)?fs::(?:read|read_to_string|read_dir|metadata'
               r'|symlink_metadata|canonicalize|File::open)')
    spans = []
    for call, macro, low, high, site in call_arguments(code, with_call=True):
        if macro:
            continue
        before = site.start() - 1
        while before >= 0 and code[before].isspace():
            before -= 1
        if before >= 0 and code[before] == '.':
            continue
        reader = re.sub(r'\s+', '', call)
        if imported or re.fullmatch(readers, reader):
            spans.append((low, high, reader))
    spans.sort()
    maximums = []
    maximum = 0
    for _, high, _ in spans:
        maximum = max(maximum, high)
        maximums.append(maximum)
    return tuple(low for low, _, _ in spans), spans, maximums


def _filesystem_arguments_at(code, position, imported=False):
    starts, spans, maximums = _filesystem_argument_index(code, imported)
    index = bisect.bisect_right(starts, position) - 1
    while index >= 0 and maximums[index] > position:
        low, high, reader = spans[index]
        if position < high:
            yield reader, low, high
        index -= 1


def _plain_path_argument(code, low, high, start, end):
    prefix, suffix = code[low:start], code[end:high]
    return (re.fullmatch(r'\s*(?:(?:&\s*(?:mut\b\s*)?)|\(\s*)*', prefix) is not None
            and re.fullmatch(r'\s*(?:\)\s*)*', suffix) is not None
            and prefix.count('(') == suffix.count(')'))


@functools.lru_cache(maxsize=64)
def _function_result_use_index(code, text):
    readers = []
    for reader, macro, low, high in call_arguments(code):
        reader = re.sub(r'\s+', '', reader)
        if macro or not re.fullmatch(
                r'(?:::)?(?:std::)?fs::(?:read|read_to_string|read_dir|metadata|symlink_metadata|File::open)'
                r'|File::open', reader):
            continue
        bound, standard = (('std', 'std') if reader.lstrip(':').startswith('std::')
                           else ('File', 'std::fs::File') if reader == 'File::open'
                           else ('fs', 'std::fs'))
        if (_absolute_crate_shadowed(code, bound) if reader.startswith('::')
                else _shadowed(code, bound, standard, low)):
            continue
        if reader == 'File::open':
            scope, uses, _, _, module_blocks = _shadow_index(code)
            call_scope = scope(low)
            visible = []
            for depth in range(len(call_scope), -1, -1):
                visible.append(call_scope[:depth])
                if depth and call_scope[depth - 1] in module_blocks:
                    break
            if (not any(bound in ('File', '*') and not conditional
                        and path.lstrip(':') == ('std::fs::File' if bound == 'File' else 'std::fs::*')
                        and (not _absolute_crate_shadowed(code, 'std') if path.startswith('::')
                             else not _shadowed(code, 'std', 'std', low))
                        for block in visible for _, path, bound, conditional in uses.get(block, ()))
                    or any(scope(item.start()) in visible for item in re.finditer(
                        r'\b(?:struct|enum|type|trait|union|mod)\s+(?:r#)?File\b', code))):
                continue
        readers.append((low, high))

    references = {}
    declaration = re.compile(r'\bfn\Z')
    identifier = re.compile(r'(?:::)?(?:(?:r#)?\w+\s*::\s*)*(?:r#)?(?P<name>\w+)')
    for call in re.finditer(r'(?<!\w)(?:::)?(?:(?:r#)?\w+\s*(?:::|\.)\s*)*'
                            r'(?:r#)?(?P<name>\w+)\b(?!\s*::\s*(?:r#)?\w)', code):
        preceding = call.start()
        while preceding and code[preceding - 1].isspace():
            preceding -= 1
        if not declaration.search(code, max(0, preceding - 3), preceding):
            for token in identifier.finditer(code, call.start(), call.end()):
                references.setdefault(token['name'], []).append((call.start(), token.end()))
    readers.sort()
    maximums = []
    maximum = 0
    for _, high in readers:
        maximum = max(maximum, high)
        maximums.append(maximum)
    return tuple(low for low, _ in readers), readers, maximums, references


def _function_result_read_unchanged(code, text, name):
    starts, readers, maximums, references = _function_result_use_index(code, text)

    def direct_read(start, end):
        index = bisect.bisect_right(starts, start) - 1
        while index >= 0 and maximums[index] >= end:
            low, high = readers[index]
            if end <= high and _plain_path_argument(code, low, high, start, end):
                return True
            index -= 1
        return False

    for start, stop in references.get(name, ()):
        opening = re.match(r'\s*\(', code[stop:])
        if opening is None or re.search(r'[.:]\s*\Z', code[:start]):
            return False
        end = _closing(code, stop + opening.end(), '(', ')')
        if end is None:
            return False
        if direct_read(start, end):
            continue
        binding = re.search(r'\blet\s+(?:mut\s+)?(?P<name>\w+)'
                            r'(?:\s*:[^=;{}]+)?\s*=\s*\Z', code[:start])
        if binding is None or not re.match(r'\s*;', code[end:]):
            return False
        scopes = _block_scopes(code, binding.start())
        stop = _closing(code, scopes[-1] + 1, '{', '}') if scopes else len(code)
        if stop is None:
            return False
        alias = binding['name']
        if any(not direct_read(end + use.start(), end + use.end())
               for use in re.finditer(r'\b' + re.escape(alias) + r'\b', code[end:stop])):
            return False
        if any(captured == alias for captured, _ in format_captures(code[end:stop], text[end:stop])):
            return False
    return True


def _ancestor_count(argument):
    literal = re.fullmatch(r'\s*(0x_*[0-9a-fA-F][0-9a-fA-F_]*'
                           r'|0o_*[0-7][0-7_]*|0b_*[01][01_]*|[0-9][0-9_]*)'
                           r'(?:[ui](?:8|16|32|64|128|size))?\s*,?\s*', argument)
    if literal is None:
        return None
    digits = literal[1].replace('_', '')
    base = {'0x': 16, '0o': 8, '0b': 2}.get(digits[:2], 10)
    digits = (digits[2:] if base != 10 else digits).lstrip('0') or '0'
    return 10 ** 6 if len(digits) > 20 else min(int(digits, base), 10 ** 6)


def relative_paths(path, text, directory, code=None, cwd_relative=False, crate_root=None):
    """See `_relative_paths`; the paths are found before the first one is returned. `crate_root`
    says whether the file is a target's root; without it, the file's name decides."""
    global _crate_root
    root = _is_crate_root(path) if crate_root is None else crate_root
    if root != _crate_root:
        # The cached scope checks depend on the crate-root setting.
        for cached in (_let_shadowed, _local_function_binds, _closure_flags, _readers_at,
                       _function_calls, _file_readers, _format_bindings, _function_result_use_index,
                       _inline_glob_supplies_cached, _scope_glob_supplies, _extern_crate_bindings):
            cached.cache_clear()
        _crate_root = root
    yield from list(_relative_paths(path, text, directory, code, cwd_relative))


def _relative_paths(path, text, directory, code=None, cwd_relative=False):
    """The repository paths that the `../` literals in `text` (the file at `path`, in the member at
    `directory`) name, normalized; paths that leave the repository are left out. An include_str! or
    include_bytes! path is relative to the file, and module_paths resolves a `#[path]` path. Any
    other literal names a path only in a file that uses CARGO_MANIFEST_DIR, or with `cwd_relative`
    in a build script or test code (Cargo runs both from the member's directory), relative to the
    member: elsewhere `../` literals are data (relationship targets, hrefs) that tests feed to
    parsers. Literals are decoded first, so escapes count."""
    if not may_climb(text):
        return
    manifest_relative = cwd_relative or 'CARGO_MANIFEST_DIR' in text
    if code is None:
        code = blank_literals(text)
    scope_at, indexed_uses, _, _, module_blocks = _shadow_index(code)
    imports_by_scope = {}
    include_scopes = {scope_at(include.start()) for include in re.finditer(r'\binclude\s*!', code)}
    constructor_calls = {call.end(): call for call in re.finditer(
        r'(?<![\w:.])(?P<receiver>(?:(?:::\s*)?std\s*::\s*path\s*::\s*)?(?:r#)?\w+)'
        r'\s*::\s*(?P<constructor>new|from)(?:\s*::\s*<[^;{}()]*?>)?\s*\(\s*', code)}
    join_arguments = {join.end() for join in re.finditer(r'\.\s*(?:join|push)\s*\(\s*', code)}
    relative_join_arguments = set()
    relative_segment = re.compile(r'"(?![^"]*\.\.)[^"/\\][^"\\]*"\s*,?\s*\)')
    join_call = re.compile(r'\s*\.\s*(?:join|push)\s*\(\s*')
    for constructor in re.finditer(
            r'(?<![\w:])(?:PathBuf\s*::\s*new\s*\(\s*\)|(?:Path\s*::\s*new|PathBuf\s*::\s*from)'
            r'\s*\(\s*"(?![^"]*\.\.)[^"/\\][^"\\]*"\s*\))', text):
        end = constructor.end()
        while (join := join_call.match(text, end)) is not None:
            relative_join_arguments.add(join.end())
            segment = relative_segment.match(text, join.end())
            if segment is None:
                break
            end = segment.end()
    function_headers = {function.end() - 1: function[1] for function in re.finditer(
        r'\bfn\s+(?:r#)?(\w+)[^{};]*\{', code)}
    manifest_constructors = {}
    token_macro_arguments = {low for low, _ in _token_only_macro_spans(code)}
    for start, call in constructor_calls.items():
        manifest = re.compile(r'(?:(?:::)?\s*(?:std|core)\s*::\s*)?env\s*!\s*\(\s*').match(code, start)
        argument = STRING_LITERAL.match(code, manifest.end()) if manifest else None
        if argument is None or path_literal(text[argument.start():argument.end()]) != 'CARGO_MANIFEST_DIR':
            continue
        if (code.index('(', start, manifest.end()) + 1 not in token_macro_arguments
                or re.search(r'#\s*\[\s*macro_use\b', code)):
            continue
        macro_path = re.sub(r'\s+', '', code[start:code.index('!', start, manifest.end())])
        if '::' in macro_path:
            crate = macro_path.lstrip(':').split('::')[0]
            if (not _crate_root or _absolute_crate_shadowed(code, crate)
                    or (not macro_path.startswith('::') and _shadowed(code, crate, crate, start))):
                continue
        join = re.compile(r'\s*,?\s*\)\s*,?\s*\)\s*\.\s*join\s*\(\s*').match(code, argument.end())
        if join:
            manifest_constructors[join.end()] = call
    nonstandard_types = set(re.findall(r'\b(?:type|struct|enum|trait|union|mod)\s+(?:r#)?(\w+)\b', code))
    nonstandard_types.update(re.findall(r'(?=[<,]\s*(?:r#)?(\w+)\s*[:,>=])', code))
    # The literals of include_str!/include_bytes! calls and of `#[path]` attributes, found in the
    # blanked source so that comments between the macro or attribute and its literal do not hide them.
    includes = {m.start('literal') for m in INCLUDE_CALL.finditer(code)} if 'include_' in text else set()
    # module_graph resolves `#[path]` and literal include! paths from the file.
    attributes = {m.start('literal') for m in PATH_ATTRIBUTE.finditer(code)} if 'path' in text else set()
    if 'cfg_attr' in text:
        attributes.update(start for _, start, _, _, _ in cfg_attr_paths(code))
    attributes.update(m.start('literal') for m in source_includes(code))
    data_literals = {literal.start() for data in PREFIX_TEST_LIST.finditer(code)
                     for literal in STRING_LITERAL.finditer(code, data.start(), data.end())}
    data_literals.update(tuple_data_literals(code, text))
    joined_literals = set()
    for match in STRING_LITERAL.finditer(code):
        if match.start() in joined_literals:
            continue
        token = text[match.start():match.end()].lstrip('bc')
        if '../' not in token and not PATH_ESCAPE.search(token):
            continue
        literal = path_literal(token)
        if literal is None or not RELATIVE.match(literal):
            continue
        if match.start() in attributes:
            continue
        token_absolute = literal.startswith('/')
        repeated = NOT_A_READ_AFTER.match(code, match.end()) is not None
        if repeated:
            # A repeat is data only as the value of a `let` whose name has only known data uses.
            binding = REPEAT_BINDING.search(code, max(0, match.start() - 100), match.start())
            repeated = binding is not None and repeat_is_data(code, text, binding['name'], match.end())
        if match.start() in includes:
            if literal.startswith('/'):
                continue
            base = posixpath.dirname(path)
        elif not NAMED_SEGMENT.search(literal) and (
                PREFIX_TEST_BEFORE.search(code, max(0, match.start() - 100), match.start())
                or repeated
                or match.start() in data_literals):
            continue
        elif literal.startswith('/'):
            base, literal = directory, literal[1:]
        elif manifest_relative:
            base = directory
        else:
            continue
        if match.start() not in includes and not NAMED_SEGMENT.search(literal):
            end, parent, unresolved = match.end(), literal, False
            relative_parent = parent
            rooted_join = False
            components = []
            joined_components = []
            normalization_history = []

            def append_components(segment, initial=False):
                for part in segment.split('/'):
                    if part in ('', '.'):
                        continue
                    canceled = part == '..' and bool(joined_components) and joined_components[-1] != '..'
                    components.append((part, canceled and not initial))
                    if canceled:
                        normalization_history.append(joined_components.pop())
                    else:
                        normalization_history.append(None)
                        joined_components.append(part)

            append_components(literal, initial=True)

            while (join := JOIN_AFTER.match(code, end)) is not None:
                argument = STRING_LITERAL.match(code, join.end())
                segment = None
                if argument is not None and re.match(r'\s*,?\s*\)', code[argument.end():]):
                    segment = path_literal(text[argument.start():argument.end()].lstrip('bc'))
                # A backslash separates components on Windows, so the segment is not resolved.
                if segment is None or '\\' in segment or re.match(r'[A-Za-z]:', segment):
                    unresolved = True
                    if rooted_join:
                        parent = relative_parent
                    break
                # Resolve literal joins; a rooted segment replaces the path.
                token_absolute = token_absolute or segment.startswith('/')
                if segment.startswith('/'):
                    rooted_join = True
                    parent = segment
                    components.clear()
                    joined_components.clear()
                    normalization_history.clear()
                append_components(segment)
                literal = posixpath.join(literal, segment)
                joined_literals.add(argument.start())
                end = argument.end()
            if end != match.end():
                for reader, low, high in _filesystem_arguments_at(code, match.start()):
                    if re.fullmatch(r'(?:std::)?fs::(?:read|read_to_string|read_dir|metadata|canonicalize|File::open)', reader):
                        bound, standard = (('std', 'std') if reader.startswith('std::')
                                           else ('fs', 'std::fs'))
                        if _shadowed(code, bound, standard, low):
                            unresolved = True
            # A method after the joins that can change the destination leaves it unknown as well.
            if PATH_CHANGE_AFTER.match(code, end) or (rooted_join and _method_chain(code, end)):
                chain = _method_chain(code, end)
                methods = [method for method, _, _ in chain]
                conversion = next((index for index, method in enumerate(methods) if method in PATH_CONVERSIONS), None)
                # A query of the converted text yields no path; any other call on it may edit it.
                edited = queried = False
                for method in methods[conversion:] if conversion is not None else ():
                    if method in TEXT_QUERIES:
                        queried = True
                        break
                    if method not in TEXT_KEEPING_CALLS:
                        edited = True
                        break
                # An operator or an index after converted text may edit the destination.
                # It keeps the destination at `)`, `;` or `,`, including after block tails.
                if conversion is not None and not edited and not queried:
                    tail_start = chain[-1][2] + 1
                    tail = re.compile(r'(?:\s*\?)*(?P<braces>(?:\s*\})*)\s*').match(code, tail_start)
                    following_start = tail.end()
                    qualified_end = (_closing_type_path(code, following_start + 1)
                                     if code.startswith('<', following_start) else None)
                    qualified = (qualified_end is not None
                                 and re.compile(r'\s*::').match(code, qualified_end) is not None)
                    queried = (not tail['braces'] and not qualified
                               and re.compile(r'(?:==|!=|<=|>=|<(?![<=])|>(?![>=]))').match(
                                   code, following_start) is not None)
                    edited = not queried and re.compile(r'[),;]').match(code, following_start) is None
                    if edited and re.match(r'else\s*\{', code[following_start:]):
                        constructor = constructor_calls.get(match.start()) or manifest_constructors.get(match.start())
                        binding = (re.search(r'\blet\s+(?:Ok|Some)\s*\(\s*(?P<name>\w+)\s*\)\s*=\s*\Z',
                                             code[:constructor.start()]) if constructor else None)
                        if binding is not None:
                            opening = code.index('{', following_start)
                            closing = _closing(code, opening + 1, '{', '}')
                            scopes = _block_scopes(code, binding.start())
                            stop = _closing(code, scopes[-1] + 1, '{', '}') if scopes else len(code)
                            if closing is not None and stop is not None and re.match(r'\s*;', code[closing:]):
                                name = binding['name']
                                uses = list(re.finditer(r'\b' + re.escape(name) + r'\b', code[closing:stop]))
                                edited = not uses or any(not any(
                                    _plain_path_argument(code, low, high, closing + use.start(), closing + use.end())
                                    for _, low, high in _filesystem_arguments_at(code, closing + use.start()))
                                    for use in uses)
                                edited = edited or any(captured == name for captured, _ in
                                                       format_captures(code[closing:stop], text[closing:stop]))
                    if edited and tail['braces']:
                        scopes = _block_scopes(code, tail_start)
                        functions = [function_headers[brace] for brace in scopes[-tail['braces'].count('}'):]
                                     if brace in function_headers]
                        edited = not functions or not all(
                            _function_result_read_unchanged(code, text, function)
                            for function in functions)
                if edited:
                    yield '.'
                    continue
                # A conversion that keeps the text keeps the destination.
                ancestor_lookups = set()
                for index, (method, low, high) in enumerate(chain[:-1]):
                    if method != 'ancestors' or code[low:high].strip():
                        continue
                    lookup, low, high = chain[index + 1]
                    count = code[low:high]
                    if ((lookup == 'next' and not count.strip())
                            or (lookup == 'nth' and _ancestor_count(count) is not None)):
                        ancestor_lookups.update((index, index + 1))
                destination_known = (
                    bool(chain) and not unresolved
                    and (match.start() in manifest_constructors
                         or match.start() not in join_arguments)
                    and all(index in ancestor_lookups
                            or method in ('parent', 'pop', 'join', 'push', 'unwrap', 'expect',
                                       'as_path', 'as_ref', 'to_path_buf', 'clone', 'to_owned')
                            for index, method in enumerate(methods)))
                unresolved = unresolved or not (methods and methods[0] in PATH_CONVERSIONS)
                # parent() and pop() drop the last component, `..` included, and literal joins add
                # components, in order; once the literal's components run out, a path on the member's
                # absolute directory climbs above it.
                above, limit = 0, len(base.split('/')) + 1
                # A path built from the literal alone is relative: its walk ends at the empty path.
                # So is one joined onto `PathBuf::new()`, or onto a relative literal path.
                relative = not token_absolute and (
                    match.start() not in join_arguments or match.start() in relative_join_arguments)
                index, stop = 0, len(chain) if conversion is None else conversion
                dynamic_join = False
                chain_joined_literals = set()
                while index < stop and above < limit:
                    method, low, high = chain[index]
                    index += 1
                    climbs = 0
                    if method in ('parent', 'pop'):
                        climbs = 1
                    elif method == 'ancestors':
                        # ancestors().nth(k) with a literal k is k parent() calls; any other use can
                        # reach every directory above the path.
                        count = code[chain[index][1]:chain[index][2]] if index < stop else ''
                        if index < stop and chain[index][0] == 'next' and not count.strip():
                            index += 1
                        elif (index < stop and chain[index][0] == 'nth'
                              and (climbs_count := _ancestor_count(count)) is not None):
                            climbs = climbs_count
                            index += 1
                        elif relative:
                            climbs = len(components)
                        else:
                            above = limit
                            break
                    elif method in ('join', 'push'):
                        argument = code[low:high].strip().rstrip(',').rstrip()
                        literal_argument = STRING_LITERAL.fullmatch(argument)
                        start = low + code[low:high].index(argument) if argument else low
                        segment = (path_literal(text[start:start + len(argument)].lstrip('bc'))
                                   if literal_argument else None)
                        # A rooted segment replaces the whole path.
                        if segment is not None and segment.startswith('/'):
                            rooted_join = True
                            parent = segment
                            above = 0
                            relative = False
                            components.clear()
                            joined_components.clear()
                            normalization_history.clear()
                        if (segment is not None and '\\' not in segment
                                and not re.match(r'[A-Za-z]:', segment)):
                            append_components(segment)
                            chain_joined_literals.add(start)
                        else:
                            unresolved = True
                            destination_known = False
                            dynamic_join = True
                            if rooted_join:
                                parent = relative_parent
                    # A segment that is not a literal may be rooted and replace the path, so a later
                    # climb can reach any directory.
                    if climbs and dynamic_join:
                        above = limit
                        break
                    removed = min(climbs, len(components))
                    for _ in range(removed):
                        components.pop()
                        restored = normalization_history.pop()
                        if restored is None:
                            joined_components.pop()
                        else:
                            joined_components.append(restored)
                    if not relative and not rooted_join:
                        above = min(above + climbs - removed, limit)
                if above >= limit:
                    yield '.'
                    continue
                if rooted_join and (
                        dynamic_join
                        or any(index not in ancestor_lookups
                               and method not in ('parent', 'pop', 'join', 'push', 'unwrap', 'expect',
                                              'as_path', 'as_ref', 'to_path_buf', 'clone', 'to_owned')
                               for index, method in enumerate(methods[:stop]))
                        or any(method not in TEXT_KEEPING_CALLS for method in methods[stop:])):
                    parent = relative_parent
                    unresolved = True
                literal = '/'.join(['..'] * above + [part for part, _ in components])
                if rooted_join:
                    literal = '/' + literal
                climbed = posixpath.normpath(posixpath.join(base, literal))
                # Only a climb past the member's directory reaches above the repository.
                if above and (climbed == '..' or climbed.startswith(('../', '/'))):
                    yield '.'
                    continue
                # Only a literal passed straight to a standard path constructor, or joined onto a
                # path, starts the walk: another call, such as `locate("../")`, may return any path.
                # An import may rename Path or PathBuf.
                call_scope = scope_at(match.start())
                if call_scope not in imports_by_scope:
                    visible_scopes = []
                    for depth in range(len(call_scope), -1, -1):
                        visible_scopes.append(call_scope[:depth])
                        if depth and call_scope[depth - 1] in module_blocks:
                            break
                    imports_by_scope[call_scope] = (
                        [(path, bound) for block in reversed(visible_scopes)
                         for _, path, bound, _ in indexed_uses.get(block, ())],
                        any(block in include_scopes for block in visible_scopes))
                visible_imports, enclosing_include = imports_by_scope[call_scope]

                def standard_reader(call, position):
                    reader = re.sub(r'\s+', '', call)
                    if reader.lstrip(':').startswith('std::fs::'):
                        return (re.fullmatch(r'std::fs::(?:read|read_to_string|metadata|symlink_metadata|File::open)',
                                             reader.lstrip(':')) is not None
                                and _crate_root and not _absolute_crate_shadowed(code, 'std')
                                and (reader.startswith('::')
                                     or (not enclosing_include and not _shadowed(code, 'std', 'std', position))))
                    bound, _, rest = reader.partition('::')
                    target = next((path.lstrip(':') for path, name in reversed(visible_imports)
                                   if name == bound), '')
                    resolved = target + ('::' + rest if rest else '')
                    return (bool(target) and not enclosing_include
                            and re.fullmatch(r'std::fs::(?:read|read_to_string|metadata|symlink_metadata|File::open)',
                                             resolved) is not None
                            and not (target == 'std::fs::File' and bound in nonstandard_types)
                            and not _shadowed(code, bound, target, position)
                            and any(name == bound and path.lstrip(':') == target
                                    and _crate_root and not _absolute_crate_shadowed(code, 'std')
                                    and (path.startswith('::') or not _shadowed(code, 'std', 'std', position))
                                    for path, name in visible_imports))

                known_receiver = constructor_calls.get(match.start()) or manifest_constructors.get(match.start())
                if known_receiver:
                    receiver = re.sub(r'\s+', '', known_receiver['receiver'])
                    if '::' in receiver:
                        standard = receiver.lstrip(':')
                        standard_receiver = (_crate_root and not _absolute_crate_shadowed(code, 'std')
                                             if receiver.startswith('::std::')
                                             else not enclosing_include
                                             and not _shadowed(code, 'std', 'std', match.start()))
                    else:
                        standard = next((path for path, bound in visible_imports
                                         if bound == receiver and path.lstrip(':') in
                                         ('std::path::Path', 'std::path::PathBuf')),
                                        next((path.removesuffix('*') + receiver
                                              for path, bound in visible_imports
                                              if bound == '*' and path.lstrip(':') == 'std::path::*'
                                              and receiver in ('Path', 'PathBuf')), ''))
                        standard_receiver = (
                            bool(standard)
                            and not enclosing_include
                            and not _shadowed(code, receiver, standard.lstrip(':'), match.start())
                            and receiver not in nonstandard_types)
                    destination_known = (
                        destination_known and standard_receiver and (not token_absolute or rooted_join)
                        and (standard.lstrip(':'), known_receiver['constructor']) in (
                            ('std::path::Path', 'new'), ('std::path::PathBuf', 'from'),
                            ('std::path::PathBuf', 'new')))
                    destination_known = destination_known and not any(
                        bound == '*'
                        and (not re.match(r'(?:::)?(?:std|core|alloc)::', path)
                             or (_absolute_crate_shadowed(code, path.split('::')[1]) if path.startswith('::')
                                 else _shadowed(code, path.split('::')[0], path.split('::')[0], match.start())))
                        for path, bound in visible_imports)
                    destination_known = destination_known and any(
                        low <= known_receiver.start() < high
                        and _plain_path_argument(code, low, high, known_receiver.start(), chain[-1][2] + 1)
                        and standard_reader(call, low)
                        for call, low, high in _filesystem_arguments_at(code, known_receiver.start(), imported=True))
                    if destination_known and any(canceled for _, canceled in components):
                        destination_known = False
                    if destination_known:
                        joined_literals.update(chain_joined_literals)
                if destination_known and known_receiver:
                    if climbed == '..' or climbed.startswith(('../', '/')):
                        continue
                    unresolved = False
            # A join of anything but a literal leaves the destination unknown: the base stays a read.
            if unresolved:
                destinations = [resolved for segment in (parent, literal)
                                if (resolved := posixpath.normpath(posixpath.join(base, segment))) != '..'
                                and not resolved.startswith(('../', '/'))]
                if destinations:
                    yield posixpath.normpath(posixpath.commonpath(destinations))
                continue
            joined = let_join_segments(code, text, match.start(), end)
            if joined is not None:
                for segment in joined:
                    resolved = posixpath.normpath(posixpath.join(base, literal, segment))
                    if resolved != '..' and not resolved.startswith(('../', '/')):
                        yield resolved
                continue
        resolved = posixpath.normpath(posixpath.join(base, literal))
        if resolved != '..' and not resolved.startswith(('../', '/')):
            yield resolved


def _method_chain(code, end):
    """The name and the argument span of each method called in a chain on the call whose last
    argument ends at `end`."""
    match = re.match(r'\s*,?\s*\)', code[end:])
    position = end + match.end() if match else end
    methods = []
    while (call := re.match(r'(?:\s*\?)*\s*\.\s*(\w+)\s*(?:::\s*<[^;{}()]*?>\s*)?\(', code[position:])):
        closing = _closing(code, position + call.end(), '(', ')')
        if closing is None:
            break
        methods.append((call[1], position + call.end(), closing - 1))
        position = closing
    return methods


def let_join_segments(code, text, start, end):
    """The segments that a `let` binding of the path ending at `end` is joined with, when the
    statement ends there and every later use of the name is a `join` of a literal or of a `for`
    variable over a literal array, or a `display` or `strip_prefix` of it; otherwise None."""
    if not re.match(r'\s*\)\s*;', code[end:]):
        return None
    # The initializer joins the literal straight onto the member's directory.
    binding = MANIFEST_JOIN_BINDING.search(text, max(0, start - 200), start)
    if binding is None:
        return None
    name, after = binding['name'], end + code[end:].index(';') + 1
    calls = list(call_arguments(code, with_call=True))
    arguments = [argument[:4] for argument in calls]
    call_sites = {(first, last): call for _, _, first, last, call in calls}
    # Macros whose arguments only show a value, and the arguments of function calls.
    shown = [(first, last) for call, macro, first, last in arguments
             if macro and call.split('::')[-1].strip() in DATA_MACROS | {'assert', 'debug_assert', 'panic'}]
    called = [(first, last) for call, macro, first, last in arguments if not macro]
    local_closures = set(re.findall(r'\blet\s+(?:mut\s+)?(\w+)\s*(?::[^=;]+)?=\s*(?:move\s+)?\|', code))
    local_functions = set(re.findall(r'\bfn\s+(\w+)', code)) | local_closures
    standard_readers = {(bound, 'std::fs::' + path.split('::')[-1].strip(), tuple(_block_scopes(code, use.start())),
                         _conditional_prefix(code, use.start()))
                        for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
                        for path, bound in _use_bindings(use[1])
                        if FILESYSTEM_READ_CALL.search(path) and not path.strip().endswith('canonicalize')}
    standard_readers.add(('read_dir', 'std::fs::read_dir', (), False))

    def reader_visible(scope, position):
        call_scope = _block_scopes(code, position)
        return (call_scope[:len(scope)] == list(scope)
                and not any(re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', code[:brace])
                            for brace in call_scope[len(scope):]))

    file_items = set(re.findall(r'\b(?:type|struct|enum|trait|union|mod)\s+(?:r#)?(\w+)\b', code))
    file_imports = [(bound, tuple(_block_scopes(code, use.start())),
                     _conditional_prefix(code, use.start()))
                    for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
                    for path, bound in _use_bindings(use[1])
                    if bound != '*']
    glob_imports = [tuple(_block_scopes(code, use.start()))
                    for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
                    for _, bound in _use_bindings(use[1]) if bound == '*']

    def file_reader(call, position):
        if call == '::std::fs::File::open':
            return not _absolute_crate_shadowed(code, 'std')
        if call in ('std::fs::File::open', 'fs::File::open'):
            bound, standard = ('std', 'std') if call.startswith('std::') else ('fs', 'std::fs')
        elif re.fullmatch(r'\w+::open', call):
            bound, standard = call.split('::')[0], 'std::fs::File'
            if (bound in file_items or not any(
                    imported == bound and reader_visible(scope, position)
                    and (not conditional or not any(reader_visible(glob, position) for glob in glob_imports))
                    for imported, scope, conditional in file_imports)):
                return False
            # A type parameter of an enclosing fn, impl or trait shadows the imported alias.
            braces = list(reversed(_block_scopes(code, position)))
            # An import of the alias in a block takes precedence over the parameters of items around it.
            nearest_import = max((len(scope) for imported, scope, conditional in file_imports
                                  if imported == bound and not conditional and reader_visible(scope, position)),
                                 default=0)

            def leaves_scope(index):
                # A fn's body ends the search unless the fn is an associated item of an impl or trait.
                if index + 1 >= len(braces):
                    return True
                outer = re.split(r'[{};]', code[:braces[index + 1]])[-1]
                return re.search(r'\bfn\b', outer) or not re.search(r'\A\s*(?:pub(?:\s*\([^)]*\))?\s+)?(?:unsafe\s+)?(?:impl|trait)\b',
                                                                    re.sub(r'#\s*\[[^\]]*\]', '', outer))

            for index, brace in enumerate(braces):
                if len(braces) - index <= nearest_import:
                    break
                # A `->` in a bound such as `F: Fn() -> u8` closes no angle bracket.
                header = re.split(r'[{};]', code[:brace])[-1].replace('->', '  ')
                opening =re.search(r'\b(?:(?:fn|trait|struct|enum)\s+(?:r#)?\w+\s*|impl\s*)<', header)
                if opening is None:
                    if re.search(r'\bfn\s+(?:r#)?\w+\b', header) and leaves_scope(index):
                        break
                    continue
                # Only the parameter list that follows the item name declares type parameters.
                depth, end = 1, opening.end()
                while end < len(header) and depth:
                    depth += {'<': 1, '>': -1}.get(header[end], 0)
                    end += 1
                # Split at the commas of the outer level only.
                parameters, depth = [''], 0
                for character in header[opening.end():end - 1]:
                    depth += {'<': 1, '(': 1, '[': 1, '>': -1, ')': -1, ']': -1}.get(character, 0)
                    if character == ',' and depth == 0:
                        parameters.append('')
                    else:
                        parameters[-1] += character
                if any(re.match(r'\s*(?:r#)?' + re.escape(bound) + r'\s*(?:[:=]|$)', parameter)
                       for parameter in parameters):
                    return False
                if re.search(r'\bfn\s+(?:r#)?\w+\b', header) and leaves_scope(index):
                    break
        else:
            return False
        return not _shadowed(code, bound, standard, position)

    capture_shown = [(first, last) for call, macro, first, last in arguments
                     if macro and call.split('::')[-1].strip()
                     in DATA_MACROS | {'assert', 'debug_assert', 'panic'}]
    for captured, position in format_captures(code, text):
        if (captured == name and position >= after
                and (not any(low <= position < high for low, high in capture_shown)
                     or any(low <= position < high for low, high in called))):
            return None
    segments = []
    for use in re.finditer(r'(?<![.\w])' + re.escape(name) + r'\b', code[after:]):
        position = after + use.start()
        rest = code[position + len(name):]
        if ((re.match(r'\s*\.\s*display\s*\(\s*\)\s*[,)]', rest)
             and any(low <= position < high for low, high in shown)
             and not any(low <= position < high for low, high in called))
                or re.search(r'\.\s*strip_prefix\s*\(\s*&\s*\Z', code[:position])):
            continue
        join = re.match(r'\s*\.\s*join\s*\(\s*', rest)
        if join is None:
            return None
        argument_start = position + len(name) + join.end()
        literal = STRING_LITERAL.match(code, argument_start)
        argument_end = literal.end() if literal is not None else None
        variable = None
        if literal is None:
            variable = re.match(r'\w+', code[argument_start:])
            argument_end = variable and argument_start + variable.end()
        # The argument is the whole literal or name, and the joined path goes straight into a
        # function call as one of its arguments.
        if argument_end is None or not re.match(r'\s*\)\s*[,)]', code[argument_end:]):
            return None
        receivers = [(last - first, call, macro, first, last) for call, macro, first, last in arguments
                     if first <= position and argument_end < last]
        if not receivers:
            return None
        _, call, macro, receiver_start, receiver_end = min(receivers)
        joined_end = code.index(')', argument_end) + 1
        if (macro or not re.fullmatch(r'\s*(?:&\s*(?:mut\b\s*)?)?', code[receiver_start:position])
                or code[joined_end:receiver_end].strip()):
            return None
        if code[:call_sites[receiver_start, receiver_end].start()].rstrip().endswith('.'):
            return None
        # A path constructor or join returns a path whose later use is not followed.
        if PATH_CALL.search(call) and not FILESYSTEM_READ_CALL.search(call):
            return None
        helper = call.split('::')[-1].strip()
        qualified = re.sub(r'\s+', '', call)
        if qualified.startswith('::std::') and _absolute_crate_shadowed(code, 'std'):
            return None
        if '::' in qualified and qualified not in ('::std::fs::' + helper, 'std::fs::' + helper, 'fs::' + helper):
            return None
        # `fs::` names the standard library only when the file declares no other `fs`.
        if qualified == 'fs::' + helper and _shadowed(code, 'fs', 'std::fs', position):
            return None
        # `std::` names the standard library only when the file binds no other `std`.
        if qualified.startswith('std::') and _shadowed(code, 'std', 'std', position):
            return None
        # A local function or closure of that name that is in scope at the call, and not beside an
        # import of the name, is followed through its body below.
        local = call.strip() == helper and (helper in local_closures
                                            or _local_function_binds(code, helper, position))
        if (FILESYSTEM_READ_CALL.search(call) and not local
                and (receiver_start != call_sites[receiver_start, receiver_end].end()
                     or any(site.start() == call_sites[receiver_start, receiver_end].start()
                            and (first, last) != (receiver_start, receiver_end)
                            and code[first:last].strip()
                            for _, _, first, last, site in calls))):
            return None
        # An unqualified reader is the standard one only when no other is imported under its name.
        if (qualified == helper and FILESYSTEM_READ_CALL.search(call) and not local
                and _shadowed(code, helper, 'std::fs::' + helper, position)):
            return None
        # A call that returns a path (canonicalize, read_link) leaves a result that is not followed.
        if helper in ('canonicalize', 'read_link'):
            return None
        # A local function is followed through its body even when its name is that of a read.
        if not FILESYSTEM_READ_CALL.search(call) or local:
            if (call.strip() != helper
                    or re.search(r'\.\s*' + re.escape(helper) + r'\s*\(\s*\Z',
                                 code[:receiver_start])):
                return None
            # The helper's result is not followed, so the call must be a whole statement.
            opening, depth = receiver_start - 1, 0
            while opening >= 0 and (depth or code[opening] != '('):
                depth += {')': 1, ']': 1, '}': 1, '(': -1, '[': -1, '{': -1}.get(code[opening], 0)
                opening -= 1
            closing = _closing(code, opening + 1, '(', ')') if opening >= 0 else None
            if closing is None or not re.match(r'\s*;', code[closing:]):
                return None
            argument_index, stack = 0, []
            for character in code[opening + 1:receiver_start]:
                if character in '([{':
                    stack.append(character)
                elif character in ')]}' and stack:
                    stack.pop()
                elif character == ',' and not stack:
                    argument_index += 1
            bodies = []
            for function in re.finditer(r'\bfn\s+' + re.escape(helper)
                                        + r'\s*\((?P<params>[^)]*)\)[^{;]*\{', code):
                stop = _closing(code, function.end(), '{', '}')
                if stop is None:
                    return None
                bodies.append((function.end(), stop - 1, function['params']))
            for closure in re.finditer(r'\blet\s+(?:mut\s+)?' + re.escape(helper)
                                       + r'\s*=\s*(?:move\s+)?\|[^|]*\|', code[:position]):
                blocks = []
                for brace in re.finditer(r'[{}]', code[:closure.start()]):
                    if brace[0] == '{':
                        blocks.append(brace.end())
                    elif blocks:
                        blocks.pop()
                scope_end = _closing(code, blocks[-1], '{', '}') if blocks else None
                if scope_end is None or position >= scope_end:
                    continue
                stop, depth = closure.end(), 0
                while stop < len(code) and (depth or code[stop] != ';'):
                    depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(code[stop], 0)
                    if depth < 0:
                        return None
                    stop += 1
                if stop >= position:
                    return None
                bodies.append((closure.end(), stop, closure[0].split('|')[1]))
            if not bodies:
                return None
            for first, last, params in bodies:
                parameters = params.split(',')
                if argument_index >= len(parameters):
                    return None
                parameter = re.fullmatch(r'\s*(?:mut\s+)?(\w+)\s*(?::.*)?', parameters[argument_index])
                if parameter is None:
                    return None
                raw_parameter_type = parameters[argument_index].partition(':')[2].strip()
                reference = re.match(r'&\s*(?:\x27\w+\b\s*)?(?:mut\b\s*)?', raw_parameter_type)
                path_type = re.sub(r'\s+', '', raw_parameter_type[reference.end():]
                                   if reference else raw_parameter_type)
                parameter_type = ('&' if reference else '') + path_type
                parameter_scope = _block_scopes(code, first - 1)

                def visible_type_scope(at):
                    scope = _block_scopes(code, at)
                    return (scope == parameter_scope[:len(scope)]
                            and not any(re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', code[:brace])
                                        for brace in parameter_scope[len(scope):]))

                type_imports = [(re.sub(r'\s+', '', path), bound)
                                for use in re.finditer(r'\buse\b(?!\s*<)([^;]*);', code)
                                if visible_type_scope(use.start())
                                for path, bound in _use_bindings(use[1])]

                def standard_type(value, standard):
                    if value.startswith('::'):
                        return value == '::' + standard and not _absolute_crate_shadowed(code, 'std')
                    if '::' in value:
                        return (value == standard
                                and not _shadowed(code, 'std', 'std', first - 1))
                    imported = [path for path, bound in type_imports if bound == value]
                    return (bool(value == standard.split('::')[-1]
                                 or any(path.lstrip(':') == standard for path in imported))
                            and not _shadowed(code, value, standard, first - 1)
                            and not any(visible_type_scope(item.start())
                                        for item in re.finditer(
                                            r'\b(?:type|struct|enum|trait|union|mod)\s+(?:r#)?'
                                            + re.escape(value) + r'\b', code)))

                as_ref = re.fullmatch(r'impl((?:::)?[\w:]+)<((?:::)?[\w:]+)>', parameter_type)
                standard_path_parameter = (
                    standard_type(path_type, 'std::path::PathBuf')
                    or bool(reference and standard_type(path_type, 'std::path::Path'))
                    or bool(as_ref and standard_type(as_ref[1], 'std::convert::AsRef')
                            and standard_type(as_ref[2], 'std::path::Path')))
                owned_pathbuf_parameter = not reference and standard_type(path_type, 'std::path::PathBuf')
                body = code[first:last]
                if re.search(r'\b(?:parent|ancestors|pop|set_file_name|set_extension|with_file_name'
                             r'|with_extension|components|iter|canonicalize|read_link)\s*\(', body):
                    return None
                # The path, or a binding made from it, must not be stored where the caller can reach
                # it: assigned to a place or passed to a method that stores it.
                # An assignment to a binding the helper declares itself stays local.
                locals_ = set(re.findall(r'\blet\s+(?:mut\s+)?(\w+)', body))
                helper_bindings = set(re.findall(r'\b\w+\b', re.sub(r':[^,|]*', '', params)))
                helper_bindings.update(
                    name for binding in re.finditer(r'\blet\s+([^=;]+)|\|([^|]*)\|', body)
                    for name in re.findall(r'\b\w+\b', re.sub(r':[^,|]*', '', binding[1] or binding[2])))
                assignments = [(assignment[1].strip(), assignment[2], assignment.start(2))
                               for assignment in re.finditer(
                    r'(?:\A|[;{}])(?!\s*let\b)([^;{}=]*[^;{}=!<>+\-*/%&|^])=(?![=>])([^;]*)', body)]
                if reference and re.search(r'\bmut\b', reference[0]) and (
                        any(re.fullmatch(r'(?:\*\s*)?' + re.escape(parameter[1]), target)
                            for target, _, _ in assignments)
                        or re.search(r'\b' + re.escape(parameter[1])
                                     + r'\s*\.\s*(?:push|pop|set_file_name|set_extension|clear)\s*\(', body)):
                    return None
                stores = list(re.finditer(
                    r'(?P<receiver>[\w.*()\[\]]*?)\s*\.\s*(?:insert|replace|extend|set|get_or_insert'
                    r'|get_or_insert_with|push_back|push_front|append|send)\s*\((?P<arguments>[^;]*)', body))
                captures = list(format_captures(body, text[first:last], code, first))
                explicit_argument_names = {
                    low + named.start(1)
                    for _, macro, low, high in call_arguments(body)
                    if macro and (named := re.match(r'\s*(?:r#)?(\w+)\s*=(?![=>])', body[low:high]))}
                writers = []
                for writer, macro, low, high, site in call_arguments(body, with_call=True):
                    destination = re.fullmatch(
                        r'\s*(?:&\s*mut\s*(?:\*\s*)?)?(\w+)(?:\s*\.\s*by_ref\s*\(\s*\))?\s*',
                        body[low:high])
                    if (macro and writer.split('::')[-1].strip() in ('write', 'writeln')
                            and low == site.end() and destination and destination[1] in locals_):
                        closing = _closing(body, site.end(), site['open'],
                                           {'(': ')', '[': ']', '{': '}'}[site['open']])
                        writers.append((destination[1], high, closing))
                tainted = {parameter[1]}
                formatted = set()
                binding_states = {}
                formatted_states = {}
                formatted_updates = set()
                assignment_carriers = set()

                def capture_carries(name, at, formatted_only=False):
                    if name not in (formatted if formatted_only else tainted):
                        return False
                    capture_scope = _block_scopes(body, at)
                    visible = [(len(scope), start, carriers)
                               for start, (stop, scope, names, carriers) in binding_states.items()
                               if stop < at and name in names and scope == capture_scope[:len(scope)]]
                    if not visible:
                        return not formatted_only
                    _, start, carriers = max(visible, key=lambda item: item[:2])
                    stop, binding_scope, _, _ = binding_states[start]
                    if formatted_only:
                        return name in formatted_states.get(start, ()) or any(
                            target == name and offset > stop
                            and (offset < at or capture_scope != binding_scope
                                 or _block_scopes(body, offset) != binding_scope)
                            and not any(other_start != start and name in names and other_stop < offset
                                        and other_scope == _block_scopes(body, offset)[:len(other_scope)]
                                        and (len(other_scope), other_start) > (len(binding_scope), start)
                                        for other_start, (other_stop, other_scope, names, _) in binding_states.items())
                            for target, offset in formatted_updates)
                    return name in carriers or any(
                        target == name and offset > stop and offset in assignment_carriers
                        and (offset < at or capture_scope != binding_scope
                             or _block_scopes(body, offset) != binding_scope)
                        for target, value, offset in assignments)

                def carries_path(value, offset, read_results=False, formatted_only=False):
                    reads = []
                    for reader, macro, low, high, site in call_arguments(value, with_call=True):
                        if (macro or low != site.end()
                                or not re.fullmatch(
                                    r'\s*,?\s*', value[high:_closing(value, site.end(), '(', ')') - 1])
                                or not re.fullmatch(
                                    r'\s*&?\s*(?:' + '|'.join(re.escape(name) for name in tainted)
                                    + r')(?:\s*\.\s*(?:as_path|as_ref|to_path_buf)\s*\(\s*\))*\s*',
                                    value[low:high])):
                            continue
                        qualified_reader = re.sub(r'\s+', '', reader)
                        reader_name = qualified_reader.split('::')[-1]
                        if not read_results and _is_read_dir_call(code, qualified_reader, first + offset + low):
                            continue
                        if not macro and file_reader(qualified_reader, first + offset + low):
                            reads.append((low, high))
                            continue
                        opening = re.search(r'(?:\w+\s*::\s*)*\w+(?:\s*::\s*<[^;{}()]*?>)?\s*\(\s*\Z', value[:low])
                        if (not macro and opening is not None
                                and not value[:opening.start()].rstrip().endswith('.')
                                and qualified_reader not in helper_bindings
                                and any(bound == qualified_reader
                                              and reader_visible(scope, first + offset + low)
                                              and (not conditional or not any(
                                                  reader_visible(glob, first + offset + low) for glob in glob_imports))
                                              and not _shadowed(code, qualified_reader, standard, first + offset + low)
                                              for bound, standard, scope, conditional in standard_readers)
                                and not _let_shadowed(code, qualified_reader, first + offset + low)
                                and not _local_function_binds(code, qualified_reader, first + offset + low)):
                            reads.append((low, high))
                            continue
                        if macro or not FILESYSTEM_READ_CALL.search(reader) or reader_name == 'canonicalize':
                            continue
                        if (qualified_reader == 'std::fs::' + reader_name
                                and _shadowed(code, 'std', 'std', first + offset + low)):
                            continue
                        if qualified_reader != 'std::fs::' + reader_name:
                            if qualified_reader == '::std::fs::' + reader_name:
                                if not _absolute_crate_shadowed(code, 'std'):
                                    reads.append((low, high))
                                continue
                            if qualified_reader not in (reader_name, 'fs::' + reader_name):
                                continue
                            bound = 'fs' if '::' in qualified_reader else reader_name
                            standard = 'std::fs' if bound == 'fs' else 'std::fs::' + reader_name
                            if (reader_name in local_functions or opening is None
                                    or (bound == reader_name and bound in helper_bindings)
                                    or (bound == reader_name
                                        and _let_shadowed(code, reader_name, first + offset + low))
                                    or value[:opening.start()].rstrip().endswith('.')
                                    or _shadowed(code, bound, standard, first + offset + low)):
                                continue
                        reads.append((low, high))
                    carried_positions = [mention.start() for mention in mentions.finditer(value)
                                         if offset + mention.start() not in explicit_argument_names
                                         and (not formatted_only or capture_carries(
                                             mention[0], offset + mention.start(), formatted_only=True))]
                    carried_positions.extend(
                        at - offset for name, at in captures
                        if offset <= at < offset + len(value) and capture_carries(name, at))
                    return any(not any(low <= at < high for low, high in reads)
                               for at in carried_positions)

                def elements(group, offset):
                    """The top-level comma-separated parts of a parenthesized `group` with their offsets.
                    Commas inside `::<...>` type arguments do not split."""
                    stripped = group.strip()
                    start = offset + group.index(stripped) if stripped else offset
                    if (not stripped.startswith('(')
                            or _closing(stripped, 1, '(', ')') != len(stripped)):
                        return None
                    parts, depth, angles, low = [], 0, 0, 1
                    for index, character in enumerate(stripped[1:-1], 1):
                        depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(character, 0)
                        # Patterns and expressions open type arguments with `::<`; a `<` or `>`
                        # outside them is a comparison or a shift.
                        if character == '<' and not depth and (angles or re.search(r'::\s*\Z', stripped[:index])):
                            angles += 1
                        elif character == '>' and not depth and angles and stripped[index - 1] != '-':
                            angles -= 1
                        if character == ',' and not depth and not angles:
                            parts.append((stripped[low:index], start + low))
                            low = index + 1
                    parts.append((stripped[low:-1], start + low))
                    return [(part, at) for part, at in parts if part.strip()]

                def forwards_path(value, offset, formatted_only=False):
                    depth, pending_ifs = 0, 0
                    for token in re.finditer(r'\b(?:if|else)\b|[()\[\]{};]', value):
                        if token[0] == ';' and not depth:
                            value = value[:token.start()]
                            break
                        if token[0] == 'if' and not depth:
                            pending_ifs += 1
                        if token[0] == 'else' and not depth:
                            if re.match(r'\s*if\b', value[token.end():]) and pending_ifs:
                                pending_ifs -= 1
                                continue
                            if not re.match(r'\s*\{', value[token.end():]):
                                return carries_path(value, offset, read_results=True, formatted_only=formatted_only)
                            if pending_ifs:
                                pending_ifs -= 1
                                continue
                            value = value[:token.start()]
                            break
                        depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(token[0], 0)
                    return carries_path(value, offset, read_results=True, formatted_only=formatted_only)

                def bound_carriers(pattern, value, offset, formatted_only=False):
                    depth = 0
                    for index, character in enumerate(pattern):
                        if (character == ':' and not depth and pattern[index - 1:index] != ':'
                                and pattern[index + 1:index + 2] != ':'):
                            pattern = pattern[:index]
                            break
                        depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(character, 0)
                    names = re.compile(r'\b(?!(?:mut|ref)\b)[A-Za-z_]\w*\b')
                    patterns, values = elements(pattern, 0), elements(value, offset)
                    if patterns and values and len(patterns) == len(values) and '..' not in pattern:
                        return {name for (part, _), (element, at) in zip(patterns, values)
                                for name in bound_carriers(part, element, at, formatted_only)}
                    if re.search(r'\w\s*[({]', pattern):
                        return (set(names.findall(pattern))
                                if forwards_path(value, offset, formatted_only) else set())
                    return (set(names.findall(pattern))
                            if carries_path(value, offset, formatted_only=formatted_only) else set())

                expression_keyword = re.compile(r'\b(match|if|loop|unsafe|else|const|async|try)\b')
                token_spans = _token_only_macro_spans(code)
                while True:
                    previous_assignments = set(assignment_carriers)
                    previous_formatted_states = dict(formatted_states)
                    previous_formatted_updates = set(formatted_updates)
                    mentions = re.compile(r'\b(?:' + '|'.join(re.escape(name) for name in tainted) + r')\b')
                    # A tuple pattern matched against a tuple binds each name to its own element.
                    grown = set(tainted)
                    grown_formatted = set(formatted)
                    for binding in re.finditer(r'\blet\s+([^=;]+?)\s*=(?!=)', body):
                        if any(low <= first + binding.start() < high for low, high in token_spans):
                            continue
                        conditional_binding = re.search(r'(?:\b(?:if|while)|&&)\s*\Z', body[:binding.start()])
                        depth, angles, stop, expression_blocks = 0, 0, binding.end(), 0
                        uncertain = False
                        while stop < len(body):
                            character = body[stop]
                            if character == ';' and not depth:
                                uncertain = bool(conditional_binding)
                                break
                            if not depth:
                                if character == '<' and (angles or re.search(r'::\s*\Z', body[:stop])):
                                    angles += 1
                                elif character == '>' and angles and body[stop - 1] != '-':
                                    angles -= 1
                            if conditional_binding and not depth and not angles:
                                if (body.startswith('=>', stop)
                                        or (body.startswith('&&', stop) and re.search(
                                            r'(?:"#*|[\w\')\]}])\s*\Z', body[binding.end():stop]))):
                                    uncertain = bool(expression_blocks)
                                    break
                                keyword = expression_keyword.match(body, stop)
                                if keyword:
                                    if keyword[1] != 'else' or not re.match(r'\s*if\b', body[stop + 4:]):
                                        expression_blocks += 1
                                    stop = keyword.end()
                                    continue
                                if character == '{':
                                    prefix = body[binding.end():stop].rstrip()
                                    if expression_blocks:
                                        expression_blocks -= 1
                                    elif prefix and not prefix.endswith(('!', '&', '|', '=', '>', '+', '-')):
                                        break
                            depth += {'(': 1, '[': 1, '{': 1, ')': -1, ']': -1, '}': -1}.get(character, 0)
                            if depth < 0:
                                uncertain = True
                                break
                            stop += 1
                        if stop == len(body):
                            uncertain = True
                        names = set(re.findall(r'\b(?!(?:mut|ref)\b)[A-Za-z_]\w*\b', binding[1]))
                        formatted_carriers = set()
                        if uncertain:
                            carriers = names
                            grown.update(carriers)
                        else:
                            carriers = bound_carriers(binding[1], body[binding.end():stop], binding.end())
                            grown.update(carriers)
                            formatted_carriers = bound_carriers(
                                binding[1], body[binding.end():stop], binding.end(), formatted_only=True)
                            grown_formatted.update(formatted_carriers)
                        formatted_states[binding.start()] = formatted_carriers
                        binding_states[binding.start()] = (
                            stop, _block_scopes(body, binding.start()), names, carriers)
                    assignment_carriers.update(offset for target, value, offset in assignments
                                               if target in locals_ and carries_path(value, offset))
                    grown |= {target for target, value, offset in assignments
                              if offset in assignment_carriers}
                    assigned_formats = {(target, offset) for target, value, offset in assignments
                                        if target in locals_ and carries_path(value, offset, formatted_only=True)}
                    grown_formatted.update(target for target, _ in assigned_formats)
                    formatted_updates.update(assigned_formats)
                    # A collection the helper declares itself takes the path with it.
                    grown |= {stored['receiver'] for stored in stores
                              if stored['receiver'] in locals_
                              and carries_path(stored['arguments'], stored.start('arguments'))}
                    stored_formats = {(stored['receiver'], stored.start('arguments')) for stored in stores
                                      if stored['receiver'] in locals_ and carries_path(
                                          stored['arguments'], stored.start('arguments'), formatted_only=True)}
                    grown_formatted.update(target for target, _ in stored_formats)
                    formatted_updates.update(stored_formats)
                    written_formats = {(sink, high) for sink, low, high in writers
                                       if carries_path(body[low:high], low)}
                    written = {sink for sink, _ in written_formats}
                    grown |= written
                    grown_formatted |= written
                    formatted_updates.update(written_formats)
                    if (grown == tainted and grown_formatted == formatted
                            and assignment_carriers == previous_assignments
                            and formatted_states == previous_formatted_states
                            and formatted_updates == previous_formatted_updates):
                        break
                    tainted = grown
                    formatted = grown_formatted
                if (any(target not in locals_ and carries_path(value, offset)
                        for target, value, offset in assignments)
                        or any(stored['receiver'] not in locals_
                               and carries_path(stored['arguments'], stored.start('arguments'))
                               for stored in stores)):
                    return None
                # A method on the path other than a known one may read from anywhere it derives.
                if any(method[2] not in HELPER_PATH_METHODS
                       and (method[1] != parameter[1] or not re.search(
                           r'\blet\s[^=;]*\b' + re.escape(parameter[1]) + r'\b', body[:method.start()]))
                       for method in re.finditer(r'(?<![\w.])(' + '|'.join(re.escape(name) for name in tainted) + r')'
                                                 + r'\s*\.\s*(\w+)\s*(?:::\s*<[^;{}()]*?>\s*)?\(', body)):
                    return None
                # Conversions that return the path itself pass it on to the next method in the chain.
                for mention in re.finditer(r'(?<![\w.])(?:' + '|'.join(re.escape(name) for name in tainted)
                                           + r')\b', body):
                    # A `let` of the parameter before the mention binds another value.
                    if mention[0] == parameter[1] and re.search(
                            r'\blet\s[^=;]*\b' + re.escape(parameter[1]) + r'\b', body[:mention.start()]):
                        continue
                    if not standard_path_parameter and any(
                            method in ('as_path', 'as_ref', 'to_path_buf', 'clone', 'to_owned', 'as_os_str',
                                       'into_os_string', 'into_boxed_path')
                            for method, _, _ in _method_chain(body, mention.end())):
                        return None
                    if not owned_pathbuf_parameter and any(
                            method in ('into_os_string', 'into_boxed_path')
                            for method, _, _ in _method_chain(body, mention.end())):
                        return None
                    chain = _method_chain(body, mention.end())
                    if chain:
                        for method, low, high in chain[1:]:
                            if method == 'join' and STRING_LITERAL.fullmatch(body[low:high].strip().rstrip(',').rstrip()):
                                continue
                            if (method in PATH_QUERIES
                                    and not any(start < mention.start() < stop
                                                for start, (stop, _, _, _) in binding_states.items())
                                    and not any(offset <= mention.start() < offset + len(value)
                                                for _, value, offset in assignments)
                                    and not any(not macro and low <= mention.start() < high
                                                for _, macro, low, high in call_arguments(body))):
                                continue
                            if method not in TEXT_KEEPING_CALLS | {'into_boxed_path'}:
                                return None
                # A path forwarded to another local helper is not followed.
                if any(not macro and inner.strip() != helper and inner.split('::')[-1].strip() in local_functions
                       and (inner.strip() in tainted or carries_path(body[low:high], low)
                            or ((receiver := re.search(r'([^;{}]*)\.\s*\Z', body[:site.start()]))
                                and carries_path(receiver[1], receiver.start(1))))
                       for inner, macro, low, high, site in call_arguments(body, with_call=True)):
                    return None
                # So is a path passed to a function whose body is not in this file.
                for inner, macro, low, high in call_arguments(body):
                    inner_name = re.sub(r'\s+', '', inner)
                    if (macro or inner_name.split('::')[-1] == helper
                            or re.search(r'\.\s*(?:\w+\s*::\s*)*\Z', body[:body.rfind(inner, 0, low)])
                            or not carries_path(body[low:high], low)):
                        continue
                    if inner_name in ('Some', 'Ok', 'Err', 'drop', 'Box::new', 'Path::new', 'PathBuf::from'):
                        continue
                    if ((inner_name == '::std::mem::drop' and not _absolute_crate_shadowed(code, 'std'))
                            or (inner_name == 'std::mem::drop'
                                and not _shadowed(code, 'std', 'std', first + low))):
                        continue
                    argument = body[low:high]
                    if carries_path(argument, low, formatted_only=True):
                        return None
                    child_literals = list(STRING_LITERAL.finditer(argument))
                    if any((segment := path_literal(text[first + low + child.start():first + low + child.end()].lstrip('bc'))) is None
                           or '\\' in segment or segment.startswith('/') or ':' in segment
                           or '..' in segment.split('/') for child in child_literals):
                        return None
                    argument = STRING_LITERAL.sub('@CHILD@', argument)
                    if child_literals and (re.search(
                            r'\blet\s+[^=;]*\b' + re.escape(parameter[1]) + r'\b', body)
                            or any(target == parameter[1] for target, _, _ in assignments)):
                        return None
                    if not re.fullmatch(
                            r'\s*&?\s*(?:' + '|'.join(re.escape(name) for name in
                                                     ({parameter[1]} if child_literals else tainted))
                            + r')(?:\s*\.\s*(?:(?:as_path|as_ref|to_path_buf|clone|to_owned|as_os_str'
                            r'|into_os_string|into_boxed_path)\s*\(\s*\)'
                            r'|join\s*\(\s*@CHILD@\s*,?\s*\)))*\s*', argument):
                        return None
                    opening = re.search(r'(?:\w+\s*::\s*)*\w+(?:\s*::\s*<[^;{}()]*?>)?\s*\(\s*\Z', body[:low])
                    if (opening is not None and inner_name not in helper_bindings
                            and any(bound == inner_name
                                    and reader_visible(scope, first + low)
                                    and (not conditional or not any(
                                        reader_visible(glob, first + low) for glob in glob_imports))
                                    and not _shadowed(code, inner_name, standard, first + low)
                                    for bound, standard, scope, conditional in standard_readers)
                            and not _local_function_binds(code, inner_name, first + low)):
                        continue
                    if inner_name == '::std::fs::' + inner_name.split('::')[-1] and (
                            FILESYSTEM_READ_CALL.search(inner) and not inner_name.endswith('::canonicalize')
                            and not _absolute_crate_shadowed(code, 'std')):
                        continue
                    if file_reader(inner_name, first + low):
                        continue
                    if (FILESYSTEM_READ_CALL.search(inner) and inner_name.split('::')[-1] != 'canonicalize'
                            and inner_name in ('std::fs::' + inner_name.split('::')[-1],
                                               'fs::' + inner_name.split('::')[-1], inner_name.split('::')[-1])):
                        bound, standard = (('std', 'std') if inner_name.startswith('std::')
                                           else ('fs', 'std::fs') if inner_name.startswith('fs::')
                                           else (inner_name, 'std::fs::' + inner_name))
                        if (inner_name not in helper_bindings
                                and not _shadowed(code, bound, standard, first + low)):
                            continue
                    return None
                # A recursive collector: it lists the parameter's directory, binds each entry's path
                # once, and uses that path only to test it as a directory, to recurse into this
                # helper or to push it onto a `Vec` parameter. Its reads stay inside the directory.
                files = [collection[1] for item in parameters[1:]
                         if (collection := re.fullmatch(
                             r'\s*(?:mut\s+)?(\w+)\s*:\s*&\s*mut\s+Vec\s*<\s*PathBuf\s*>\s*', item))]
                children = list(re.finditer(r'\blet\s+(\w+)\s*=\s*\w+(?:\s*\.\s*unwrap\s*\(\s*\))?'
                                            r'\s*\.\s*path\s*\(\s*\)\s*;', body))
                descending = (
                    argument_index == 0 and len(parameters) == 2 and len(files) == 1
                    and len(children) == 1 and len(re.findall(r'\.\s*path\s*\(', body)) == 1
                    and re.search(r'\bread_dir\s*\(\s*' + re.escape(parameter[1]) + r'\s*\)', body)
                    and children[0][1] != files[0])
                if descending:
                    child = children[0][1]
                    for use in re.finditer(r'\b' + re.escape(child) + r'\b', body[children[0].end():]):
                        at = children[0].end() + use.start()
                        before, after_use = body[:at], body[at + len(child):]
                        if (re.match(r'\s*\.\s*is_dir\s*\(\s*\)', after_use)
                                or (re.search(r'\b' + re.escape(helper) + r'\s*\(\s*&\s*\Z', before)
                                    and re.match(r'\s*,\s*' + re.escape(files[0]) + r'\s*\)\s*;', after_use))
                                or (re.search(r'\b' + re.escape(files[0]) + r'\s*\.\s*push\s*\(\s*\Z', before)
                                    and re.match(r'\s*\)\s*;', after_use))):
                            continue
                        return None
                    # The parameter itself is only listed, before the entry path binding (which may
                    # shadow it); a separate parameter is not used after the binding either.
                    if (len(re.findall(r'\b' + re.escape(parameter[1]) + r'\b', body[:children[0].start()])) != 1
                            or (child != parameter[1] and re.search(r'\b' + re.escape(parameter[1]) + r'\b',
                                                                    body[children[0].end():]))):
                        return None
                else:
                    # Directory entries may become paths outside the joined directory.
                    if re.search(r'\.\s*path\s*\(', body):
                        return None
                    for directory_call in CALL_ARGUMENTS.finditer(body):
                        target = re.sub(r'\s+', '', directory_call['call'])
                        # A `read_dir` under any name that a `use` gives it.
                        if not _is_read_dir_call(code, target, first + directory_call.start()):
                            continue
                        directory_end = _closing(body, directory_call.end(), '(', ')')
                        if (('::' in target and target not in {'fs::read_dir', 'std::fs::read_dir', '::std::fs::read_dir'})
                                or (target.startswith('::std::') and _absolute_crate_shadowed(code, 'std'))
                                or directory_call['open'] != '(' or directory_call['macro']
                                or directory_end is None
                                or not re.search(r'(?:\A|[;{}])\s*\Z', body[:directory_call.start()])
                                or not re.match(r'\s*(?:\.\s*(?:unwrap|ok|is_ok|count)\s*\(\s*\)\s*)*(?:;|\Z)',
                                                body[directory_end:])):
                            return None
                for joined in re.finditer(r'\bjoin\s*\(\s*', body):
                    item = STRING_LITERAL.match(code, first + joined.end())
                    segment = path_literal(text[item.start():item.end()]) if item else None
                    # The literal is the whole argument.
                    if (segment is None or '..' in segment.replace('\\', '/').split('/')
                            or segment.startswith(('/', '\\')) or re.match(r'^[A-Za-z]:', segment)
                            or not re.match(r'\s*,?\s*\)', code[item.end():])):
                        return None
                # A push on the path parameter must have a literal argument.
                collections = {collection[1] for item in parameters
                               if (collection := re.fullmatch(
                                   r'\s*(?:mut\s+)?(\w+)\s*:\s*(?:&\s*mut\s+)?Vec\s*<[^>]+>\s*', item))}
                for pushed in re.finditer(r'\b(?P<receiver>\w+)\s*\.\s*push\s*\(\s*', body):
                    if pushed['receiver'] != parameter[1]:
                        # The caller can take the path back out of its vector and change it.
                        pushed_end = _closing(body, pushed.end(), '(', ')')
                        # A recursive collector pushes only the entry paths checked above.
                        if (pushed['receiver'] in collections and pushed_end is not None
                                and (descending or not carries_path(body[pushed.end():pushed_end - 1], pushed.end()))):
                            continue
                        return None
                    item = STRING_LITERAL.match(code, first + pushed.end())
                    segment = path_literal(text[item.start():item.end()]) if item else None
                    if (segment is None or '..' in segment.replace('\\', '/').split('/')
                            or segment.startswith(('/', '\\')) or re.match(r'^[A-Za-z]:', segment)
                            or not re.match(r'\s*,?\s*\)', code[item.end():])):
                        return None
        elif _is_read_dir_call(code, qualified, position):
            call_start = call_sites[receiver_start, receiver_end].start()
            directory_end = _closing(code, receiver_start, '(', ')')
            if (directory_end is None or call_start is None
                    or not re.search(r'(?:\A|[;{}])\s*\Z', code[:call_start])
                    or not re.match(r'\s*(?:\.\s*(?:unwrap|ok|is_ok|count)\s*\(\s*\)\s*)*;',
                                    code[directory_end:])):
                return None
        if literal is not None:
            segment = path_literal(text[literal.start():literal.end()].lstrip('bc'))
            if segment is None or '\\' in segment:
                return None
            segments.append(segment)
            continue
        loop = re.search(r'\bfor\s+' + re.escape(variable[0]) + r'\s+in\s+&?\s*\[(?P<items>[^\]]*)\]\s*\{[^{}]*\Z',
                         code[after:position])
        between = code[after + loop.end('items'):position] if loop else ''
        word = r'\b' + re.escape(variable[0]) + r'\b'
        if (loop is None
                or any(re.search(word, pattern[1]) for pattern in
                       re.finditer(r'\blet\s+([^=;]+)(?:=|;)', between))
                or any(re.search(word, pattern[1]) for pattern in re.finditer(r'\|([^|]*)\|', between))
                or any(re.search(word, pattern[1]) for pattern in
                       re.finditer(r'(?:\{|,)\s*([^{};]+)=>', between))):
            return None
        items_start = after + loop.start('items')
        items = code[items_start:after + loop.end('items')]
        literals = list(STRING_LITERAL.finditer(code, items_start, after + loop.end('items')))
        if not literals or STRING_LITERAL.sub('', items).replace(',', '').strip():
            return None
        for item in literals:
            segment = path_literal(text[item.start():item.end()].lstrip('bc'))
            if segment is None or '\\' in segment:
                return None
            segments.append(segment)
    return segments or None


def path_literal(token):
    """Decode a Rust path literal, or return None for an unsupported escape."""
    literal = token[token.index('"') + 1:token.rindex('"')]
    if token.startswith('r') or '\\' not in literal:
        return literal

    def unescape(match):
        escape = match[0][1:]
        simple = {'\\': '\\', '"': '"', "'": "'", 'n': '\n', 'r': '\r', 't': '\t', '0': '\0'}
        if escape in simple:
            return simple[escape]
        if escape.startswith(('\n', '\r\n')):
            return ''
        if escape.startswith('x') and len(escape) == 3 and escape[1] in '01234567':
            return chr(int(escape[1:], 16))
        if escape.startswith('u{'):
            digits = escape[2:-1].replace('_', '')
            value = int(digits, 16)
            if len(digits) <= 6 and value <= 0x10ffff and not 0xd800 <= value <= 0xdfff:
                return chr(value)
        raise ValueError('Unsupported Rust escape')

    try:
        return re.sub(r'\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F][0-9a-fA-F_]*\}|\r?\n[ \t\r\n]*|.|$)',
                      unescape, literal, flags=re.S)
    except ValueError:
        return None


def include_paths(path, text, code=None, sources=False):
    """The repository paths that the include_str!/include_bytes! literals in `text` (the file at
    `path`) name, or with `sources` its literal include! paths, relative to the file and normalized;
    absolute paths and paths that leave the repository are left out."""
    if ('include' if sources else 'include_') not in text:
        return
    if code is None:
        code = blank_literals(text)
    for match in (source_includes(code) if sources else INCLUDE_CALL.finditer(code)):
        token = text[match.start('literal'):match.end('literal')]
        literal = path_literal(token)
        if not literal or literal.startswith('/'):
            continue
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), literal))
        if resolved != '..' and not resolved.startswith('../'):
            yield resolved


def blank_literals(text, comments_only=False):
    """`text` with the contents of its comments and string and character literals replaced by
    spaces (newlines and string delimiters kept), so every offset points at the same source. With
    `comments_only`, literals and doc comments are kept and only the other comments are blanked."""
    out, pos = [], 0
    while (match := LEXEMES.search(text, pos)) is not None:
        out.append(text[pos:match.start()])
        start, end, keep_start, keep_end = match.start(), match.end(), 0, 0
        if match[0] == '/*':
            depth = 1
            while end < len(text) and depth:
                delimiter = BLOCK_COMMENT.search(text, end)
                if delimiter is None:
                    end = len(text)
                    break
                depth += 1 if delimiter[0] == '/*' else -1
                end = delimiter.end()
        elif match[1] is not None:
            close = text.find('"' + match[1], end)
            end = len(text) if close < 0 else close + 1 + len(match[1])
            keep_start, keep_end = len(match[0]), 1 + len(match[1])
        elif match[0].endswith('"') and not match[0].startswith('//'):
            keep_start, keep_end = match[0].index('"') + 1, 1
        token = text[start:end]
        if comments_only and (not token.startswith(('//', '/*')) or is_doc_comment(token)):
            out.append(token)
            pos = end
            continue
        contents = token[keep_start:len(token) - keep_end]
        inner = ('\n'.join(' ' * len(line) for line in contents.split('\n'))
                 if '\n' in contents else ' ' * len(contents))
        out.append(token[:keep_start] + inner + (token[-keep_end:] if keep_end else ''))
        pos = end
    out.append(text[pos:])
    return ''.join(out)


def is_doc_comment(token):
    """Whether the comment `token` is a doc comment: `///`, `//!`, `/**` or `/*!`, but not `////`,
    `/***` or `/**/`."""
    if token.startswith('//'):
        return token.startswith(('///', '//!')) and not token.startswith('////')
    return token.startswith(('/**', '/*!')) and not token.startswith('/***') and token != '/**/'


def module_declarations(code, pattern):
    """The matches of `pattern` in `code` that start a word (the patterns have no `\\b`)."""
    for match in pattern.finditer(code):
        before = code[match.start() - 1:match.start()]
        if not before or not (before.isalnum() or before == '_'):
            yield match


def _choice_key(value, tagged=False):
    """A module path choice, normalized so that equivalent directories compare equal. An explicit
    directory equals a name with the same text unless `tagged` (see _resolved_targets)."""
    if isinstance(value, str):
        return posixpath.normpath(value)
    if isinstance(value, tuple) and value[0] == 'path' and not tagged:
        return posixpath.normpath(value[1])
    if isinstance(value, tuple):
        return value[0], posixpath.normpath(value[1])
    return value


def _module_choices(levels, index=0, active=None, inactive=(), choice=()):
    if index == len(levels):
        yield choice
        return
    if active is None:
        active = {}
    default, options = levels[index]
    for offset, (keys, value) in enumerate([*options, ((), default)]):
        if value is False:
            continue
        assigned = active.copy()
        if any(assigned.get(key) is False for key in keys):
            continue
        assigned.update((key, True) for key in keys)
        excluded = inactive + tuple(earlier for earlier, _ in options[:offset])
        if any(all(assigned.get(key) is True for key in earlier) for earlier in excluded):
            continue
        for earlier in excluded:
            if len(earlier) == 1:
                assigned[earlier[0]] = False
        yield from _module_choices(levels, index + 1, assigned, excluded, choice + (value,))


def module_paths(path, text, crate_roots=None, sources=None, path_module=False, code=None,
                 ordinary_modules=None, edges=None):
    """The repository paths of the files that the `#[path = "..."]` attributes in `text` (the file
    at `path`) compile in, normalized; paths that leave the repository are left out. A path is
    relative to the file's directory, and inside inline modules to the directories those modules
    name (their own `#[path]`, else their names), after the file's name unless the file is a crate
    root or mod.rs, as rustc resolves it. With sources, ordinary modules name existing files too;
    files loaded through #[path] own their directory. Without target metadata, filenames identify
    crate roots. `edges` collects (path, whether an ordinary module declaration named it) for each
    path yielded."""
    if (sources is None and 'path' not in text) or not MODULE_CANDIDATE.search(text):
        return
    if code is None:
        code = blank_literals(text)
    directories, files, attributed, unconditional = {}, [], set(), {}
    for match in PATH_ATTRIBUTE.finditer(code):
        close = re.compile(r'\s*\]').match(code, match.end())
        module = _attributed_module(code, close.end()) if close else None
        if module is None or module.start('kind') in unconditional:
            continue
        unconditional[module.start('kind')] = match.start()
        token = text[match.start('literal'):match.end('literal')]
        literal = path_literal(token)
        if module['kind'] == '{':
            # An explicit directory is tagged so that _resolved_targets can tell it from a name.
            directories[module.start('kind')] = ('path', literal) if literal is not None else False
        else:
            if literal is not None:
                files.append((module.start('kind'), 'file', literal))
            attributed.add(module.end())
    alternatives = {}
    outline_alternatives = {}
    if 'cfg_attr' in text:
        predicate_keys = {}
        for attribute, start, end, kind, position in cfg_attr_paths(code, text, predicate_keys):
            literal = path_literal(text[start:end])
            # rustc uses a module's first path attribute, so an earlier #[path] shadows this one.
            if literal is None or unconditional.get(position, attribute) < attribute:
                continue
            # `any()` is never true, so its path never applies. `all()` is always true, so it adds
            # no choice: a path under `all()` alone always replaces the default.
            if 'any()' in predicate_keys[start]:
                continue
            keys = tuple(key for key in predicate_keys[start] if key != 'all()')
            if kind == '{':
                alternatives.setdefault(position, []).append((keys, ('path', literal)))
            else:
                outline_alternatives.setdefault(position, []).append((keys, ('file', literal)))
    if sources is not None:
        files.extend((m.end() - 1, 'module', m[1]) for m in module_declarations(code, OUTLINE_MODULE)
                     if m.end() not in attributed)
    defaults = {position for position, _, _ in files}
    files.extend((position, 'conditional', '') for position in outline_alternatives if position not in defaults)
    if not files:
        return
    names = {match.end() - 1: match[1] for match in module_declarations(code, INLINE_MODULE)}
    events = sorted([(m.start(), m[0], '') for m in re.finditer(r'[{}]', code)] + files)
    stack = []
    for position, kind, value in events:
        if kind == '{':
            default = directories.get(position, names.get(position))
            stack.append((default, alternatives.get(position, ())))
        elif kind == '}':
            if stack:
                stack.pop()
        else:
            directory = posixpath.dirname(path)
            is_root = path_module or (MOD_RS.search(path) if crate_roots is None else
                                      path in crate_roots or posixpath.basename(path) == 'mod.rs')
            default = (kind, value) if kind != 'conditional' else False
            # Blocks that are not modules, and modules whose every choice names one directory, add
            # nothing to choose: keep them as fixed levels outside the walk.
            levels, fixed = [], []
            # Only the outermost inline module of a file that is not a crate root or mod.rs resolves
            # an explicit directory differently from a name.
            outermost = next((index for index, (level_default, _) in enumerate(stack)
                              if level_default is not None), None)
            for index, (level_default, options) in enumerate(
                    stack + [(default, outline_alternatives.get(position, ()))]):
                tagged = index == outermost and not is_root
                values = ({_choice_key(level_default, tagged)}
                          | {_choice_key(value, tagged) for _, value in options})
                if len(values) == 1:
                    fixed.append((len(levels) + len(fixed), level_default))
                else:
                    levels.append((level_default, options))
            if any(value is False for _, value in fixed):
                continue
            seen = set()
            for walked in _module_choices(levels):
                choice = list(walked)
                for index, value in fixed:
                    choice.insert(index, value)
                choice = tuple(choice)
                if choice in seen:
                    continue
                seen.add(choice)
                selected_kind, selected_value = choice[-1]
                yield from _resolved_targets(path, directory, is_root, selected_kind, selected_value,
                                             [d for d in choice[:-1] if d is not None], sources,
                                             ordinary_modules, edges)


def _resolved_targets(path, directory, is_root, kind, value, modules, sources, ordinary_modules, edges):
    """The targets of one module declaration or `#[path]` file in `path`, inside the inline
    modules whose directories are `modules` (see module_paths): a name, or ('path', directory) for
    an explicit `#[path]`. As in rustc, a file that is not a crate root or mod.rs adds its own name
    as a directory first, unless the outermost inline module has an explicit path or the target is a
    `#[path]` file outside inline modules."""
    first = modules[0] if modules else None
    named = isinstance(first, str) if modules else kind == 'module'
    if named and not is_root:
        directory = posixpath.join(directory, posixpath.splitext(posixpath.basename(path))[0])
    parts = [module[1] if isinstance(module, tuple) else module for module in modules]
    resolved = posixpath.normpath(posixpath.join(directory, *parts, value))
    if resolved == '..' or resolved.startswith('../'):
        return
    if kind == 'module':
        for target in (resolved + '.rs', posixpath.join(resolved, 'mod.rs')):
            if target in sources:
                if ordinary_modules is not None:
                    ordinary_modules.add(target)
                if edges is not None:
                    edges.append((target, True))
                yield target
    else:
        if edges is not None:
            edges.append((resolved, False))
        yield resolved


class Workspace:
    """The members of the Cargo workspace at `root`, their directories, dependency edges and
    declared reads (`[package.metadata.craft] reads`: repository paths of other members' files that
    the member's build or tests read; `reads-every-member = true`: the member reads the files of
    every member, as a source audit that walks the tree does)."""

    def __init__(self, root, metadata):
        root = Path(root).resolve()
        members = set(metadata['workspace_members'])
        packages = [p for p in metadata['packages'] if p['id'] in members]
        self.dirs = {}
        self.reads = {}
        self.reads_every_member = set()
        self.crate_roots = set()
        # {crate root: the members whose targets declare it}. A `[lib] path` root can sit outside the
        # declaring member's directory.
        self.root_members = {}
        self.legacy_roots = set()
        # Build script, test and bench roots: Cargo runs these from their member's directory.
        self.run_roots = set()
        for p in packages:
            directory = Path(p['manifest_path']).resolve().parent
            relative = directory.relative_to(root).as_posix()
            self.dirs[p['name']] = '' if relative == '.' else relative
            if 'targets' in p:
                for target in p['targets']:
                    source = Path(target['src_path']).resolve()
                    if source.is_relative_to(root):
                        relative_root = source.relative_to(root).as_posix()
                        self.crate_roots.add(relative_root)
                        self.root_members.setdefault(relative_root, set()).add(p['name'])
                        if {'custom-build', 'test', 'bench'} & set(target.get('kind', ())):
                            self.run_roots.add(relative_root)
            else:
                self.legacy_roots.add(p['name'])
            craft = (p.get('metadata') or {}).get('craft') or {}
            reads = craft.get('reads', [])
            if not isinstance(reads, list) or not all(isinstance(r, str) for r in reads):
                raise SystemExit(f'{self.manifest(p["name"])}: [package.metadata.craft] reads must be a list of paths')
            self.reads[p['name']] = [r.strip('/') for r in reads]
            every = craft.get('reads-every-member', False)
            if not isinstance(every, bool):
                raise SystemExit(f'{self.manifest(p["name"])}: [package.metadata.craft] reads-every-member must be true or false')
            if every:
                self.reads_every_member.add(p['name'])
        self.dependents = {name: set() for name in self.dirs}
        for p in packages:
            for dep in p['dependencies']:
                if dep['name'] in self.dirs and dep['name'] != p['name']:
                    self.dependents[dep['name']].add(p['name'])

    def manifest(self, name):
        return posixpath.join(self.dirs.get(name, ''), 'Cargo.toml')

    def owner(self, path):
        """The member whose directory holds `path` (the deepest one), or None."""
        best = None
        for name, directory in self.dirs.items():
            if directory == '' or path.startswith(directory + '/'):
                if best is None or len(directory) > len(self.dirs[best]):
                    best = name
        return best

    def is_root_package(self, name):
        """Whether member `name` is the package in the workspace root."""
        return name is not None and self.dirs.get(name) == ''

    def run_sources(self, graph, nodes=None, codes=None):
        """{(source, member)} for the sources that `member`'s build script, test and bench roots, and
        the `#[cfg(test)]` module declarations in the files it compiles, reach through module
        declarations and include! files: Cargo runs them from that member's directory. `graph`,
        `nodes` and `codes` are compiled_sources'."""
        reached = {(root, member) for root in self.run_roots for member in self.root_members.get(root, ())}
        edges = {}
        for (path, _), targets in graph.items():
            edges.setdefault(path, set()).update(target for target, _ in targets)
        for node, members in (nodes or {}).items():
            code = (codes or {}).get(node[0])
            if code is None or 'test' not in code:
                continue
            for target in test_module_targets(code, {target for target, _ in graph.get(node, ())}):
                reached.update((target, member) for member in members)
        stack = list(reached)
        while stack:
            path, member = stack.pop()
            for target in edges.get(path, ()):
                if (target, member) not in reached:
                    reached.add((target, member))
                    stack.append((target, member))
        return reached

    def runs_from_member(self, path, text, reader, run_sources=()):
        """Whether `path` is build script or test code, which Cargo runs from the directory of
        `reader`, the member that compiles it. `run_sources` is run_sources'."""
        if (path, reader) in run_sources or (reader in self.legacy_roots and posixpath.basename(path) == 'build.rs'):
            return True
        directory = self.dirs[reader]
        relative = path[len(directory) + 1:] if directory and path.startswith(directory + '/') else path
        return relative.startswith(('tests/', 'benches/')) or TEST_ATTRIBUTE.search(text) is not None

    def platform_crates(self, files, compiled=None):
        """Members whose Cargo.toml has a platform cfg, and members that compile a tracked Rust
        source with one: their own .rs files, their crate roots whatever the extension, and the
        files their module declarations name, wherever those are (see compiled_sources)."""
        found = set()
        for path in files:
            if PurePosixPath(path).name != 'Cargo.toml':
                continue
            owner = self.owner(path)
            if owner is None or owner in found:
                continue
            try:
                text = Path(path).read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            if has_platform_cfg(text, manifest=True):
                found.add(owner)
        if compiled is None:
            compiled = self.compiled_sources(files)
        for path, text in compiled['sources'].items():
            members = compiled['compilers'][path]
            if not members <= found and has_platform_cfg(text):
                found |= members
        return found

    def declares(self, name, path):
        """Whether member `name` declares a read of `path`, a path in another member."""
        return name in self.reads_every_member or any(covers(d, path) for d in self.reads[name])

    def module_targets(self, sources, codes=None, path_targets=None):
        """The tracked module targets of each source, including shared module contexts."""
        if codes is None:
            codes = {path: blank_literals(text) for path, text in sources.items()
                     if MODULE_CANDIDATE.search(text)}
        if path_targets is None:
            path_targets = {}
        for path, text in sources.items():
            path_targets[path] = set(self.module_paths(path, text, code=codes.get(path)))
            path_targets[path].update(include_paths(path, text, codes.get(path), sources=True))
        path_modules = set()
        reached = {target for targets in path_targets.values() for target in targets}
        while reached - path_modules:
            pending = (reached - path_modules) & sources.keys()
            path_modules |= reached
            reached = set()
            for path in pending:
                resolved = set(self.module_paths(path, sources[path], path_module=True,
                                                 code=codes.get(path)))
                resolved.update(include_paths(path, sources[path], codes.get(path), sources=True))
                path_targets[path].update(resolved)
                reached.update(resolved)
        # A shared file can compile in both contexts. Keep only tracked targets.
        targets = {}
        ordinary_modules = set()
        for path, text in sources.items():
            resolved = [t for t in self.module_paths(path, text, sources, path in path_modules,
                                                    code=codes.get(path),
                                                    ordinary_modules=ordinary_modules) if t in sources]
            resolved.extend(t for t in path_targets[path] if t in sources and t not in resolved)
            targets[path] = resolved
        pending = ordinary_modules & path_modules
        visited = set()
        while pending:
            path = pending.pop()
            visited.add(path)
            resolved = self.module_paths(path, sources[path], sources, code=codes.get(path),
                                         ordinary_modules=ordinary_modules)
            targets[path].extend(t for t in resolved if t in sources and t not in targets[path])
            pending |= ordinary_modules & path_modules - visited
        return targets

    def own_directory(self, path):
        """Whether `path` resolves its module declarations from its own directory when it compiles
        as an ordinary module or crate root: crate roots and mod.rs (see module_paths)."""
        if self.legacy_roots and self.owner(path) in self.legacy_roots:
            return MOD_RS.search(path) is not None
        return path in self.crate_roots or posixpath.basename(path) == 'mod.rs'

    def module_graph(self, sources, codes=None, missing=None, retained=None):
        """{(file, own directory): [(target, own directory)]} for the Rust sources in `sources`: the
        tracked files that each file's module declarations and literal include! calls name, in each
        context the file compiles in. A file compiled through `#[path]` or include! resolves its
        declarations from its own directory; an ordinary module does so only when it is a crate root
        or mod.rs, and otherwise from a directory named after it. `retained` collects the files that
        crate roots and .rs files reach, and `missing` the `#[path]` and include! targets that are
        not in `sources` that those files name."""
        if codes is None:
            codes = {}
        graph, reached = {}, set()
        # Crate roots first, then .rs files, then other files. Every file after the crate roots
        # starts in its ordinary context only when nothing reached so far names it, so a file loaded
        # only through `#[path]` or include! is not also followed as an ordinary module.
        roots = {path for path in sources if path in self.crate_roots
                 or (self.own_directory(path) and posixpath.basename(path) != 'mod.rs')}
        others = set(sources) - roots
        rust = sorted(path for path in others if path.endswith('.rs'))
        stack = []
        for index, start in enumerate(sorted(roots) + rust + sorted(others - set(rust)) + [None]):
            if index == len(roots) + len(rust):
                # The remaining files are reached only from files that nothing compiles.
                if retained is not None:
                    retained.update(reached)
                missing = None
            if start is None:
                break
            if start not in roots and start in reached:
                continue
            stack.append((start, self.own_directory(start)))
            while stack:
                node = stack.pop()
                if node in graph:
                    continue
                reached.add(node[0])
                graph[node] = self.module_edges(node, sources, codes, missing)
                stack.extend(graph[node])
        return graph

    def module_edges(self, node, sources, codes, missing):
        """The (target, own directory) nodes that `node`'s file names in its context (see
        module_graph)."""
        path, own = node
        text, code = sources[path], codes.get(path)
        named, edges = [], []
        # No crate roots: `own` alone says whether this context resolves from the file's directory.
        for _ in module_paths(path, text, set(), sources, own, code, edges=named):
            pass
        named.extend((target, False) for target in include_paths(path, text, code, sources=True))
        for target, ordinary in named:
            if target not in sources:
                if missing is not None:
                    missing.add(target)
                continue
            # An ordinary module is never a crate root, even when a target names the file.
            child = (target, posixpath.basename(target) == 'mod.rs' if ordinary else True)
            if child not in edges:
                edges.append(child)
        return edges

    def node_compilers(self, sources, graph=None):
        """{(file, own directory): the members that compile the file in that context}: the member
        that holds the file and the members whose targets name it as a crate root, in its ordinary
        context (or, for a file loaded only through `#[path]` or include!, in that context), and
        every member that compiles a file whose declarations name it, in the context they name it
        in."""
        if graph is None:
            graph = self.module_graph(sources)
        members = {node: set() for node in graph}
        contexts = {}
        for node in graph:
            contexts.setdefault(node[0], []).append(node)
        for path in sources:
            natural = (path, self.own_directory(path))
            holders = ({self.owner(path)} - {None}) | self.root_members.get(path, set())
            for node in [natural] if natural in members else contexts.get(path, []):
                members[node] |= holders
        stack = list(graph)
        while stack:
            node = stack.pop()
            for child in graph[node]:
                if not members[node] <= members[child]:
                    members[child] |= members[node]
                    stack.append(child)
        return members

    def compilers(self, sources, graph=None):
        """{file: the members that compile it} for the Rust sources in `sources` ({file: text}), in
        any context (see node_compilers)."""
        compiled = {path: set() for path in sources}
        for (path, _), members in self.node_compilers(sources, graph).items():
            compiled[path] |= members
        return compiled

    def module_paths(self, path, text, sources=None, path_module=False, code=None,
                     ordinary_modules=None, edges=None):
        roots = (None if self.legacy_roots and self.owner(path) in self.legacy_roots
                 else self.crate_roots)
        return module_paths(path, text, roots, sources, path_module, code, ordinary_modules, edges)

    def compiled_sources(self, files):
        """The tracked Rust sources in `files` and how they compile, as a dict: `sources` ({file:
        text}: every .rs file, every crate root and every file a module declaration names, followed
        to any depth, in every context), `codes` (blanked sources), `graph` (see module_graph),
        `nodes` (see node_compilers) and `compilers` ({file: the members that compile it})."""
        files = set(files)
        sources = {}
        for path in files:
            if path.endswith('.rs') or path in self.crate_roots:
                try:
                    sources[path] = Path(path).read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
        codes = {path: blank_literals(text) for path, text in sources.items()
                 if 'include' in text or may_climb(text) or MODULE_CANDIDATE.search(text)}
        attempted, dropped, reloaded = set(sources), set(), set()
        while True:
            missing, retained = set(), set()
            graph = self.module_graph(sources, codes, missing, retained)
            # A dropped file is loaded once more when a retained context names it.
            pending = (missing & files - attempted) | (missing & dropped - reloaded)
            reloaded |= pending & dropped
            if not pending:
                # A file without the .rs extension that only an earlier round's provisional context
                # named compiles nowhere: drop it, with the files only it reached, and look again.
                stray = {path for path in sources
                         if not path.endswith('.rs') and path not in self.crate_roots and path not in retained}
                if not stray:
                    break
                for path in stray:
                    del sources[path]
                    codes.pop(path, None)
                dropped |= stray
                continue
            attempted.update(pending)
            dropped -= pending
            for path in pending:
                try:
                    text = Path(path).read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
                sources[path] = text
                codes[path] = blank_literals(text)
        nodes =self.node_compilers(sources, graph)
        compilers = {path: set() for path in sources}
        for (path, _), members in nodes.items():
            compilers[path] |= members
        return {'sources': sources, 'codes': codes, 'graph': graph, 'nodes': nodes, 'compilers': compilers}

    def undeclared_reads(self, files, compiled=None, docs=()):
        """(file, path, member) for each path into another member's directory that a tracked Rust
        source names and the `reads` of a member that compiles the file does not cover (an
        include_str!/include_bytes! or `#[path]` path, a `../` literal in a file that uses
        CARGO_MANIFEST_DIR, or a `../` literal naming a tracked file in a build script or test code),
        and for each such path to tracked documentation (DOCUMENTATION or `docs`) outside every
        member but the root package, plus (manifest, path, member) for each declared read that
        matches no tracked file."""
        files = set(files)
        problems = []
        for name, reads in self.reads.items():
            for declared in reads:
                parts = declared.split('/')
                # `.` alone declares a read of the repository root.
                if (not declared or '..' in parts or ('.' in parts and declared != '.')
                        or not any(covers(declared, f) for f in files)):
                    problems.append((self.manifest(name), declared, name))
        if compiled is None:
            compiled = self.compiled_sources(files)
        sources, codes, graph = compiled['sources'], compiled['codes'], compiled['graph']
        # A member reads the files that a source names in the context the member compiles it in.
        reads = {}
        for node, readers in compiled['nodes'].items():
            path = node[0]
            targets = {target for target, _ in graph[node]}
            for reader in readers:
                reads.setdefault((path, reader), set()).update(targets)
        owners = {}
        run_sources = self.run_sources(graph, compiled['nodes'], codes)
        for (path, reader) in sorted(reads):
            text = sources[path]
            code = codes.get(path)
            found = reads[(path, reader)] | set(include_paths(path, text, code))
            # Target metadata names the crate roots; a member without it falls back to file names.
            crate_root = path in self.crate_roots or (reader in self.legacy_roots and _is_crate_root(path))
            found.update(relative_paths(path, text, self.dirs[reader], code, crate_root=crate_root))
            if self.runs_from_member(path, code if code is not None else text, reader, run_sources):
                # Literals in build scripts and tests count only when they name tracked files:
                # many are data that the tests feed to parsers.
                found.update(read for read in relative_paths(path, text, self.dirs[reader], code, cwd_relative=True,
                                                             crate_root=crate_root)
                             if any(covers(read, f) for f in files))
            for read in sorted(found):
                if read not in owners:
                    owners[read] = self.owner(read + '/')
                owner = owners[read]
                if owner is None or self.is_root_package(owner):
                    # A read outside every other member: it has to be declared when it covers
                    # another member's files, or documentation (only documentation narrows the
                    # selection there). A change to the root package's documentation runs the root
                    # package's tests. Test selection adds only explicit readers for documentation,
                    # so reads-every-member does not cover it.
                    kinds = self._covers_selected(read, reader, files, docs)
                    explicit = any(covers(d, read) for d in self.reads[reader])
                    if ('documentation' in kinds and not explicit) or ('member' in kinds and not self.declares(reader, read)):
                        problems.append((path, read, reader))
                elif owner != reader and not self.declares(reader, read):
                    problems.append((path, read, reader))
        return problems

    def _covers_selected(self, read, reader, files, docs):
        """What `read`, a path outside every member but the root package, covers: `member` when it
        covers a tracked file of a member other than `reader` and the root package, and
        `documentation` when it covers tracked documentation that `reader` does not own."""
        kinds = set()
        for f in files:
            if not covers(read, f):
                continue
            holder = self.owner(f)
            if holder is not None and holder != reader and not self.is_root_package(holder):
                kinds.add('member')
            elif holder != reader and matches(f, DOCUMENTATION + tuple(docs)):
                kinds.add('documentation')
            if len(kinds) == 2:
                break
        return kinds

    def readers(self, path):
        return {name for name, reads in self.reads.items() if any(covers(d, path) for d in reads)}

    def with_dependents(self, crates):
        seen, stack = set(crates), list(crates)
        while stack:
            for dependent in self.dependents.get(stack.pop(), ()):
                if dependent not in seen:
                    seen.add(dependent)
                    stack.append(dependent)
        return seen


def metadata():
    # The image's stable toolchain: --no-deps reads only the manifests, so no rust-toolchain.toml
    # channel has to be installed for it.
    env = {**os.environ, 'RUSTUP_TOOLCHAIN': os.environ.get('SELECT_TOOLCHAIN', 'stable')}
    out = subprocess.run(['cargo', 'metadata', '--no-deps', '--format-version', '1', '--offline'],
                         check=True, capture_output=True, env=env).stdout
    return json.loads(out)


class Repository:
    """The workspace and tracked files of the checkout, read once and only when a rule needs them."""

    def __init__(self):
        self._workspace = self._tracked = self._compiled = None

    @property
    def workspace(self):
        if self._workspace is None:
            self._workspace = Workspace(Path.cwd(), metadata())
        return self._workspace

    @property
    def tracked(self):
        if self._tracked is None:
            self._tracked = [p for p in git('ls-files', '-z').decode().split('\0') if p]
        return self._tracked

    @property
    def compiled(self):
        if self._compiled is None:
            self._compiled = self.workspace.compiled_sources(self.tracked)
        return self._compiled


def platform_change(changed, paths, crates, docs, repo):
    """(platform, reason) for the changed files of a pull request."""
    for path in changed:
        pattern = matches(path, BUILD_SETUP + tuple(paths))
        if pattern:
            return True, f'{path} matches {pattern}'
    workspace = repo.workspace
    unknown = sorted(set(crates) - set(workspace.dirs))
    if unknown:
        raise SystemExit(f'select-crates names crates that are not workspace members: {", ".join(unknown)}')
    affected = workspace.with_dependents(workspace.platform_crates(repo.tracked, repo.compiled) | set(crates))
    for path in changed:
        owner = workspace.owner(path)
        if owner is None:
            if not matches(path, DOCUMENTATION + tuple(docs)):
                return True, f'{path} is outside every workspace member'
        elif owner in affected:
            return True, f'{path} is in {owner}, which has platform code or depends on a crate that does'
        compilers = sorted(repo.compiled['compilers'].get(path, set()) & affected)
        if compilers:
            return True, f'{path} compiles in {compilers[0]}, which has platform code or depends on a crate that does'
    return False, f'none of the {len(changed)} changed files can change platform behaviour'


def test_selection(changed, paths, docs, workspace, compilers=None):
    """(tests, reason, selected members) for the changed files of a pull request. `compilers` ({file:
    the members that compile it}, from compiled_sources) defaults to the members whose targets name
    each crate root."""
    if compilers is None:
        compilers = workspace.root_members
    seeds, tree_readers = set(), set()
    for path in changed:
        pattern = matches(path, BUILD_SETUP + tuple(paths))
        if pattern:
            return 'all', f'{path} matches {pattern}', None
        owner = workspace.owner(path)
        # The members that compile this file: as a crate root, a module or an include! file.
        compiling = compilers.get(path, set())
        if owner is None or workspace.is_root_package(owner):
            # The read check covers documentation outside every other member, so only
            # documentation narrows the selection here.
            if matches(path, DOCUMENTATION + tuple(docs)):
                # The root package's own tests can read its documentation by a path the read
                # check does not see, so they run too.
                seeds |= workspace.readers(path) | compiling
                if owner is not None:
                    seeds.add(owner)
                    tree_readers |= workspace.reads_every_member
                continue
            if owner is not None:
                return 'all', f'{path} is in the root package', None
            return 'all', f'{path} is outside every workspace member', None
        if path == workspace.manifest(owner):
            return 'all', f'{path} is a member manifest, whose features reach every crate of a unified build', None
        seeds.add(owner)
        seeds |= workspace.readers(path) | compiling
        # A member that reads every member's files at run time: its own tests read the change, and
        # its code does not change, so the members that depend on it are not selected for it.
        tree_readers |= workspace.reads_every_member
    if not seeds:
        return 'none', f'none of the {len(changed)} changed files is in a workspace member', set()
    selected = workspace.with_dependents(seeds) | tree_readers
    readers = sorted(tree_readers - seeds)
    if selected == set(workspace.dirs):
        reason = f'every member depends on {", ".join(sorted(seeds))}'
        if readers:
            reason += f'; {", ".join(readers)} {"reads" if len(readers) == 1 else "read"} every member'
        return 'all', reason, None
    reason = (f'{len(selected)} of {len(workspace.dirs)} members: {", ".join(sorted(seeds))} '
              'and the members that depend on or read them')
    if readers:
        reason += f'; {", ".join(readers)}, which {"reads" if len(readers) == 1 else "read"} every member'
    return 'some', reason, selected


def decide(event, labels, label, paths, crates, docs=(), select_tests=False, base='HEAD^1'):
    """A dict with platform, reason, tests, tests_reason, selected and members for the run in the
    current directory. `selected` is None when every test runs."""
    result = {'tests': 'all', 'tests_reason': 'test selection is off', 'selected': None, 'members': []}
    if event != 'pull_request':
        return {**result, 'platform': True, 'reason': f'event {event}', 'tests_reason': f'event {event}'}
    repo = Repository()
    if select_tests:
        problems = repo.workspace.undeclared_reads(repo.tracked, repo.compiled, docs)
        if problems:
            for where, read, member in problems:
                print(f'::error file={where}::{where}: {read} is not declared in {repo.workspace.manifest(member)} '
                      'under [package.metadata.craft] reads, or a declared read matches no tracked file')
            raise SystemExit(f'{len(problems)} undeclared or stale cross-member reads; a member that reads another '
                             "member's files lists them in its Cargo.toml under [package.metadata.craft] reads")
        result['members'] = sorted(repo.workspace.dirs)
    if label and label in labels:
        return {**result, 'platform': True, 'reason': f'label {label}',
                'tests_reason': f'label {label}' if select_tests else result['tests_reason']}
    try:
        changed = [p for p in git('diff', '-z', '--name-only', '--no-renames', base, 'HEAD').decode().split('\0') if p]
    except subprocess.CalledProcessError:
        return {**result, 'platform': True, 'reason': f'no diff against {base}',
                'tests_reason': f'no diff against {base}' if select_tests else result['tests_reason']}
    platform, reason = platform_change(changed, paths, crates, docs, repo)
    result.update(platform=platform, reason=reason)
    if select_tests:
        tests, tests_reason, selected = test_selection(changed, paths, docs, repo.workspace, repo.compiled['compilers'])
        result.update(tests=tests, tests_reason=tests_reason, selected=selected)
    return result


def test_outputs(result):
    """(filter, skip) for `decide`'s result."""
    if result['tests'] == 'all':
        return 'all()', ''
    selected = result['selected']
    skip = ' '.join(m for m in result['members'] if m not in selected)
    if not selected:
        return 'none()', skip
    return ' | '.join(f'package(={m})' for m in sorted(selected)), skip


REST = '(rest)'
ALWAYS = '(always)'


def shard_selection(lines, result):
    """(the shards that run, numbered from 1; a line per shard that does not run, with the reason) for
    `decide`'s result and `--shard-members`: one line per shard, each naming the members whose tests
    that shard runs, `(rest)` for every member no other line names, or `(always)` for a shard that
    runs on every event (one that runs checks other than tests). A shard runs when it names a
    selected member. The names are checked against the workspace when `decide` read it (pull
    requests), and every member must be in some shard. Members whose tests are split across several
    shards repeat the same line on each."""
    shards = []
    named = {}
    for number, line in enumerate(lines, 1):
        words = line.split()
        if words in ([REST], [ALWAYS]):
            shards.append(words[0])
            continue
        for word in words:
            if word.startswith('('):
                raise SystemExit(f'shard-members line {number}: {word} must be alone on its line, and only '
                                 f'{REST} and {ALWAYS} are allowed')
            if word in named and shards[named[word] - 1] != set(words):
                raise SystemExit(f'shard-members names {word} on lines {named[word]} and {number}; shards that '
                                 'split the same members repeat the whole line')
            named.setdefault(word, number)
        shards.append(set(words))
    if not shards:
        raise SystemExit('shard-members names no shard')
    if shards.count(REST) > 1:
        raise SystemExit(f'shard-members has more than one {REST} line')
    members = set(result['members'])
    if members:
        unknown = sorted(set(named) - members)
        if unknown:
            raise SystemExit(f'shard-members names crates that are not workspace members: {", ".join(unknown)}')
        if REST not in shards:
            unplaced = sorted(members - set(named))
            if unplaced:
                raise SystemExit(f'shard-members puts these members in no shard; add them to a line or add a '
                                 f'{REST} line: {", ".join(unplaced)}')
    if result['tests'] == 'all':
        return list(range(1, len(shards) + 1)), []
    selected = set(result['selected'] or ())
    run, skipped = [], []
    for number, shard in enumerate(shards, 1):
        if shard == ALWAYS:
            run.append(number)
        elif shard == REST:
            if selected - set(named):
                run.append(number)
            else:
                skipped.append(f'{number} (no selected member outside the other shards)')
        elif shard & selected:
            run.append(number)
        else:
            skipped.append(f'{number} (none of {" ".join(sorted(shard))} selected)')
    return run, skipped


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--os', required=True, help='JSON array of every leg')
    parser.add_argument('--select-os', required=True, help='JSON array of the legs that need a platform change')
    parser.add_argument('--paths', default='', help='extra globs, one per line, that run every leg and every test')
    parser.add_argument('--crates', default='', help='extra crate names, one per line, treated as platform crates')
    parser.add_argument('--docs', default='', help='extra globs, one per line, of files outside every member that no build or test reads')
    parser.add_argument('--select-tests', default='false', choices=('true', 'false'), help='select the tests too')
    parser.add_argument('--label', default='', help='a pull request label that runs every leg and every test')
    parser.add_argument('--shard-members', default='',
                        help=f'one line per test shard: the members it tests, {REST} or {ALWAYS} (needs --select-tests)')
    args = parser.parse_args(argv)
    shard_lines = split_lines(args.shard_members)
    if shard_lines and args.select_tests != 'true':
        raise SystemExit('shard-members needs select-tests: true')

    every = json.loads(args.os)
    selected = json.loads(args.select_os)
    if not isinstance(every, list) or not isinstance(selected, list):
        raise SystemExit('os and select-os must be JSON arrays')
    if not set(selected) <= set(every):
        raise SystemExit(f'select-os names legs that are not in os: {sorted(set(selected) - set(every))}')
    others = [o for o in every if o not in selected]
    if not others:
        raise SystemExit('select-os must leave at least one leg that always runs')

    result = decide(os.environ.get('EVENT', ''), json.loads(os.environ.get('LABELS') or '[]') or [],
                    args.label.strip(), split_lines(args.paths), split_lines(args.crates), split_lines(args.docs),
                    args.select_tests == 'true')
    legs = every if result['platform'] else others
    reason = result['reason'].replace('\n', ' ').replace('\r', ' ')
    tests_reason = result['tests_reason'].replace('\n', ' ').replace('\r', ' ')
    test_filter, skip = test_outputs(result)
    print(f'legs: {", ".join(legs)} ({reason})')
    print(f'tests: {result["tests"]} ({tests_reason})')
    if skip:
        print(f'tests skipped for {len(skip.split())} of {len(result["members"])} members ({tests_reason}): {skip}')
    shards, skipped_shards = shard_selection(shard_lines, result) if shard_lines else ([], [])
    if shard_lines:
        print(f'test shards: {" ".join(map(str, shards)) or "none"} of {len(shard_lines)} run')
        if skipped_shards:
            print(f'test shards skipped: {", ".join(skipped_shards)}')
    if 'GITHUB_OUTPUT' in os.environ:
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
            out.write(f'os={json.dumps(legs, separators=(",", ":"))}\nplatform={str(result["platform"]).lower()}\n'
                      f'reason={reason}\ntests={result["tests"]}\nfilter={test_filter}\nskip={skip}\n'
                      f'tests-reason={tests_reason}\n'
                      f'shards={json.dumps(shards, separators=(",", ":")) if shard_lines else ""}\n')
    if 'GITHUB_STEP_SUMMARY' in os.environ:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write(f'Gate legs: {", ".join(legs)}. {reason}.\n')
            if args.select_tests == 'true':
                out.write(f'\nTests: {result["tests"]}. {tests_reason}.\n')
                if skip:
                    out.write(f'\nSkipped members: {skip}.\n')
                if skipped_shards:
                    out.write(f'\nSkipped test shards: {", ".join(skipped_shards)}.\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())

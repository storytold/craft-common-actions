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

With --inert-workflows, a changed workflow file (.github/workflows/<name>.yml or .yaml) whose
triggers, before and after the change, include none of pull_request, pull_request_target,
merge_group and workflow_call, and that does not call gate.yml, is not build setup: it cannot run
in the pull request. Release, schedule, workflow_dispatch and workflow_run workflows are such
files. A workflow that cannot be read that way (not a regular file, too large, not valid YAML, no
readable triggers, PyYAML missing) stays build setup. --inert-paths names more files under .github/
that no build or test reads, such as a signing policy. An inert file selects only the members that
declare a read of it (or the root package that owns it), as documentation does; a path that matches
--paths is never inert.

A pull request labelled `--label`, and every other event, runs every leg and every test.

Writes `os` (a JSON array for the matrix), `platform` (true/false), `reason`, `tests`
(all/some/none), `filter` (a nextest filterset), `skip` (the members whose tests do not run),
`tests-reason`, `shards` (a JSON array of shard numbers, empty without `--shard-members`) and the
pull request's changed files (`changed-files`, a JSON array; `changed-files-count`; `changed-files-status`: ok,
truncated when the array would be longer than CHANGED_FILES_LIMIT characters, or unknown for other
events, the label and a failed diff, both with an empty array) to GITHUB_OUTPUT.
"""
import argparse
import bisect
import fnmatch
import functools
import glob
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
# A workflow file GitHub reads, and the triggers that run a workflow in, or as part of, a pull
# request's checks: a workflow with none of them cannot change what the pull request runs.
WORKFLOW_FILE = re.compile(r'\.github/workflows/[^/]+\.ya?ml')
PULL_REQUEST_TRIGGERS = frozenset(('pull_request', 'pull_request_target', 'merge_group', 'workflow_call'))
# A workflow that calls the gate is a gate caller whatever its triggers say (it may be dispatched
# by one that runs on pull requests).
GATE_CALL = 'craft-common-actions/.github/workflows/gate.yml'
WORKFLOW_SIZE_LIMIT = 256 * 1024
REGULAR_FILE_MODES = ('100644', '100755')
ABSENT_MODE = '000000'
# The longest changed-files output, in characters of JSON: well under GitHub's limits for an output
# and for an environment variable on Windows.
CHANGED_FILES_LIMIT = 20000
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
RELATIVE = re.compile(r'/?\.\./[^\n]*\Z')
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
JOIN_AFTER = re.compile(r'\s*(?:,\s*)?\)\s*\.\s*(?:join|push)\s*\(\s*')
# A string literal in source with literal contents blanked: raw (group 1 holds its hashes) or not,
# each plain, byte (`b`) or C (`c`).
STRING_LITERAL = re.compile(r'(?<![\w#])(?:[bc]?r(\#*)"[^"]*"\1|[bc]?"[^"]*")')
# Arrays used for prefix tests, and candidate arrays of literal test-data tuples.
_DATA_LITERAL = r'(?:[bc]?r\#*"[^"]*"\#*|[bc]?"[^"]*")'
_LITERAL_LIST = _DATA_LITERAL + r'(?:\s*,\s*' + _DATA_LITERAL + r')*\s*,?'
# A `const` or `static` item whose whole initializer is an array of string literals.
CONST_STRING_ARRAY = re.compile(
    r'\b(?:const|static)\s+(?:mut\s+)?(?:r#)?(?P<name>\w+)\s*:(?:[^\[\]=;{}]|\[[^\]]*\])+='
    r'\s*&?\s*(?P<array>\[\s*' + _LITERAL_LIST + r'\s*\])\s*;')
PREFIX_TEST_LIST = re.compile(r'\[\s*' + _LITERAL_LIST + r'\s*\]\s*\.\s*iter\s*\(\s*\)'
                              r'\s*\.\s*any\s*\(\s*\|\s*(?P<parameter>\w+)\s*\|\s*'
                              r'\w+\s*\.\s*(?:starts_with|ends_with|strip_prefix|strip_suffix)'
                              r'\s*\(\s*(?P=parameter)\s*\)\s*\)')
TUPLE_DATA_LIST = re.compile(r'\[\s*(?:\(\s*' + _DATA_LITERAL + r'\s*,\s*' + _LITERAL_LIST
                             + r'\s*\)\s*,?\s*)+\]')
LOOP_BODY = re.compile(r'\s*\{')
TUPLE_FOR = re.compile(r'\bfor\s*\(\s*(?P<names>\w+(?:\s*,\s*\w+)+)\s*(?:,\s*)?\)\s+in\s*\Z')
# A name is used unless a member access precedes it; a range operator (`..name`) is a use.
NAME_USE = r'(?:(?<![.\w])|(?<=\.\.))'
# A use of a string table that reads only its size: a `len` or `is_empty` call on the table.
TABLE_SIZE = re.compile(r'\s*\.\s*(?P<call>len|is_empty)\s*\(\s*\)')
# A call after an index of a string table that reads only the entry's bytes or size, and that no
# further call, field or index uses. `_entry_bytes_are_data` checks where `as_bytes` bytes go.
TABLE_ENTRY_DATA = re.compile(r'\s*\.\s*(?P<call>as_bytes|len|is_empty)\s*\(\s*\)(?!\s*[.\[])')
# The methods of standard strings, slices, iterators and options that a function body proven not to
# read may call, and that a call proven not to read may have chained onto it without arguments. Any
# other method counts as a possible read, since its implementation may be in another file.
DATA_METHODS = frozenset(('len', 'is_empty', 'as_bytes', 'as_str', 'contains', 'starts_with', 'ends_with', 'iter',
                          'chars', 'bytes', 'position', 'any', 'all', 'unwrap_or', 'is_ascii_alphabetic', 'split',
                          'trim', 'to_owned'))
# A `let`, `const` or `static` that binds the tuple table after it to a name.
TABLE_BINDING = re.compile(r'\b(?P<kind>let|const|static)\s+(?:mut\s+)?(?P<name>\w+)\s*(?::[^=;{}]+)?=\s*(?:&\s*)?\Z')
PATH_CALL = re.compile(r'\b(?:read_dir|read|read_to_string|open|metadata|canonicalize|join|push'
                       r'|(?:Path|WalkDir)\s*::\s*new|PathBuf\s*::\s*from)\Z')
# Other calls that take a path to the filesystem or to a process.
FILESYSTEM_CALL = re.compile(r'\b(?:symlink_metadata|read_link|exists|try_exists|is_dir|is_file|is_symlink|create'
                             r'|create_dir|create_dir_all|remove_file|remove_dir|remove_dir_all|copy|rename|hard_link'
                             r'|set_permissions|write|current_dir|set_current_dir|arg|args)\Z')
# These names indicate that a function body may construct or use a path.
PATH_BODY_NAME = re.compile(r'\b(?:Path|PathBuf|fs|File|OpenOptions|Command|WalkDir)\b')
# These names indicate that a function body may reach the filesystem or a process.
FILESYSTEM_BODY_NAME = re.compile(r'\b(?:fs|File|OpenOptions|Command|WalkDir)\b')
# A call or method in a function body may specify generic arguments with a turbofish.
BODY_CALL = re.compile(r'\b(?:r#)?(?P<name>\w+)\s*(?:::\s*<[^;{}]*?>\s*)?\(')
# An inline module declaration ends at the opening brace of its body.
INLINE_MOD = re.compile(r'\bmod\s+(?:r#)?\w+\s*\Z')
# These characters can precede the opening parenthesis of a call or macro invocation.
CALL_PREFIX_END = re.compile(r'[\w!>\]]\Z')
# The parameter lists of closures, in group 1.
CLOSURE_PARAMETERS = re.compile(
    r'(?:[=(,\[{:;>]|\b(?:async|move|return|break|yield)\b|\A)\s*((?:\|[^|]*\|\s*)+)')
# An argument may start with whitespace and an optional borrow.
ARGUMENT_PREFIX = re.compile(r'\s*&?\s*')
# A method called on the result of a call, with any `?` before it.
CHAINED_METHOD = re.compile(r'\s*(?:\?\s*)?\.\s*(?:r#)?(?P<name>\w+)\s*(?:::\s*<[^<>]*>\s*)?\(')
FILESYSTEM_READ_CALL = re.compile(r'\b(?:read_dir|read|read_to_string|open|metadata|canonicalize'
                                  r'|WalkDir\s*::\s*new)\Z')
CALL_ARGUMENTS = re.compile(r'\b(?P<call>\w+(?:\s*::\s*\w+)*)\s*(?:(?P<macro>!)\s*)?(?P<open>[(\[{])')
DATA_MACROS = frozenset(('assert_eq', 'assert_ne', 'debug_assert_eq', 'debug_assert_ne',
                         'print', 'println', 'eprint', 'eprintln'))
# Methods of DATA_METHODS without arguments chained onto a call, and the space after them.
CALL_CHAIN = re.compile(r'(?:\s*\.\s*(?:' + '|'.join(sorted(DATA_METHODS)) + r')\s*\(\s*\))*\s*')
# The standard types that a function proven not to read may take, return and name.
STANDARD_TYPE_NAMES = r'(?:str|String|[ui](?:8|16|32|64|128|size)|f32|f64|bool|char)'
# The keywords that a function body proven not to read may use.
BODY_KEYWORDS = frozenset(('as', 'break', 'continue', 'else', 'false', 'for', 'if', 'in', 'let', 'loop', 'match',
                           'move', 'mut', 'ref', 'return', 'true', 'while'))
# The most functions one proof that a call reads no path may visit.
PROOF_FUNCTION_LIMIT = 64
# The data macros that compare their first two arguments.
COMPARE_MACROS = frozenset(('assert_eq', 'assert_ne', 'debug_assert_eq', 'debug_assert_ne'))
# A string literal, a `bool` or a number, in blanked source (which blanks a character literal whole).
PLAIN_VALUE = re.compile(r'(?:[bc]?r?#*"[^"]*"#*|true|false|-?\d[\w.]*)\s*')
# The macros besides DATA_MACROS whose whole arguments are data in the strict check.
STRICT_DATA_MACROS = frozenset(('assert', 'debug_assert'))
# Standard macros that a helper body may use without reaching a path.
HELPER_MACROS = frozenset(('assert', 'debug_assert', 'format', 'format_args', 'write', 'writeln', 'vec', 'matches',
                           'panic', 'concat', 'stringify', 'unreachable', 'todo', 'unimplemented'))
# Standard macros that declare no item, so a file that invokes only these may hold proven helpers.
KNOWN_MACROS = DATA_MACROS | STRICT_DATA_MACROS | HELPER_MACROS | frozenset((
    'dbg', 'env', 'option_env', 'line', 'column', 'file', 'module_path', 'cfg', 'include_str', 'include_bytes',
    'compile_error'))
# Standard macros that only build a value from their arguments.
VALUE_MACROS = frozenset(('format', 'format_args', 'vec', 'matches'))
# A `#[macro_use]` attribute, also one that `cfg_attr` applies on some platforms.
MACRO_USE = r'#\s*\[\s*(?:cfg_attr\s*\((?:[^\[\]]|\[[^\[\]]*\])*\bmacro_use\b(?:[^\[\]]|\[[^\[\]]*\])*|macro_use\b[^\]]*)\]'
# A `#[macro_export]` attribute, also one that `cfg_attr` applies on some platforms.
MACRO_EXPORT = MACRO_USE.replace('macro_use', 'macro_export')
# The macros that the `alloc` crate exports; another macro named through `alloc` comes from a crate
# or module of that name.
ALLOC_MACROS = frozenset(('format', 'vec'))
# A macro path through `std`, `core` or `alloc`, absolute or not.
STANDARD_PATH = re.compile(r'\s*(?P<absolute>::\s*)?(?P<crate>std|core|alloc)\s*::\s*\w+\s*\Z')
# A hexadecimal or Unicode escape, which can spell a brace or a letter of a format capture, and a
# line continuation, which can split one across lines.
FORMAT_ESCAPE = re.compile(r'\\(?:x[0-7][0-9a-fA-F]|u\{|\r?\n)')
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
        start = _word_start(before)
        word = before[start:]
        label = word and before[start - 1:start] == "'"
        if match[0].startswith('::') and word and not label and word not in RUST_KEYWORDS:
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
        if code[index] == opening:
            depth += 1
        elif code[index] == closing:
            depth -= 1
            if not depth:
                return index + 1
    return None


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


def workflow_triggers(text):
    """The names of the events that start a workflow, from its text, or None when they cannot be
    read: invalid YAML, no `on`, a trigger that is not a name, or no PyYAML."""
    try:
        import yaml
    except ImportError:
        return None
    try:
        document = yaml.safe_load(text)
    except Exception:  # A YAMLError, or a document too deeply nested to load.
        return None
    if not isinstance(document, dict):
        return None
    # YAML 1.1, which PyYAML reads, loads an unquoted `on` key as True.
    triggers = document['on'] if 'on' in document else document.get(True)
    if isinstance(triggers, str):
        triggers = [triggers]
    if not isinstance(triggers, (list, dict)) or not triggers or not all(isinstance(t, str) for t in triggers):
        return None
    return set(triggers)


def names_the_gate(value):
    """Whether a loaded YAML value holds a string that names the gate workflow, at any depth: a
    quoted string can spell it with escapes that only the loaded value shows. Aliases share their
    target, so each mapping and list is read once, which also ends a cycle such as
    "env: &a {SELF: *a}"."""
    seen, stack = set(), [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if GATE_CALL in item:
                return True
        elif isinstance(item, (dict, list)) and id(item) not in seen:
            seen.add(id(item))
            stack.extend([*item.keys(), *item.values()] if isinstance(item, dict) else item)
    return False


def workflow_is_inert(text):
    """Whether a workflow's text can run in no pull request: it calls no gate, in its text or in
    its loaded values, and none of its triggers runs it in, or as part of, a pull request's checks."""
    if GATE_CALL in text:
        return False
    triggers = workflow_triggers(text)
    if triggers is None or triggers & PULL_REQUEST_TRIGGERS:
        return False
    import yaml  # workflow_triggers read the triggers, so PyYAML is there and the text loads.
    return not names_the_gate(yaml.safe_load(text))


def changed_modes(base):
    """{path: (old mode, new mode)} for the changes from `base` to HEAD."""
    entries = git('diff', '--raw', '-z', '--no-renames', '--no-abbrev', base, 'HEAD', '--').split(b'\0')[:-1]
    modes = {}
    for header, path in zip(entries[::2], entries[1::2]):
        old, new, *_ = header.decode().lstrip(':').split()
        modes[os.fsdecode(path)] = (old, new)
    return modes


def blob_text(revision, path):
    """The text of `path` at `revision`, or None when it is larger than WORKFLOW_SIZE_LIMIT, missing or
    not UTF-8."""
    try:
        if int(git('cat-file', '-s', f'{revision}:{path}')) > WORKFLOW_SIZE_LIMIT:
            return None
        return git('cat-file', 'blob', f'{revision}:{path}').decode('utf-8')
    except (subprocess.CalledProcessError, ValueError):
        return None


def workflow_change_is_inert(base, path, modes):
    """Whether the workflow file `path` is inert on both sides of the change that `modes` (old,
    new) gives: each side that exists is a regular file whose text workflow_is_inert accepts."""
    if modes is None:
        return False
    sides = 0
    for revision, mode in zip((base, 'HEAD'), modes):
        if mode == ABSENT_MODE:
            continue
        if mode not in REGULAR_FILE_MODES:
            return False
        text = blob_text(revision, path)
        if text is None or not workflow_is_inert(text):
            return False
        sides += 1
    return sides > 0


def inert_changes(changed, paths, inert_workflows, inert_paths, base):
    """{changed file: why it is inert} for the changed files under .github/ that are not build setup:
    those matching `inert_paths`, and with `inert_workflows` the workflows workflow_change_is_inert
    accepts. A file that matches `paths` is never inert."""
    inert = {}
    workflows = []
    for path in changed:
        if not path.startswith('.github/') or matches(path, tuple(paths)):
            continue
        pattern = matches(path, tuple(inert_paths))
        if pattern:
            inert[path] = f'matches inert path {pattern}'
        elif inert_workflows and WORKFLOW_FILE.fullmatch(path):
            workflows.append(path)
    if workflows:
        modes = changed_modes(base)
        for path in workflows:
            if workflow_change_is_inert(base, path, modes.get(path)):
                inert[path] = 'a workflow that runs in no pull request'
    return inert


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


def call_arguments(code, with_position=False, track_generics=False):
    """Yield call names, macro flags and argument spans in blanked source, with call offsets on request."""
    for call in CALL_ARGUMENTS.finditer(code):
        opening = call['open']
        if not call['macro'] and (opening != '(' or call['call'] in RUST_KEYWORDS
                                  or call['call'] in ('if', 'for', 'loop', 'match', 'fn')):
            continue
        closing = {'(': ')', '[': ']', '{': '}'}[opening]
        end = _closing(code, call.end(), opening, closing)
        if end is None:
            continue
        start, stack, angles = call.end(), [], 0
        for index in range(start, end):
            character = code[index]
            if character in '([{':
                stack.append(character)
            elif character in ')]}' and stack:
                stack.pop()
            # Generic arguments follow `::`, and a qualified path (`<T as Trait<A, B>>::f()`) starts
            # the argument with `<`, after any borrow, dereference or negation.
            elif track_generics and not stack and character == '<' and (
                    angles or code[start:index].rstrip().endswith('::') or re.fullmatch(r'[\s&*!-]*', code[start:index])):
                angles += 1
            elif not stack and character == '>' and angles and code[index - 1] != '-':
                angles -= 1
            elif (character == ',' and not stack and not angles) or index == end - 1:
                argument = (call['call'], bool(call['macro']), start, index)
                yield argument + (call.start(),) if with_position else argument
                start = index + 1


def path_reader_names(code, position=None):
    """Aliases of path calls and local helpers that read paths, with the `let` closures that read
    paths and are in scope at `position`."""
    names, closures = _readers_at(code, position)
    return set(names) | set(closures)


def _use_bindings(imported):
    """The (path, name) pairs that the tree of one `use` declaration brings into scope."""
    imported = re.sub(r'\br#', '', imported.strip())
    brace = imported.find('{')
    # `<prefix>{<items>}`: the first `{` and a `}` that ends the tree.
    if 0 <= brace < len(imported) - 1 and imported.endswith('}'):
        prefix, items, depth, item = imported[:brace], [], 0, ''
        for character in imported[brace + 1:-1]:
            depth += {'{': 1, '}': -1}.get(character, 0)
            if character == ',' and not depth:
                items.append(item)
                item = ''
            else:
                item += character
        items.append(item)
        return [binding for item in items if item.strip()
                for binding in _use_bindings(prefix + item.strip())]
    # `<path> as <name>`: the last two words, split as `\s+` would split them.
    words = imported.rsplit(None, 2)
    renamed = len(words) == 3 and words[1] == 'as' and re.fullmatch(r'\w+', words[2])
    path, name = (words[0], words[2]) if renamed else (imported, imported.split('::')[-1].strip())
    if re.fullmatch(r'(.*?)::\s*self', path, re.S):
        path = re.sub(r'::\s*self\Z', '', path)
        name = words[2] if renamed else path.split('::')[-1].strip()
    return [(path, name)]


@functools.lru_cache(maxsize=256)
def _shadowed(code, name, standard, position):
    """Whether `code` declares `name` as something other than the standard item `standard`: a
    `mod` of that name, or a `use` that binds the name to another path."""
    def scope(at):
        blocks = []
        for brace in re.finditer(r'[{}]', code[:at]):
            if brace[0] == '{':
                blocks.append(brace.start())
            elif blocks:
                blocks.pop()
        return blocks

    call_scope = scope(position)

    def visible(at):
        # An inline `mod` block between the declaration and the call starts a new module scope.
        declaration_scope = scope(at)
        return (call_scope[:len(declaration_scope)] == declaration_scope
                and not any(re.search(r'\bmod\s+(?:r#)?\w+\s*\Z', code[:brace])
                            for brace in call_scope[len(declaration_scope):]))

    def conditional(at):
        attributes = re.search(r'(?:#\s*\[[^\]]*\]\s*)+(?:pub(?:\s*\([^)]*\))?\s+)?\Z', code[:at])
        return bool(attributes and re.search(r'#\s*\[\s*cfg(?:_attr)?\s*\(', attributes[0]))

    uses = [(len(scope(use.start())), re.sub(r'\s+', '', path), bound, conditional(use.start()))
            for use in re.finditer(r'\buse\b([^;]*);', code)
            if visible(use.start())
            for path, bound in _use_bindings(use[1])]
    modules = [(len(scope(module.start())), None, module[1], conditional(module.start()))
               for module in re.finditer(r'\bmod\s+(?:r#)?(\w+)\b', code) if visible(module.start())]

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
        if not declarations:
            yield None, bound

    def resolved(path, depth, seen=frozenset()):
        if path is None or (path, depth) in seen:
            return {None}
        if path.startswith('::'):
            return {path[2:]}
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
                    and item != 'canonicalize' and FILESYSTEM_READ_CALL.search(item))

    return any(other(target) for depth, path in candidates(name, len(call_scope), not standard.startswith('std::fs::'))
               if depth is not None
               for target in resolved(path, depth))


def _block_scopes(code, at):
    """The offsets of the `{` of every block open at `at`, outermost first."""
    positions, innermost, parents = _brace_index(code)
    index = bisect.bisect_left(positions, at) - 1
    block = innermost[index] if index >= 0 else -1
    blocks = []
    while block >= 0:
        blocks.append(positions[block])
        block = parents[block]
    return blocks[::-1]


@functools.lru_cache(maxsize=64)
def _brace_index(code):
    """The offset of every brace in `code`, the innermost block open just after each one (as an
    index of its `{`, or -1), and the enclosing block of each `{`, so that `_block_scopes` does not
    rescan the file for every position."""
    positions, innermost, parents = [], [], []
    block = -1
    for index, brace in enumerate(re.finditer(r'[{}]', code)):
        positions.append(brace.start())
        if brace[0] == '{':
            parents.append(block)
            block = index
        else:
            parents.append(-1)
            if block >= 0:
                block = parents[block]
        innermost.append(block)
    return positions, innermost, parents


def _local_function_binds(code, name, position):
    """The matching function declarations at the deepest visible scope for the call.
    A declaration must be in the same module and deeper than every visible import of `name`."""
    return _local_function_binds_in(code, name, tuple(_block_scopes(code, position)))


def _inline_module(code, brace):
    """Whether the block that opens at `brace` is an inline module (`mod name {`). The search reads
    the text just before the brace with whitespace and comments shortened, so that a file with many
    blocks is not rescanned from the start for each one."""
    return INLINE_MOD.search(_compact_before(code, brace, 200)) is not None


@functools.lru_cache(maxsize=4096)
def _local_function_binds_in(code, name, call_scope):
    """`_local_function_binds` for a call inside the blocks `call_scope`, which alone decide the answer."""

    def depth_in_scope(at):
        scope = tuple(_block_scopes(code, at))
        if call_scope[:len(scope)] != scope or any(_inline_module(code, brace) for brace in call_scope[len(scope):]):
            return None
        return len(scope)

    functions = [(depth, function) for function in _function_declarations(code, name)
                 if (depth := depth_in_scope(function.start())) is not None]
    imports = [depth for start in _use_binding_offsets(code).get(name, ())
               if (depth := depth_in_scope(start)) is not None]
    deepest_import = max(imports, default=-1)
    deepest = max((depth for depth, _ in functions), default=-1)
    return tuple(function for depth, function in functions
                 if depth == deepest and depth > deepest_import)


@functools.lru_cache(maxsize=64)
def _use_binding_offsets(code):
    """The offsets of the `use` declarations in `code` that bind each name."""
    offsets = {}
    for use in re.finditer(r'\buse\b([^;]*);', code):
        for _, bound in _use_bindings(use[1]):
            offsets.setdefault(bound, []).append(use.start())
    return offsets


def _read_dir_aliases(code):
    """The names that `use` declarations in `code` give to a `read_dir`."""
    return {bound for use in re.finditer(r'\buse\b([^;]*);', code)
            for path, bound in _use_bindings(use[1])
            if re.sub(r'\s+', '', path).split('::')[-1] == 'read_dir'}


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
    for index, (name, closure_start, closure_end, scope_end, body) in enumerate(closures):
        if body is None:
            flags.append(False)
            continue
        earlier = _visible(closures[:index], flags, closure_start)
        params = set(re.findall(r'\b\w+\b', re.sub(r':[^,|]*', '', code[code.index('|', closure_start) + 1:body - 1])))
        inner = code[body:closure_end]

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
def _filesystem_aliases(code):
    """The names that `use ... as` declarations in `code` give to a filesystem or process call."""
    return frozenset(alias[2] for use in re.finditer(r'\buse\b[^;]*;', code)
                     for alias in re.finditer(r'\b(\w+(?:\s*::\s*\w+)*)\s+as\s+(\w+)', use[0])
                     if FILESYSTEM_CALL.search(alias[1]) or FILESYSTEM_READ_CALL.search(alias[1]))


@functools.lru_cache(maxsize=64)
def _file_readers(code):
    """The file-wide reader names and `let` bindings of `code` as (name, start, end, scope end,
    body start). Non-closure bindings have no body start."""
    aliases = {alias[2] for use in re.finditer(r'\buse\b[^;]*;', code)
               for alias in re.finditer(r'\b(\w+(?:\s*::\s*\w+)*)\s+as\s+(\w+)', use[0])
               if PATH_CALL.search(alias[1])}
    path_names = set(aliases) | _filesystem_aliases(code)
    helpers = {}
    for function in re.finditer(r'\bfn\s+(\w+)\b[^{;]*\{', code):
        end = _closing(code, function.end(), '{', '}')
        if end is not None:
            helpers.setdefault(function[1], []).extend(
                call for call, macro, _, _ in
                call_arguments(code[function.end():end - 1]) if not macro)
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
        readers = {name for name, calls in helpers.items()
                   if any(FILESYSTEM_READ_CALL.search(call) or call.split('::')[-1].strip() in path_names
                          for call in calls)}
        if readers <= path_names:
            break
        path_names.update(readers)
    return frozenset(path_names), tuple(closures)


def format_captures(code, text):
    """Names and positions of implicit captures in literal first macro arguments, and in any literal
    argument of `write!` and `writeln!`, whose format string comes after the destination."""
    for call, macro, first, last in call_arguments(code):
        # A first argument follows the opening delimiter; later ones follow a comma.
        if not macro or (code[first - 1] not in '([{' and call.split('::')[-1].strip() not in ('write', 'writeln')):
            continue
        start = first + len(code[first:last]) - len(code[first:last].lstrip())
        literal = STRING_LITERAL.match(code, start, last)
        if literal is None or code[literal.end():last].strip():
            continue
        for capture in re.finditer(r'\{\{|\}\}|\{(?P<name>\w+)(?:\}|:)',
                                   text[literal.start():literal.end()]):
            if capture['name'] is not None:
                yield capture['name'], literal.start() + capture.start('name')


def repeat_is_data(code, text, name, after):
    """Whether every use of `name` after `after` is known data: its `len()` or `is_empty()`, the
    whole argument of an assert or print macro, a capture in such a macro's format string, or the
    whole argument of a `let` closure in scope that reads no path, called outside every function
    call's arguments."""
    arguments = list(call_arguments(code))
    _, bindings = _file_readers(code)

    def non_reading_closure(call, first):
        if '::' in call:
            return False
        visible = {}
        for binding, _, end, scope_end, body in bindings:
            if end <= first < scope_end:
                visible[binding] = body is not None
        return (visible.get(call, False) and not is_path_reader(code, call, first)
                and not any(not macro and low < first <= high for _, macro, low, high in arguments))

    for use in re.finditer(NAME_USE + re.escape(name) + r'\b', code[after:]):
        position = after + use.start()
        if re.match(r'\s*\.\s*(?:len|is_empty)\s*\(\s*\)', code[position + len(name):]):
            continue
        if any(re.fullmatch(r'\s*&?\s*' + re.escape(name) + r'\s*', code[first:last])
               and ((macro and _is_data_macro(code, call, position=first))
                    or (not macro and non_reading_closure(call.strip(), first)))
               for call, macro, first, last in arguments):
            continue
        return False
    for captured, position in format_captures(code, text):
        if captured != name or position < after:
            continue
        # The innermost call or macro around the capture must be an assert or print macro.
        around = [(last - first, call, macro) for call, macro, first, last in arguments
                  if first <= position < last]
        if not around:
            return False
        _, call, macro = min(around)
        if not (macro and _is_data_macro(code, call, position=position)):
            return False
    return True


def _word_start(text):
    """Where the word characters (as the regex `\\w` matches them) that end `text` start."""
    start = len(text)
    while start and (text[start - 1].isalnum() or text[start - 1] == '_'):
        start -= 1
    return start


def _path_start(text, raw=False):
    """Where the path (`a::b`, its segments raw identifiers such as `r#type` when raw) that ends
    `text` starts, or None when `text` does not end in a name."""
    start = None
    while (word := _word_start(text)) < len(text):
        start = word - 2 if raw and text[:word].endswith('r#') else word
        text = text[:start].rstrip()
        if not text.endswith('::'):
            break
        text = text[:-2].rstrip()
    return start


def _call_start(text):
    """Where the call whose `(` (and spaces) ends `text` starts at its name or path, or None."""
    text = text.rstrip()
    return _path_start(text[:-1].rstrip()) if text.endswith('(') else None


def _for_patterns(code):
    """The pattern text of each `for <pattern> in` loop: from the spaces after `for` to the spaces
    before the first `in` word, on the same line."""
    patterns, at, failed, newline = [], 0, -1, -1
    while (loop := re.compile(r'\bfor\s+').search(code, at)) is not None:
        start = loop.end()
        if start < failed:
            # A `for` whose pattern starts on a line where an earlier one found no `in` finds none.
            at = loop.start() + 1
            continue
        # The `in` may follow the spaces that end the line, but the pattern ends on it.
        if newline < start:
            # The line's end is found once for all the headers on it.
            newline = code.find('\n', start)
            newline = len(code) if newline < 0 else newline
            spaces_end = re.compile(r'\s*').match(code, newline).end()
        keyword = re.compile(r'\sin\b').search(code, start, min(len(code), spaces_end + 3))
        end = start + len(code[start:keyword.start()].rstrip()) if keyword else None
        if keyword is not None and '\n' not in code[start:end]:
            patterns.append(code[start:end])
            at = keyword.end()
        elif loop.end() - loop.start() > 4 and re.compile(r'in\b').match(code, start):
            # Only spaces before `in`: the last of them separates it, and the pattern is empty.
            patterns.append('')
            at = start + 2
        else:
            at, failed = loop.start() + 1, newline
    return patterns


def _declared_type(binding):
    """The text between the first `:` and the last `=` of a binding whose `=` is followed only by
    spaces and at most one `&`, or None."""
    colon, equals = binding.find(':'), binding.rfind('=')
    if 0 <= colon < equals and re.fullmatch(r'\s*(?:&\s*)?', binding[equals + 1:]):
        return binding[colon + 1:equals]
    return None


def table_loop(code, text, data):
    """The `for` loop over the tuple table `data` when a `let`, `const` or `static` binds the table
    to a name inside a function body, the table is the whole initializer, and that loop is the only
    mention of the name in the rest of the block (for a `let`) or the whole block (for an item): a
    match whose `names` group holds the loop's names and that ends after the `{` of the loop body,
    or None. A `const` or `static` outside a function body can be used from other files, and code
    that a file includes (`include!`) can use any table in scope where it is included. A macro or an
    attribute macro of the file may also use a `const` or `static` table where it expands, or define
    the macro a loop over a `let` table passes its entries to, so a bound table needs a file that
    passes the file-wide checks of the helper proof."""
    binding = TABLE_BINDING.search(code, max(0, data.start() - 200), data.start())
    if binding is not None and not _file_keeps_standard_types(code):
        return None
    # A declared type other than an array or slice of `&str` tuples (`&dyn Rows`) may iterate
    # through another file's code.
    declared = _declared_type(binding[0]) if binding is not None else None
    if (binding is None or not re.match(r'\s*;', code[data.end():]) or _includes_code(code)
            or not _only_builtin_attributes(code, binding.start())
            or (declared is not None and not re.fullmatch(
                r"\s*(?:&\s*(?:'static\s*)?)?\[\s*\(\s*&\s*(?:'static\s*)?str(?:\s*,\s*&\s*(?:'static\s*)?str)*\s*,?\s*\)"
                r"\s*(?:;[^\[\]]*)?\]\s*", declared))):
        return None
    name = binding['name']
    blocks = _block_scopes(code, data.start())
    if not blocks or not any(_block_is(code, brace, 'fn') for brace in blocks):
        return None
    if _block_is(code, blocks[-1], 'mod|impl|trait'):
        return None
    end = _closing(code, blocks[-1] + 1, '{', '}')
    if end is None:
        return None
    # A later `let` of the same name counts as a mention, so a shadowing initializer that reads the
    # table keeps its literals reads.
    start = data.end() if binding['kind'] == 'let' else blocks[-1]
    uses = [position for position in _name_uses(code).get(name, ())
            if start <= position < end and position != binding.start('name')]
    if len(uses) != 1 or any(start <= position < end for position in _capture_positions(code, text).get(name, ())) \
            or _hidden_captures(code, text, name, start, end):
        return None
    loop = re.compile(r'\bfor\s*&?\s*\(\s*(?P<names>\w+(?:\s*,\s*\w+)+)\s*,?\s*\)\s+in\s+&?\s*' + re.escape(name)
                      + r'(?:\s*\.\s*(?:iter|into_iter)\s*\(\s*\))?\s*\{')
    for match in loop.finditer(code, max(0, uses[0] - 200), end):
        if match.start() < uses[0] < match.end():
            return match if _standard_iteration(code, match[0]) else None
    return None


def _standard_iteration(code, loop):
    """Whether the `for` loop header `loop` iterates a table with the standard methods: it calls no
    `iter` or `into_iter`, or `_standard_method` holds for both names. A trait can give an array
    its own `iter`, which Rust picks before the slice's."""
    return (re.search(r'\.\s*(?:iter|into_iter)\s*\(', loop) is None
            or (_standard_method(code, 'iter') and _standard_method(code, 'into_iter')))


def tuple_data_literals(code, text, directives=False):
    """Literal positions whose tuple-loop names have only recognized data uses. The loop may iterate
    the table itself or a name that a `let`, `const` or `static` binds it to; both forms take the
    same checks. With `directives` (the file may print Cargo directives) only a table written inline
    in its loop's header counts, and only when the loop body prints nothing and calls no function."""
    for data in TUPLE_DATA_LIST.finditer(code):
        # Only a table that holds a parent step needs the checks below.
        if '..' not in text[data.start():data.end()] and not PATH_ESCAPE.search(text, data.start(), data.end()):
            continue
        loop = TUPLE_FOR.search(code, max(0, data.start() - 200), data.start())
        body = LOOP_BODY.match(code, data.end())
        bound = loop is None or body is None
        if bound and directives:
            continue
        if bound:
            loop = body = table_loop(code, text, data)
        # A macro other than the standard assert and print ones receives the table and the loop as
        # tokens, and may use them in any way (`scan!(for (p, l) in [("../", "x")] {})`).
        if loop is None or _inside_other_macro(code, data.start()) or _inside_other_macro(code, loop.start()):
            continue
        start = body.end()
        end = _closing(code, start, '{', '}')
        if end is None:
            continue
        names = [name.strip() for name in loop.group('names').split(',')]
        body_code = code[start:end - 1]
        safe_uses = set()
        arguments = _call_argument_spans(body_code, track_generics=True)
        # A name that the body binds again (`let expected = Probe;`) may hold a value whose
        # `PartialEq` reads the entry it is compared with.
        # A local item (`const l: Probe = Probe;`, `use probe::PROBE as l;`) shadows one too.
        rebinds = re.search(r'\b(?:let|for|match|while|if\s+let|const|static|use|fn|struct|enum|union|type|mod|impl|trait'
                            r'|extern|macro_rules)\b', body_code) is not None or any(
            # A closure binds its parameters; `a || b` binds nothing.
            closure[1].strip() != '||' for closure in CLOSURE_PARAMETERS.finditer(body_code)) or any(
            # A macro other than the standard data and value ones may expand to such a binding.
            macro and call.strip() not in RUST_KEYWORDS
            and (call.split('::')[-1].strip() not in DATA_MACROS | STRICT_DATA_MACROS | VALUE_MACROS
                       or ('::' in call and not STANDARD_PATH.match(_without_keyword(call)))
                       or not _raw_macro_path_standard(body_code, call, offset))
            for call, macro, _, _, offset in arguments)
        # The file-wide checks also rule out a macro of the file that shadows a standard one.
        if rebinds or (directives and (not _file_keeps_standard_types(code) or
                re.search(r'\bprint(?:ln)?\s*!', body_code) or any(not macro for _, macro, _, _, _ in arguments))):
            continue
        # A table written in the loop's header takes the same checks as a bound one. Only the strict
        # macro check counts (`use helpers::assert_eq;` may import a macro that reads), as the other
        # new exemptions do.
        data_spans = [(first, last) for call, macro, first, last, offset in arguments
                      if macro and _is_data_macro(code, call, call_start=start + offset)]
        # The argument scanner does not include calls with explicit generic arguments, or a call of
        # an indexed or parenthesized value (`(checker)(id(p))`). Nor does it follow values through
        # statements or a closure inside an assertion (`assert_eq!({ let q = format!("{p}"); read(q) }, true)`).
        unsafe_spans = {(first, last) for first, last in data_spans
                        if re.search(r'::\s*<|;|\blet\b|(?:\A|[(,=]|\bmove)\s*\||[\])]\s*\(', body_code[first:last])}
        # A value compared with an entry must have a known `PartialEq`.
        unsafe_spans.update((first, last) for call, macro, first, last, offset in arguments
                            if (first, last) in data_spans and not _data_macro_argument(
                                code, call, start + offset, start + first, start + last, frozenset(names)))
        # A path call or a path method on its result can read even inside a data macro.
        unsafe_spans.update((first, last) for call, macro, first, last, _ in arguments
                            if not macro and (_is_path_call(call) or is_path_reader(code, call, start + first)
                                              or _chained_path_call(code, start + first)))
        # A macro other than the standard ones that only build a value receives its tokens before
        # they run (`assert_eq!(scan!(id(p)), true)`); `format!` in a diagnostic does not.
        unsafe_spans.update((first, last) for call, macro, first, last, _ in arguments
                            if macro and (first, last) not in data_spans
                            and not _is_data_macro(code, call, VALUE_MACROS, position=start + first))
        helper_reads = {}

        def reads_through_helper(call, first, position, start=start, helper_reads=helper_reads):
            # Whether `call` may reach the filesystem: any call that `_proven_data_call` does not
            # prove may read, whether the table is bound or written in the loop's header.
            if (call, position) not in helper_reads:
                helper_reads[(call, position)] = not _proven_data_call(code, call, start + first, start + position)
            return helper_reads[(call, position)]

        captures = list(format_captures(body_code, text[start:end - 1]))
        hidden = {name for name in names if _hidden_captures(code, text, name, start, end - 1)}
        for call, macro, first, last, _ in arguments:
            if macro and (first, last) not in data_spans:
                continue
            # A function's own argument is data only inside a data macro's argument, since an
            # unknown function (an alias or a helper) may read the path.
            if not macro and ((first, last) in unsafe_spans
                              or not any(low <= first and last <= high for low, high in data_spans)):
                continue
            argument = re.fullmatch(r'\s*(?:&\s*)?(?:mut\s+)?(?P<name>\w+)\s*', body_code[first:last])
            if argument and argument['name'] in names:
                position = first + argument.start('name')
                if not any(low <= position < high for low, high in unsafe_spans) and not any(
                        reads_through_helper(around, low, offset) for around, around_macro, low, high, offset
                        in arguments if not around_macro and low <= position < high):
                    safe_uses.add(position)
        data_names = {name for name in names
                      if name not in hidden and all(use.start() in safe_uses
                             for use in re.finditer(r'\b' + re.escape(name) + r'\b', body_code))
                      and all(any(low <= position < high for low, high in data_spans)
                              and not any(low <= position < high for low, high in unsafe_spans)
                              # A call around the capture receives the formatted value.
                              and not any(reads_through_helper(around, low, offset)
                                          for around, around_macro, low, high, offset
                                          in arguments if not around_macro and low <= position < high)
                              for captured, position in captures if captured == name)}
        # Nothing but proven calls and a data macro may take an entry (`Probe == id(p)` runs
        # `Probe`'s `PartialEq`), and a capture is data only in a data macro's own format string.
        data_names = {name for name in data_names
                      if all(_bound_entry_is_data(code, start + use.start(), start + use.end(), frozenset(names))
                             for use in re.finditer(r'(?<![\w#])(?:r#)?' + re.escape(name) + r'\b', body_code))
                      and all(_capture_in_data_macro(code, start + position)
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


def _bound_entry_is_data(code, start, end, names):
    """Whether the loop name from `start` to `end` is the whole argument of a data macro that
    `_data_macro_argument` accepts (after any `&` or `*`), or of calls that `is_call_data` accepts."""
    if is_call_data(code, start, end, names):
        return True
    for first, last, call, macro, position, _ in _enclosing_arguments(code, start):
        return bool(macro and re.compile(r'[\s&*]*').match(code, first, last).end() == start
                    and not code[end:last].strip() and _data_macro_argument(code, call, position, first, last, names))
    return False


def _capture_in_data_macro(code, position):
    """Whether the format capture at `position` is in a literal that is the whole argument of a data
    macro that `_data_macro_argument` accepts, so that only the standard formatting reads it."""
    for first, last, call, macro, call_start, _ in _enclosing_arguments(code, position):
        literal = STRING_LITERAL.match(code, re.compile(r'\s*').match(code, first, last).end(), last)
        return bool(macro and literal is not None and literal.start() <= position < literal.end()
                    and not code[literal.end():last].strip() and _data_macro_argument(code, call, call_start, first, last))
    return False


@functools.lru_cache(maxsize=64)
def _call_argument_spans(code, track_generics=False):
    return tuple(call_arguments(code, with_position=True, track_generics=track_generics))


@functools.lru_cache(maxsize=64)
def _defined_macros(code):
    """The names of the macros that `code` defines with `macro_rules!`."""
    return frozenset(re.findall(r'\bmacro_rules\s*!\s*(?:r#)?(\w+)', code))


@functools.lru_cache(maxsize=64)
def _imports(code):
    """The names that `use` declarations in `code` bind, other than from `std`, `core` or `alloc`
    when the file declares no module, crate or import of that name (a renamed item at the root of
    one of those crates, which may be a macro, is kept), each with the offsets of those
    declarations, whether the declaration renames the item (`use a::scan as dbg;`) and the imported
    path. A glob binds
    `*`, except a glob of the current module (`use self::*;`) or, inside an inline `mod` block, of
    its parent (`use super::*;`), whose macros and imports are in the file."""
    imports = {}
    for use in re.finditer(r'\buse\b([^;]*);', code):
        for path, bound in _use_bindings(use[1]):
            path = re.sub(r'\s+', '', path).removeprefix('::')
            standard = re.match(r'(std|core|alloc)::', path)
            # A standard macro is at the root of its crate, so `use std::write as println;` renames
            # a macro and stays an import.
            renamed_macro = path.split('::')[-1] != bound and (
                re.fullmatch(r'(?:std|core|alloc)::(?:r#)?\w+', path)
                or bound in DATA_MACROS | STRICT_DATA_MACROS | HELPER_MACROS)
            if (standard and not renamed_macro and not _declares_name(code, standard[1])) or path == 'self::*' or (
                    path == 'super::*' and any(_block_is(code, brace, 'mod') for brace in _block_scopes(code, use.start()))):
                continue
            imports.setdefault(bound, []).append((use.start(), path.split('::')[-1] != bound, path))
    return imports


@functools.lru_cache(maxsize=64)
def _shadows_standard_crate(code, crate):
    """Whether the file declares a module, crate or import named `crate` (`std`, `core` or
    `alloc`), so that a path through it may name something else."""
    return _declares_name(code, crate) or crate in _imports(code)


def _standard_path(code, qualifier, call_start=None, strict=False):
    """Whether the `STANDARD_PATH` match `qualifier` names the standard crate: an absolute path
    (`::std::`, also when the scanner left the leading `::` before `call_start`) unless an
    `extern crate` takes the name, and any other path unless the file declares or imports the name
    or glob-imports another module, which may bring in a module of that name. With `strict`, an
    absolute path needs the same, since in a Rust 2015 crate `::std` starts at the crate root, whose
    module of that name the file may declare."""
    crate = qualifier['crate']
    absolute = qualifier['absolute'] is not None or (
        call_start is not None and re.search(r'(?<![\w:])::\s*\Z', _compact_before(code, call_start)) is not None)
    if absolute and not strict:
        return re.search(r'\bextern\s+crate\s+(?:r#)?\w+\s+as\s+(?:r#)?' + crate + r'\b', code) is None
    return (not _shadows_standard_crate(code, crate) and '*' not in _imports(code)
            and re.search(r'\bextern\s+crate\s+(?:r#)?\w+\s+as\s+(?:r#)?' + crate + r'\b', code) is None)


def _compact_before(code, position, limit=100):
    """Up to `limit` characters before `position`, with each run of whitespace (blanked comments
    included) shortened to one space, so that a long comment does not hide the path before a name."""
    kept = []
    index = position - 1
    gap = False
    while index >= 0 and len(kept) < limit:
        char = code[index]
        if char.isspace():
            gap = True
        else:
            if gap and kept:
                kept.append(' ')
            gap = False
            kept.append(char)
        index -= 1
    return ''.join(reversed(kept))


def _declares_name(code, name):
    """Whether the file declares a module or crate named `name`, or imports something as `name`,
    renamed or not (`use support::std;`)."""
    return re.search(r'\b(?:mod|crate|as)\s+(?:r#)?' + name + r'\b', code) is not None or name in _use_binding_offsets(code)


@functools.lru_cache(maxsize=64)
def _argument_tree(code, macros_only):
    """The argument spans of the calls in `code` (only macro invocations with `macros_only`),
    ordered by start, as `(first, last, call, macro, offset, parent)`, where `parent` indexes the
    nearest span that encloses the span, or is -1. Argument spans nest or do not overlap."""
    spans = sorted((first, last, call, macro, position) for call, macro, first, last, position
                   in _call_argument_spans(code) if macro or not macros_only)
    nested, open_spans = [], []
    for index, span in enumerate(spans):
        while open_spans and spans[open_spans[-1]][1] <= span[0]:
            open_spans.pop()
        nested.append(span + (open_spans[-1] if open_spans else -1,))
        open_spans.append(index)
    return tuple(nested)


def _enclosing_arguments(code, position, macros_only=False):
    """The argument spans of `_argument_tree` that hold `position`, innermost first."""
    spans = _argument_tree(code, macros_only)
    index = bisect.bisect_right(spans, (position, float('inf'))) - 1
    # The innermost span that holds `position` is the last one starting at or before it, or one of
    # that span's ancestors.
    while index >= 0 and not spans[index][0] <= position < spans[index][1]:
        index = spans[index][5]
    while index >= 0:
        yield spans[index]
        index = spans[index][5]


def _inside_other_macro(code, position):
    """Whether `position` is inside an argument of a macro other than an assert or print macro that
    `_is_data_macro` accepts strictly: such a macro receives the tokens before anything in them runs
    (`wrapper!(assert_eq!(s, ""))`). Every enclosing macro is in the list, so each one is checked
    without checking its own enclosing macros again, which deep nesting would turn into deep recursion.
    An item around `position` with an attribute other than the built-in ones (`#[tokio::test]`)
    counts too, since an attribute macro receives the whole item and may rewrite it, and so does
    any position in a file whose code outside strings and comments holds a character other than
    ASCII: the scanner reads names with `\\w` and compares their spelling, while Rust also takes
    combining marks into names and treats each normalization form of a name as the same name."""
    return (not code.removeprefix('\ufeff').isascii()
            or any(not _strict_data_macro(code, call, STRICT_DATA_MACROS, start, False)
                   for _, _, call, _, start, _ in _enclosing_arguments(code, position, macros_only=True))
            or any(not _builtin_attributes(code[_item_start(code, brace):brace]) for brace in _block_scopes(code, position))
            or any(first <= position < last for first, last in _macro_rules_bodies(code)))


@functools.lru_cache(maxsize=64)
def _macro_rules_bodies(code):
    """The spans of the bodies of the `macro_rules!` definitions in `code`. Code there expands where
    the macro is invoked, whose macros and items the step does not resolve."""
    spans = []
    # The name may hold characters that `\w` does not match, such as combining marks.
    for definition in re.finditer(r'\bmacro_rules\s*!\s*[^\s({\[]+\s*([({\[])', code):
        end = _closing(code, definition.end(), definition[1], {'(': ')', '{': '}', '[': ']'}[definition[1]])
        spans.append((definition.end(), end if end is not None else len(code)))
    return tuple(spans)


@functools.lru_cache(maxsize=64)
def _macro_use_elsewhere(code):
    """Whether the file has any `#[macro_use]` or inner `#![macro_use]`, which may take macros from
    a module file or an external crate, which the step does not read, or bring an inline module's
    macros into the scope around it. The attribute counts wherever it is, since attributes with
    nested brackets between it and its item hide which item it is on."""
    return re.search(r'\bmacro_use\b', code) is not None


def _import_visible(code, name, position, strict):
    """Whether a `use` that renames an item to `name`, or with `strict` any `use` that binds `name`
    or a glob that `_imports` keeps (`use helpers::*;`), is in a block that holds `position`, or
    anywhere in the file without `position`. An import does not reach into an inline module that
    does not glob-import its parent (`use super::*;`)."""
    imports = _imports(code)
    declarations = [start for start, renamed, _ in imports.get(name, ()) if renamed or strict]
    if strict:
        declarations += [start for start, _, _ in imports.get('*', ())]
    if position is None:
        return bool(declarations)
    at = _block_scopes(code, position)
    return any(at[:len(scopes)] == scopes
               and all(not _block_is(code, brace, 'mod') or _module_globs_parent(code, brace) for brace in at[len(scopes):])
               for scopes in (_block_scopes(code, start) for start in declarations))


def _module_globs_parent(code, brace):
    """Whether the inline module whose block opens at `brace` glob-imports its parent (`use super::*;`,
    `use super::{*};`)."""
    end = _closing(code, brace + 1, '{', '}') or len(code)
    return any(_block_scopes(code, use.start())[-1:] == [brace]
               and any(re.sub(r'\s+', '', path).removeprefix('::') == 'super::*' for path, _ in _use_bindings(use[1]))
               for use in re.compile(r'\buse\b([^;]*);').finditer(code, brace + 1, end))


def _macro_defined_at(code, name, position):
    """Whether a `macro_rules!` definition of `name` in the file may be the macro that an invocation
    at `position` names: a definition earlier in an enclosing block, or in a `#[macro_use]` module
    that ends before it, or any `#[macro_export]` definition."""
    at = _block_scopes(code, position)
    for definition in re.finditer(r'\bmacro_rules\s*!\s*(?:r#)?' + re.escape(name) + r'\b', code):
        if re.search(MACRO_EXPORT + r'\s*(?:#\s*\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*)*\Z', code[:definition.start()]):
            return True
        if definition.start() > position:
            continue
        scopes = _block_scopes(code, definition.start())
        common = 0
        while common < min(len(scopes), len(at)) and scopes[common] == at[common]:
            common += 1
        if all(_block_is(code, brace, 'mod') and re.search(
                MACRO_USE + r'\s*(?:#\s*\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*)*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(?:r#)?\w+\s*\Z',
                code[:brace]) for brace in scopes[common:]):
            return True
    return False


def _is_data_macro(code, call, extra=frozenset(), position=None, call_start=None):
    """Whether the macro `call` is one of DATA_MACROS or `extra` and is either qualified with
    `std` or `core` (or `alloc`, for the macros of ALLOC_MACROS) or is not a macro that the file
    defines or imports under that name from another (`use scan as dbg;`) where the invocation at
    `position` can see it, which may pass its arguments to a path call. Without `position`, a
    definition or import anywhere in the file counts.

    With `call_start`, the offset of the invocation, the check is strict, since the step cannot read
    a macro of another file or crate: the invocation must name the macro alone or through `std`,
    `core` or `alloc`, with no other path or raw prefix (`checks::r#assert_eq!`). A macro named
    alone also needs a file that does not import a macro of that name, glob-import anything but its
    own parent or current module (`use super::*;`) where the invocation can see it, or take macros
    with `#[macro_use]` from a module file or a crate anywhere, and the invocation must not sit
    inside the arguments of another macro that does not pass this check."""
    # The scanner reads a keyword before an absolute path as a segment (`return ::std::assert`).
    keyword = re.match(r'\s*(\w+)\s*::', call)
    if keyword is not None and keyword[1] in RUST_KEYWORDS:
        call = '::' + call[keyword.end():]
    if call_start is not None:
        return _strict_data_macro(code, call, frozenset(extra), call_start)
    name = call.split('::')[-1].strip()
    if name not in DATA_MACROS | extra:
        return False
    qualifier = STANDARD_PATH.match(call)
    if qualifier is not None and qualifier['crate'] == 'alloc' and name not in ALLOC_MACROS:
        return False
    if qualifier is not None and _standard_path(code, qualifier):
        return True
    if '::' in call:
        # A path may name a macro that a module defines or re-exports (`helpers::assert_eq!`), so
        # any definition or renaming import of the name in the file counts.
        position = None
    if _import_visible(code, name, position, False):
        return False
    if name not in _defined_macros(code):
        return True
    return position is not None and not _macro_defined_at(code, name, position)


# Whether the file that relative_paths is scanning may be a module of another file (it is not a
# crate root), where a `macro_rules!` of a parent file defined before `mod child;` can shadow a
# standard macro named alone. relative_paths sets it before each check that uses it.
_CHILD_MODULE = [False]
# The paths of crate roots relative to the member's directory, which no other file of the crate
# declares as a module.
CRATE_ROOT = re.compile(r'build\.rs|src/(?:lib|main)\.rs|src/bin/[^/]+\.rs|src/bin/[^/]+/main\.rs'
                        r'|(?:tests|benches|examples)/[^/]+\.rs|(?:tests|benches|examples)/[^/]+/main\.rs')


def _in_module_scope(child_module, check, *arguments):
    """Run `check` on `arguments` with the macro scope of a file that may (`child_module`) or may
    not be a module of another file. relative_paths yields between checks, so it sets the scope
    for each one."""
    _CHILD_MODULE[0] = child_module
    return check(*arguments)


def _strict_data_macro(code, call, extra, call_start, enclosing=True):
    """`_is_data_macro` with `call_start`. In a file that may be a module of another file, only a
    macro named through `std`, `core` or `alloc` counts."""
    return _strict_data_macro_in(code, call, extra, call_start, enclosing, _CHILD_MODULE[0])


@functools.lru_cache(maxsize=4096)
def _strict_data_macro_in(code, call, extra, call_start, enclosing, child_module):
    """`_strict_data_macro` for a file that may (`child_module`) or may not be a module of another
    file. Each invocation is checked once, since the check of an enclosing macro repeats for every
    invocation inside it. Without `enclosing`, the macros around the invocation are not checked; the
    caller checks each of them itself."""
    keyword = re.match(r'\s*(\w+)\s*::', call)
    if keyword is not None and keyword[1] in RUST_KEYWORDS:
        call = '::' + call[keyword.end():]
    name = call.split('::')[-1].strip()
    if name not in DATA_MACROS | extra:
        return False
    # The scanner leaves a raw name's path out of `call` (`std::r#assert!` gives `assert` after
    # `std::r#`), so the path is read from the text before it. A raw spelling names the same macro.
    # Any other path or raw prefix (`checks::r#std::assert_eq!`), or a `#[macro_use]` module file
    # or crate, may supply a macro of the same name.
    before = _compact_before(code, call_start)
    raw = re.search(r'(?<![\w#])r#\Z', before)
    qualifier = STANDARD_PATH.match(call)
    if raw is not None:
        before = before[:raw.start()]
        path = re.search(r'(?<![\w:])(?P<absolute>::\s*)?(?P<crate>std|core|alloc)\s*::\s*\Z', before)
        if path is not None and '::' not in call:
            qualifier, before = path, before[:path.start()]
    # A keyword before `::` (`return ::std::assert!`) starts an absolute path, not a segment.
    tail = before.rstrip()
    segment = tail[:-2].rstrip() if tail.endswith('::') else ''
    segment = segment[_word_start(segment):]
    if (before.rstrip().endswith('#') or (segment and segment not in RUST_KEYWORDS)
            or (enclosing and _inside_other_macro(code, call_start))):
        return False
    # In a module file the scope of the including or parent file, which the step does not read, may
    # bind the macro's name or `std` itself.
    if child_module:
        return False
    if qualifier is not None and qualifier['crate'] == 'alloc' and name not in ALLOC_MACROS:
        return False
    if qualifier is not None and _standard_path(code, qualifier, call_start, strict=True):
        return True
    # A `#[macro_export]` macro of a module file (`mod child;`) sits in the crate root's scope,
    # where it shadows the standard macro of the same name.
    if ('::' in call or qualifier is not None or _macro_use_elsewhere(code) or _declares_module_file(code)
            or _import_visible(code, name, call_start, True)):
        return False
    return _is_data_macro(code, call, extra, call_start)


def _names_binding(code, name, position):
    """Whether `name` may be a variable rather than a function at `position`: a `let` before it
    binds the name (`let f = scan;`), or a function or closure parameter anywhere has the name.
    Calling a variable runs whatever it holds, which the step cannot see."""
    first_let = _binding_names(code)[0].get(name)
    return (first_let is not None and first_let < position) or name in _binding_names(code)[1]


@functools.lru_cache(maxsize=64)
def _binding_names(code):
    """The names that `let` patterns bind, each with the offset of its first `let`, and the names
    that a parameter (`name:`) or a closure parameter list holds anywhere in `code`."""
    lets = {}
    for binding in re.finditer(r'\blet\s([^=;]+)=', code):
        for name in re.findall(r'(?<![\w#])(?:r#)?([^\W\d]\w*)', binding[1]):
            lets.setdefault(name, binding.start())
    # A loop label (`'outer:`) binds no value.
    parameters = set(re.findall(r'(?<![\w#\'])(?:r#)?([^\W\d]\w*)\s*:(?!:)', code))
    for closure in CLOSURE_PARAMETERS.finditer(code):
        parameters.update(re.findall(r'(?<![\w#])(?:r#)?([^\W\d]\w*)', closure[1]))
    return lets, frozenset(parameters)


@functools.lru_cache(maxsize=64)
def _argument_counts(code):
    """The number of arguments of each call, by the offset of the call. A trailing comma leaves an
    empty span that is not an argument."""
    counts = {}
    for _, _, first, last, position in _call_argument_spans(code):
        if code[first:last].strip():
            counts[position] = counts.get(position, 0) + 1
    return counts


def _discarded_plain_call(code, call, call_start):
    """Whether the call `call` at `call_start` is a plain function call (no method, macro or path)
    with one argument, is a statement of its own that ends with `;` and drops its result
    (`parse(t);`, `let _ = parse(t);`), is not a path call or reader, and is a function that
    `_proven_non_reading_function` proves. A call without the `;` may be the value of a block that
    a `return` or a binding takes."""
    if ('::' in call or _is_path_call(call) or is_path_reader(code, call, call_start)
            or _inside_other_macro(code, call_start) or _names_binding(code, call, call_start)):
        return False
    # The call's name may be a raw identifier (`r#parse(t);`).
    before = re.sub(r'\br#\Z', '', _compact_before(code, call_start, 1000))
    before = re.sub(r'\blet\s+_\s*=\s*\Z', '', before.rstrip()).rstrip()
    # Attributes on the statement (`#[cfg(unix)] parse(t);`) decide only whether it runs.
    before = re.sub(r'(?:#\s*\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*)+\Z', '', before).rstrip()
    if before and before[-1] not in '{};':
        return False
    opening = CALL_ARGUMENTS.match(code, call_start)
    if opening is None or opening['macro'] or opening['open'] != '(':
        return False
    end = _closing(code, opening.end(), '(', ')')
    if end is None or not re.match(r'\s*;', code[end:]):
        return False
    if _argument_counts(code).get(call_start) != 1:
        return False
    return _proven_non_reading_function(code, call, call_start)


def _proven_non_reading_function(code, name, position, visited=None):
    """Whether the unqualified call of `name` at `position` is proven not to reach a path, the
    filesystem or a process: `_name_only_called` holds for the name, it resolves to a free function
    of this file at `position`, and `_body_proven_non_reading` proves every function of that name in
    the file, since a `cfg` may compile out the one the call resolves to. Anything else, such as a
    method, a path, an alias, an import, a constructor or a function of another file, is a possible
    read. `visited` holds the functions already being proved, which recursion reaches again."""
    name = name.strip()
    if (not re.fullmatch(r'[^\W\d]\w*', name) or name in RUST_KEYWORDS or _is_path_call(name)
            or FILESYSTEM_READ_CALL.search(name) or not _name_only_called(code, name)):
        return False
    if not (_local_function_binds(code, name, position) or _parent_function_binds(code, name, position)):
        return False
    if visited is None:
        return _declarations_proven(code, name, _CHILD_MODULE[0])
    return all(_body_proven_non_reading(code, function, visited) for function in _function_declarations(code, name))


@functools.lru_cache(maxsize=4096)
def _declarations_proven(code, name, child_module):
    """Whether `_body_proven_non_reading` proves every function named `name` in `code`, starting a
    new proof, so that each name is proved once per file and per value of `child_module`, which the
    macro checks in the bodies read."""
    visited = set()
    return all(_body_proven_non_reading(code, function, visited) for function in _function_declarations(code, name))


@functools.lru_cache(maxsize=4096)
def _name_only_called(code, name):
    """Whether every mention of `name` in `code` declares a function (`fn name`), calls it
    unqualified (`name(`, `name::<`), names a method or field (`.name`), calls a path that ends in it
    (`a::name(`), or imports it unrenamed from the file itself (`use super::name;`, `use self::name;`).
    Any other mention (a `let`, a parameter, a `for` or `match` pattern, a closure parameter, an
    import from elsewhere or under another name, a value) may bind the name to something else."""
    for mention in re.finditer(r'(?<![\w#])(?:r#)?' + re.escape(name) + r'\b', code):
        before, after = _compact_before(code, mention.start(), 60), code[mention.end():mention.end() + 200]
        if (re.search(r'\bfn\Z', before) or before.endswith('.')
                or (re.match(r'\s*(?:\(|::\s*<)', after) and (not before.endswith('::') or re.match(r'\s*\(', after)))
                or (re.search(r'\buse\s+(?:::\s*)?(?:self|super)\s*::\Z', before) and re.match(r'\s*;', after))):
            continue
        return False
    return True


@functools.lru_cache(maxsize=64)
def _imports_from_other_files(code):
    """Whether a `use` in `code` may bring in an item of another file, such as a trait that adds a
    method to a standard type: anything but one item or a glob of the current module
    (`self::name`, `self::*`), one item or a glob of the parent module from inside an inline module
    of this file (`super::*`), or a path through `std`, `core` or `alloc` when the file declares or
    imports nothing of that name. At the top of a file the parent module is another file."""
    for use in re.finditer(r'\buse\b([^;]*);', code):
        inline = any(_block_is(code, brace, 'mod') for brace in _block_scopes(code, use.start()))
        for path, _ in _use_bindings(use[1]):
            path = re.sub(r'\s+', '', path).removeprefix('::')
            if re.fullmatch(r'self::(?:r#)?(?:\w+|\*)', path) or (
                    inline and re.fullmatch(r'super::(?:r#)?(?:\w+|\*)', path)):
                continue
            crate = re.match(r'(std|core|alloc)::', path)
            if crate is None or _shadows_standard_crate(code, crate[1]):
                return True
    return False


@functools.lru_cache(maxsize=64)
def _includes_code(code):
    """Whether `code` includes another file's code: an `include!` invocation, or an import of the
    `include` macro under any name (`use std::include as load;`)."""
    return re.search(r'\binclude\s*!', code) is not None or any(
        re.sub(r'\s+', '', path).split('::')[-1].removeprefix('r#') == 'include'
        for use in re.finditer(r'\buse\b([^;]*);', code) for path, _ in _use_bindings(use[1]))


# An `include!` argument that is one string literal, and one under `OUT_DIR`, from after the opening
# delimiter.
LITERAL_INCLUDE_ARGUMENT = re.compile(r'\s*' + _LITERAL + r'\s*,?\s*[)\]}]')
OUT_DIR_INCLUDE_ARGUMENT = re.compile(r'\s*concat\s*!\s*\(\s*env\s*!\s*\(\s*(?P<variable>"[^"]*")\s*\)\s*,\s*'
                                      r'(?P<rest>"[^"]*")\s*,?\s*\)\s*,?\s*[)\]}]')


@functools.lru_cache(maxsize=64)
def _includes_unresolved(code, text):
    """Whether `code` (the blanked `text`) may include a file that the module graph does not
    resolve: it imports the `include` macro under another name (`use std::include as load;`), or
    invokes the standard `include!` with anything but one string literal
    (`include!(concat!("tests/", "table.rs"))`) or a path under `OUT_DIR`, which holds no tracked
    file."""
    for call in re.finditer(r'(?<![\w#])(?:r#)?include\s*!\s*[(\[{]', code):
        before = _compact_before(code, call.start(), 200)
        # Another path names another macro (`fixtures::include!`), as for the module graph.
        if before.endswith('::') and not re.search(r'(?<![\w:])(?:::\s*)?(?:r#)?(?:std|core)\s*::\Z', before):
            continue
        if LITERAL_INCLUDE_ARGUMENT.match(code, call.end()):
            continue
        # `concat!(env!("OUT_DIR"), "/gen.rs")` with no parent step or escape in the second literal.
        generated = OUT_DIR_INCLUDE_ARGUMENT.match(code, call.end())
        if (generated and text[generated.start('variable'):generated.end('variable')] == '"OUT_DIR"'
                and not re.search(r'\.\.|\\', text[generated.start('rest'):generated.end('rest')])):
            continue
        return True
    return any(re.sub(r'\s+', '', path).split('::')[-1].removeprefix('r#') == 'include'
               and bound.removeprefix('r#') != 'include'
               for use in re.finditer(r'\buse\b([^;]*);', code) for path, bound in _use_bindings(use[1]))


@functools.lru_cache(maxsize=64)
def _file_keeps_standard_types(code):
    """The file-wide part of `_standard_types`: `code` declares and imports nothing under a standard
    type's name or under `std`, `core` or `alloc` (`mod alloc;`, which a standard macro's path
    then names), imports nothing that `_imports_from_other_files` flags and uses no `include!`."""
    names = r'(?:' + STANDARD_TYPE_NAMES + r'|std|core|alloc)'
    return not (re.search(r'\b(?:struct|enum|union|type|trait|mod|(?<!extern\s)crate)\s+(?:r#)?' + names + r'\b'
                          r'|\bextern\s+crate\s+\w+\s+as\s+(?:r#)?' + names + r'\b'
                          # A value may take a primitive type's name (`static u8: Probe`).
                          r'|\b(?:static|const|fn|let)\s+(?:(?:mut|ref)\s+)*(?:r#)?' + STANDARD_TYPE_NAMES + r'\b'
                          r'|[(,|]\s*(?:mut\s+)?(?:r#)?' + STANDARD_TYPE_NAMES + r'\s*:(?!:)', code)
                or _includes_code(code)
                # An attribute macro on any item may emit a function that shadows the helper.
                or not _builtin_attributes(code)
                or any(re.fullmatch(names, bound) for use in re.finditer(r'\buse\b([^;]*);', code)
                       for _, bound in _use_bindings(use[1]))
                or _imports_from_other_files(code)
                # A macro other than a standard one may declare a function in the caller's scope that
                # shadows the file's helper (`support::declare_check!();`).
                # A macro the file defines or imports may take a standard macro's name.
                or _defined_macros(code) or _macro_use_elsewhere(code)
                # A keyword before a negation (`if !(enabled)`) is not a macro.
                or any(macro and call.strip() not in RUST_KEYWORDS and (call.split('::')[-1].strip() not in KNOWN_MACROS
                                  or call.split('::')[-1].strip() in _imports(code)
                                  or ('::' in call and not STANDARD_PATH.match(_without_keyword(call)))
                                  or not _raw_macro_path_standard(code, call, start)
                                  # A module file may export a macro under a standard name.
                                  or ('::' not in call and _declares_module_file(code)))
                       for call, macro, _, _, start in _call_argument_spans(code)))


def _raw_macro_path_standard(code, call, start):
    """Whether the path before a macro `call` at `start` that the scanner left out of `call` is
    none or a standard one: a raw name leaves its path out (`support::r#dbg!` gives `dbg`), and
    only `r#name` alone or through `std`, `core` or `alloc` names the standard macro."""
    before = _compact_before(code, start)
    raw = re.search(r'(?<![\w#])r#\Z', before)
    if raw is not None:
        before = before[:raw.start()]
    if re.search(r'\w\s*::\s*\Z', before) is None:
        return True
    return (raw is not None and '::' not in call
            and re.search(r'(?<![\w:])(?:::\s*)?(?:std|core|alloc)\s*::\s*\Z', before) is not None)


def _without_keyword(call):
    """The call path `call` without a keyword that the scanner read as its first segment
    (`return ::std::assert` gives `::std::assert`)."""
    keyword = re.match(r'\s*(\w+)\s*(?=::)', call)
    return call[keyword.end():] if keyword is not None and keyword[1] in RUST_KEYWORDS else call


def _standard_types(code, signature):
    """Whether every parameter and the return type in the function signature `signature` (the text
    from the name to the body) is a string, a byte slice, a number, a `bool` or a `char`, borrowed or
    not, so that no method or operator of another type can run on them, and `code` declares or
    imports nothing under any of those names (`use probe::Probe as String;`) and nothing that
    `_imports_from_other_files` flags, since an imported trait can add a method of a standard name to a
    standard type (`str` has no `iter`, and an imported trait may supply one), and includes no
    other file (`include!`), whose items the step does not read."""
    if not _file_keeps_standard_types(code):
        return False
    match = re.fullmatch(r'\s*\((?P<parameters>[^()]*)\)(?P<rest>[^{}]*)', signature)
    # After the parameters: nothing, or `-> <result>`, with any spaces around them.
    rest = match['rest'].lstrip() if match else ''
    if match is None or (rest and not rest.startswith('->')) or rest == '->':
        return False
    result = rest[2:].strip() or rest[-1:]
    types = [parameter.split(':', 1)[1] if ':' in parameter else '' for parameter in match['parameters'].split(',')
             if parameter.strip()]
    if result:
        types.append(result)
    # A `&mut` parameter may carry the argument out of the call (`save("../", &mut path)`).
    return all(re.fullmatch(r"\s*(?:&\s*(?:'\w+\s*)?)?(?:\[\s*u8\s*\]|" + STANDARD_TYPE_NAMES + r")\s*", kind)
               for kind in types)


@functools.lru_cache(maxsize=64)
def _item_names(code):
    """The names that a `const`, `static`, `struct`, `enum` or `union` item or a `use` in `code`
    binds: a pattern with such a name (`let policy = policy;` with a unit struct `policy`) names
    the item and binds nothing."""
    names = set(re.findall(r'\b(?:const|static|struct|enum|union)\s+(?:mut\s+)?(?:r#)?([^\W\d]\w*)', code))
    names.update(bound for use in re.finditer(r'\buse\b([^;]*);', code) for _, bound in _use_bindings(use[1]))
    return frozenset(names)


def _only_builtin_attributes(code, start):
    """Whether the item at `start` (after its attributes, visibility and qualifiers) carries only
    built-in attributes that do not change it: an attribute macro, also one that `cfg_attr`
    applies, may replace the item or use its contents in any way."""
    # The shortened text ends without the space before the item's keyword.
    before = _compact_before(code, start, 2000)
    attributes = re.search(r'((?:#\s*\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*)*)(?:pub(?:\s*\([^)]*\))?(?:\s+|\Z))?'
                           r'(?:(?:const|async|unsafe|extern(?:\s+"[^"]*")?)(?:\s+|\Z))*\Z', before)
    # A `]` just before the attributes ends one the pattern could not read whole: one longer than
    # the shortened text, or one with deeper brackets.
    return not before[:attributes.start()].rstrip().endswith(']') and _builtin_attributes(attributes[1])


def _builtin_attributes(text):
    """Whether every attribute in `text` is a built-in one that does not change its item. An
    attribute that the pattern cannot read whole (deeper brackets) is not."""
    attributes = list(re.finditer(r'#\s*(?:!\s*)?\[(?:[^\[\]]|\[[^\[\]]*\])*\]', text))
    return len(attributes) == len(re.findall(r'#\s*(?:!\s*)?\[', text)) and all(
        re.fullmatch(r'#\s*!?\s*\[\s*(?:allow|warn|deny|forbid|expect|inline|must_use|cold|doc|cfg|test|should_panic|ignore|repr)\s*'
                     r'(?:[(=](?:[^\[\]]|\[[^\[\]]*\])*)?\]', attribute[0]) for attribute in attributes)


def _body_proven_non_reading(code, function, visited):
    """Whether the body of the declared free function `function` is proven not to reach a path:
    the function is not an associated function, `_standard_types` holds for its signature, the body
    names no type, constant or constructor (no identifier that starts with a capital letter), no
    path (`a::b`), no item or `unsafe` block and no call of an indexed or parenthesized value, every macro is
    a standard one that only builds a value or asserts, every method is one of DATA_METHODS that the
    file does not declare, every other call is a function that `_proven_non_reading_function`
    proves, and every name used as a value is a parameter or a local binding. Values in such a body have standard
    types only, so the standard methods and operators on them run no code of the file or of another."""
    if function.start() in visited:
        return True
    # A long chain of calls is not proved, which keeps the recursion well inside Python's limit.
    if len(visited) >= PROOF_FUNCTION_LIMIT:
        return False
    visited.add(function.start())
    blocks = _block_scopes(code, function.start())
    if blocks and _block_is(code, blocks[-1], 'impl|trait'):
        return False
    # A macro around the declaration (`wrap!(fn check(...) {...})`) may emit any other function.
    if not _only_builtin_attributes(code, function.start()) or _inside_other_macro(code, function.start()):
        return False
    body = _function_body_open(code, function.end())
    if body is None:
        return False
    end = _closing(code, body, '{', '}')
    if end is None:
        return False
    signature, inner = code[function.end():body - 1], code[body:end - 1]
    if not _standard_types(code, signature):
        return False
    if re.search(r'(?<![\w#\'])(?:r#)?[A-Z]|::|[\])]\s*\(|\b(?:unsafe|impl|struct|enum|union|trait|extern|static|const'
                 r'|mod|use|macro_rules)\b', inner):
        return False
    if any(call['macro'] and not _strict_data_macro(code, call['call'], HELPER_MACROS, body + call.start(), False)
           for call in CALL_ARGUMENTS.finditer(inner)):
        return False
    # Every name the body uses as a value is a parameter or a local binding: an item of the file or
    # of another (a function passed as a value, a lowercase `static`) may have any type.
    lets, parameters = _binding_names(signature + ';' + inner)
    local = set(lets) | parameters | {name for pattern in _for_patterns(inner)
                                      for name in re.findall(r'(?<![\w#])(?:r#)?([^\W\d]\w*)', pattern)}
    # A pattern name that a `const` or `static` of the file, or an import, also binds names that
    # item (`if let policy = policy` with a constant `policy`), not a new local.
    local -= _item_names(code)
    # A `let` or loop binding of a function's name may end with its block
    # (`{ let visit = 0; } p.split('x').any(visit)`), after which the name is the function again, so
    # such a name counts as a value of the file. A parameter is in scope in the whole body.
    local -= set(re.findall(r'\bfn\s+(?:r#)?(\w+)', code)) - parameters
    # A string prefix (`b"..."`, `r#"..."#`) is not a name.
    for word in re.finditer(r'(?<![\w#.\'])(?:r#)?([^\W\d]\w*)\b(?!["#])', inner):
        if (word[1] not in local and word[1] not in BODY_KEYWORDS and not re.fullmatch(STANDARD_TYPE_NAMES, word[1])
                and not re.match(r'\s*(?:[(!]|::\s*<)', inner[word.end():])
                and not re.search(r'\bfn\s*\Z', inner[:word.start()])):
            return False
    for call in BODY_CALL.finditer(inner):
        name = call['name']
        before = inner[:call.start()].rstrip()
        if name in RUST_KEYWORDS or name in ('for', 'loop', 'fn') or re.search(r'\bfn\s*\Z', before):
            continue
        if before.endswith('.'):
            # In a file that another file may declare or include as a module, a trait of that file
            # may supply the method.
            if name not in DATA_METHODS or _method_declarations(code, name) or _CHILD_MODULE[0]:
                return False
        elif not _proven_non_reading_function(code, name, body + call.start(), visited):
            return False
    return True


def _import_reads(code, name, position, plain_unknown=True, visited=None):
    """Whether a `use` visible at `position` that binds `name` (`use io::scan;`, `use self::scan as
    probe;`, or a glob) may bring in a function that reaches the filesystem: one that the file
    declares with such a body, or one the step cannot find in the file. Without `plain_unknown`, a
    glob or an import that keeps the item's name (`use helpers::parse;`) and that the step cannot
    resolve in the file does not count, as for any other function of another file. `visited` holds
    the functions already being checked, which an import cycle reaches again."""
    visited = set() if visited is None else visited
    at = _block_scopes(code, position)
    imports = _imports(code)
    candidates = list(imports.get(name, ())) + (list(imports.get('*', ())) if plain_unknown else [])
    for start, renamed, path in candidates:
        scopes = _block_scopes(code, start)
        if at[:len(scopes)] != scopes or not all(
                not _block_is(code, brace, 'mod') or _module_globs_parent(code, brace) for brace in at[len(scopes):]):
            continue
        functions = _path_declarations(code, path, start) if not path.endswith('*') else ()
        if not functions and (renamed or plain_unknown):
            return True
        # A renamed target is checked without trusting calls the step cannot resolve, since a
        # wrapper may pass the value on to a function of another file.
        if any(_function_body_reads_path(code, function, visited, filesystem_only=not renamed) for function in functions):
            return True
    return False


def _path_declarations(code, path, start):
    """The function declarations of the file that the imported `path` at `start` names: a bare name
    or `self::name` in the import's scope, `super::name` in the scope around the import's inline
    module, or `module::name` inside an inline module of that name; otherwise none."""
    segments = [segment.strip().removeprefix('r#') for segment in path.split('::')]
    if len(segments) == 1 or segments[:-1] == ['self']:
        return _local_function_binds(code, segments[-1], start) or _parent_function_binds(code, segments[-1], start)
    if segments[:-1] == ['super']:
        modules = [brace for brace in _block_scopes(code, start) if _block_is(code, brace, 'mod')]
        return (_local_function_binds(code, segments[-1], modules[-1]) or _parent_function_binds(
            code, segments[-1], modules[-1])) if modules else ()
    if len(segments) != 2 or segments[0] in ('self', 'super', 'crate') or not re.search(
            r'\bmod\s+(?:r#)?' + re.escape(segments[0]) + r'\s*\{', code):
        return ()
    # Only a function directly in the module; a re-export or a nested function stays unresolved.
    return tuple(function for function in _function_declarations(code, segments[-1])
                 if (scopes := _block_scopes(code, function.start()))
                 and re.search(r'\bmod\s+(?:r#)?' + re.escape(segments[0]) + r'\s*\Z', _compact_before(code, scopes[-1], 200)))


@functools.lru_cache(maxsize=64)
def _literal_braces(code, text):
    """Whether a string literal of the file that is not raw holds an escape of FORMAT_ESCAPE, and
    the names that follow a `{` in any literal, read once per file."""
    escapes, names = False, set()
    for literal in STRING_LITERAL.finditer(code):
        token = text[literal.start():literal.end()]
        escapes = escapes or (not re.match(r'[bc]?r', token) and FORMAT_ESCAPE.search(token) is not None)
        names.update(re.findall(r'\{\s*(?:r#)?(\w+)', token))
    return escapes, frozenset(names)


def _hidden_captures(code, text, name, start, end):
    """Whether a string literal between `start` and `end` may capture `name` where format_captures
    does not look: a literal that is not raw and spells a character with a hexadecimal or Unicode
    escape (`"\\x7bname}"`, `"{\\x74}"`), whose captures the step does not decode, a capture of
    `name` with spaces in it (`{name }`), or a capture of `name` (`{name}`, `{name:?}`) inside the
    arguments of a macro other than the standard assert, print and value macros, which may pass the
    literal on to `format!`. A standard macro is one that the strict check of `_is_data_macro`
    accepts."""
    escapes, braced = _literal_braces(code, text)
    if not escapes and name not in braced:
        return False
    # A brace before the capture may close an escaped pair (`"{{{name}}}"`), so it is not skipped.
    capture = re.compile(r'\{\s*(?:r#)?' + re.escape(name) + r'\s*[:}]')
    spaced = re.compile(r'\{(?:\s+(?:r#)?' + re.escape(name) + r'\b\s*|(?:r#)?' + re.escape(name) + r'\s+)[:}]')
    for literal in STRING_LITERAL.finditer(code, start, end):
        if not re.match(r'[bc]?r', text[literal.start():literal.end()]) and FORMAT_ESCAPE.search(
                text, literal.start(), literal.end()):
            return True
        if spaced.search(text, literal.start(), literal.end()):
            return True
        if capture.search(text, literal.start(), literal.end()) and any(
                not _is_data_macro(code, call, HELPER_MACROS | STRICT_DATA_MACROS, call_start=position)
                for _, _, call, _, position, _ in _enclosing_arguments(code, literal.start(), macros_only=True)):
            return True
    return False


def _only_passed_to_plain_calls(code, text, name, start, end):
    """Whether every use of `name` between `start` and `end` is a `len` or `is_empty` call on it or
    an argument of an assert or print macro that `_data_macro_argument` accepts or the whole
    argument of a call that `_discarded_plain_call` accepts, and no string literal there captures
    it."""
    if (any(captured == name and start <= position < end for captured, position in format_captures(code, text))
            or _hidden_captures(code, text, name, start, end)):
        return False
    use = re.compile(NAME_USE + r'(?:r#)?' + re.escape(name) + r'\b')
    # The positions of the uses that are the whole argument of an accepted call.
    accepted = set()
    for call, macro, first, last, call_start in _call_argument_spans(code):
        argument = re.fullmatch(r'\s*(?:&\s*)?((?:r#)?' + re.escape(name) + r')\s*', code[first:last])
        if start <= first < end and argument and (
                _data_macro_argument(code, call, call_start, first, last) if macro
                else _discarded_plain_call(code, call.strip(), call_start)):
            accepted.add(first + argument.start(1))
    # A `len` or `is_empty` call reads only the size.
    return all(found.start() in accepted or ((size := TABLE_SIZE.match(code, found.end()))
                                             and _standard_method(code, size['call'])
                                             and not _inside_other_macro(code, found.start()))
               for found in use.finditer(code, start, end))


def _is_path_call(name):
    """Whether `name` matches a known path, filesystem, or process call."""
    return PATH_CALL.search(name) is not None or FILESYSTEM_CALL.search(name) is not None


def _chained_path_call(code, first):
    """Whether a method chained onto the call with an argument at `first` may use a path: a path
    method, or a method that the file declares in an `impl` or `trait` with a body that reaches the
    filesystem (`make(p).run()`)."""
    end = _closing(code, first, '(', ')')
    # The receiver starts at the call's name; grouping parentheses around it (`(make(p)).run()`)
    # do not end the chain, and the parentheses of an enclosing call or macro do.
    before = code[max(0, first - 201):first - 1]
    name = _path_start(before.rstrip(), raw=True)
    begin = first - 1 - (len(before) - name if name is not None else 0)
    while end is not None:
        while (closing := re.compile(r'\s*\)').match(code, end)) is not None:
            opening = len(code[:begin].rstrip()) - 1
            # A `(` after a name, `!`, `>`, `]` or `)` opens a call's arguments, not a group.
            if opening < 0 or code[opening] != '(' or re.search(r'[\w!>\])]\Z', code[:opening].rstrip()):
                break
            end, begin = closing.end(), opening
        chained = CHAINED_METHOD.match(code, end)
        if chained is None:
            # An index, `?` or field after the call does not end the chain (`id(p)[..].probe()`); a
            # field at the end of the chain (`wrap(p).0`) calls nothing.
            postfix = re.compile(r'(?:\s*(?:\[[^\[\]]*\]|\?|\.\s*\w+\b(?!\s*[(:])))+(?=\s*\.\s*(?:r#)?\w+\s*(?:::\s*<[^;{}]*?>\s*)?\()'
                                 ).match(code, end, end + 300)
            if postfix is None:
                break
            chained = CHAINED_METHOD.match(code, postfix.end())
            if chained is None:
                return True
        if (_is_path_call(chained['name']) or FILESYSTEM_READ_CALL.search(chained['name'])
                or any(_function_body_reads_path(code, function, set(), filesystem_only=True)
                       for function in _method_declarations(code, chained['name']))):
            return True
        end = _closing(code, chained.end(), '(', ')')
    return False


def _parent_function_binds(code, name, position):
    """The declarations directly in the parent scope of an inline module that imports `name`
    from its parent."""
    call_scope = _block_scopes(code, position)
    for brace in reversed(call_scope):
        if not _inline_module(code, brace):
            continue
        end = _closing(code, brace + 1, '{', '}') or len(code)
        imported = False
        for use in re.finditer(r'\buse\b([^;]*);', code[brace + 1:end]):
            scope = _block_scopes(code, brace + 1 + use.start())
            if call_scope[:len(scope)] != scope:
                continue
            for path, bound in _use_bindings(use[1]):
                path = re.sub(r'\s+', '', path)
                if bound == name and path != 'super::' + name:
                    return ()
                if bound in ('*', name) and path == 'super::' + bound:
                    imported = True
        if imported:
            parent_scope = _block_scopes(code, brace)
            return tuple(function for function in re.finditer(r'\bfn\s+(?:r#)?' + re.escape(name) + r'\b', code)
                         if _block_scopes(code, function.start()) == parent_scope)
        break
    return ()


def _function_body_open(code, start):
    """The offset just past the `{` that opens the body of the function whose signature continues
    at `start`, or None when a `;` ends the declaration first. Braces inside parentheses, brackets
    or generic arguments (`-> Flag<{ 1 }>`) are part of the signature."""
    # The open delimiters; a `>` closes only a `<`, so a shift inside brackets (`[u8; 4 >> 1]`)
    # does not end a generic argument list.
    open_delimiters = []
    index = start
    while index < len(code):
        char = code[index]
        if char in '([' or (char == '<' and (not open_delimiters or open_delimiters[-1] == '<')):
            open_delimiters.append(char)
        elif char in ')]':
            while open_delimiters and open_delimiters.pop() == '<':
                pass
        elif char == '>' and code[index - 1] not in '-=' and open_delimiters and open_delimiters[-1] == '<':
            open_delimiters.pop()
        elif char == '{':
            if not open_delimiters:
                return index + 1
            # Skip the braced argument.
            index = _closing(code, index + 1, '{', '}')
            if index is None:
                return None
            continue
        elif char == ';' and not open_delimiters:
            return None
        index += 1
    return None


def _function_body_reads_path(code, function, visited, filesystem_only=False):
    """Whether the declared function's body may construct or use a path. With `filesystem_only`,
    whether it may reach the filesystem or a process: building a path string does not count."""
    if function.start() in visited:
        return False
    # A long chain of calls counts as a read, which keeps the recursion well inside Python's limit.
    if len(visited) >= PROOF_FUNCTION_LIMIT:
        return True
    visited.add(function.start())
    body = _function_body_open(code, function.end())
    if body is None:
        return True
    end = _closing(code, body, '{', '}')
    if end is None:
        return True
    inner = code[body:end - 1]
    if (FILESYSTEM_BODY_NAME if filesystem_only else PATH_BODY_NAME).search(inner):
        return True
    # The strict check of every macro in the body: one that the body names through another path or
    # imports (`checks::assert!`) may read its arguments. Each macro is checked, so the macros
    # around one need no second check against a narrower list.
    # Tokens inside the standard `stringify!` become text and do not run.
    if any(call['macro'] and not _strict_data_macro(code, call['call'], HELPER_MACROS, body + call.start(), False)
           and not any(_strict_data_macro(code, around, frozenset(('stringify',)), start, False)
                       and around.split('::')[-1].strip() == 'stringify'
                       for _, _, around, _, start, _ in _enclosing_arguments(code, body + call.start(), True))
           for call in CALL_ARGUMENTS.finditer(inner)):
        return True
    # A call of an indexed or parenthesized value (`VERIFY[0](p)`) is a call the scanner does not name.
    if re.search(r'[\])]\s*\(', inner):
        return True
    for call in BODY_CALL.finditer(inner):
        name = call['name']
        before = inner[:call.start()].rstrip()
        if FILESYSTEM_CALL.search(name) or FILESYSTEM_READ_CALL.search(name):
            return True
        if not before.endswith('.') and name in _filesystem_aliases(code):
            return True
        if not filesystem_only and _is_path_call(name):
            return True
        if name in RUST_KEYWORDS or name in ('for', 'loop', 'fn'):
            continue
        # With `filesystem_only`, unresolved functions are treated as data.
        if before.endswith('.'):
            functions = _method_declarations(code, name)
            if not functions:
                continue
        elif before.endswith('::'):
            if not filesystem_only:
                return True
            functions = _function_declarations(code, name)
        else:
            position = body + call.start()
            functions = _local_function_binds(code, name, position) or _parent_function_binds(code, name, position)
            # A `let` alias of a path (`let f = scan;`) may call what the path names, and a visible
            # import of the name (`use self::scan as walk;`) may supply the function; every such
            # target is checked, since a `cfg` or a reassignment decides which one runs, and one the
            # step cannot resolve may reach the filesystem.
            at = _block_scopes(code, position)
            alias_pattern = re.compile(r'\blet\s+(?:mut\s+)?(?:r#)?' + re.escape(name)
                                       + r'\s*(?::[^=;]+)?=\s*(?:r#)?(\w+(?:\s*::\s*(?:r#)?\w+)*)\s*;')
            identifier = re.compile(r'(?<![\w#])(?:r#)?' + re.escape(name) + r'\b')
            for binding in re.finditer(r'\blet\s([^=;]+)=', inner[:call.start()]):
                if (not identifier.search(binding[1])
                        or at[:len(scopes := _block_scopes(code, body + binding.start()))] != scopes):
                    continue
                alias = alias_pattern.match(inner, binding.start())
                # A binding other than a plain alias (`let (f,) = (scan,);`) holds what the step
                # cannot resolve.
                targets = _path_declarations(code, alias[1], body + alias.start()) if alias else ()
                if not targets:
                    return True
                functions = tuple(functions) + tuple(targets)
            if _import_reads(code, name, position, plain_unknown=False, visited=visited):
                return True
        if not functions and not filesystem_only:
            return True
        if any(_function_body_reads_path(code, declared, visited, filesystem_only) for declared in functions):
            return True
    return False


@functools.lru_cache(maxsize=4096)
def _function_declarations(code, name):
    """The function declarations with `name` anywhere in the file."""
    return tuple(re.finditer(r'\bfn\s+(?:r#)?' + re.escape(name) + r'\b', code))


def _block_header(code, brace):
    """The header of the block that opens at `brace`: the text back to the previous `{`, `}` or `;`
    outside parentheses and brackets, without the text inside them (`impl Scanner<[u8; 1]>` keeps
    `impl Scanner<>`, and `fn f(x: impl Read)` keeps `fn f()`). A braced const argument in the
    generic arguments (`impl Scanner<{ 1 + 1 }>`) is skipped too: a `}` followed by `>` or `,`
    closes one."""
    depth = 0
    kept = []
    index = brace - 1
    while index >= 0:
        char = code[index]
        if char == '}' and (depth or re.match(r'\s*[>,]', code[index + 1:brace])):
            depth += 1
        elif char in ')]':
            depth += 1
        elif char in '([' and depth:
            depth -= 1
        elif char == '{' and depth:
            depth -= 1
        elif depth == 0 and char in '{};':
            break
        elif depth == 0:
            kept.append(char)
        index -= 1
    return ''.join(reversed(kept))


@functools.lru_cache(maxsize=4096)
def _item_start(code, brace):
    """The offset where the item or statement whose block opens at `brace` starts, its attributes
    included: just after the previous `{`, `}` or `;` outside parentheses and brackets, skipping
    braced const arguments as `_block_header` does."""
    depth = 0
    index = brace - 1
    while index >= 0:
        char = code[index]
        if char == '}' and (depth or re.match(r'\s*[>,]', code[index + 1:brace])):
            depth += 1
        elif char in ')]':
            depth += 1
        elif char in '([' and depth:
            depth -= 1
        elif char == '{' and depth:
            depth -= 1
        elif depth == 0 and char in '{};':
            break
        index -= 1
    start = index + 1
    return start + len(code[start:brace]) - len(code[start:brace].lstrip())


def _block_is(code, brace, keywords):
    """Whether the block that opens at `brace` belongs to an item that starts with one of `keywords`.
    `fn` needs a name after it, since `fn(u8)` is a function pointer type."""
    keywords = keywords.replace('fn', r'fn\s+(?:r#)?\w+')
    return re.search(r'\b(?:' + keywords + r')\b', _block_header(code, brace)) is not None


def _method_declarations(code, name):
    """The function declarations with `name` directly inside an `impl` or `trait` block: a method
    call (`value.name(...)`) cannot call a free function."""
    return tuple(function for function in _function_declarations(code, name)
                 if (blocks := _block_scopes(code, function.start()))
                 and _block_is(code, blocks[-1], 'impl|trait'))


def _data_macro_argument(code, call, call_start, first, last, names=()):
    """Whether the argument from `first` to `last` of the macro `call` at `call_start` only shows or
    asserts a value: the macro passes the strict data-macro check and, when the argument is one of
    the two values that `assert_eq!`, `assert_ne!` or their debug forms compare, the other value is
    a literal, a `bool` or a number, one of `names`, or a call that `_proven_data_call` proves. A
    value of another type may compare with its own `PartialEq`, which can read the argument."""
    if not _is_data_macro(code, call, STRICT_DATA_MACROS, call_start=call_start):
        return False
    if call.split('::')[-1].strip() not in COMPARE_MACROS:
        return True
    spans = _macro_arguments(code).get(call_start, [])
    compared = spans[:2]
    if (first, last) not in compared:
        return (first, last) in spans
    return all(_plain_value(code, low, high, names) for low, high in compared if (low, high) != (first, last))


@functools.lru_cache(maxsize=64)
def _macro_arguments(code):
    """The argument spans of each macro invocation in `code`, by the offset of the invocation. A
    comma inside generic arguments (`make::<u8, u16>()`) does not end an argument; a span that
    differs from the plain scan's then matches no argument there, and the value counts as a read."""
    spans = {}
    for _, macro, low, high, offset in _call_argument_spans(code, track_generics=True):
        if macro:
            spans.setdefault(offset, []).append((low, high))
    return spans


def _plain_value(code, first, last, names=(), compared=True):
    """Whether the expression from `first` to `last` is a literal, a `bool` or a number, one of
    `names`, or a call that `_proven_data_call` proves, with any borrow, dereference or `!` before
    it, or (with `compared`) one `==` or `!=` of two such values."""
    depth = 0
    for operator in re.compile(r'[()\[\]{}]|(?<![=!<>])[=!]=(?!=)').finditer(code, first, last):
        if operator[0] in '([{':
            depth += 1
        elif operator[0] in ')]}':
            depth -= 1
        elif not depth:
            return (compared and _plain_value(code, first, operator.start(), names, False)
                    and _plain_value(code, operator.end(), last, names, False))
    value = re.compile(r'\s*(?:[&*!]+\s*)?').match(code, first, last).end()
    if PLAIN_VALUE.fullmatch(code, value, last) or (
            re.fullmatch(r'(?:r#)?(\w+)\s*', code[value:last]) and code[value:last].strip().removeprefix('r#') in names):
        return True
    call = re.compile(r'(\w+)\s*\(').match(code, value, last)
    if call is None:
        return False
    end = _closing(code, call.end(), '(', ')')
    return (end is not None and end <= last and CALL_CHAIN.match(code, end, last).end() == last
            and _proven_data_call(code, call[1], call.end(), call.start()))


def _proven_data_call(code, call, first, position):
    """Whether the call at `position`, whose argument list starts at `first`, is a plain function
    that `_proven_non_reading_function` proves, outside grouping parentheses, and only methods of
    DATA_METHODS that the file does not declare follow its result, without arguments. Any other
    method, an index, a `?` or a field after it counts as a possible read."""
    before = _compact_before(code, position)
    prefix = before.rstrip(' &')
    if before.endswith(('.', '::', '#')) or (prefix.endswith('(') and not CALL_PREFIX_END.search(prefix[:-1].rstrip())):
        return False
    if not _proven_non_reading_function(code, call, position):
        return False
    end = _closing(code, first, '(', ')')
    while end is not None:
        chained = CHAINED_METHOD.match(code, end)
        if chained is None:
            return re.match(r'\s*[\[?.]', code[end:end + 100]) is None
        end = _closing(code, chained.end(), '(', ')')
        if (end is None or '?' in chained[0] or code[chained.end():end - 1].strip()
                or chained['name'] not in DATA_METHODS or _method_declarations(code, chained['name'])):
            return False
    return False


def _is_pub(code, start):
    """Whether a `pub` visibility, with any restriction, comes right before the item at `start`."""
    before = _compact_before(code, start, 200)
    if before.endswith(')'):
        opening = before.rfind('(')
        # A restriction that reaches the start of the shortened text may follow a `pub` the text
        # cuts off, so the item counts as public.
        if opening < 0 or len(before) >= 200:
            return True
        before = before[:opening].rstrip()
    return re.search(r'(?<!\w)pub\Z', before) is not None


def _loop_passes_entries_to_plain_calls(code, text, use):
    """Whether the table reference `use` is what a `for` loop iterates, and the loop body uses the
    loop name only as the whole argument of plain function call statements that `_discarded_plain_call`
    accepts, such as `for t in TOKENS { parse(t); }`."""
    loop = re.search(r'\bfor\s+(?:&\s*)?(?:mut\s+)?(?:r#)?(?P<var>\w+)\s+in\s*(?:&\s*)?\Z', code[max(0, use.start() - 200):use.start()])
    opening = re.compile(r'(?:\s*\.\s*(?:iter|into_iter)\s*\(\s*\))?\s*\{').match(code, use.end())
    if loop is None or opening is None or not _standard_iteration(code, opening[0]):
        return False
    end = _closing(code, opening.end(), '{', '}')
    if end is None:
        return False
    return _only_passed_to_plain_calls(code, text, loop['var'], opening.end(), end - 1)


def _entry_bytes_are_data(code, text, start, end):
    """Whether the bytes of the table entry from `start` to `end` (`STEPS[0].as_bytes()`) go only to
    a data macro or a dropped plain call: they are an argument of an assert or print macro that
    `_data_macro_argument` accepts, one side of an `==` or `!=` that is the whole argument of one
    and whose other side is a value `_plain_value` accepts, the whole argument of a call
    that `_discarded_plain_call` accepts, or the whole initializer of a `let` whose name the rest of
    the block uses only that way (`let token = TOKENS[0].as_bytes(); fuzz(token);`). Bytes that
    reach any other call can be decoded back into a path."""
    prefix = re.compile(r'[\s&]*(?:(?:r#)?\w+\s*::\s*)*\Z')
    compared_prefix = re.compile(r'[=!]=[\s&]*(?:(?:r#)?\w+\s*::\s*)*\Z')
    # Only the arguments that hold the entry count, read from the file's argument index.
    for first, last, call, macro, call_start, _ in sorted(_enclosing_arguments(code, start)):
        if not (first <= start and end <= last):
            continue
        before, after = code[first:start], code[end:last]
        if prefix.match(before) and not after.strip():
            if macro:
                return _data_macro_argument(code, call, call_start, first, last)
            return _discarded_plain_call(code, call.strip(), call_start)
        # The other side of the comparison must be a plain value, since its `PartialEq` runs.
        operator = re.match(r'\s*[=!]=(?!=)', after)
        if macro and prefix.match(before) and operator:
            return (_plain_value(code, end + operator.end(), last)
                    and _is_data_macro(code, call, STRICT_DATA_MACROS, call_start=call_start))
        compared = compared_prefix.search(before)
        if macro and compared and not after.strip():
            return (_plain_value(code, first, first + compared.start())
                    and _is_data_macro(code, call, STRICT_DATA_MACROS, call_start=call_start))
    # A declared type other than a byte slice (`&dyn Probe`) may format or use the bytes its own way.
    binding = re.search(r"\blet\s+(?:mut\s+)?(?:r#)?(?P<name>\w+)\s*(?::\s*&\s*(?:'\w+\s*)?\[\s*u8\s*\]\s*)?"
                        r'=\s*&?\s*(?:(?:r#)?\w+\s*::\s*)*\Z',
                        code[max(0, start - 200):start])
    statement = re.match(r'\s*;', code[end:])
    blocks = _block_scopes(code, start)
    if binding is None or statement is None or not blocks:
        return False
    block_end = _closing(code, blocks[-1] + 1, '{', '}')
    if block_end is None:
        return False
    return _only_passed_to_plain_calls(code, text, binding['name'], end + statement.end(), block_end - 1)


@functools.lru_cache(maxsize=64)
def _declares_module_file(code):
    """Whether `code` declares a module in another file (`mod child;`)."""
    return re.search(r'\bmod\s+(?:r#)?\w+\s*;', code) is not None


@functools.lru_cache(maxsize=64)
def _name_uses(code):
    """The offsets of the uses of each name in `code` (see NAME_USE), a raw prefix included, read
    once per file."""
    uses = {}
    for use in re.finditer(NAME_USE + r'(?:r#)?(\w+)\b', code):
        uses.setdefault(use[1], []).append(use.start())
    return uses


@functools.lru_cache(maxsize=64)
def _capture_positions(code, text):
    """The positions of each name that format_captures finds in `code`, read once per file."""
    positions = {}
    for captured, position in format_captures(code, text):
        positions.setdefault(captured, []).append(position)
    return positions


def _captured_names(code, text):
    """The names that format_captures finds in `code`."""
    return _capture_positions(code, text).keys()


def _standard_method(code, name):
    """Whether a call of the method `name` on a table, an entry or a reference to one is the
    standard one: the file declares no method of that name and imports nothing from another file,
    since a trait for the array, `&str` or `&&str` would be picked before the inherent method, and
    the file holds nothing that `_file_keeps_standard_types` rejects, such as a macro that may
    generate such a trait. In a file that may be a module of another file or included by one, a
    trait of that other file may supply the method, so no method counts as the standard one."""
    return not _CHILD_MODULE[0] and not _method_declarations(code, name) and _file_keeps_standard_types(code)


def table_has_only_data_uses(code, text, table):
    """Whether the `const` or `static` string table is not `pub` and every reference to it reads only
    its size (`len`, `is_empty`), the size of one indexed entry (`len`, `is_empty`), the bytes of
    one indexed entry (`as_bytes`) that go only where `_entry_bytes_are_data` allows, or is a `for`
    loop that passes each entry whole to dropped plain calls proven not to read paths. A `pub` table
    can be used from other files, and so can a table outside a function body in a file that declares
    a module in another file (`mod child;`), since a child module sees its parent's private items,
    and any table in a file that includes another file (`include!`), since included code shares the
    scope it is included in, a function body included. Any other use (a
    binding, an import, a slice, a method or macro argument, a format capture, a use after a `let` of
    the same name) may append an entry to a path."""
    name = table['name']
    # A byte or C string entry is not a `str`, so a trait of the file or of another one can give
    # it its own `len` or `as_bytes`; only a `str` has those methods inherently.
    # The declared type must be an array or a slice of `&str`; a type such as `&dyn Inspect` has
    # methods of another file.
    declared = _declared_type(code[table.start():table.start('array')])
    if (_is_pub(code, table.start()) or re.search(r'(?<![\w#])[bc]r?#*"', table['array']) or declared is None
            or not re.fullmatch(r"\s*(?:&\s*(?:'static\s*)?)?\[\s*&\s*(?:'static\s*)?str\s*(?:;\s*\d[\w]*\s*)?\]\s*",
                                declared)):
        return False
    scopes = _block_scopes(code, table.start())
    # A macro or an attribute macro anywhere in the file may generate a reference to the table
    # that the file does not spell out.
    if (not _file_keeps_standard_types(code)
            or _inside_other_macro(code, table.start()) or not _only_builtin_attributes(code, table.start())
            # A table outside a function body is visible to a module in another file (`mod child;`),
            # and to the scope of a file that includes this one, which a module file may be.
            or (not any(_block_is(code, brace, 'fn') for brace in scopes)
                and (_CHILD_MODULE[0] or _declares_module_file(code)))):
        return False
    # An associated constant is used through its type (`Paths::STEPS`, `Self::STEPS`).
    if scopes and not _block_is(code, scopes[-1], 'fn') and _block_is(code, scopes[-1], 'impl|trait'):
        return False
    if name in _captured_names(code, text) or _hidden_captures(code, text, name, 0, len(code)):
        return False
    # Every reference of the name counts, a path through another module (`other::TOKENS`, which a
    # glob or an alias may make the same table) included.
    reference = re.compile(r'(?:r#)?' + re.escape(name) + r'\b')
    for position in _name_uses(code).get(name, ()):
        use = reference.match(code, position)
        # The shortened text ends without the space before the name.
        if position == table.start('name') or re.search(r'\blet(?:\s+(?:ref|mut))*\Z', _compact_before(code, position, 40)):
            continue
        # A macro other than the standard assert and print ones receives the reference as a token.
        if _inside_other_macro(code, position):
            return False
        after = use.end()
        size = TABLE_SIZE.match(code, after)
        if size and _standard_method(code, size['call']):
            continue
        # Only an integer index is the standard one; an index of another type may call the file's
        # or another file's `Index` implementation with the whole table.
        index = re.match(r'\s*\[(?=\s*\d[\d_]*(?:usize)?\s*\])', code[after:])
        if index is not None:
            closing = _closing(code, after + index.end(), '[', ']')
            entry = TABLE_ENTRY_DATA.match(code, closing) if closing is not None else None
            if entry is not None and _standard_method(code, entry['call']) and (
                    entry['call'] != 'as_bytes' or _entry_bytes_are_data(code, text, position, entry.end())):
                continue
        if _loop_passes_entries_to_plain_calls(code, text, use):
            continue
        return False
    return True


def is_call_data(code, start, end, names=()):
    """Whether the literal (or loop name, with `names` the loop's names that a compared value may
    be) is a whole call argument inside an assert or print macro.
    Every enclosing call must be one that `_proven_data_call` proves, each one with its chained
    methods must be the whole argument of the next (after any `&`, or for the macro any `!`), the
    macro argument must be one that `_data_macro_argument` accepts, and it must contain no block or
    closure or call with explicit generic arguments."""
    around = [(last - first, call, macro, first, last, position)
              for first, last, call, macro, position, _ in _enclosing_arguments(code, start) if end <= last]
    if not around or around[0][2]:
        return False
    _, _, _, first, last, _ = around[0]
    if ARGUMENT_PREFIX.match(code, first, last).end() != start or code[end:last].strip():
        return False
    outer = None
    for _, call, macro, first, last, position in around:
        if outer is not None:
            # Anything else in the argument (`Probe == id("../")`) may run code on the inner result.
            closing = _closing(code, outer[0], '(', ')')
            if (closing is None or closing > last
                    or re.compile(r'[\s&!]*' if macro else r'[\s&]*').match(code, first, last).end() != outer[1]
                    or CALL_CHAIN.match(code, closing, last).end() != last):
                return False
        if macro:
            argument = code[first:last]
            # A call of an indexed or parenthesized value (`readers[0](id("../"))`) is a call the
            # scanner does not name, and a method on an array or index (`[id("../")].probe()`) has a
            # receiver it does not follow.
            return (_data_macro_argument(code, call, position, first, last, names)
                    and '{' not in argument and '|' not in argument and not re.search(r'::\s*<', argument)
                    and not re.search(r'[\])]\s*\(|\]\s*\.', argument))
        if not _proven_data_call(code, call, first, position):
            return False
        outer = (first, position)
    return False


def relative_paths(path, text, directory, code=None, cwd_relative=False, module_child=False):
    """The repository paths that the `../` literals in `text` (the file at `path`, in the member at
    `directory`) name, normalized; paths that leave the repository are left out. An include_str! or
    include_bytes! path is relative to the file, and module_paths resolves a `#[path]` path. Any
    other literal names a path only in a file that uses CARGO_MANIFEST_DIR, or with `cwd_relative`
    in a build script or test code (Cargo runs both from the member's directory), relative to the
    member: elsewhere `../` literals are data (relationship targets, hrefs) that tests feed to
    parsers. Literals are decoded first, so escapes count. `module_child` says that another file
    declares or includes this one as a module, whose macros may then be in scope here."""
    if not may_climb(text):
        return
    uses_manifest_dir = 'CARGO_MANIFEST_DIR' in text
    manifest_relative = cwd_relative or uses_manifest_dir
    if code is None:
        code = blank_literals(text)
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
    child_module = module_child or CRATE_ROOT.fullmatch(posixpath.relpath(path, directory or '.')) is None
    _CHILD_MODULE[0] = child_module
    # A file that writes to standard output with `print!` or `println!` may print Cargo directives
    # (`cargo::rerun-if-changed=`) from a build script, also ones it builds from pieces, and a file
    # that names `cargo` may print them some other way; either may pass the path to Cargo, so no
    # table or call exemption applies there, except the earlier one for a tuple table written inline
    # in a loop that prints nothing, calls no function and binds no name.
    directives = 'cargo' in text.lower() or re.search(r'\bprint(?:ln)?\s*!', code) is not None
    data_literals.update(tuple_data_literals(code, text, directives))
    const_array_literals = {literal.start(): data for data in CONST_STRING_ARRAY.finditer(code)
                            for literal in STRING_LITERAL.finditer(code, *data.span('array'))}
    joined_literals = set()
    data_tables = {}
    for match in STRING_LITERAL.finditer(code):
        if match.start() in joined_literals:
            continue
        token = text[match.start():match.end()].lstrip('bc')
        if '../' not in token and not PATH_ESCAPE.search(token):
            continue
        literal = path_literal(token)
        if literal is None or not RELATIVE.match(literal):
            continue
        named = NAMED_SEGMENT.search(literal) is not None
        if match.start() in attributes:
            continue
        repeated = NOT_A_READ_AFTER.match(code, match.end()) is not None
        if repeated:
            # A repeat is data only as the value of a `let` whose name has only known data uses.
            binding = REPEAT_BINDING.search(code, max(0, match.start() - 100), match.start())
            repeated = binding is not None and repeat_is_data(code, text, binding['name'], match.end())
        if match.start() in includes:
            if literal.startswith('/'):
                continue
            base = posixpath.dirname(path)
        elif not named and (
                PREFIX_TEST_BEFORE.search(code, max(0, match.start() - 100), match.start())
                or repeated
                or match.start() in data_literals
                or (not directives
                    and _in_module_scope(child_module, is_call_data, code, match.start(), match.end()))):
            continue
        elif literal.startswith('/'):
            # Parent steps alone with a leading slash, listed in a private `const` or `static` table
            # of strings whose every use reads only its size or an entry's bytes, or passes each entry
            # to plain calls proven not to read paths, are data.
            table = const_array_literals.get(match.start())
            if not uses_manifest_dir and not named and not directives and table is not None:
                # Every entry of one table shares the table's answer.
                if table.start() not in data_tables:
                    data_tables[table.start()] = _in_module_scope(child_module, table_has_only_data_uses, code, text, table)
                if data_tables[table.start()]:
                    continue
            base = directory
            literal = literal[1:]
        elif manifest_relative:
            base = directory
        else:
            continue
        if match.start() not in includes and not named:
            end, parent, unresolved = match.end(), literal, False
            while (join := JOIN_AFTER.match(code, end)) is not None:
                argument = STRING_LITERAL.match(code, join.end())
                segment = None
                if argument is not None and re.match(r'\s*(?:,\s*)?\)', code[argument.end():]):
                    segment = path_literal(text[argument.start():argument.end()].lstrip('bc'))
                if segment is None:
                    unresolved = True
                    break
                # Resolve literal joins.
                literal = posixpath.join(literal, segment)
                joined_literals.add(argument.start())
                end = argument.end()
            # A join of anything but a literal leaves the destination unknown: the base stays a read.
            if unresolved:
                resolved = posixpath.normpath(posixpath.join(base, parent))
                if resolved != '..' and not resolved.startswith('../'):
                    yield resolved
                continue
            joined = let_join_segments(code, text, match.start(), end)
            if joined is not None:
                for segment in joined:
                    resolved = posixpath.normpath(posixpath.join(base, literal, segment))
                    if resolved != '..' and not resolved.startswith('../'):
                        yield resolved
                continue
        resolved = posixpath.normpath(posixpath.join(base, literal))
        if resolved != '..' and not resolved.startswith('../'):
            yield resolved


def _ends_in_argument_position(code):
    """Whether `code` ends where a call's argument starts: after `name(` or `,`, with an optional `&`."""
    code = code.rstrip()
    code = code[:-1].rstrip() if code.endswith('&') else code
    return code.endswith(',') or (code.endswith('(') and re.match(r'\w', code[:-1].rstrip()[-1:]) is not None)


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
    arguments = list(call_arguments(code))
    # Macros whose arguments only show a value, and the arguments of function calls.
    shown = [(first, last) for call, macro, first, last in arguments
             if macro and _is_data_macro(code, call, frozenset(('assert', 'debug_assert', 'panic')), first)]
    called = [(first, last) for call, macro, first, last in arguments if not macro]
    local_closures = set(re.findall(r'\blet\s+(?:mut\s+)?(\w+)\s*(?::[^=;]+)?=\s*(?:move\s+)?\|', code))
    local_functions = set(re.findall(r'\bfn\s+(\w+)', code)) | local_closures
    read_dir_names = _read_dir_aliases(code) | {'read_dir'}
    capture_shown = [(first, last) for call, macro, first, last in arguments
                     if macro and _is_data_macro(code, call, frozenset(('assert', 'debug_assert', 'panic')), first)]
    for captured, position in format_captures(code, text):
        if (captured == name and position >= after
                and (not any(low <= position < high for low, high in capture_shown)
                     or any(low <= position < high for low, high in called))):
            return None
    segments = []
    for use in re.finditer(NAME_USE + re.escape(name) + r'\b', code[after:]):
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
        if (argument_end is None or not re.match(r'\s*\)\s*[,)]', code[argument_end:])
                or not _ends_in_argument_position(code[:position])):
            return None
        receivers = [(last - first, call, macro, first, last) for call, macro, first, last in arguments
                     if first <= position and argument_end < last]
        if not receivers:
            return None
        _, call, macro, receiver_start, receiver_end = min(receivers)
        joined_end = code.index(')', argument_end) + 1
        if (macro or not re.fullmatch(r'\s*(?:&\s*)?', code[receiver_start:position])
                or code[joined_end:receiver_end].strip()):
            return None
        # A path constructor or join returns a path whose later use is not followed.
        if PATH_CALL.search(call) and not FILESYSTEM_READ_CALL.search(call):
            return None
        helper = call.split('::')[-1].strip()
        qualified = re.sub(r'\s+', '', call)
        if '::' in qualified and qualified not in ('std::fs::' + helper, 'fs::' + helper):
            return None
        # `fs::` names the standard library only when the file declares no other `fs`.
        if qualified == 'fs::' + helper and _shadowed(code, 'fs', 'std::fs', position):
            return None
        # A local function or closure of that name that is in scope at the call, and not beside an
        # import of the name, is followed through its body below.
        local = call.strip() == helper and (helper in local_closures
                                            or _local_function_binds(code, helper, position))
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
                body = code[first:last]
                if re.search(r'\b(?:parent|ancestors|pop|set_file_name|set_extension|with_file_name'
                             r'|with_extension|components|iter|canonicalize|read_link)\s*\(', body):
                    return None
                # The path, or a binding made from it, must not be stored where the caller can reach
                # it: assigned to a place or passed to a method that stores it.
                # An assignment to a binding the helper declares itself stays local.
                locals_ = set(re.findall(r'\blet\s+(?:mut\s+)?(\w+)', body))
                assignments = [(assignment[1].strip(), assignment[2], assignment.start(2))
                               for assignment in re.finditer(
                    r'(?:\A|[;{}])(?!\s*let\b)([^;{}=]*[^;{}=!<>+\-*/%&|^])=(?![=>])([^;]*)', body)]
                stores = list(re.finditer(
                    r'(?P<receiver>[\w.*()\[\]]*?)\s*\.\s*(?:insert|replace|extend|set|get_or_insert'
                    r'|get_or_insert_with|push_back|push_front|append|send)\s*\((?P<arguments>[^;]*)', body))
                tainted = {parameter[1]}

                def carries_path(value, offset):
                    reads = []
                    for reader, macro, low, high in call_arguments(value):
                        qualified_reader = re.sub(r'\s+', '', reader)
                        reader_name = qualified_reader.split('::')[-1]
                        if macro or not FILESYSTEM_READ_CALL.search(reader) or reader_name == 'canonicalize':
                            continue
                        if qualified_reader != 'std::fs::' + reader_name:
                            if qualified_reader not in (reader_name, 'fs::' + reader_name):
                                continue
                            bound = 'fs' if '::' in qualified_reader else reader_name
                            standard = 'std::fs' if bound == 'fs' else 'std::fs::' + reader_name
                            opening = _call_start(value[:low])
                            if (reader_name in local_functions or opening is None
                                    or value[:opening].rstrip().endswith('.')
                                    or _shadowed(code, bound, standard, first + offset + low)):
                                continue
                        reads.append((low, high))
                    return any(not any(low <= mention.start() < high for low, high in reads)
                               for mention in mentions.finditer(value))

                while True:
                    mentions = re.compile(r'\b(?:' + '|'.join(re.escape(name) for name in tainted) + r')\b')
                    grown = tainted | {binding[1] for binding in re.finditer(
                        r'\blet\s+(?:mut\s+)?(\w+)\s*(?::[^=;]+)?=([^;]*)', body)
                        if carries_path(binding[2], binding.start(2))}
                    grown |= {target for target, value, offset in assignments
                              if target in locals_ and carries_path(value, offset)}
                    # A collection the helper declares itself takes the path with it.
                    grown |= {stored['receiver'] for stored in stores
                              if stored['receiver'] in locals_
                              and carries_path(stored['arguments'], stored.start('arguments'))}
                    if grown == tainted:
                        break
                    tainted = grown
                if (any(target not in locals_ and carries_path(value, offset)
                        for target, value, offset in assignments)
                        or any(stored['receiver'] not in locals_
                               and carries_path(stored['arguments'], stored.start('arguments'))
                               for stored in stores)):
                    return None
                # A path forwarded to another local helper is not followed.
                if any(not macro and inner.strip() != helper and inner.split('::')[-1].strip() in local_functions
                       for inner, macro, _, _ in call_arguments(body)):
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
                    for child_use in re.finditer(r'\b' + re.escape(child) + r'\b', body[children[0].end():]):
                        at = children[0].end() + child_use.start()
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
                        if target.split('::')[-1] not in read_dir_names:
                            continue
                        directory_end = _closing(body, directory_call.end(), '(', ')')
                        if (target not in read_dir_names | {'fs::read_dir', 'std::fs::read_dir'}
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
                            or not re.match(r'\s*(?:,\s*)?\)', code[item.end():])):
                        return None
                # A push on the path parameter must have a literal argument.
                collections = {collection[1] for item in parameters
                               if (collection := re.fullmatch(
                                   r'\s*(?:mut\s+)?(\w+)\s*:\s*(?:&\s*mut\s+)?Vec\s*<[^>]+>\s*', item))}
                for pushed in re.finditer(r'\b(?P<receiver>\w+)\s*\.\s*push\s*\(\s*', body):
                    if pushed['receiver'] != parameter[1]:
                        if pushed['receiver'] in collections:
                            continue
                        return None
                    item = STRING_LITERAL.match(code, first + pushed.end())
                    segment = path_literal(text[item.start():item.end()]) if item else None
                    if (segment is None or '..' in segment.replace('\\', '/').split('/')
                            or segment.startswith(('/', '\\')) or re.match(r'^[A-Za-z]:', segment)
                            or not re.match(r'\s*(?:,\s*)?\)', code[item.end():])):
                        return None
        elif helper in read_dir_names:
            call_start = _call_start(code[:receiver_start])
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
                       re.finditer(r'\blet\s([^=;]+)[=;]', between))
                or any(re.search(word, pattern[1]) for pattern in re.finditer(r'\|([^|]*)\|', between))
                or any(re.search(word, pattern[1]) for pattern in
                       re.finditer(r'[{,]([^{};]+)=>', between))):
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
                for index, fixed_value in fixed:
                    choice.insert(index, fixed_value)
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
        # The files that another file declares or includes as a module, in any context.
        children = {target for targets in graph.values() for target, _ in targets}
        # An `include` macro imported under another name, or one whose path is not a single literal,
        # in a file that a member compiles may include any file, so every file may be a module of
        # another.
        compiled_paths = {node[0] for node, readers in compiled['nodes'].items() if readers}
        unresolved_include = any(code is not None and path in compiled_paths
                                 and _includes_unresolved(code, sources[path]) for path, code in codes.items())
        for (path, reader) in sorted(reads):
            text = sources[path]
            code = codes.get(path)
            child = unresolved_include or path in children
            found = reads[(path, reader)] | set(include_paths(path, text, code))
            found.update(relative_paths(path, text, self.dirs[reader], code, module_child=child))
            if self.runs_from_member(path, code if code is not None else text, reader, run_sources):
                # Literals in build scripts and tests count only when they name tracked files:
                # many are data that the tests feed to parsers.
                found.update(read for read in relative_paths(path, text, self.dirs[reader], code, cwd_relative=True,
                                                             module_child=child)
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


def platform_change(changed, paths, crates, docs, repo, inert=frozenset()):
    """(platform, reason) for the changed files of a pull request. `inert` holds the changed files that
    are not build setup (inert_changes): they count as documentation."""
    for path in changed:
        pattern = None if path in inert else matches(path, BUILD_SETUP + tuple(paths))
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
            if path not in inert and not matches(path, DOCUMENTATION + tuple(docs)):
                return True, f'{path} is outside every workspace member'
        elif owner in affected:
            return True, f'{path} is in {owner}, which has platform code or depends on a crate that does'
        compilers = sorted(repo.compiled['compilers'].get(path, set()) & affected)
        if compilers:
            return True, f'{path} compiles in {compilers[0]}, which has platform code or depends on a crate that does'
    return False, f'none of the {len(changed)} changed files can change platform behaviour'


def test_selection(changed, paths, docs, workspace, compilers=None, inert=frozenset()):
    """(tests, reason, selected members) for the changed files of a pull request. `compilers` ({file:
    the members that compile it}, from compiled_sources) defaults to the members whose targets name
    each crate root. `inert` holds the changed files that are not build setup (inert_changes): they
    count as documentation."""
    if compilers is None:
        compilers = workspace.root_members
    seeds, tree_readers = set(), set()
    for path in changed:
        pattern = None if path in inert else matches(path, BUILD_SETUP + tuple(paths))
        if pattern:
            return 'all', f'{path} matches {pattern}', None
        owner = workspace.owner(path)
        # The members that compile this file: as a crate root, a module or an include! file.
        compiling = compilers.get(path, set())
        if owner is None or workspace.is_root_package(owner):
            # The read check covers documentation outside every other member, so only
            # documentation narrows the selection here.
            if path in inert or matches(path, DOCUMENTATION + tuple(docs)):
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


def decide(event, labels, label, paths, crates, docs=(), select_tests=False, base='HEAD^1',
           inert_workflows=False, inert_paths=()):
    """A dict with platform, reason, tests, tests_reason, selected and members for the run in the
    current directory. `selected` is None when every test runs."""
    result = {'tests': 'all', 'tests_reason': 'test selection is off', 'selected': None, 'members': [],
              'changed': None}
    if event != 'pull_request':
        return {**result, 'platform': True, 'reason': f'event {event}', 'tests_reason': f'event {event}'}
    repo = Repository()
    try:
        changed = [p for p in git('diff', '-z', '--name-only', '--no-renames', base, 'HEAD').decode().split('\0') if p]
    except subprocess.CalledProcessError:
        changed = None
    inert = {}
    if changed is not None and (inert_workflows or inert_paths):
        inert = inert_changes(changed, paths, inert_workflows, inert_paths, base)
    if select_tests:
        # An inert file counts as documentation, so a member that reads it must declare the read.
        problems = repo.workspace.undeclared_reads(repo.tracked, repo.compiled,
                                                   tuple(docs) + tuple(glob.escape(p) for p in sorted(inert)))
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
    if changed is None:
        return {**result, 'platform': True, 'reason': f'no diff against {base}',
                'tests_reason': f'no diff against {base}' if select_tests else result['tests_reason']}
    result['changed'] = changed
    for path in sorted(inert):
        display = path.replace('\n', ' ').replace('\r', ' ')
        print(f'not build setup: {display} ({inert[path]})')
    platform, reason = platform_change(changed, paths, crates, docs, repo, inert)
    result.update(platform=platform, reason=reason)
    if select_tests:
        tests, tests_reason, selected = test_selection(changed, paths, docs, repo.workspace, repo.compiled['compilers'],
                                                       inert)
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


def changed_files_outputs(changed):
    """(changed-files, changed-files-count, changed-files-status) for decide's `changed` (None when
    unknown)."""
    if changed is None:
        return '[]', '', 'unknown'
    files = json.dumps(changed, ensure_ascii=False, separators=(',', ':'))
    if len(files) > CHANGED_FILES_LIMIT:
        return '[]', str(len(changed)), 'truncated'
    return files, str(len(changed)), 'ok'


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
    parser.add_argument('--inert-workflows', default='false', choices=('true', 'false'),
                        help='a changed workflow that runs in no pull request is not build setup')
    parser.add_argument('--inert-paths', default='',
                        help='globs, one per line, of files under .github/ that no build or test reads')
    parser.add_argument('--shard-members', default='',
                        help=f'one line per test shard: the members it tests, {REST} or {ALWAYS} (needs --select-tests)')
    args = parser.parse_args(argv)
    shard_lines = split_lines(args.shard_members)
    inert_paths = split_lines(args.inert_paths)
    outside = [p for p in inert_paths if not p.startswith('.github/')]
    if outside:
        raise SystemExit(f'inert-paths globs must start with .github/: {", ".join(outside)}')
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
                    args.select_tests == 'true', inert_workflows=args.inert_workflows == 'true',
                    inert_paths=inert_paths)
    legs = every if result['platform'] else others
    reason = result['reason'].replace('\n', ' ').replace('\r', ' ')
    tests_reason = result['tests_reason'].replace('\n', ' ').replace('\r', ' ')
    test_filter, skip = test_outputs(result)
    changed_files, changed_count, changed_status = changed_files_outputs(result['changed'])
    print(f'changed files: {changed_count or "unknown"} ({changed_status})')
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
                      f'shards={json.dumps(shards, separators=(",", ":")) if shard_lines else ""}\n'
                      f'changed-files={changed_files}\nchanged-files-count={changed_count}\n'
                      f'changed-files-status={changed_status}\n')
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

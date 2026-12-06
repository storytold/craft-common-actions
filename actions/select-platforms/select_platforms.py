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
import fnmatch
import functools
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

from rust_parser import (
    IMPORT_ERROR, Binding, READERS, STANDARD_MACROS,
    analyze, blank_literals, decode_literal as path_literal, field, format_fields,
    has_test_attribute, include_paths, is_crate_root as _is_crate_root,
    macro_calls, module_paths, rust_platform_cfg, test_module_targets,
    unit as rust_unit, use_bindings, walk,
)


# Changes that reach every crate's build. `*` also matches `/`, as in changed-paths.yml.
BUILD_SETUP = ('.github/*', 'Cargo.lock', 'Cargo.toml', 'rust-toolchain', 'rust-toolchain.toml',
               '.cargo/*', '.config/*')
# Files outside every workspace member that no build reads.
DOCUMENTATION = ('*.md', 'docs/*', 'LICENSE*')
# Bytes read from each Cargo manifest or configuration file scanned for `[patch]` tables. A larger
# file is treated as one that may patch dependencies.
MANIFEST_SCAN_LIMIT = 1024 * 1024


# TOML comments and strings have different delimiters from Rust.
TOML_LEXEMES = re.compile(r'"""(?:[^"\\]|\\.|"(?!""))*"""(?:""?(?!"))?|\'\'\'.*?\'\'\'(?:\'\'?(?!\'))?'
                          r'|"(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\'|#[^\n]*', re.S)
TOML_CFG = re.compile(r'\bcfg(?:_attr)?!?\s*\(')
TOML_PLATFORM = re.compile(r'\b(?:windows|unix|target_os|target_vendor)\b'
                           r'|\btarget_family\s*=\s*"(?:windows|unix)"')


def git(*args):
    return subprocess.run(['git', *args], check=True, capture_output=True).stdout


def split_lines(text):
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def matches(path, patterns):
    return next((p for p in patterns if fnmatch.fnmatchcase(path, p)), None)


def covers(declared, path):
    return declared == '.' or path == declared or path.startswith(declared + '/')


def toml_code(text):
    return TOML_LEXEMES.sub(lambda m: ' ' * len(m[0]) if m[0].startswith('#') else m[0], text)


def has_platform_cfg(text, manifest=False):
    if not manifest and not text.lstrip().startswith('[target.'):
        return rust_platform_cfg(text)
    text = toml_code(text)
    for match in TOML_CFG.finditer(text):
        depth, end = 1, match.end()
        while end < len(text) and depth:
            depth += {'(': 1, ')': -1}.get(text[end], 0)
            end += 1
        if TOML_PLATFORM.search(text, match.end(), end):
            return True
    return False


def relative_paths(path, text, directory, code=None, cwd_relative=False, crate_root=None):
    # Import and reader indexes share the file's cached syntax tree.
    _file_readers(code if code is not None else blank_literals(text))
    analysis = analyze(path, text, directory, cwd_relative, crate_root)
    return iter(analysis.paths())


def _use_bindings(imported):
    if isinstance(imported, tuple):
        node, parsed = imported
    else:
        parsed = rust_unit('use ' + imported.rstrip(';') + ';')
        declaration = next(iter(parsed.by_kind.get('use_declaration', ())), None)
        node = field(declaration, 'argument') if declaration else None
    return list(use_bindings(node, parsed))


@functools.lru_cache(maxsize=None)
def _shadow_index(code):
    return rust_unit(code)


def _block_scopes(code, at):
    parsed = _shadow_index(code)
    scope = parsed.scope_at(parsed.byte(at))
    result = []
    while scope is not None:
        node = parsed.scopes[scope].node
        result.append(parsed.char(node.start_byte))
        scope = parsed.scopes[scope].parent
    return tuple(reversed(result))


def _closing(code, start, opening, closing):
    parsed = rust_unit(code)
    position = parsed.byte(start)
    for node in parsed.nodes:
        if node.start_byte < position <= node.end_byte:
            children = node.children
            if children and parsed.text(children[0]) == opening and parsed.text(children[-1]) == closing:
                return parsed.char(node.end_byte)
    return None


@functools.lru_cache(maxsize=None)
def _inline_modules(code):
    parsed = rust_unit(code)
    return tuple(node for node in parsed.by_kind.get('mod_item', ()) if field(node, 'body'))


@functools.lru_cache(maxsize=None)
def _inline_glob_supplies_cached(code, path, origin, name, crate_root=True):
    parsed = rust_unit(code)
    scope = parsed.scope_at(parsed.byte(origin[-1])) if origin else 0
    binding = Binding('*', 'use', scope, 0, len(parsed.data), path)
    return parsed.glob_supplies(binding, name, crate_root) is not False


def _inline_glob_supplies(code, path, origin, name):
    return _inline_glob_supplies_cached(code, path, origin, name, True)


def _shadowed(code, name, standard, position):
    parsed = rust_unit(code)
    result = parsed.resolve(name, parsed.byte(position))
    expected = '::' + standard.lstrip(':')
    return result not in (expected, standard)


def _local_function_binds(code, name, position):
    parsed = rust_unit(code)
    return any(b.kind == 'function' for b in parsed.visible(name, parsed.byte(position)))


@functools.lru_cache(maxsize=None)
def _shadowing_macro_spans(code):
    parsed = rust_unit(code)
    result = []
    for node in parsed.by_kind.get('macro_invocation', ()):
        expression = parsed.expr(node)
        name = expression.value.split('::')[-1]
        rebound = parsed.visible(name, node.start_byte)
        if name == 'include' or not parsed.macro_standard(expression) or (
                rebound and name not in ('write', 'writeln')):
            result.append((parsed.char(node.start_byte), parsed.char(node.end_byte)))
    return tuple(result)


@functools.lru_cache(maxsize=None)
def _let_shadowed(code, name, position):
    parsed = rust_unit(code)
    at = parsed.byte(position)
    bindings = parsed.visible(name, at)
    if not bindings:
        return False
    for binding in bindings:
        if binding.kind not in ('let', 'parameter'):
            continue
        if binding.kind == 'let' and binding.target is not None:
            resolved = parsed.resolve(name, at)
            if isinstance(resolved, str) and resolved.startswith('::std::fs::') and not binding.conditional:
                intervening = [span for span in _shadowing_macro_spans(code)
                               if span[0] < position and
                               parsed.scope_at(parsed.byte(span[0])) in
                               _binding_scopes(parsed, at)]
                if not intervening:
                    continue
        return True
    return False


def _binding_scopes(parsed, position):
    scopes = set()
    scope = parsed.scope_at(position)
    while scope is not None:
        scopes.add(scope)
        scope = parsed.scopes[scope].parent
    return scopes


@functools.lru_cache(maxsize=None)
def _file_readers(code):
    parsed = rust_unit(code)
    names, closures = set(), []
    checked = set()
    for node in parsed.by_kind.get('use_declaration', ()):
        for path, name in _use_bindings((field(node, 'argument'), parsed)):
            root = path.lstrip(':').split('::')[0]
            scope = parsed.scope_of.get(node.id)
            if root in ('std', 'core') and (scope, root) not in checked:
                _shadowed(code, root, root, parsed.char(node.start_byte))
                checked.add((scope, root))
            resolved = parsed.resolve(name, node.start_byte)
            if isinstance(resolved, str) and resolved.startswith('::std::fs::') and resolved.split('::')[-1] in READERS:
                names.add(name)
    for node in parsed.by_kind.get('function_item', ()):
        body = field(node, 'body')
        if body and any(parsed.expr(n).kind == 'call'
                        and parsed.expr(n).value.split('::')[-1] in READERS
                        for n in walk(body) if n.type == 'call_expression'):
            names.add(parsed.text(field(node, 'name')))
    return frozenset(names), tuple(closures)


def path_reader_names(code, position=None):
    return set(_file_readers(code)[0])


def is_path_reader(code, call, position=None):
    parsed = rust_unit(code)
    resolved = parsed.resolve(call, parsed.byte(position or 0))
    return isinstance(resolved, str) and (
        resolved.startswith('::std::fs::') and resolved.split('::')[-1] in READERS
        or resolved in _file_readers(code)[0])


class CallSpan:
    def __init__(self, parsed, expression):
        self.parsed, self.expression = parsed, expression

    def start(self, group=None):
        return self.parsed.char(self.expression.start)

    def end(self, group=None):
        node = self.expression.node
        arguments = field(node, 'arguments') if node else None
        return self.parsed.char(arguments.start_byte + 1 if arguments else self.expression.end)

    def __getitem__(self, group):
        if group == 'call':
            return self.expression.value
        if group == 'macro':
            return '!' if self.expression.kind == 'macro' else None
        return self.parsed.source[self.start():self.end()]


def call_arguments(code, with_call=False):
    parsed = rust_unit(code)
    for node in parsed.nodes:
        if node.type not in ('call_expression', 'macro_invocation'):
            continue
        expression = parsed.expr(node)
        for argument in expression.args[1:] if expression.kind == 'method' else expression.args:
            result = (expression.value, expression.kind == 'macro',
                      parsed.char(argument.start), parsed.char(argument.end))
            yield result + (CallSpan(parsed, expression),) if with_call else result


@functools.lru_cache(maxsize=None)
def _filesystem_argument_index(code, imported=False):
    return tuple(argument for argument in call_arguments(code) if is_path_reader(code, argument[0], argument[2]))


@functools.lru_cache(maxsize=None)
def _function_result_use_index(code, text):
    return tuple(call_arguments(code))


@functools.lru_cache(maxsize=None)
def _format_bindings(code):
    parsed = rust_unit(code)
    return tuple(pair for node in parsed.by_kind.get('use_declaration', ())
                 for pair in _use_bindings((field(node, 'argument'), parsed)))


def format_captures(code, text, binding_code=None, offset=None):
    parsed = rust_unit(text)
    for node in parsed.by_kind.get('macro_invocation', ()):
        expression = parsed.expr(node)
        name = expression.value.split('::')[-1]
        if name in ('write', 'writeln'):
            _format_bindings(binding_code or code)
        for argument in expression.args:
            if argument.kind != 'literal':
                continue
            template = path_literal(argument.value)
            if template is not None:
                for capture, _, _ in format_fields(template):
                    if capture and capture.isidentifier():
                        yield capture, parsed.char(argument.start)


def cargo_patch_sources(root):
    """The files that can hold `[patch]` tables for the workspace at `root`: its manifest, the
    Cargo configuration files of `root` and every ancestor directory, and `$CARGO_HOME`'s."""
    yield root / 'Cargo.toml'
    for directory in (root, *root.parents):
        yield directory / '.cargo' / 'config.toml'
        yield directory / '.cargo' / 'config'
    home = os.environ.get('CARGO_HOME')
    home = Path(home) if home else Path.home() / '.cargo'
    yield home / 'config.toml'
    yield home / 'config'


def toml_top_level_code(code):
    depth = 0
    for match in re.finditer(
            r'[^\r\n\v\f\x1c-\x1e\x85\u2028\u2029]*'
            r'(?:\r\n|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]|$)', code):
        line = match[0]
        if depth == 0 and line.lstrip(' \t').startswith('['):
            return code[:match.start()]
        depth += line.count('[') - line.count(']')
    return code


def patch_tables_possible(path, uncertainties=None):
    """Return whether the TOML file at `path` may define a `[patch]` table.

    Files over MANIFEST_SCAN_LIMIT, undecodable files, and files containing Unicode escapes
    count as possible patch sources. Cargo configuration files containing `include` also count.
    """
    try:
        with open(path, 'rb') as file:
            data = file.read(MANIFEST_SCAN_LIMIT + 1)
    except FileNotFoundError:
        return False
    except OSError:
        return path.exists()
    if len(data) > MANIFEST_SCAN_LIMIT:
        return True
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return True
    config_include = False
    config_paths = False
    if path.name in ('config.toml', 'config'):
        code = TOML_LEXEMES.sub(
            lambda match: match[0][1:-1] if match[0] in (
                '"include"', "'include'", '"paths"', "'paths'")
            else re.sub(r'[^\r\n]', ' ', match[0]), toml_code(text))
        top_level = toml_top_level_code(code)
        config_include = (re.search(r'(?m)^[ \t]*include[ \t]*=', top_level) is not None
                          or re.search(r'(?m)^[ \t]*\[\[[ \t]*include[ \t]*\]\]', code) is not None)
        config_paths = re.search(r'(?m)^[ \t]*paths[ \t]*=', top_level) is not None
        if (config_paths or re.search(r'\\[uU]', text) is not None) and uncertainties is not None:
            uncertainties.add('Cargo paths overrides may redirect workspace dependencies')
    replace_code = TOML_LEXEMES.sub(
        lambda match: 'replace' if match[0] in ('"replace"', "'replace'")
        else re.sub(r'[^\r\n]', ' ', match[0]), toml_code(text))
    replace_top_level = toml_top_level_code(replace_code)
    replace_key = (re.search(r'(?m)^[ \t]*\[[ \t]*replace[ \t]*(?:\]|\.)',
                             replace_code) is not None
                   or re.search(r'(?m)^[ \t]*replace[ \t]*(?:\.|=)',
                                replace_top_level) is not None)
    return ('patch' in text or replace_key
            or config_include or config_paths
            or re.search(r'\\[uU]', text) is not None)


class Workspace:
    """The members of the Cargo workspace at `root`, their directories, dependency edges and
    declared reads (`[package.metadata.craft] reads`: repository paths of other members' files that
    the member's build or tests read; `reads-every-member = true`: the member reads the files of
    every member, as a source audit that walks the tree does)."""

    def __init__(self, root, metadata):
        root = Path(root).resolve()
        self.uncertainties = set()
        self.configuration_uncertainties = set()
        self.invocation_paths = {}
        self.invocation_targets = {}
        self.merged_invocation_paths = {}
        self.resolved_reads = {}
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
        self.target_members = {p['name'] for p in packages if 'targets' in p}
        # Build script, test and bench roots: Cargo runs these from their member's directory.
        self.run_roots = set()
        self.library_roots = {}
        self.dependency_libraries = {}
        self.dependency_macro_calls = {}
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
                        if {'lib', 'rlib', 'dylib', 'cdylib', 'staticlib', 'proc-macro'} & set(target.get('kind', ())):
                            crate_name = target.get('name', p['name']).replace('-', '_')
                            self.library_roots.setdefault(p['name'], {})[crate_name] = relative_root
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
        # `cargo metadata --no-deps` reports a dependency's declared source even when a `[patch]`
        # table redirects it to a workspace member, so any patch table keeps registry and git
        # dependency edges on members of the same name.
        patch_sources = [patch_tables_possible(manifest, self.configuration_uncertainties)
                         for manifest in cargo_patch_sources(root)]
        patched = any(patch_sources)
        self.uncertainties.update(self.configuration_uncertainties)
        for p in packages:
            for dep in p['dependencies']:
                if dep['name'] in self.dirs and dep['name'] != p['name']:
                    member_directory = (root / self.dirs[dep['name']]).resolve()
                    dependency_path = dep.get('path')
                    if dependency_path is not None:
                        if Path(dependency_path).resolve() != member_directory:
                            continue
                    elif dep.get('source') is not None:
                        if patched:
                            self.dependents[dep['name']].add(p['name'])
                        continue
                    self.dependents[dep['name']].add(p['name'])
                    alias = (dep.get('rename') or dep['name']).replace('-', '_')
                    roots = set(self.library_roots.get(dep['name'], {}).values())
                    if len(roots) == 1:
                        self.dependency_libraries.setdefault(p['name'], {})[alias] = (dep['name'], roots.pop())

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
        for node, targets in graph.items():
            for member in (nodes or {}).get(node, ()):
                edges.setdefault((node[0], member), set()).update(
                    target for target, _ in self.member_edges.get((node, member), targets))
        for node, members in (nodes or {}).items():
            code = (codes or {}).get(node[0])
            if code is None or 'test' not in code:
                continue
            for member in members:
                targets = self.member_edges.get((node, member), graph.get(node, ()))
                reached.update((target, member) for target in test_module_targets(
                    code, {target for target, _ in targets}))
        stack = list(reached)
        while stack:
            path, member = stack.pop()
            for target in edges.get((path, member), ()):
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
        return relative.startswith(('tests/', 'benches/')) or has_test_attribute(text)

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
                text = read_source(path)
            except OSError:
                self.uncertainties.add(f'Cannot read manifest {path}')
                continue
            if has_platform_cfg(text, manifest=True):
                found.add(owner)
        if compiled is None:
            compiled = self.compiled_sources(files)
        for path, text in compiled['sources'].items():
            members = compiled['compilers'][path]
            for member in members - found:
                if rust_platform_cfg(text, path, read_source, self.uncertainties,
                                     directory=self.dirs[member]):
                    found.add(member)
        return found

    def declares(self, name, path):
        """Whether member `name` declares a read of `path`, a path in another member."""
        return name in self.reads_every_member or any(covers(d, path) for d in self.reads[name])

    def module_targets(self, sources, codes=None, path_targets=None):
        """The tracked module targets of each source, including shared module contexts."""
        if codes is None:
            codes = {path: blank_literals(text) for path, text in sources.items()}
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
        if self.owner(path) in self.dirs.keys() - self.target_members:
            return _is_crate_root(path)
        return path in self.crate_roots or posixpath.basename(path) == 'mod.rs'

    def module_graph(self, sources, codes=None, missing=None, retained=None, include_contexts=None):
        """{(file, own directory): [(target, own directory)]} for the Rust sources in `sources`: the
        tracked files that each file's module declarations and literal include! calls name, in each
        context the file compiles in. A file compiled through `#[path]` or include! resolves its
        declarations from its own directory; an ordinary module does so only when it is a crate root
        or mod.rs, and otherwise from a directory named after it. `retained` collects the files that
        crate roots and .rs files reach, and `missing` the `#[path]` and include! targets that are
        not in `sources` that those files name."""
        if codes is None:
            codes = {}
        member_missing = missing
        graph, reached = {}, set()
        deferred_includes = set()
        # Crate roots first, then .rs files, then other files. Every file after the crate roots
        # starts in its ordinary context only when nothing reached so far names it, so a file loaded
        # only through `#[path]` or include! is not also followed as an ordinary module.
        roots = {path for path in sources if path in self.crate_roots
                 or (self.own_directory(path) and posixpath.basename(path) != 'mod.rs')}
        others = set(sources) - roots
        rust = sorted(path for path in others if path.endswith('.rs')
                      and self.owner(path) in self.dirs.keys() - self.target_members)
        others = {path for path in others if self.owner(path) in self.dirs.keys() - self.target_members}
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
                graph[node] = self.module_edges(node, sources, codes, missing,
                                                include_contexts=include_contexts,
                                                deferred_includes=deferred_includes)
                stack.extend(graph[node])
        self.member_edges = {}
        contexts = {}
        for node in graph:
            contexts.setdefault(node[0], []).append(node)
        pending = []
        for path in sources:
            if (retained is not None and path not in retained and not path.endswith('.rs')
                    and path not in self.crate_roots):
                continue
            natural = (path, self.own_directory(path))
            holders = ({self.owner(path)} - {None}) | self.root_members.get(path, set())
            pending.extend((node, member)
                           for node in ([natural] if natural in graph else contexts.get(path, ()))
                           for member in holders)
        reachable = {((path, self.own_directory(path)), member)
                     for path, members in self.root_members.items() if path in sources
                     for member in members}
        pending.extend(reachable)
        while pending:
            node, member = pending.pop()
            if (node, member) in self.member_edges:
                continue
            compiled = (node, member) in reachable or member not in self.target_members
            previous_uncertainties = set(self.uncertainties)
            edges = self.module_edges(node, sources, codes, member_missing if compiled else None, member,
                                      include_contexts=include_contexts)
            if not compiled:
                self.uncertainties = previous_uncertainties
            self.member_edges[(node, member)] = edges
            for child in edges:
                if child not in graph:
                    graph[child] = []
                if child not in graph[node]:
                    graph[node].append(child)
                if retained is not None:
                    retained.add(child[0])
                pending.append((child, member))
                if compiled:
                    reachable.add((child, member))
        placed = {node for node, member in self.member_edges}
        if deferred_includes - placed:
            self.uncertainties.add('An include path depends on an unknown compilation member')
        return graph

    def module_edges(self, node, sources, codes, missing, member=None, include_contexts=None,
                     deferred_includes=None):
        """The (target, own directory) nodes that `node`'s file names in its context (see
        module_graph)."""
        path, own = node
        text, code = sources[path], codes.get(path)
        named, edges = [], []
        # No crate roots: `own` alone says whether this context resolves from the file's directory.
        for _ in module_paths(path, text, set(), sources, own, code, edges=named,
                              uncertainties=self.uncertainties):
            pass
        members = ({member} if member is not None else
                   self.root_members.get(path, set())
                   | ({self.owner(path)} - {None} - self.target_members))
        for member in members:
            named.extend((target, False) for target in include_paths(
                path, text, code, sources=True, directory=self.dirs[member],
                uncertainties=self.uncertainties,
                context=(include_contexts or {}).get((path, member)),
                invocation_paths=self.macro_invocation_paths(path, member)))
            named.extend((target, False) for target in self.dependency_macro_reads(
                path, member, sources, sources_only=True))
        if not members:
            problems = set()
            named.extend((target, False) for target in include_paths(
                path, text, code, sources=True, uncertainties=problems))
            unknown = 'An include path depends on an unknown compilation member'
            if unknown in problems and deferred_includes is not None:
                deferred_includes.add(node)
                problems.remove(unknown)
            self.uncertainties.update(problems)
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
            for member in members[node].copy():
                for child in self.member_edges.get((node, member), graph[node]):
                    if member not in members[child]:
                        members[child].add(member)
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
        roots = (None if self.owner(path) in self.dirs.keys() - self.target_members
                 else self.crate_roots)
        return module_paths(path, text, roots, sources, path_module, code, ordinary_modules, edges)

    def compiled_sources(self, files):
        """The tracked Rust sources in `files` and how they compile, as a dict: `sources` ({file:
        text}: every .rs file, every crate root and every file a module declaration names, followed
        to any depth, in every context), `codes` (blanked sources), `graph` (see module_graph),
        `nodes` (see node_compilers) and `compilers` ({file: the members that compile it})."""
        self.uncertainties = set(self.configuration_uncertainties)
        self.invocation_paths = {}
        self.invocation_targets = {}
        self.merged_invocation_paths = {}
        self.resolved_reads = {}
        self.dependency_macro_calls = {}
        files = set(files)
        sources = {}
        for path in files:
            if path.endswith('.rs') or path in self.crate_roots:
                try:
                    sources[path] = read_source(path)
                except OSError:
                    if path in self.crate_roots:
                        self.uncertainties.add(f'Cannot read source {path}')
                    continue
        codes = {path: blank_literals(text) for path, text in sources.items()}
        attempted, dropped, reloaded = set(sources), set(), set()
        read_uncertainties = set(self.uncertainties)
        previous_edges = None
        include_contexts = {}
        for resolution_pass in range(128):
            self.uncertainties = set(read_uncertainties)
            missing, retained = set(), set()
            graph = self.module_graph(sources, codes, missing, retained, include_contexts)
            if resolution_pass == 127:
                self.uncertainties.add('The compilation graph did not converge')
                break
            compilers = self.compilers(sources, graph)
            invocation_targets = {}
            pending_targets = [((root, self.own_directory(root)), member, root)
                               for root, members in self.root_members.items() if root in sources
                               for member in members]
            visited_targets = set()
            while pending_targets:
                node, member, root = pending_targets.pop()
                if (node, member, root) in visited_targets:
                    continue
                visited_targets.add((node, member, root))
                invocation_targets.setdefault((node[0], member), set()).add(root)
                pending_targets.extend((child, member, root) for child in
                                       self.member_edges.get((node, member), graph.get(node, ())))
            for source_path, members in compilers.items():
                for member in members - self.target_members:
                    invocation_targets.setdefault((source_path, member), set()).add(None)
            targets_changed = invocation_targets != self.invocation_targets
            self.invocation_targets = invocation_targets
            exported_macros = {}
            macro_definitions = {}
            for source_path, members in compilers.items():
                parsed = rust_unit(sources[source_path])
                for definition in parsed.by_kind.get('macro_definition', ()):
                    if parsed.disabled(definition):
                        continue
                    name = parsed.path(field(definition, 'name'))
                    for member in members:
                        for root in invocation_targets.get((source_path, member), ()):
                            macro_definitions.setdefault((member, root, name), set()).add(
                                (source_path, definition.start_byte))
                            if parsed.macro_exported(definition):
                                exported_macros.setdefault((member, root), {}).setdefault(name, set()).add(
                                    (source_path, definition.start_byte))
            invocation_paths = {}
            dependency_calls = {}
            visibility_context = {'sources': sources}
            for source_path, _ in graph:
                invoking = rust_unit(sources[source_path])
                for invocation, arguments in macro_calls(invoking):
                    if invoking.macro_definition_at(invocation) is not None:
                        continue
                    qualifier, separator, name = invocation.value.rpartition('::')
                    resolved = invoking.resolve(invocation.value, invocation.start, True, macro=True)
                    library_qualifier, library_separator, library_name = (
                        resolved.lstrip(':').rpartition('::') if isinstance(resolved, str)
                        else ('', '', name))
                    for member in compilers.get(source_path, ()):
                        if not separator or qualifier in ('crate', '$crate'):
                            for root in invocation_targets.get((source_path, member), ()):
                                if separator and name not in exported_macros.get((member, root), ()):
                                    continue
                                definitions = (exported_macros.get((member, root), {}).get(name, ())
                                               if separator else macro_definitions.get((member, root, name), ()))
                                if len(definitions) > 1:
                                    continue
                                if not separator and definitions and not self.macro_visible(
                                        source_path, member, invocation, next(iter(definitions)),
                                        visibility_context):
                                    continue
                                key = (('export', name) if separator and
                                       len(macro_definitions.get((member, root, name), ())) > 1 else name)
                                invocation_paths.setdefault((member, root), {}).setdefault(
                                    key, set()).add(source_path)
                        if separator and qualifier in ('crate', '$crate'):
                            continue
                        dependency = self.dependency_libraries.get(member, {}).get(library_qualifier)
                        if library_separator and dependency is not None:
                            dependency_member, dependency_root = dependency
                            definitions = exported_macros.get((dependency_member, dependency_root), {}).get(
                                library_name, ())
                            if len(definitions) == 1:
                                definition_path, definition_offset = next(iter(definitions))
                                definition_unit = rust_unit(sources[definition_path])
                                definition = next(node for node in definition_unit.by_kind['macro_definition']
                                                  if node.start_byte == definition_offset)
                                if not definition_unit.conditional(definition) and not definition_unit.generated(definition):
                                    dependency_calls.setdefault((source_path, member), set()).add(
                                        (definition_path, library_name, tuple(arguments)))
                        for crate_name, root in self.library_roots.get(member, {}).items():
                            verified = True
                            if not separator:
                                binding = self.library_macro_binding(
                                    source_path, member, invocation, crate_name, visibility_context)
                                if binding is None:
                                    continue
                                exported_name, verified = binding
                            elif library_separator and library_qualifier == crate_name:
                                exported_name = library_name
                            else:
                                continue
                            if exported_name not in exported_macros.get((member, root), ()):
                                continue
                            definitions = (exported_macros.get((member, root), {}).get(exported_name, ())
                                           if library_separator else
                                           macro_definitions.get((member, root, exported_name), ()))
                            if len(definitions) > 1:
                                continue
                            key = (('uncertain', exported_name) if not verified else
                                   ('export', exported_name) if library_separator and
                                   len(macro_definitions.get((member, root, exported_name), ())) > 1
                                   else exported_name)
                            if not verified:
                                self.uncertainties.add('An unknown macro may read paths or generate bindings')
                            invocation_paths.setdefault((member, root), {}).setdefault(
                                key, set()).add(source_path)
            invocations_changed = (invocation_paths != self.invocation_paths
                                   or dependency_calls != self.dependency_macro_calls)
            self.invocation_paths = invocation_paths
            self.dependency_macro_calls = dependency_calls
            if invocations_changed or targets_changed:
                self.merged_invocation_paths.clear()
            # A dropped file is loaded once more when a retained context names it.
            pending = (missing & files - attempted) | (missing & dropped - reloaded)
            reloaded |= pending & dropped
            if not pending:
                # A file without the .rs extension that only an earlier round's provisional context
                # named compiles nowhere: drop it, with the files only it reached, and look again.
                stray = {path for path in sources
                         if not path.endswith('.rs') and path not in self.crate_roots and path not in retained}
                if not stray:
                    if self.member_edges == previous_edges and not invocations_changed and not targets_changed:
                        break
                    previous_edges = {key: list(children) for key, children in self.member_edges.items()}
                    provisional = {'sources': sources}
                    include_contexts = {}
                    for path, member in self.member_edges:
                        source_path = path[0]
                        if (member not in self.root_members.get(source_path, ())
                                and any(rust_unit(sources[source_path]).by_kind.get(kind)
                                        for kind in ('macro_invocation', 'macro_definition'))):
                            context = self.parent_contexts(provisional, source_path, member).get(source_path)
                            if context is not None:
                                include_contexts[source_path, member] = context
                    continue
                for path in stray:
                    del sources[path]
                    codes.pop(path, None)
                dropped |= stray
                previous_edges = None
                continue
            attempted.update(pending)
            dropped -= pending
            for path in pending:
                try:
                    text = read_source(path)
                except OSError:
                    continue
                sources[path] = text
                codes[path] = blank_literals(text)
            previous_edges = None
        nodes = self.node_compilers(sources, graph)
        if missing:
            self.uncertainties.add('A compiled source is unavailable for analysis')
        compilers = {path: set() for path in sources}
        for (path, _), members in nodes.items():
            compilers[path] |= members
        contexts = self.compilation_contexts(sources, graph, nodes)
        context_index = {}
        for path, member, root in contexts:
            context_index.setdefault((path, member), set()).add(root)
        for path, _, _ in contexts:
            self.uncertainties.update(rust_unit(sources[path]).uncertainties)
        return {'sources': sources, 'codes': codes, 'graph': graph, 'nodes': nodes,
                'compilers': compilers, 'contexts': contexts, 'context_index': context_index}

    def library_macro_binding(self, path, member, invocation, crate_name, compiled):
        parsed = rust_unit(compiled['sources'][path])
        context = self.parent_contexts(compiled, path, member).get(path)
        if context is not None:
            original = parsed.macro_calls_named(invocation.value)
            index = next((i for i, call in enumerate(original) if call.start == invocation.start), None)
            parsed, low, high, spans = context[:4]
            region = parsed.source_regions(spans).get(path)
            if region is None:
                return invocation.value, False
            _, kinds, _, _ = region
            expanded = [call for call in parsed.macro_calls_named(invocation.value, kinds)
                        if low <= call.start < high and parsed.source_owner(call.start) == path]
            if index is None or index >= len(expanded):
                return invocation.value, False
            invocation = expanded[index]
        if parsed.macro_definition_at(invocation) is not None:
            return None
        scope = parsed.scope_at(invocation.start)
        imports = []
        globs = False
        while scope is not None:
            current = parsed.scopes[scope]
            globs |= bool(current.globs)
            if any(binding.kind == 'macro' and binding.start <= invocation.start < binding.end
                   for binding in current.bindings.get(invocation.value, ())):
                return None
            for binding in parsed.macro_imports.get(scope, ()):
                if (binding.kind == 'extern' and binding.node is not None
                        and binding.node.start_byte < invocation.start
                        and any(attribute and attribute[0].value.removeprefix('r#') == 'macro_use'
                                and (len(attribute) == 1 or len(attribute) == 2
                                     and attribute[1].kind == 'group'
                                     and any(token.value.removeprefix('r#') == invocation.value
                                             for token in attribute[1].children))
                                for attribute in parsed.attrs(binding.node))):
                    imports.append(binding)
            scope = current.parent
        resolved = parsed.resolve(invocation.value, invocation.start, True, macro=True)
        if isinstance(resolved, str):
            qualifier, separator, name = resolved.lstrip(':').rpartition('::')
            if separator and qualifier == crate_name:
                return name, True
            if separator:
                return None
        if (len(imports) == 1 and imports[0].target == crate_name
                and not globs and not parsed.visible(invocation.value, invocation.start, namespace='macro')
                and not imports[0].conditional and not parsed.generated(imports[0].node)):
            return invocation.value, True
        return invocation.value, False

    def macro_visible(self, path, member, invocation, definition, compiled):
        definition_path, offset = definition
        if definition_path == path:
            parsed = rust_unit(compiled['sources'][path])
            visible = parsed.macro_definition_at(invocation)
            return visible is not None and visible.start_byte == offset
        context = self.parent_contexts(compiled, path, member).get(path)
        if context is None:
            context = self.parent_contexts(compiled, definition_path, member).get(path)
        if context is None:
            return False
        parsed, low, high, spans = context[:4]
        region = parsed.source_regions(spans).get(path)
        if region is None:
            return False
        _, kinds, _, _ = region

        original = rust_unit(compiled['sources'][path])
        calls = original.macro_calls_named(invocation.value)
        index = next((i for i, call in enumerate(calls) if call.start == invocation.start), None)
        expanded = [call for call in parsed.macro_calls_named(invocation.value, kinds)
                    if low <= call.start < high and parsed.source_owner(call.start) == path]
        if index is None or index >= len(expanded):
            return False
        visible = parsed.macro_definition_at(expanded[index])
        definition_unit = rust_unit(compiled['sources'][definition_path])
        expected = next((node for node in definition_unit.by_kind.get('macro_definition', ())
                         if node.start_byte == offset), None)
        return (visible is not None and expected is not None
                and parsed.source_owner(visible.start_byte) == definition_path
                and parsed.text(visible) == definition_unit.text(expected))

    def dependency_macro_reads(self, path, member, sources, sources_only=False):
        for definition_path, name, arguments in self.dependency_macro_calls.get((path, member), ()):
            if definition_path not in sources:
                self.uncertainties.add('A dependency macro definition is unavailable for analysis')
                continue
            yield from include_paths(
                definition_path, sources[definition_path], sources=sources_only,
                directory=self.dirs[member], uncertainties=self.uncertainties,
                invocation_paths={('export', name): {path}}, exported_definition=name,
                exported_arguments=arguments)

    def macro_invocation_paths(self, path, member):
        roots = frozenset(self.invocation_targets.get((path, member), ()))
        if len(roots) == 1:
            return self.invocation_paths.get((member, next(iter(roots))), {})
        key = (member, roots)
        if key in self.merged_invocation_paths:
            return self.merged_invocation_paths[key]
        paths = {}
        for root in roots:
            for name, sites in self.invocation_paths.get((member, root), {}).items():
                paths.setdefault(name, set()).update(sites)
        self.merged_invocation_paths[key] = paths
        return paths

    def compilation_contexts(self, sources, graph, nodes):
        contexts = set()
        pending = []
        for path, members in self.root_members.items():
            if path in sources:
                pending.extend(((path, self.own_directory(path)), member, True) for member in members)
        visited = set()
        pairs = set()
        while pending:
            node, member, root = pending.pop()
            key = (node, member, root)
            if key in visited:
                continue
            visited.add(key)
            contexts.add((node[0], member, root))
            pairs.add((node[0], member))
            pending.extend((child, member, False)
                           for child in self.member_edges.get((node, member), graph.get(node, ())))
        for node, members in nodes.items():
            for member in members:
                if member not in self.target_members and (node[0], member) not in pairs:
                    contexts.add((node[0], member, _is_crate_root(node[0])))
                    pairs.add((node[0], member))
        return contexts

    def stale_reads(self, files):
        files = set(files)
        return [(self.manifest(name), declared, name)
                for name, reads in self.reads.items() for declared in reads
                if (not declared or '..' in declared.split('/')
                    or ('.' in declared.split('/') and declared != '.')
                    or not any(covers(declared, f) for f in files))]

    def parent_contexts(self, compiled, path, member):
        if 'parent_edges' not in compiled:
            parents = {}
            for (node, owner), children in self.member_edges.items():
                for child in children:
                    parents.setdefault((child[0], owner), set()).add((node, child))
            compiled['parent_edges'] = parents
        parents = compiled['parent_edges']
        chain, current = [], path
        while current == path or member not in self.root_members.get(current, ()):
            if current in chain or len(chain) >= 128:
                return {}
            chain.append(current)
            candidates = parents.get((current, member), ())
            if len(candidates) != 1:
                return {}
            (current, _), _ = next(iter(candidates))
        root = current
        contexts = compiled.setdefault('parent_contexts', {})
        if (root, member) in contexts:
            return contexts[root, member]
        declarations = compiled.setdefault('parent_declarations', {})

        def expand(node, active):
            source_path, own = node
            parsed = rust_unit(compiled['sources'][source_path])
            if len(active) >= 128 or source_path in active:
                return None
            if node not in declarations:
                found = []
                list(module_paths(source_path, compiled['sources'][source_path], crate_roots=set(),
                                  sources=compiled['sources'], path_module=own, declarations=found))
                targets = {}
                for target, declaration in found:
                    targets.setdefault(target, {})[declaration.id] = declaration
                declarations[node] = targets
            replacements = {}
            for child in self.member_edges.get((node, member), ()):
                candidates = parents.get((child[0], member), ())
                found = declarations[node].get(child[0], {})
                if len(candidates) != 1 or len(found) != 1:
                    continue
                declaration = next(iter(found.values()))
                if parsed.generated(declaration):
                    continue
                replacements.setdefault(declaration.id, []).append((declaration, child))
            pieces, spans, source_maps, size, cursor = [], {}, {}, 0, 0
            starts, offsets = [0], [0]
            for entries in sorted(replacements.values(), key=lambda entries: entries[0][0].start_byte):
                if len(entries) != 1:
                    continue
                declaration, child = entries[0]
                expanded = expand(child, active | {source_path})
                if expanded is None:
                    continue
                data, child_spans, child_maps = expanded
                prefix = parsed.data[cursor:declaration.end_byte - 1] + b'{\n'
                pieces.extend((prefix, data, b'\n}'))
                size += len(prefix)
                for target, (low, high) in child_spans.items():
                    spans[target] = (low + size, high + size)
                    child_starts, child_offsets = child_maps[target]
                    source_maps[target] = (child_starts, tuple(offset + size for offset in child_offsets))
                size += len(data) + 2
                cursor = declaration.end_byte
                starts.append(cursor)
                offsets.append(size - cursor)
                if size > 32 * 1024 * 1024:
                    return None
            pieces.append(parsed.data[cursor:])
            data = b''.join(pieces)
            if len(data) > 32 * 1024 * 1024:
                return None
            spans[source_path] = (0, len(data))
            source_maps[source_path] = (tuple(starts), tuple(offsets))
            return data, spans, source_maps

        expanded = expand((root, self.own_directory(root)), set())
        result = {}
        if expanded is not None:
            data, spans, source_maps = expanded
            parsed = rust_unit(data.decode('utf-8'))
            source_spans = tuple((low, high, target) for target, (low, high) in spans.items())
            for target, (low, high) in spans.items():
                result[target] = (parsed, low, high, source_spans, source_maps[target])
        contexts[root, member] = result
        return result

    def analyze_source(self, compiled, path, member, crate_root, cwd_relative=False):
        cache = compiled.setdefault('scope_contexts', {})
        key = (path, member, crate_root)
        if key not in cache:
            context = None
            parsed_child = rust_unit(compiled['sources'][path])
            declaration_kinds = {'function_item', 'mod_item', 'let_declaration', 'parameter',
                                 'const_item', 'static_item', 'type_item', 'struct_item', 'enum_item',
                                 'trait_item', 'type_parameter'}
            needs_parent = any(parsed_child.by_kind.get(kind)
                               for kind in ('use_declaration', 'crate', 'super', 'self')) or any(
                not (node.parent is not None and node.parent.type in declaration_kinds and (
                    field(node.parent, 'name') == node or field(node.parent, 'pattern') == node))
                and not parsed_child.visible(parsed_child.text(node), node.start_byte)
                for kind in ('identifier', 'type_identifier')
                for node in parsed_child.by_kind.get(kind, ()))
            if not crate_root and needs_parent:
                context = self.parent_contexts(compiled, path, member).get(path)
            cache[key] = context
        analysis = analyze(path, compiled['sources'][path], self.dirs[member],
                           cwd_relative=cwd_relative, crate_root=crate_root, context=cache[key])
        if cache[key] is not None and analysis.uncertainties:
            fallback = analyze(path, compiled['sources'][path], self.dirs[member],
                               cwd_relative=cwd_relative, crate_root=crate_root)
            verified_fallback = analyze(path, compiled['sources'][path], self.dirs[member],
                                        cwd_relative=cwd_relative, crate_root=crate_root,
                                        binding_context=cache[key])
            if any(verified_fallback.rejected_bindings.values()):
                fallback.unverified_reads.update(fallback.reads - analysis.reads - verified_fallback.reads)
            fallback.reads.update(analysis.resolved_reads)
            fallback.resolved_reads.difference_update(fallback.unverified_reads)
            fallback.resolved_reads.update(analysis.resolved_reads)
            fallback.uncertainties.update(analysis.uncertainties)
            return fallback
        return analysis

    def undeclared_reads(self, files, compiled=None, docs=()):
        """(file, path, member) for each path into another member's directory that a tracked Rust
        source names and the `reads` of a member that compiles the file does not cover (an
        include_str!/include_bytes! or `#[path]` path, a `../` literal in a file that uses
        CARGO_MANIFEST_DIR, or a `../` literal naming a tracked file in a build script or test code),
        and for each such path to tracked documentation (DOCUMENTATION or `docs`) outside every
        member but the root package, plus (manifest, path, member) for each declared read that
        matches no tracked file."""
        files = set(files)
        problems = self.stale_reads(files)
        if compiled is None:
            compiled = self.compiled_sources(files)
        sources, codes, graph = compiled['sources'], compiled['codes'], compiled['graph']
        # A member reads the files that a source names in the context the member compiles it in.
        reads = {}
        for node, readers in compiled['nodes'].items():
            path = node[0]
            for reader in readers:
                targets = {target for target, _ in self.member_edges.get((node, reader), graph[node])}
                reads.setdefault((path, reader), set()).update(targets)
        owners = {}
        run_sources = self.run_sources(graph, compiled['nodes'], codes)
        for (path, reader) in sorted(reads):
            text = sources[path]
            code = codes.get(path)
            include_context = None
            if (reader not in self.root_members.get(path, ())
                    and any(rust_unit(text).by_kind.get(kind)
                            for kind in ('macro_invocation', 'macro_definition'))):
                include_context = self.parent_contexts(compiled, path, reader).get(path)
            found = reads[(path, reader)] | set(include_paths(
                path, text, code, directory=self.dirs[reader], uncertainties=self.uncertainties,
                context=include_context, invocation_paths=self.macro_invocation_paths(path, reader)))
            found.update(self.dependency_macro_reads(path, reader, sources))
            resolved = self.resolved_reads.setdefault((path, reader), set())
            resolved.update(found)
            # Target metadata names the crate roots; a member without it falls back to file names.
            contexts = compiled['context_index'].get((path, reader), ())
            for crate_root in contexts:
                analysis = self.analyze_source(compiled, path, reader, crate_root)
                found.update(analysis.reads - analysis.unverified_reads)
                resolved.update(analysis.resolved_reads)
                self.uncertainties.update(analysis.uncertainties)
                if self.runs_from_member(path, text, reader, run_sources):
                    analysis = self.analyze_source(compiled, path, reader, crate_root, cwd_relative=True)
                    found.update(read for read in analysis.reads - analysis.unverified_reads
                                 if any(covers(read, f) for f in files))
                    resolved.update(read for read in analysis.resolved_reads if any(covers(read, f) for f in files))
                    self.uncertainties.update(analysis.uncertainties)
            for read in sorted(found | resolved):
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


def read_source(path):
    source = Path(path)
    if source.stat().st_size > 32 * 1024 * 1024:
        raise OSError('Source exceeds the 32 MiB analysis limit')
    return source.read_text(encoding='utf-8', errors='replace')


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
    compiled = repo.compiled
    for source, member, root in compiled['contexts']:
        analysis = workspace.analyze_source(compiled, source, member, root,
                           cwd_relative=workspace.runs_from_member(source, compiled['sources'][source], member))
        workspace.uncertainties.update(analysis.uncertainties)
    if workspace.uncertainties:
        return True, 'Rust analysis is uncertain; every platform is selected'
    affected = workspace.with_dependents(workspace.platform_crates(repo.tracked, repo.compiled) | set(crates))
    if workspace.uncertainties:
        return True, 'Rust analysis is uncertain; every platform is selected'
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
        readers = sorted(workspace.readers(path) & affected)
        if readers:
            return True, f'{path} is read by {readers[0]}, which has platform code or depends on a crate that does'
    return False, f'none of the {len(changed)} changed files can change platform behaviour'


def test_selection(changed, paths, docs, workspace, compilers=None):
    """(tests, reason, selected members) for the changed files of a pull request. `compilers` ({file:
    the members that compile it}, from compiled_sources) defaults to the members whose targets name
    each crate root."""
    if workspace.uncertainties:
        return 'all', 'Rust analysis is uncertain; every test is selected', None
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


def validate_reads(workspace, problems):
    if problems:
        for where, read, member in problems:
            print(f'::error file={where}::{where}: {read} is not declared in {workspace.manifest(member)} '
                  'under [package.metadata.craft] reads, or a declared read matches no tracked file')
        raise SystemExit(f'{len(problems)} undeclared or stale cross-member reads; a member that reads another '
                         "member's files lists them in its Cargo.toml under [package.metadata.craft] reads")


def decide(event, labels, label, paths, crates, docs=(), select_tests=False, base='HEAD^1'):
    """A dict with platform, reason, tests, tests_reason, selected and members for the run in the
    current directory. `selected` is None when every test runs."""
    result = {'tests': 'all', 'tests_reason': 'test selection is off', 'selected': None, 'members': []}
    if event != 'pull_request':
        return {**result, 'platform': True, 'reason': f'event {event}', 'tests_reason': f'event {event}'}
    if IMPORT_ERROR is not None:
        if event == 'pull_request' and (select_tests or crates):
            repo = Repository()
            unknown = sorted(set(crates) - set(repo.workspace.dirs))
            if unknown:
                raise SystemExit(f'select-crates names crates that are not workspace members: {", ".join(unknown)}')
            if select_tests:
                if any(repo.workspace.reads.values()):
                    validate_reads(repo.workspace, repo.workspace.stale_reads(repo.tracked))
                result['members'] = sorted(repo.workspace.dirs)
        print('::warning::Rust parser could not be imported; selecting every platform and every test')
        return {**result, 'platform': True, 'reason': 'Rust parser is unavailable',
                'tests_reason': 'Rust parser is unavailable'}
    repo = Repository()
    if select_tests:
        problems = repo.workspace.undeclared_reads(repo.tracked, repo.compiled, docs)
        if repo.workspace.uncertainties:
            problems = [(where, read, member) for where, read, member in problems
                        if where == repo.workspace.manifest(member)
                        or read in repo.workspace.resolved_reads.get((where, member), ())]
        validate_reads(repo.workspace, problems)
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

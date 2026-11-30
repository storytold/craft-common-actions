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
of a feature-unified build) or a non-documentation file outside every member changed. A change to
documentation that a member declares a read of selects that member and its dependents; a change to
documentation outside every member that no member declares a read of runs no tests. The same pass fails when a member compiles a source that
names a path into another member's directory that the member's `reads` does not declare, so the
declarations stay complete. A member compiles its own sources, the files its `#[path]` modules
name, and the modules those files declare, wherever they are. The job log lists the members whose
tests do not run. With `--shard-members` (one line per test shard: the members it tests, `(rest)` or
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
# A predicate that differs between Linux, macOS and Windows. Any target_os or target_vendor
# counts: a Linux-only branch has an alternative that runs on the other systems.
PLATFORM = re.compile(r'\b(?:windows|unix|target_os|target_vendor)\b|\btarget_family\s*=\s*"(?:windows|unix)"')

# A string literal that climbs out of its directory: `"../x"`, or `"/../x"` as concat!'ed onto
# CARGO_MANIFEST_DIR.
RELATIVE = re.compile(r'"(/?(?:\.\./)+[^"\\\n]*)"')
# An include_str!/include_bytes! call just before a literal makes it relative to the file.
INCLUDE = re.compile(r'\binclude_(?:str|bytes)!\s*[(\[{]\s*(?:r\#*)?$')
# An include_str!/include_bytes! call in source with literal contents blanked.
INCLUDE_CALL = re.compile(r'\binclude_(?:str|bytes)!\s*[(\[{]\s*'
                          r'(?P<literal>r(?P<hashes>\#*)"[^"]*"(?P=hashes)|"[^"]*")')
# A `#[path = ...]` attribute just before a literal: module_paths resolves it.
PATH_ATTRIBUTE = re.compile(r'#\[\s*path\s*=\s*(?:r\#*)?$')

# A path attribute and its module in source with comments and literal contents blanked.
MODULE_PATH = re.compile(r'#\[\s*path\s*=\s*(?P<literal>r(?P<hashes>\#*)"[^"]*"(?P=hashes)|"[^"]*")'
                         r'\s*\]\s*(?:#\[[^\]]*\]\s*)*'
                         r'(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(?:r#)?\w+\s*(?P<kind>[{;])')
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
    return path == declared or path.startswith(declared + '/')


def has_platform_cfg(text):
    for match in CFG.finditer(text):
        depth, end = 1, match.end()
        while end < len(text) and depth:
            depth += {'(': 1, ')': -1}.get(text[end], 0)
            end += 1
        if PLATFORM.search(text, match.end(), end):
            return True
    return False


def relative_paths(path, text, directory, code=None):
    """The repository paths that the `../` literals in `text` (the file at `path`, in the member at
    `directory`) name, normalized; paths that leave the repository are left out. An include_str! or
    include_bytes! path is relative to the file, and module_paths resolves a `#[path]` path. Any
    other literal names a path only in a file that uses CARGO_MANIFEST_DIR, relative to the member:
    elsewhere `../` literals are data (relationship targets, hrefs) that tests feed to parsers."""
    if '../' not in text:
        return
    manifest_relative = 'CARGO_MANIFEST_DIR' in text
    if code is None:
        code = blank_literals(text)
    for match in RELATIVE.finditer(text):
        if code[match.start()] != '"':
            continue
        literal = match[1]
        before = max(0, match.start() - 40)
        if PATH_ATTRIBUTE.search(code, before, match.start()):
            continue
        if literal.startswith('/'):
            base, literal = directory, literal[1:]
        elif INCLUDE.search(code, before, match.start()):
            base = posixpath.dirname(path)
        elif manifest_relative:
            base = directory
        else:
            continue
        resolved = posixpath.normpath(posixpath.join(base, literal))
        if resolved != '..' and not resolved.startswith('../'):
            yield resolved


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


def include_paths(path, text, code=None):
    """The repository paths that the include_str!/include_bytes! literals in `text` (the file at
    `path`) name, relative to the file and normalized; absolute paths and paths that leave the
    repository are left out."""
    if 'include_' not in text:
        return
    if code is None:
        code = blank_literals(text)
    for match in INCLUDE_CALL.finditer(code):
        token = text[match.start('literal'):match.end('literal')]
        literal = path_literal(token)
        if not literal or literal.startswith('/'):
            continue
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), literal))
        if resolved != '..' and not resolved.startswith('../'):
            yield resolved


def blank_literals(text):
    """`text` with the contents of its comments and string and character literals replaced by
    spaces (newlines and string delimiters kept), so every offset points at the same source."""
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
        contents = token[keep_start:len(token) - keep_end]
        inner = ('\n'.join(' ' * len(line) for line in contents.split('\n'))
                 if '\n' in contents else ' ' * len(contents))
        out.append(token[:keep_start] + inner + (token[-keep_end:] if keep_end else ''))
        pos = end
    out.append(text[pos:])
    return ''.join(out)


def module_declarations(code, pattern):
    """The matches of `pattern` in `code` that start a word (the patterns have no `\\b`)."""
    for match in pattern.finditer(code):
        before = code[match.start() - 1:match.start()]
        if not before or not (before.isalnum() or before == '_'):
            yield match


def module_paths(path, text, crate_roots=None, sources=None, path_module=False, code=None,
                 ordinary_modules=None, kinds=None):
    """The repository paths of the files that the `#[path = "..."]` attributes in `text` (the file
    at `path`) compile in, normalized; paths that leave the repository are left out. A path is
    relative to the file's directory, and inside inline modules to the directories those modules
    name (their own `#[path]`, else their names), after the file's name unless the file is a crate
    root or mod.rs or the outermost inline module has its own `#[path]`, as rustc resolves it. With
    sources, ordinary modules name existing files too; files loaded through #[path] own their
    directory. Without target metadata, filenames identify crate roots. With `kinds`, each target's
    kinds ('file' for a #[path] target, 'module' for an ordinary module) are added to kinds[target]."""
    if (sources is None and 'path' not in text) or not MODULE_CANDIDATE.search(text):
        return
    if code is None:
        code = blank_literals(text)
    directories, files, attributed = {}, [], set()
    for match in MODULE_PATH.finditer(code):
        token = text[match.start('literal'):match.end('literal')]
        literal = path_literal(token)
        if match['kind'] == '{':
            directories[match.end('kind') - 1] = literal if literal is not None else False
        else:
            if literal is not None:
                files.append((match.start(), 'file', literal))
            attributed.add(match.end())
    if sources is not None:
        files.extend((m.start(), 'module', m[1]) for m in module_declarations(code, OUTLINE_MODULE)
                     if m.end() not in attributed)
    if not files:
        return
    names = {match.end() - 1: match[1] for match in module_declarations(code, INLINE_MODULE)}
    events = sorted([(m.start(), m[0], '') for m in re.finditer(r'[{}]', code)] + files)
    stack, open_braces = [], []
    for position, kind, value in events:
        if kind == '{':
            stack.append(directories.get(position, names.get(position)))
            open_braces.append(position)
        elif kind == '}':
            if stack:
                stack.pop()
                open_braces.pop()
        else:
            if False in stack:
                continue
            modules = [d for d in stack if d is not None]
            directory = posixpath.dirname(path)
            is_root = path_module or (MOD_RS.search(path) if crate_roots is None else
                                      path in crate_roots or posixpath.basename(path) == 'mod.rs')
            # An outermost inline module with its own #[path] resolves from the file's directory.
            outermost = next((p for p, d in zip(open_braces, stack) if d is not None), None)
            if (modules or kind == 'module') and not is_root and outermost not in directories:
                directory = posixpath.join(directory, posixpath.splitext(posixpath.basename(path))[0])
            resolved = posixpath.normpath(posixpath.join(directory, *modules, value))
            if resolved != '..' and not resolved.startswith('../'):
                if kind == 'module':
                    for target in (resolved + '.rs', posixpath.join(resolved, 'mod.rs')):
                        if target in sources:
                            if ordinary_modules is not None:
                                ordinary_modules.add(target)
                            if kinds is not None:
                                kinds.setdefault(target, set()).add(kind)
                            yield target
                else:
                    if kinds is not None:
                        kinds.setdefault(resolved, set()).add(kind)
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
        self.legacy_roots = set()
        for p in packages:
            directory = Path(p['manifest_path']).resolve().parent
            relative = directory.relative_to(root).as_posix()
            self.dirs[p['name']] = '' if relative == '.' else relative
            if 'targets' in p:
                for target in p['targets']:
                    source = Path(target['src_path']).resolve()
                    if source.is_relative_to(root):
                        self.crate_roots.add(source.relative_to(root).as_posix())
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

    def platform_crates(self, files):
        """Members with a platform cfg in a tracked .rs file or Cargo.toml."""
        found = set()
        for path in files:
            name = PurePosixPath(path).name
            if not (name.endswith('.rs') or name == 'Cargo.toml'):
                continue
            owner = self.owner(path)
            if owner is None or owner in found:
                continue
            try:
                text = Path(path).read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            if has_platform_cfg(text):
                found.add(owner)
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
        path_modules = set()
        reached = {target for targets in path_targets.values() for target in targets}
        while reached - path_modules:
            pending = (reached - path_modules) & sources.keys()
            path_modules |= reached
            reached = set()
            for path in pending:
                resolved = set(self.module_paths(path, sources[path], path_module=True,
                                                 code=codes.get(path)))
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

    def compile_contexts(self, sources, codes=None, tracked=()):
        """{file: {member: the module targets of the file as that member compiles it}} for the Rust
        sources in `sources` ({file: text}). The member that holds a file compiles it as an ordinary
        module; a file that a `#[path]` attribute loads compiles as one that owns its directory, and
        an ordinary module declaration loads an ordinary module, so a file shared by two members can
        name different targets for each. Targets are sources, or `#[path]` targets in `tracked`."""
        codes = codes or {}
        resolved = {}
        contexts = {path: {} for path in sources}
        seen = set()
        # A #[path] target other than a crate root starts in its owner's path context, and any other
        # file in its owner's ordinary context. An ordinary module declaration that reaches a #[path]
        # target adds the ordinary context. Every member uses only the context of the edge that
        # loads the file.
        path_targets = {}
        self.module_targets(sources, codes, path_targets)
        path_modules = {t for targets in path_targets.values() for t in targets} - self.crate_roots
        stack = [(path, path in path_modules, owner) for path in sources
                 if (owner := self.owner(path)) is not None]
        while stack:
            state = stack.pop()
            if state in seen:
                continue
            seen.add(state)
            path, path_module, member = state
            if (path, path_module) not in resolved:
                kinds = {}
                for _ in self.module_paths(path, sources[path], sources, path_module, codes.get(path),
                                           kinds=kinds):
                    pass
                resolved[path, path_module] = [
                    (target, kind == 'file') for target, found in kinds.items() for kind in sorted(found)
                    if target in sources or (kind == 'file' and target in tracked)]
            targets = contexts[path].setdefault(member, set())
            for target, target_path_module in resolved[path, path_module]:
                targets.add(target)
                if target in sources:
                    stack.append((target, target_path_module, member))
        return contexts

    def compilers(self, sources, contexts=None):
        """{file: the members that compile it} for the Rust sources in `sources` ({file: text}): the
        member that holds it, and every member that compiles a file whose module declarations name
        it, followed through any number of such files."""
        if contexts is None:
            contexts = self.compile_contexts(sources)
        return {path: set(contexts[path]) for path in sources}

    def module_paths(self, path, text, sources=None, path_module=False, code=None,
                     ordinary_modules=None, kinds=None):
        roots = (None if self.legacy_roots and self.owner(path) in self.legacy_roots
                 else self.crate_roots)
        return module_paths(path, text, roots, sources, path_module, code, ordinary_modules, kinds)

    def undeclared_reads(self, files):
        """(file, path, member) for each path into another member's directory that a tracked Rust
        source names and the `reads` of a member that compiles the file does not cover (an
        include_str!/include_bytes! or `#[path]` path, or a `../` literal in a file that uses
        CARGO_MANIFEST_DIR), plus (manifest, path, member) for each declared read that matches no
        tracked file."""
        files = set(files)
        problems = []
        for name, reads in self.reads.items():
            for declared in reads:
                parts = declared.split('/')
                if not declared or '..' in parts or '.' in parts or not any(covers(declared, f) for f in files):
                    problems.append((self.manifest(name), declared, name))
        sources = {}
        for path in files:
            if path.endswith('.rs') or path in self.crate_roots:
                try:
                    sources[path] = Path(path).read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
        codes = {path: blank_literals(text) for path, text in sources.items()
                 if 'include_' in text or '../' in text or MODULE_CANDIDATE.search(text)}
        path_targets = {}
        self.module_targets(sources, codes, path_targets)
        attempted = set(sources)
        while True:
            pending = {target for paths in path_targets.values() for target in paths} & files - attempted
            if not pending:
                break
            attempted.update(pending)
            loaded = False
            for path in pending:
                try:
                    text = Path(path).read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
                sources[path] = text
                codes[path] = blank_literals(text)
                loaded = True
            if loaded:
                self.module_targets(sources, codes, path_targets)
        owners = {}
        for path, by_reader in self.compile_contexts(sources, codes, files).items():
            text = sources[path]
            code = codes.get(path)
            included = set(include_paths(path, text, code))
            for reader in sorted(by_reader):
                found = set(relative_paths(path, text, self.dirs[reader], code)) | included | by_reader[reader]
                for read in sorted(found):
                    if read not in owners:
                        owners[read] = self.owner(read + '/')
                    owner = owners[read]
                    if owner and owner != reader and not self.declares(reader, read):
                        problems.append((path, read, reader))
        return problems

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
        self._workspace = self._tracked = None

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
    affected = workspace.with_dependents(workspace.platform_crates(repo.tracked) | set(crates))
    for path in changed:
        owner = workspace.owner(path)
        if owner is None:
            if not matches(path, DOCUMENTATION + tuple(docs)):
                return True, f'{path} is outside every workspace member'
        elif owner in affected:
            return True, f'{path} is in {owner}, which has platform code or depends on a crate that does'
    return False, f'none of the {len(changed)} changed files can change platform behaviour'


def test_selection(changed, paths, docs, workspace):
    """(tests, reason, selected members) for the changed files of a pull request."""
    seeds, tree_readers = set(), set()
    for path in changed:
        pattern = matches(path, BUILD_SETUP + tuple(paths))
        if pattern:
            return 'all', f'{path} matches {pattern}', None
        owner = workspace.owner(path)
        if owner is None:
            if matches(path, DOCUMENTATION + tuple(docs)):
                seeds |= workspace.readers(path)
                continue
            return 'all', f'{path} is outside every workspace member', None
        if owner == '':
            return 'all', f'{path} is in the root package', None
        if path == workspace.manifest(owner):
            return 'all', f'{path} is a member manifest, whose features reach every crate of a unified build', None
        seeds.add(owner)
        seeds |= workspace.readers(path)
        # A member that reads every member's files at run time: its own tests read the change, and
        # its code does not change, so the members that depend on it are not selected for it.
        tree_readers |= workspace.reads_every_member
    if not seeds:
        return 'none', f'none of the {len(changed)} changed files is in a workspace member', set()
    selected = workspace.with_dependents(seeds) | tree_readers
    if selected == set(workspace.dirs):
        return 'all', f'every member depends on {", ".join(sorted(seeds | tree_readers))}', None
    return 'some', (f'{len(selected)} of {len(workspace.dirs)} members: {", ".join(sorted(seeds | tree_readers))} '
                    'and the members that depend on or read them'), selected


def decide(event, labels, label, paths, crates, docs=(), select_tests=False, base='HEAD^1'):
    """A dict with platform, reason, tests, tests_reason, selected and members for the run in the
    current directory. `selected` is None when every test runs."""
    result = {'tests': 'all', 'tests_reason': 'test selection is off', 'selected': None, 'members': []}
    if event != 'pull_request':
        return {**result, 'platform': True, 'reason': f'event {event}', 'tests_reason': f'event {event}'}
    repo = Repository()
    if select_tests:
        problems = repo.workspace.undeclared_reads(repo.tracked)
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
        tests, tests_reason, selected = test_selection(changed, paths, docs, repo.workspace)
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

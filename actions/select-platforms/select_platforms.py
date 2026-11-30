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
none when only documentation changed. The same pass fails when a member compiles a source that
names a path into another member's directory that the member's `reads` does not declare, so the
declarations stay complete. A member compiles its own sources, the files its `#[path]` modules
name, and the modules those files declare, wherever they are. The job log lists the members whose
tests do not run.

A pull request labelled `--label`, and every other event, runs every leg and every test.

Writes `os` (a JSON array for the matrix), `platform` (true/false), `reason`, `tests`
(all/some/none), `filter` (a nextest filterset), `skip` (the members whose tests do not run) and
`tests-reason` to GITHUB_OUTPUT.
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

# A decoded string literal that climbs out of its directory: `"../x"`, or `"/../x"` as concat!'ed
# onto CARGO_MANIFEST_DIR.
RELATIVE = re.compile(r'/?(?:\.\./)+[^\n]*\Z')
# A string literal in source with literal contents blanked: raw (group 1 holds its hashes) or not,
# each plain, byte (`b`) or C (`c`).
STRING_LITERAL = re.compile(r'(?<![\w#])(?:[bc]?r(\#*)"[^"]*"\1|[bc]?"[^"]*")')
# An escape that can spell `.` or `/`, or a line continuation after a dot.
PATH_ESCAPE = re.compile(r'\\(?:x2[eEfF]|u\{(?:0[0_]*)?2_*[eEfF]_*\})|\.\\\r?\n')
# TOML strings and comments, for toml_code.
TOML_LEXEMES = re.compile(r'"""(?:[^"\\]|\\.|"(?!""))*"""|\'\'\'.*?\'\'\'|"(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\'|#[^\n]*',
                          re.S)
# An include_str!/include_bytes! call just before a literal makes it relative to the file.
INCLUDE = re.compile(r'include_(?:str|bytes)!\s*\(\s*(?:r\#*)?$')
# An include_str!/include_bytes! call in source with literal contents blanked.
INCLUDE_CALL = re.compile(r'\binclude_(?:str|bytes)!\s*\(\s*'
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


def has_platform_cfg(text, manifest=False):
    """Whether `text`, Rust source or with `manifest` a Cargo.toml, has a platform cfg outside its
    comments. Rust doc comments count, since their code blocks compile as doc tests."""
    if not CFG.search(text) or not PLATFORM.search(text):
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


def relative_paths(path, text, directory, code=None):
    """The repository paths that the `../` literals in `text` (the file at `path`, in the member at
    `directory`) name, normalized; paths that leave the repository are left out. An include_str! or
    include_bytes! path is relative to the file, and module_paths resolves a `#[path]` path. Any
    other literal names a path only in a file that uses CARGO_MANIFEST_DIR, relative to the member:
    elsewhere `../` literals are data (relationship targets, hrefs) that tests feed to parsers.
    Literals are decoded first, so escapes count."""
    if not may_climb(text):
        return
    manifest_relative = 'CARGO_MANIFEST_DIR' in text
    if code is None:
        code = blank_literals(text)
    for match in STRING_LITERAL.finditer(code):
        token = text[match.start():match.end()].lstrip('bc')
        if '../' not in token and not PATH_ESCAPE.search(token):
            continue
        literal = path_literal(token)
        if literal is None or not RELATIVE.match(literal):
            continue
        quote = text.index('"', match.start())
        before = max(0, quote - 40)
        if PATH_ATTRIBUTE.search(text, before, quote):
            continue
        if literal.startswith('/'):
            base, literal = directory, literal[1:]
        elif INCLUDE.search(text, before, quote):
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


def module_paths(path, text, crate_roots=None, sources=None, path_module=False, code=None,
                 ordinary_modules=None):
    """The repository paths of the files that the `#[path = "..."]` attributes in `text` (the file
    at `path`) compile in, normalized; paths that leave the repository are left out. A path is
    relative to the file's directory, and inside inline modules to the directories those modules
    name (their own `#[path]`, else their names), after the file's name unless the file is a crate
    root or mod.rs, as rustc resolves it. With sources, ordinary modules name existing files too;
    files loaded through #[path] own their directory. Without target metadata, filenames identify
    crate roots."""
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
    stack = []
    for position, kind, value in events:
        if kind == '{':
            stack.append(directories.get(position, names.get(position)))
        elif kind == '}':
            if stack:
                stack.pop()
        else:
            if False in stack:
                continue
            modules = [d for d in stack if d is not None]
            directory = posixpath.dirname(path)
            is_root = path_module or (MOD_RS.search(path) if crate_roots is None else
                                      path in crate_roots or posixpath.basename(path) == 'mod.rs')
            if (modules or kind == 'module') and not is_root:
                directory = posixpath.join(directory, posixpath.splitext(posixpath.basename(path))[0])
            resolved = posixpath.normpath(posixpath.join(directory, *modules, value))
            if resolved != '..' and not resolved.startswith('../'):
                if kind == 'module':
                    for target in (resolved + '.rs', posixpath.join(resolved, 'mod.rs')):
                        if target in sources:
                            if ordinary_modules is not None:
                                ordinary_modules.add(target)
                            yield target
                else:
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

    def compilers(self, sources, targets=None):
        """{file: the members that compile it} for the Rust sources in `sources` ({file: text}): the
        member that holds it, and every member that compiles a file whose module declarations name
        it, followed through any number of such files."""
        compiled = {path: {self.owner(path)} - {None} for path in sources}
        if targets is None:
            targets = self.module_targets(sources)
        stack = list(sources)
        while stack:
            path = stack.pop()
            for target in targets[path]:
                if not compiled[path] <= compiled[target]:
                    compiled[target] |= compiled[path]
                    stack.append(target)
        return compiled

    def module_paths(self, path, text, sources=None, path_module=False, code=None,
                     ordinary_modules=None):
        roots = (None if self.legacy_roots and self.owner(path) in self.legacy_roots
                 else self.crate_roots)
        return module_paths(path, text, roots, sources, path_module, code, ordinary_modules)

    def compiled_sources(self, files):
        """The tracked Rust sources in `files` and how they compile, as a dict: `sources` ({file:
        text}: every .rs file, every crate root and every file a module declaration names, followed
        to any depth), `codes` (blanked sources), `path_targets`, `targets` and `compilers` ({file:
        the members that compile it})."""
        files = set(files)
        sources = {}
        for path in files:
            if path.endswith('.rs') or path in self.crate_roots:
                try:
                    sources[path] = Path(path).read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
        codes = {path: blank_literals(text) for path, text in sources.items()
                 if 'include_' in text or may_climb(text) or MODULE_CANDIDATE.search(text)}
        path_targets = {}
        targets = self.module_targets(sources, codes, path_targets)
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
                targets = self.module_targets(sources, codes, path_targets)
        return {'sources': sources, 'codes': codes, 'path_targets': path_targets, 'targets': targets,
                'compilers': self.compilers(sources, targets)}

    def undeclared_reads(self, files, compiled=None):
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
        if compiled is None:
            compiled = self.compiled_sources(files)
        sources, codes, path_targets, targets = (compiled['sources'], compiled['codes'],
                                                 compiled['path_targets'], compiled['targets'])
        owners = {}
        for path, readers in compiled['compilers'].items():
            text = sources[path]
            code = codes.get(path)
            shared = (path_targets[path] & files) | set(include_paths(path, text, code))
            shared.update(targets[path])
            for reader in sorted(readers):
                found = set(relative_paths(path, text, self.dirs[reader], code)) | shared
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
        problems = repo.workspace.undeclared_reads(repo.tracked, repo.compiled)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--os', required=True, help='JSON array of every leg')
    parser.add_argument('--select-os', required=True, help='JSON array of the legs that need a platform change')
    parser.add_argument('--paths', default='', help='extra globs, one per line, that run every leg and every test')
    parser.add_argument('--crates', default='', help='extra crate names, one per line, treated as platform crates')
    parser.add_argument('--docs', default='', help='extra globs, one per line, of files outside every member that no build or test reads')
    parser.add_argument('--select-tests', default='false', choices=('true', 'false'), help='select the tests too')
    parser.add_argument('--label', default='', help='a pull request label that runs every leg and every test')
    args = parser.parse_args(argv)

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
    if 'GITHUB_OUTPUT' in os.environ:
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
            out.write(f'os={json.dumps(legs, separators=(",", ":"))}\nplatform={str(result["platform"]).lower()}\n'
                      f'reason={reason}\ntests={result["tests"]}\nfilter={test_filter}\nskip={skip}\n'
                      f'tests-reason={tests_reason}\n')
    if 'GITHUB_STEP_SUMMARY' in os.environ:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write(f'Gate legs: {", ".join(legs)}. {reason}.\n')
            if args.select_tests == 'true':
                out.write(f'\nTests: {result["tests"]}. {tests_reason}.\n')
                if skip:
                    out.write(f'\nSkipped members: {skip}.\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())

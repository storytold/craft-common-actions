"""Unpacks the split warm legs' files into the target directory (actions/warm-merge).

Reads DIRECTORY (the downloaded artifacts), PREFIX (their names before the shard number),
SHARDS (the expected count), CARGO_TARGET_DIR (default `target`), CRAFT_CACHE_UNITS
(the record actions/cache-trim reads) and REPORT_SKIP (`true`: a replaced base exits 0 and
writes `skip=true` to GITHUB_OUTPUT instead of failing; a merge writes `skip=false`).
"""
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

META = Path('.ci-cache-meta/commit')
COMMIT = re.compile(r'[0-9a-f]{40}')
UNIT = re.compile(r'[0-9a-f]{16}')
WINDOWS = os.name == 'nt'


def legs(directory, prefix, shards):
    """The directories of this runner's legs. One downloaded artifact lands in `directory` itself."""
    found = [directory] if shards == 1 and (directory / 'warm.tar').is_file() else []
    if directory.is_dir():
        name = re.compile(re.escape(prefix) + r'[0-9]+')
        found += sorted(d for d in directory.iterdir() if d.is_dir() and name.fullmatch(d.name))
    expected = {f'{prefix}{k}' for k in range(1, shards + 1)}
    if directory in found:
        if len(found) != 1:
            raise ValueError('duplicate warm artifacts')
    elif {d.name for d in found} != expected:
        raise ValueError(f'expected exactly one warm artifact for each shard 1..{shards}')
    return found


def text(path):
    return path.read_text(encoding='utf-8').strip() if path.is_file() else ''


class BaseReplaced(ValueError):
    """The merge leg restored another entry in the warm legs' cache lineage."""


# actions/rust-cache's digest of an empty restored target directory (SHA-256 of zero entries).
EMPTY_TARGET = hashlib.sha256().hexdigest()


def restored_nothing(identity):
    """A leg whose cache download missed or failed: no commit, and no entry or an empty target's."""
    base, entry = identity
    return not base and (not entry or re.fullmatch(rf'deps-false-[^\r\n]+-restored-{EMPTY_TARGET}', entry))


def check_base(legs, restored):
    """Requires matching identities or empty legs; reports replacements in the same cache lineage."""
    if restored == legs:
        return
    if legs == ('', ''):
        # Dependency cache-hit=false can include a fallback restore, so only empty metadata
        # identifies legs that restored nothing and built every unit they use.
        return
    workspace = r'[0-9]+(?:-[0-9]+)?'
    dependencies = r'deps-(?:true|false)-([^\r\n]+)'
    old, new = (re.fullmatch(dependencies, entry) for _, entry in (legs, restored))
    if (all(re.fullmatch(workspace, entry) for _, entry in (legs, restored))
            or (old and new and re.sub(r'-restored-[0-9a-f]{64}$', '', old[1])
                == re.sub(r'-restored-[0-9a-f]{64}$', '', new[1]))):
        raise BaseReplaced('another run saved an entry in between; this run saves nothing '
                           '(the next main run saves)')
    raise ValueError('the merge leg restored a different cache identity than the warm legs; '
                     'this run saves nothing')


def report_skip(skip):
    """Writes `skip=true` or `skip=false` for the workflow's save step, which runs only on an
    explicit false: without GITHUB_OUTPUT the step reads no output and saves nothing."""
    output = os.environ.get('GITHUB_OUTPUT')
    if not output:
        return
    with open(output, 'a', encoding='utf-8') as file:
        file.write(f'skip={"true" if skip else "false"}\n')


def junction(path):
    if hasattr(os.path, 'isjunction'):
        return os.path.isjunction(path)
    try:
        attributes = getattr(os.lstat(path), 'st_file_attributes', 0)
    except FileNotFoundError:
        return False
    return bool(attributes & 0x400) and not os.path.islink(path)  # FILE_ATTRIBUTE_REPARSE_POINT


def unlink(path, target):
    """Removes a file. A read-only file on Windows has the attribute cleared first."""
    try:
        path.unlink()
    except PermissionError:
        if not WINDOWS or path.is_symlink():
            raise
        info = path.stat()
        remaining = None
        if info.st_nlink > 1:
            resolved = Path(os.path.realpath(path.parent), path.name)
            for parent, subdirs, files in os.walk(target, followlinks=False):
                subdirs[:] = [d for d in subdirs if not junction(os.path.join(parent, d))]
                remaining = next((candidate for entry in files
                                  if (candidate := Path(os.path.realpath(parent), entry)) != resolved
                                  and os.path.samestat(candidate.lstat(), info)), None)
                if remaining is not None:
                    break
            # Without another name under target, a shared mode cannot be restored after unlink.
            if remaining is None:
                raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        try:
            path.unlink()
        except OSError:
            if remaining is None:
                remaining = path
            raise
        finally:
            if remaining is not None:
                os.chmod(remaining, stat.S_IMODE(info.st_mode))


def unit_key(name):
    """The `<profile>/build/<package>/<hash>` unit directory an archive member lies in, or None."""
    parts = PurePosixPath(name).parts
    for i in range(len(parts) - 2):
        if parts[i] == 'build' and UNIT.fullmatch(parts[i + 2]):
            return PurePosixPath(*parts[:i + 3]).as_posix()
    return None


def units(archive):
    """Each unit directory in `archive`, with its member names, its oldest file's mtime, its own
    fingerprint hashes, the fingerprint hashes of the units it was built against, and a digest of
    its crate metadata (`.rmeta`, or a proc macro's shared library), which holds the crate's SVH."""
    found = {}
    with tarfile.open(archive) as tar:
        for member in tar:
            key = unit_key(member.name)
            if key is None:
                continue
            unit = found.setdefault(key, {'names': set(), 'mtime': math.inf, 'own': set(), 'deps': set(),
                                          'meta': {}})
            unit['names'].add(member.name)
            if member.islnk() and unit_key(member.linkname) is None:
                # The profile-level copy tar stored first goes with the unit it was uplifted from.
                unit['names'].add(member.linkname)
            # A hard link's data is its target's, which extractfile reads.
            if not (member.isfile() or member.islnk()):
                continue
            unit['mtime'] = min(unit['mtime'], member.mtime)
            inner = PurePosixPath(member.name).relative_to(PurePosixPath(key)).parts
            if len(inner) != 2:
                continue
            folder, file = inner
            if folder == 'fingerprint':
                if file.endswith('.json'):
                    data = tar.extractfile(member)
                    try:
                        fingerprint = json.loads(data.read().decode('utf-8'))
                    except ValueError:
                        continue
                    deps = fingerprint.get('deps') if isinstance(fingerprint, dict) else None
                    for dep in deps if isinstance(deps, list) else []:
                        if isinstance(dep, list) and len(dep) == 4 and isinstance(dep[3], int) \
                                and 0 <= dep[3] < 1 << 64:
                            # Cargo writes a fingerprint file as the hash's little-endian bytes in hex.
                            unit['deps'].add(dep[3].to_bytes(8, 'little').hex())
                elif '.' not in file and not file.startswith(('dep-', 'output-')):
                    value = tar.extractfile(member).read(65).decode('ascii', 'replace').strip()
                    if UNIT.fullmatch(value):
                        unit['own'].add(value)
            elif folder == 'out' and file.endswith(('.rmeta', '.so', '.dylib', '.dll')):
                digest = hashlib.sha256()
                data = tar.extractfile(member)
                for block in iter(lambda: data.read(1 << 20), b''):
                    digest.update(block)
                unit['meta'][file] = digest.hexdigest()
    for unit in found.values():
        meta = unit.pop('meta')
        unit['digest'] = hashlib.sha256(json.dumps(sorted(meta.items())).encode()).hexdigest() if meta else None
    return found


def plan(legs_units):
    """Picks one leg for each unit directory, so that every unit kept is extracted with all of its
    files from one leg and was built against the copies of its dependencies that are kept.

    Two legs that each built a unit can hold different metadata for it (rustc's output for one
    unit is not always the same in two jobs). A dependent unit from one leg next to its dependency from
    another fails to compile ("can't find crate" or "colliding StableCrateId values"). A unit is
    taken from the leg with its oldest copy that is consistent with its dependencies' choices, and
    a unit no leg can supply consistently is left out, so Cargo builds it again.

    Only a leg that packed a unit's fingerprint built it; a leg holding only some of its files (the
    hard-link mates of a fresh unit's profile-level files) does not supply it while another leg
    built it. Dependencies are decided before their dependents.

    Returns, for each leg, the member names not to extract, and the unit directories left out."""
    holders, partial = {}, {}
    for index, found in enumerate(legs_units):
        for key, unit in found.items():
            (holders if unit['own'] else partial).setdefault(key, []).append(index)
    order = {key: sorted(legs, key=lambda i: (legs_units[i][key]['mtime'], i)) for key, legs in holders.items()}
    by_hash = [{value: key for key, unit in found.items() for value in unit['own']} for found in legs_units]
    packed = {value for found in by_hash for value in found}
    choice = {}

    def chosen(key):
        return choice.get(key)

    def consistent(key, leg):
        for value in legs_units[leg][key]['deps']:
            dep = by_hash[leg].get(value)
            if dep is None:
                # Built against the restored copy, which a copy from another leg would replace.
                if value in packed:
                    return False
                continue
            if dep == key:
                continue
            other = chosen(dep)
            if other == leg:
                continue
            if other is None:
                return False
            mine, kept = legs_units[leg][dep]['digest'], legs_units[other][dep]['digest']
            # Units without crate metadata (build-script runs, binaries) match one another.
            if mine != kept:
                return False
        return True

    def dependencies(key):
        return {dep for leg in order[key]for value in legs_units[leg][key]['deps']
                if (dep := by_hash[leg].get(value)) is not None and dep != key and dep in order}

    # Depth-first, dependencies first. Cargo's unit graph has no cycles; a cycle in damaged
    # fingerprints is cut where it is found.
    done, active = set(), set()
    for root in sorted(order):
        if root in done:
            continue
        stack =[(root, iter(sorted(dependencies(root))))]
        active.add(root)
        while stack:
            key, pending = stack[-1]
            dep = next((d for d in pending if d not in done and d not in active), None)
            if dep is not None:
                active.add(dep)
                stack.append((dep, iter(sorted(dependencies(dep)))))
                continue
            stack.pop()
            active.discard(key)
            if key in done:
                continue
            done.add(key)
            choice[key] = next((leg for leg in order[key] if consistent(key, leg)), None)
    skip = [set() for _ in legs_units]
    for key, legs in order.items():
        keep = chosen(key)
        for leg in legs + partial.get(key, []):
            if leg != keep:
                skip[leg] |= legs_units[leg][key]['names']
    return skip, sorted(key for key in order if chosen(key) is None)


def unpack(archive, target, kept, skip=frozenset()):
    """Extracts `archive` into `target`, keeping the older copy of a file an earlier leg wrote.
    Members named in `skip`, and hard links to them, are not extracted."""
    extracted = {}
    with tarfile.open(archive) as tar:
        directories, links, files = set(), {}, set()
        if WINDOWS:
            for member in tar.getmembers():
                if member.name in skip or (member.islnk() and member.linkname in skip):
                    continue
                # An entry the loop below skips keeps the earlier leg's copy on disk.
                if member.name in kept and kept[member.name] <= member.mtime:
                    continue
                path = PurePosixPath(member.name)
                directories.update(os.path.normcase(os.path.normpath(str(parent))) for parent in path.parents)
                if member.isdir():
                    directories.add(os.path.normcase(os.path.normpath(member.name)))
                elif member.issym():
                    links[os.path.normcase(os.path.normpath(member.name))] = os.path.normpath(
                        str(path.parent / member.linkname))
                else:
                    files.add(os.path.normcase(os.path.normpath(member.name)))

        real_target = os.path.realpath(target)

        def chain(name):
            """Yields each path that `name` resolves through, ending at a path no link member or restored link moves.

            `name` keeps its spelling for the file system; archive members are matched case-folded, and a link
            member in a leading component is resolved as well. A restored link under the target is followed, and
            the path it leads to is looked up in the archive again.
            """
            seen = set()
            # A link into its own subtree never repeats a path, so the hops are bounded as the OS bounds them.
            while (key := os.path.normcase(name)) not in seen and len(seen) < 40:
                seen.add(key)
                yield name, key
                parts = PurePosixPath(name.replace(os.sep, '/')).parts
                for count in range(1, len(parts)):
                    prefix = os.path.normcase(os.path.join(*parts[:count]))
                    if prefix in links:
                        name = os.path.normpath(os.path.join(links[prefix], *parts[count:]))
                        break
                else:
                    if key in links:
                        name = links[key]
                        continue
                    # One restored link at a time, so the archive is checked again after each hop.
                    for count in range(1, len(parts) + 1):
                        if not (target.joinpath(*parts[:count])).is_symlink():
                            continue
                        pointee = os.readlink(target.joinpath(*parts[:count]))
                        if pointee.startswith('\\\\?\\'):
                            pointee = pointee[4:]
                        if os.path.isabs(pointee):
                            pointee = os.path.normpath(pointee)
                            root = next((r for r in (str(target), real_target)
                                         if Path(pointee).is_relative_to(Path(r))), None)
                            if root is None:
                                return
                            pointee = os.path.relpath(pointee, root)
                        else:
                            pointee = os.path.join(*parts[:count - 1], pointee) if count > 1 else pointee
                        name = os.path.normpath(os.path.join(pointee, *parts[count:]))
                        if os.path.isabs(name) or name.split(os.sep)[0] == '..':
                            return
                        break
                    else:
                        return

        def names_directory(name):
            """Reports whether `name` resolves to a directory. Returns None when it resolves to a file member."""
            last = None
            for last, key in chain(name):
                # Members can be stored through a directory link, so their own paths match first.
                if key in directories:
                    return True
                if key in files:
                    return None
            return last is not None and (target / last).is_dir()

        # Windows marks a link to an existing directory as a directory link, so a link to a file member is
        # created after every other member, once that file has replaced any stale directory. Other links keep
        # the archive order, since members can be stored through a directory link.
        deferred, late = [], False
        for member in itertools.chain(tar, [None], deferred):
            if member is None:
                late = True
                # A link to another deferred link comes after it, so no stale directory remains at its target.
                waiting = {os.path.normcase(os.path.normpath(link.name)): link for link in deferred}
                ordered, placed = [], set()
                for link in deferred:
                    dependencies = []
                    while link is not None and id(link) not in placed:
                        placed.add(id(link))
                        dependencies.append(link)
                        referent = os.path.normpath(str(PurePosixPath(link.name).parent / link.linkname))
                        link = next((waiting[key] for _, key in chain(referent) if key in waiting), None)
                    ordered.extend(reversed(dependencies))
                deferred[:] = ordered
                continue
            if member.name in skip or (member.islnk() and member.linkname in skip):
                continue
            if member.name in kept and kept[member.name] <= member.mtime:
                continue
            if (WINDOWS and member.issym() and not late and names_directory(
                    os.path.normpath(str(PurePosixPath(member.name).parent / member.linkname))) is None):
                deferred.append(member)
                continue
            # Checked before anything at `dest` is removed.
            if os.path.isabs(member.name) or '..' in Path(member.name).parts:
                raise ValueError(f'{archive}: {member.name} is outside the target directory')
            dest = target / member.name
            # A symlinked directory on the way could still lead outside.
            if not Path(os.path.realpath(dest.parent)).is_relative_to(Path(os.path.realpath(target))):
                raise ValueError(f'{archive}: {member.name} is outside the target directory')
            if member.isdir() and dest.is_dir() and not dest.is_symlink():
                continue
            if dest.is_dir() and not dest.is_symlink():
                dest.rmdir()
            if member.islnk():
                source = target / member.linkname
                identity = extracted.get(member.linkname)
                if identity is not None and source.is_file() and not source.is_symlink():
                    info = source.stat()
                    if (info.st_dev, info.st_ino) == identity:
                        if hasattr(tarfile, 'tar_filter'):
                            tarfile.tar_filter(member, target)
                        if dest.is_symlink() or dest.is_file():
                            unlink(dest, target)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        os.link(source, dest)
                        kept[member.name] = member.mtime
                        extracted[member.name] = identity
                        continue
                data = tar.extractfile(member)
                if data is None:
                    raise ValueError(f'cannot read hard link: {member.name}')
                # Apply the same path checks as regular tar extraction.
                regular = tarfile.TarInfo(member.name)
                regular.size, regular.mode, regular.mtime = member.size, member.mode, member.mtime
                if hasattr(tarfile, 'tar_filter'):
                    tarfile.tar_filter(regular, target)
                if dest.is_symlink() or dest.is_file():
                    unlink(dest, target)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with data, dest.open('wb') as out:
                    shutil.copyfileobj(data, out)
                dest.chmod(member.mode)
                os.utime(dest, (member.mtime, member.mtime))
                kept[member.name] = member.mtime
                info = dest.stat()
                extracted[member.name] = (info.st_dev, info.st_ino)
                continue
            if dest.is_symlink() or dest.is_file():
                unlink(dest, target)
            if WINDOWS and member.issym():
                if hasattr(tarfile, 'tar_filter'):
                    tarfile.tar_filter(member, target)
                directory = bool(names_directory(
                    os.path.normpath(str(PurePosixPath(member.name).parent / member.linkname))))
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.symlink(member.linkname, dest, target_is_directory=directory)
                except OSError:
                    # tar's fallback would leave an empty directory in place of a directory link.
                    if directory:
                        raise ValueError(f'cannot extract directory symbolic link: {member.name}') from None
                    # Without the symlink privilege, the file the type check resolved to is copied instead.
                    referent = None
                    for referent, _ in chain(os.path.normpath(
                            str(PurePosixPath(member.name).parent / member.linkname))):
                        pass
                    source = Path(os.path.realpath(target / referent)) if referent is not None else None
                    if (source is None or not source.is_relative_to(Path(real_target))
                            or not source.is_file() or source.is_symlink()):
                        raise ValueError(f'cannot extract symbolic link: {member.name}') from None
                    shutil.copy2(source, dest)
                    kept[member.name] = member.mtime
                    extracted.pop(member.name, None)
                    continue
                else:
                    kept[member.name] = member.mtime
                    extracted.pop(member.name, None)
                    continue
            if hasattr(tarfile, 'tar_filter'):
                tar.extract(member, target, filter='tar')
            else:
                tar.extract(member, target)
            if member.issym() and not os.path.lexists(dest):
                raise ValueError(f'cannot extract symbolic link: {member.name}')
            kept[member.name] = member.mtime
            if member.isfile():
                info = dest.stat()
                extracted[member.name] = (info.st_dev, info.st_ino)
            else:
                extracted.pop(member.name, None)


def main():
    directory = Path(os.environ['DIRECTORY'])
    shards = int(os.environ['SHARDS'])
    if shards < 1:
        raise ValueError('shards must be positive')
    found = legs(directory, os.environ['PREFIX'], shards)
    bases, records = set(), []
    target = Path(os.environ.get('CARGO_TARGET_DIR') or 'target').resolve()
    pins = []
    for name, checkout in (
            ('craft-i18n', os.environ.get('CRAFT_I18N_DIR') or 'craft-i18n'),
            ('craft-fonts', os.environ.get('CRAFT_FONTS_DIR') or 'craft-fonts')):
        commit = ''
        if Path(checkout, '.git').exists():
            commit = subprocess.check_output(['git', '-C', checkout, 'rev-parse', 'HEAD'], text=True).strip()
        pins.append(f'{name}={commit}')
    pins = '\n'.join(pins)
    for leg in found:
        for name in ('warm.tar', 'base', 'pins', 'entry', 'start', 'target', 'units.jsonl'):
            if not (leg / name).is_file():
                raise ValueError(f'{leg.name} has no {name}')
        if text(leg / 'pins') != pins:
            raise ValueError(f'{leg.name} has different external checkout commits; this run saves nothing')
        base = text(leg / 'base')
        if base and not COMMIT.fullmatch(base):
            raise ValueError(f'{leg.name} has an invalid base commit')
        entry = text(leg / 'entry')
        if entry and not re.fullmatch(r'(?:[0-9]+(?:-[0-9]+)?|deps-(?:true|false)-[0-9a-f]{64}-[^\r\n]+)', entry):
            raise ValueError(f'{leg.name} has an invalid base entry')
        bases.add((base, entry))
        start = float(text(leg / 'start'))
        if not math.isfinite(start) or start < 0:
            raise ValueError(f'{leg.name} has an invalid start time')
        root = Path(text(leg / 'target'))
        if not root.is_absolute():
            raise ValueError(f'{leg.name} has no absolute target root')
        try:
            records.append(rewrite((leg / 'units.jsonl').read_text(encoding='utf-8'), root, target))
        except ValueError as error:
            raise ValueError(f'{leg.name}: {error}') from error
    merge_base = (text(META), os.environ['CRAFT_CACHE_RESTORED_ENTRY'].strip())
    try:
        if len(bases) != 1:
            restored = {identity for identity in bases if not restored_nothing(identity)}
            if len(restored) != 1:
                raise ValueError('the warm legs restored different commits or cache entries')
            if not restored_nothing(merge_base):
                # The merge leg must still match the legs that restored an entry.
                check_base(restored.pop(), merge_base)
            # A leg whose cache download missed or failed restored nothing and built every unit cold.
            raise BaseReplaced('a warm leg restored no cache entry while the others restored one; '
                               'this run saves nothing (the next main run saves)')
        check_base(bases.pop(), merge_base)
    except BaseReplaced as replaced:
        if os.environ.get('REPORT_SKIP', '').strip().lower() != 'true':
            # A caller that saves in rust-cache's post step must fail here to save nothing.
            raise
        report_skip(True)
        print(f'::notice::{replaced}')
        return 0
    target.mkdir(parents=True, exist_ok=True)
    skips, dropped = plan([units(leg / 'warm.tar') for leg in found])
    removed = prune(found, target, skips)
    real = Path(os.path.realpath(target))
    for key in dropped:
        unit = target / key
        if unit.is_dir() and not unit.is_symlink() and Path(os.path.realpath(unit)).is_relative_to(real):
            shutil.rmtree(unit)
            removed += 1
    record = os.environ.get('CRAFT_CACHE_UNITS', '')
    kept = {}
    for leg, lines, skip in zip(found, records, skips):
        unpack(leg / 'warm.tar', target, kept, skip)
        (leg / 'warm.tar').unlink()
        if record:
            with open(record, 'a', encoding='utf-8') as out:
                out.write(lines if lines.endswith('\n') or not lines else lines + '\n')
    print(f"unpacked {len(found)} warm legs' files ({len(kept)} files, {removed} removed, "
          f"{len(dropped)} units left out because no leg built them against the kept dependencies)")
    report_skip(False)
    return 0


def prune(legs, target, skips=None):
    """Removes obsolete files, symlinks and directories from each leg's `full-dirs` snapshots.
    Members a leg's `skips` entry names are not extracted, so they do not keep a restored file.
    Returns how many it removed."""
    skips = skips or [frozenset()] * len(legs)
    def paths(leg, name):
        # `full-dirs` has one directory per line; `links` is NUL-separated, as names can hold a newline.
        listing = leg / name
        if not listing.is_file():
            lines = []
        elif name == 'links':
            lines = [os.fsdecode(raw) for raw in listing.read_bytes().split(b'\0')]
        else:
            lines = listing.read_text(encoding='utf-8').splitlines()
        for line in filter(None, lines):
            path = PurePosixPath(line)
            if path.is_absolute() or '..' in path.parts or not path.parts:
                raise ValueError(f'{leg.name} lists a path outside the target directory: {line}')
            yield path

    directories, present, packed_dirs = set(), set(), set()
    for leg, skip in zip(legs, skips):
        directories.update(paths(leg, 'full-dirs'))
        # A link in a unit directory this leg does not supply belongs to the skipped copy.
        skipped = {unit_key(name) for name in skip} - {None}
        present.update(path for path in paths(leg, 'links') if unit_key(path.as_posix()) not in skipped)
        with tarfile.open(leg / 'warm.tar') as tar:
            for member in tar:
                path = PurePosixPath(member.name)
                if member.name not in skip and not (member.islnk() and member.linkname in skip):
                    present.add(path)
                packed_dirs.update(path.parents)
                if member.isdir():
                    packed_dirs.add(path)
    present.update(parent for path in list(present) for parent in path.parents)
    removed = 0
    real = Path(os.path.realpath(target))

    def inside(path):
        return Path(os.path.realpath(path)).is_relative_to(real)

    for directory in sorted(directories):
        base = target / directory.as_posix()
        if base.is_symlink() or junction(base) or not base.is_dir() or not inside(base):
            continue
        obsolete = []
        for parent, subdirs, files in os.walk(base, followlinks=False):
            # A symlinked directory is removed like a file when no leg kept it. The walk never
            # enters a junction, and never removes one.
            linked = [d for d in subdirs if os.path.islink(os.path.join(parent, d))]
            subdirs[:] = [d for d in subdirs if d not in linked and not junction(os.path.join(parent, d))]
            obsolete.extend(Path(parent, d) for d in subdirs
                            if PurePosixPath(Path(parent, d).relative_to(target).as_posix()) not in present)
            for entry in sorted(files + linked):
                file = Path(parent, entry)
                path = PurePosixPath(file.relative_to(target).as_posix())
                if path in present and path not in packed_dirs:
                    continue
                unlink(file, target)
                removed += 1
        for path in reversed(obsolete):
            if not any(path.iterdir()):
                path.rmdir()
                removed += 1
    return removed


def rewrite(units, root, target):
    """Rebases Cargo's recorded paths under this leg's target directory."""
    def normalized(value):
        value = str(value).replace('\\', '/')
        if value.startswith('//?/UNC/'):
            value = '//' + value[8:]
        elif value.startswith('//?/'):
            value = value[4:]
        if re.match(r'^[A-Za-z]:/', value):
            value = value[0].lower() + value[1:]
        return PurePosixPath(value)

    root = normalized(root)

    def path(value):
        try:
            return str(target / normalized(value).relative_to(root))
        except ValueError:
            return value

    lines = []
    recorded = False
    for line in units.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            lines.append(line)
            continue
        if isinstance(message, dict):
            if message.get('reason') == 'compiler-artifact':
                recorded |= bool(message.get('filenames') or message.get('executable'))
                message['filenames'] = [path(p) for p in message.get('filenames') or []]
                if message.get('executable'):
                    message['executable'] = path(message['executable'])
            elif message.get('reason') == 'build-script-executed' and message.get('out_dir'):
                recorded = True
                message['out_dir'] = path(message['out_dir'])
        lines.append(json.dumps(message))
    if not recorded:
        raise ValueError('warm-command must record Cargo compiler-artifact or build-script-executed '
                         'messages with output paths in CRAFT_CACHE_UNITS')
    return '\n'.join(lines)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        print(f'::error::{error}')
        sys.exit(1)

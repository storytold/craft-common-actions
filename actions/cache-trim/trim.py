"""Prunes unrecorded older build units from a Cargo target directory.

Cargo's unit layout keeps each unit in `<profile>/build/<package>/<hash>/` (`out/`, `fingerprint/`,
`run/`). Cargo prints a `compiler-artifact` message for every unit a build compiled or found fresh,
and a `build-script-executed` message for every build-script run, fresh or not; their paths name the
units the build used. A unit the build asked for by name (a doctest's library, a `cargo build -p`
binary) is reported at its uplifted copy in `<profile>/`, a hard link to the file in the unit's
`out/`, so such a path is matched to its unit by the file's identity. Directories of the old layout
(`deps/`, `.fingerprint/`, `build/<pkg>-<hash>`) are left to rust-cache's own cleanup.

actions/rust-cache writes the job's start time beside the record (`<record stem>.start`, seconds since
the epoch) before any build runs. Restored units keep their archived mtimes, so a unit the trim would
remove that holds a file newer than that was built in this job: one of the leg's build commands does
not record its units. Keep those units and name them in a warning, while still trimming unrecorded
units from earlier jobs. An unreadable or invalid start file leaves the target unchanged.

CRAFT_CACHE_MAX_GB caps the bytes the kept units hold on disk. Over the cap, recorded executables
that lie in a unit directory are removed, largest first: integration tests, benchmarks and examples
before unit-test harnesses and binaries, until the units fit. Nothing depends on an executable, so
the next run links only the ones removed. Build scripts and libraries are never removed for the cap.
Empty means no cap; any other value must be a positive number of gigabytes (10^9 bytes).

CRAFT_CACHE_DROP_EXECUTABLES names packages (separated by spaces or commas) whose recorded
executables are removed before the cap applies. They suit packages that depend on nearly the whole
workspace, so almost every change rebuilds their executables anyway and keeping them only costs
cache space and restore time. Their libraries and build scripts stay.
"""
import json
import math
import os
import re
import shutil
import sys
from pathlib import Path

UNIT = re.compile(r'[0-9a-f]{16}')


def recorded_paths(record):
    """Every path the record's compiler-artifact and build-script-executed messages name."""
    paths = []
    with open(record, encoding='utf-8', errors='replace') as lines:
        for line in lines:
            line = line.strip()
            if not line.startswith('{'):
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            reason = message.get('reason')
            if reason == 'compiler-artifact':
                paths.extend(message.get('filenames') or [])
                if message.get('executable'):
                    paths.append(message['executable'])
            elif reason == 'build-script-executed' and message.get('out_dir'):
                paths.append(message['out_dir'])
    return paths


# Executables of these target kinds are linked from a test, bench or example file of their own.
STANDALONE = {'test', 'bench', 'example'}


def recorded_executables(record):
    """(executable path, rank) for each recorded executable other than a build script. Rank 0 is an
    integration test, benchmark or example; rank 1 is a unit-test harness or a binary."""
    found = []
    with open(record, encoding='utf-8', errors='replace') as lines:
        for line in lines:
            line = line.strip()
            if not line.startswith('{'):
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get('reason') != 'compiler-artifact':
                continue
            executable = message.get('executable')
            target = message.get('target')
            kinds = set(target.get('kind') or []) if isinstance(target, dict) else set()
            if not executable or 'custom-build' in kinds:
                continue
            found.append((executable, 0 if kinds & STANDALONE else 1))
    return found


def max_bytes(value):
    """The cap CRAFT_CACHE_MAX_GB sets, in bytes, or None without one. Raises ValueError for a
    value that is not a positive finite number."""
    value = value.strip()
    if not value:
        return None
    try:
        amount = float(value)
    except ValueError:
        raise ValueError(f'CRAFT_CACHE_MAX_GB must be a positive number of gigabytes, not {value!r}') from None
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError(f'CRAFT_CACHE_MAX_GB must be a positive number of gigabytes, not {value!r}')
    return int(amount * 1e9)


def drop_packages(value):
    """The package names CRAFT_CACHE_DROP_EXECUTABLES lists."""
    return {name for name in re.split(r'[\s,]+', value) if name}


def executable_units(found, used, record):
    """The kept units that hold a recorded executable other than a build script, without another
    hard link: ({unit key: (package, unit)} of the kept units, {unit key: rank})."""
    kept = {key(unit): (package, unit) for package, unit in found if key(unit) in used}
    ranks, by_identity = {}, None
    for path, rank in recorded_executables(record):
        unit = unit_of(path)
        if unit is None:
            continue
        if key(unit) not in kept:
            # Another spelling of a kept unit, such as a Windows extended path.
            if by_identity is None:
                by_identity = {i: name for name, (_, u) in kept.items() if (i := identity(u))}
            name = by_identity.get(identity(unit))
            if name is None:
                continue
            unit = kept[name][1]
        try:
            # A copy linked into the profile directory would keep the bytes in the entry.
            if os.stat(path).st_nlink > 1:
                continue
        except OSError:
            continue
        ranks[key(unit)] = min(rank, ranks.get(key(unit), rank))
    return kept, ranks


def drop(found, used, record, packages):
    """Removes the kept executable units of the named packages and takes them out of `used`.
    Returns (units removed, bytes removed)."""
    if not packages:
        return 0, 0
    kept, ranks = executable_units(found, used, record)
    removed = removed_bytes = 0
    names = []
    for name in sorted(ranks):
        package, unit = kept[name]
        if package not in packages:
            continue
        amount = size(unit)
        shutil.rmtree(unit, ignore_errors=True)
        removed_bytes += amount - (size(unit) if unit.exists() else 0)
        if not unit.exists():
            removed += 1
            used.discard(name)
            names.append(f'{package}/{unit.name}')
            try:
                unit.parent.rmdir()
            except OSError:
                pass
    print(f'cache-trim: removed {removed} executable units ({gb(removed_bytes)}) of '
          f'{", ".join(sorted(packages))}, which are rebuilt on the next run')
    if names:
        print('::group::executables removed by package')
        print('\n'.join(names))
        print('::endgroup::')
    return removed, removed_bytes


def cap(found, used, record, limit, kept_bytes):
    """Removes executable units, rank 0 first and the largest first within a rank, until the kept
    units hold at most `limit` bytes. Returns (units removed, bytes removed, bytes still kept)."""
    if limit is None or kept_bytes <= limit:
        return 0, 0, kept_bytes
    kept, ranks = executable_units(found, used, record)
    candidates = sorted(((rank, -size(kept[name][1]), name) for name, rank in ranks.items()))
    removed = removed_bytes = 0
    names = []
    for rank, negative, name in candidates:
        if kept_bytes <= limit:
            break
        package, unit = kept[name]
        shutil.rmtree(unit, ignore_errors=True)
        freed = -negative - (size(unit) if unit.exists() else 0)
        kept_bytes -= freed
        removed_bytes += freed
        if not unit.exists():
            removed += 1
            names.append(f'{package}/{unit.name}')
            try:
                unit.parent.rmdir()
            except OSError:
                pass
    print(f'cache-trim: over the {gb(limit)} cap, removed {removed} executable units ({gb(removed_bytes)}); '
          f'the kept units hold {gb(kept_bytes)}')
    if names:
        print('::group::executables removed for the cap')
        print('\n'.join(names))
        print('::endgroup::')
    if kept_bytes > limit:
        print(f'::warning::cache-trim: the kept units hold {gb(kept_bytes)}, over the {gb(limit)} cap, '
              'after every recorded executable was removed; libraries and build scripts stay')
    return removed, removed_bytes, kept_bytes


def key(path):
    return os.path.normcase(os.path.abspath(path))


def unit_of(path):
    """The `build/<package>/<hash>` directory a path lies in, if any."""
    path = Path(path)
    for directory in (path, *path.parents):
        if UNIT.fullmatch(os.path.normcase(directory.name)) and os.path.normcase(directory.parent.parent.name) == 'build':
            return directory
    return None


def identity(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def used_units(paths, found):
    """The unit directories the recorded paths name, by path or by file identity."""
    known = {key(unit) for _, unit in found}
    used, aliases, uplifted = set(), set(), []
    for path in paths:
        unit = unit_of(path)
        if unit:
            name = key(unit)
            used.add(name)
            if name not in known:
                aliases.add(unit)
        else:
            uplifted.append(path)
    if aliases:
        # A recorded unit can use a different spelling of the same directory, such as a Windows extended path.
        wanted_units = {i for i in map(identity, aliases) if i}
        if wanted_units:
            used.update(key(unit) for _, unit in found if identity(unit) in wanted_units)
    if uplifted:
        wanted = {i for i in map(identity, uplifted) if i}
        for _, unit in found:
            if key(unit) in used:
                continue
            for root, _, files in os.walk(unit):
                if any(identity(os.path.join(root, name)) in wanted for name in files):
                    used.add(key(unit))
                    break
    return used


def profiles(target):
    """`<profile>` and `<triple>/<profile>` directories that hold a `build` directory."""
    for first in sorted(p for p in target.iterdir() if p.is_dir()):
        if (first / 'build').is_dir():
            yield first
        else:
            for second in sorted(p for p in first.iterdir() if p.is_dir()):
                if (second / 'build').is_dir():
                    yield second


def units(target):
    for profile in profiles(target):
        for package in sorted(p for p in (profile / 'build').iterdir() if p.is_dir()):
            for unit in sorted(p for p in package.iterdir() if p.is_dir() and UNIT.fullmatch(p.name)):
                yield package.name, unit


def files(directory):
    """(size, mtime) of every file under a directory."""
    for root, _, names in os.walk(directory):
        for name in names:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            yield st.st_size, st.st_mtime


def size(directory):
    return sum(amount for amount, _ in files(directory))


def built_since(unit, start):
    return any(mtime >= start for _, mtime in files(unit))


def start_time(record):
    """The job's start time actions/rust-cache wrote beside the record, if it did."""
    stamp = Path(record).with_suffix('.start')
    try:
        stamp.lstat()
    except FileNotFoundError:
        return None
    start = float(stamp.read_text(encoding='utf-8').strip())
    if not math.isfinite(start):
        raise ValueError('non-finite start time')
    return start


def contents(unit):
    """A few file names of a unit, to tell a library from an executable or a build-script run."""
    names = []
    for sub in ('out', 'run'):
        if (unit / sub).is_dir():
            names += [f'{sub}/{n}' for n in sorted(os.listdir(unit / sub))[:3]]
    return names or ['(empty)']


def gb(n):
    return f'{n / 1e9:.2f} GB'


def trim(target, record, limit=None, packages=frozenset()):
    if not record or not Path(record).is_file() or Path(record).stat().st_size == 0:
        print('cache-trim: no unit record, so the target directory stays as it is (rust-cache trims by package name)')
        return 0
    if not target.is_dir():
        print(f'cache-trim: no target directory at {target}')
        return 0
    try:
        start = start_time(record)
    except (OSError, ValueError):
        print('::warning::cache-trim: the unit record start time is unreadable or invalid, so nothing is trimmed')
        return 0
    found = list(units(target))
    used = used_units(recorded_paths(record), found)
    if not any(key(unit) in used for _, unit in found):
        print(f'::warning::cache-trim: none of the {len(used)} recorded units is in {target}, so nothing is trimmed')
        return 0
    unused = [(package, unit) for package, unit in found if key(unit) not in used]
    if start is not None:
        unrecorded = [(package, unit) for package, unit in unused if built_since(unit, start)]
        if unrecorded:
            names = [f'{package}/{unit.name}' for package, unit in unrecorded[:5]]
            print(f'::warning::cache-trim: {len(unrecorded)} units built in this job are not in the record '
                  f'({", ".join(names)}{", ..." if len(unrecorded) > 5 else ""}); keeping them and '
                  'trimming unrecorded units from earlier jobs')
            used.update(key(unit) for _, unit in unrecorded)
            unused = [(package, unit) for package, unit in unused if key(unit) not in used]
    kept_bytes = sum(size(unit) for _, unit in found if key(unit) in used)
    removed = removed_bytes = 0
    by_package, details, left_behind = {}, [], []
    for package, unit in unused:
        amount = size(unit)
        details.append(f'{package}/{unit.name} {gb(amount)}: {", ".join(contents(unit))}')
        shutil.rmtree(unit, ignore_errors=True)
        left = size(unit) if unit.exists() else 0
        if left:
            left_behind.append(f'{package}/{unit.name} ({gb(left)})')
        else:
            removed += 1
        removed_bytes += amount - left
        by_package[package] = by_package.get(package, 0) + amount - left
        try:
            unit.parent.rmdir()
        except OSError:
            pass
    print(f'cache-trim: kept {len(found) - len(unused)} units ({gb(kept_bytes)}), removed {removed} units '
          f'({gb(removed_bytes)}) in {target}')
    if left_behind:
        print(f'::warning::cache-trim: {len(left_behind)} units could not be deleted completely: '
              f'{", ".join(left_behind[:5])}{", ..." if len(left_behind) > 5 else ""}')
    for package, amount in sorted(by_package.items(), key=lambda item: -item[1])[:15]:
        print(f'  removed {package}: {gb(amount)}')
    if details:
        print('::group::removed units')
        print('\n'.join(details))
        print('::endgroup::')
    dropped, dropped_bytes = drop(found, used, record, packages)
    return removed + dropped + cap(found, used, record, limit, kept_bytes - dropped_bytes)[0]


def main():
    target = Path(os.environ.get('CARGO_TARGET_DIR') or 'target').resolve()
    try:
        limit = max_bytes(os.environ.get('CRAFT_CACHE_MAX_GB', ''))
    except ValueError as error:
        print(f'::error::cache-trim: {error}; nothing is trimmed')
        return 2
    try:
        trim(target, os.environ.get('CRAFT_CACHE_UNITS', ''), limit,
             drop_packages(os.environ.get('CRAFT_CACHE_DROP_EXECUTABLES', '')))
    except Exception as error:  # noqa: BLE001 - a trim failure leaves a usable cache
        print(f'::warning::cache-trim stopped: {error!r}. The entry is saved with whatever trimming completed')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

"""Set the source times that Cargo compares with a restored cache, or record what the cache was built from.

usage: restore_mtimes.py restore | record [<modified-lists>]
(in the root of the checkout; action.yml describes both modes)

The times are set with os.utime, because the options of `touch` differ between GNU and BSD.
"""
import functools
import os
from pathlib import Path
import re
import subprocess
import sys

META = Path('.ci-cache-meta')
OLD = 978307200  # 2001-01-01; cached outputs carry their 2026 mtimes through the tarball
EXTERNAL = ('craft-i18n', 'craft-fonts')
LISTED = 50
MARKER_LIMIT = 64 * 1024
MODIFIED_LIMIT = 16 * 1024 * 1024


def git_paths(*args):
    """The paths a git command prints with -z."""
    out = subprocess.run(['git', *args], check=True, stdout=subprocess.PIPE).stdout
    return [os.fsdecode(path) for path in out.split(b'\0') if path]


def pins():
    """The commits the external checkouts are at, not the refs that named them: a branch or tag pin
    can move while its text stays the same. Empty for a directory without a readable commit."""
    found = {}
    for name in EXTERNAL:
        found[name] = ''
        if os.path.exists(os.path.join(name, '.git')):
            head = subprocess.run(['git', '-C', name, 'rev-parse', '--verify', 'HEAD^{commit}'],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
            if head.returncode == 0:
                found[name] = head.stdout.strip()
    return found


def pin_text(found):
    """Format the external checkout commits for the pins marker."""
    return ''.join(f'{name}={commit}\n' for name, commit in found.items())


def read_marker(name):
    """Read a marker, returning an empty string if absent or None if unreadable."""
    path = META / name
    if not os.path.lexists(path):
        return ''
    limit = MODIFIED_LIMIT if name == 'modified' else MARKER_LIMIT
    reason = 'cannot be read'
    # Opening a named pipe would wait for a writer.
    if path.is_file():
        try:
            with path.open('rb') as marker:
                data = marker.read(limit + 1)
            if len(data) <= limit:
                text = data.decode('utf-8', 'surrogateescape')
                return text if name == 'modified' else text.rstrip('\n')
            reason = 'exceeds 16 MiB' if name == 'modified' else 'exceeds 64 KiB'
        except OSError:
            pass
    print(f'::warning::cache marker {path} {reason}')
    return None


def read_modified():
    """The tracked paths that were modified when the cache was recorded, or None if that is unknown: the
    marker is damaged, or an earlier version saved the entry without one."""
    text = read_marker('modified')
    if text is None or not os.path.exists(META / 'modified'):
        return None
    paths = parse_modified(text)
    if paths is None:
        print(f'::warning::cache marker {META / "modified"} is damaged')
    return paths


def parse_modified(text):
    """The paths in a list of modified files, each ended by a NUL character, or None if it is damaged."""
    *paths, rest = text.split('\0')
    # `.` and an empty path have no parts.
    if rest or any(not Path(path).parts or Path(path).anchor or '..' in Path(path).parts for path in paths):
        return None
    return paths


def modified_in_other_jobs(directory):
    """The paths in the `modified` marker that each folder of a directory holds, or the directory itself
    when it holds the only one, as after the download of a single artifact. A missing or damaged one
    fails, because the entry would otherwise be saved without a trace of those files."""
    paths = []
    folders = []
    directory = Path(directory)
    if directory.is_dir():
        folders = sorted(directory.iterdir())
        flat = directory / 'modified'
        if os.path.lexists(flat) and not flat.is_dir():
            if any(folder.is_dir() and os.path.lexists(folder / 'modified') for folder in folders):
                sys.exit(f'::error::ambiguous lists of modified files in {directory}')
            folders = [directory]
    if not folders:
        sys.exit(f'::error::no lists of modified files in {directory}')
    for folder in folders:
        marker = folder / 'modified'
        try:
            found = None
            if marker.is_file():
                found = parse_modified(marker.read_bytes().decode('utf-8', 'surrogateescape'))
        except OSError:
            found = None
        if found is None:
            sys.exit(f'::error::the list of modified files in {folder} is missing or damaged')
        paths += found
    return paths


def write_marker(name, text):
    """Write marker text while preserving filesystem bytes."""
    (META / name).write_bytes(text.encode('utf-8', 'surrogateescape'))


def junction(path):
    if os.name != 'nt':
        return False
    if hasattr(os.path, 'isjunction'):
        return os.path.isjunction(path)
    try:
        attributes = getattr(os.lstat(path), 'st_file_attributes', 0)
    except FileNotFoundError:
        return False
    return bool(attributes & 0x400) and not os.path.islink(path)  # FILE_ATTRIBUTE_REPARSE_POINT


@functools.lru_cache(maxsize=None)
def through_link(folder):
    """Whether a folder is or lies behind a symbolic link or junction."""
    return bool(folder) and (os.path.islink(folder) or junction(folder) or through_link(os.path.dirname(folder)))


def make_old(path):
    """Age existing paths, skipping junctions and paths behind links or junctions."""
    follow = os.utime not in os.supports_follow_symlinks
    if through_link(os.path.dirname(path)) or junction(path) or (follow and os.path.islink(path)):
        return
    try:
        os.utime(path, (OLD, OLD), follow_symlinks=follow)
    except FileNotFoundError:
        pass


def make_new(path):
    """Refresh an existing path, including the target of a symbolic link. Junctions are left alone."""
    if junction(path):
        return
    link = os.path.islink(path)
    if link and os.utime in os.supports_follow_symlinks:
        os.utime(path, follow_symlinks=False)
    if os.path.exists(path):
        try:
            os.utime(path)
        except PermissionError:
            # A link may lead to a file outside the checkout that belongs to another user.
            if not link:
                raise


def nearest_directory(path):
    """The nearest directory that still exists above a path, or an empty string for the root."""
    parent = os.path.dirname(path)
    while parent and not os.path.isdir(parent):
        parent = os.path.dirname(parent)
    return parent


def tracked(*options):
    """Every file and directory of a checkout's HEAD; `-C <folder>` names another than this one. The
    index is not read, because it may hold staged changes that no commit covers."""
    return git_paths(*options, 'ls-tree', '-r', '-t', '-z', '--name-only', 'HEAD')


def restore_tracked_times(paths, *, best_effort=False):
    """Ages tracked paths and refreshes the closest directory above each missing path."""
    present = []
    missing_parents = set()
    for path in paths:
        if through_link(os.path.dirname(path)):
            continue
        if os.path.lexists(path):
            present.append(path)
        else:
            missing_parents.add(nearest_directory(path))
    missing_parents.discard('')

    failed = 0
    for set_time, paths in ((make_old, present), (make_new, missing_parents)):
        for path in paths:
            try:
                set_time(path)
            except OSError:
                if not best_effort:
                    raise
                failed += 1
    return failed


def changed_since(commit, *options):
    """The tracked paths whose committed, staged or edited state differs from a commit.
    --no-renames lists a moved file's old path too."""
    return git_paths(*options, 'diff', '--no-renames', '--name-only', '-z', commit, '--')


def external_changes(name):
    """The edited tracked paths of an external checkout, named from the root of this one."""
    return [f'{name}/{path}' for path in changed_since('HEAD', '-C', name)]


def under_changed_attributes(changed, paths):
    """The paths at or below the folder of a changed .gitattributes. Git can check such a file out with
    other bytes (line endings, encoding, filters) while its blob, and so the diff, stays the same.
    Symbolic links are left out: attributes do not convert them."""
    folders = tuple({path[:-len('.gitattributes')] for path in changed
                     if ('/' + path).endswith('/.gitattributes')})
    known = set(changed)
    return [path for path in paths if path.startswith(folders) and path not in known and not os.path.islink(path)]


def refresh(paths):
    """Makes changed files look new, and so the nearest directory that still exists above each,
    which is the only trace a deleted file leaves."""
    here = [path for path in paths if not through_link(os.path.dirname(path))]
    for path in here:
        make_new(path)
    for folder in {nearest_directory(path) for path in here} - {''}:
        make_new(folder)


def make_external_old(name, modified):
    """Return whether the external checkout could be processed. `modified` holds the paths that were
    modified when the cache was recorded; the name of the checkout itself stands for all of it."""
    if through_link(name) or name in modified:
        return False
    try:
        paths, edited = tracked('-C', name), external_changes(name)
    except subprocess.CalledProcessError:
        print(f'::warning::cannot list tracked paths in {name}')
        return False
    paths = [name, *(f'{name}/{path}' for path in paths)]
    edited += [path for path in modified if path.startswith(f'{name}/')]
    failed = restore_tracked_times(paths, best_effort=True)
    refresh(edited + under_changed_attributes(edited, paths))
    if failed:
        print(f'external checkouts: {name} has {failed} paths left as checked out')
    return True


def record(other_jobs=None):
    """Record the cache commit, checkout path, external commits, and the tracked paths that differ from
    them, here and in the other jobs that built a part of the cache."""
    META.mkdir(exist_ok=True)
    commit = subprocess.run(['git', 'rev-parse', 'HEAD'], check=True, stdout=subprocess.PIPE,
                            universal_newlines=True).stdout.strip()
    checkout = os.path.realpath('.')
    found, modified = pins(), changed_since('HEAD')
    for name in found:
        # A restore leaves a checkout behind a link alone.
        if found[name] and not through_link(name):
            try:
                modified += external_changes(name)
            except subprocess.CalledProcessError:
                print(f'::warning::cannot list modified paths in {name}: all of it counts as modified')
                modified.append(name)
    if other_jobs is not None:
        modified = list(dict.fromkeys(modified + modified_in_other_jobs(other_jobs)))
    write_marker('commit', commit + '\n')
    write_marker('pins', pin_text(found))
    write_marker('checkout', checkout + '\n')
    write_marker('modified', ''.join(path + '\0' for path in modified))
    print(f'recorded cache commit {commit} in {checkout}, {len(modified)} modified files')


def restore():
    """Restore source times for a cache built in this checkout."""
    base = read_marker('commit')
    if not base:
        print('no cache marker: Cargo builds everything')
        return
    if len(base) not in (40, 64) or not re.fullmatch(r'[0-9a-fA-F]+', base):
        label = base if base.isprintable() else ascii(base)
        print(f'::warning::cache commit {label} cannot be fetched: Cargo builds everything')
        return
    # A workspace crate's outputs hold its checkout's absolute path (env!("CARGO_MANIFEST_DIR"),
    # file!()), but Cargo fingerprints it relative to the workspace root, so it would reuse an
    # xtask or test binary built in another checkout (/home/runner/_work/... on the cluster,
    # /home/runner/work/... hosted) that then reads files there. Sources left new rebuild the
    # workspace crates; the dependencies, under the shared CARGO_HOME spelling, stay fresh.
    built_in, checkout = read_marker('checkout'), os.path.realpath('.')
    if built_in != checkout:
        print(f'cache built in {built_in or "an unrecorded checkout"}, not {checkout}: '
              'Cargo rebuilds the workspace crates')
        return
    modified = read_modified()
    if modified is None:
        print('the files modified before the cache was saved are unknown: Cargo rebuilds the workspace crates')
        return
    # git waits on a stalled connection without a limit of its own: end a transfer that stays
    # under 10 bytes/s for 60 s. git prefers GIT_HTTP_LOW_SPEED_* when the job sets them, as
    # gate.yml does.
    fetch = subprocess.run(['git', '-c', 'http.lowSpeedLimit=10', '-c', 'http.lowSpeedTime=60', 'fetch', '--quiet',
                            '--depth=1', 'origin', base])
    # A server can also send a tree or a blob by its id.
    if fetch.returncode != 0 or subprocess.run(['git', 'cat-file', '-e', base + '^{commit}']).returncode != 0:
        print(f'::warning::cache commit {base} cannot be fetched: Cargo builds everything')
        return
    # The outputs hold the modified text of a file that was edited before they were built, whatever
    # the commits say about it.
    found = pins()
    external = tuple(f'{name}/' for name, commit in found.items() if commit)
    changed = list(dict.fromkeys(changed_since(base) + [path for path in modified if not path.startswith(external)]))
    # Directories get an old mtime too: Cargo reads a directory's own mtime when a build script
    # watches it (cargo::rerun-if-changed=<dir>), and the checkout gave every directory a new one.
    paths = tracked()
    restore_tracked_times(paths)
    converted = under_changed_attributes(changed, paths)
    refresh(changed + converted)
    print(f'cache commit {base}, {len(changed)} changed files touched'
          + (f', and {len(converted)} paths below a changed .gitattributes' if converted else ''))
    for path in changed[:LISTED]:
        # No line starts with a name, or with the rest of one after a line break: the runner would
        # run a name that starts with `::` as a command.
        print('-', path if path.isprintable() else ascii(path))
    folders = [name for name in found if os.path.isdir(name)]
    if not folders:
        print('external checkouts: none')
        return
    if read_marker('pins') != pin_text(found).rstrip('\n'):
        print(f'external checkouts: pins differ or absent, left as checked out for {", ".join(folders)}')
        return
    restored, skipped = [], []
    for name in folders:
        if found[name] and make_external_old(name, modified):
            restored.append(name)
        else:
            skipped.append(name)
    summary = []
    if restored:
        summary.append(f'pins unchanged, old mtimes set for {", ".join(restored)}')
    if skipped:
        summary.append(f'left as checked out for {", ".join(skipped)}')
    print('external checkouts: ' + ', '.join(summary))


def main():
    """Parse the mode and run the requested action."""
    # File names go to the log, and Windows would encode them in its own code page. Each line is
    # written at once, so that it stays in order with git's messages.
    sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace', line_buffering=True)
    if sys.argv[1:2] == ['record'] and len(sys.argv) <= 3:
        record(*sys.argv[2:])
    elif sys.argv[1:] == ['restore']:
        restore()
    else:
        sys.exit(f'invalid mode {sys.argv[1:]}: use restore or record')


if __name__ == '__main__':
    main()

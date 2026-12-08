"""Build native packages from the app tarballs inside the FreeBSD release guest."""
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CROSS = Path('/var/tmp/craft-cross')
ARCHES = {'x86_64': ('amd64', 62), 'aarch64': ('aarch64', 183)}


def output(*args):
    return subprocess.check_output(args, text=True)


def stage(archive, root, name):
    """Keep the app's prefix layout or install the shared workflow's flat fallback."""
    prefix = root / 'usr/local'
    prefix.parent.mkdir(parents=True)
    unpacked = root.parent / 'unpacked'
    with tarfile.open(archive) as tar:
        tar.extractall(unpacked, filter='data')
    entries = list(unpacked.iterdir())
    tree = unpacked
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink() and entries[0].name != 'bin':
        tree = entries[0]
    # Stripping the wrapper changes the root against which symlinks must be safe.
    for path in tree.rglob('*'):
        if path.is_symlink() and not path.resolve().is_relative_to(tree.resolve()):
            raise ValueError(f'link outside package prefix: {path}')
    tree.rename(prefix)
    if not (prefix / 'bin').is_dir():
        (prefix / 'bin').mkdir()
        for path in list(prefix.iterdir()):
            if path.name == 'bin':
                continue
            if path.name in {name, name + '-cli'}:
                dest = prefix / 'bin' / path.name
            elif path.suffix == '.desktop':
                dest = prefix / 'share/applications' / path.name
            elif path.name == 'icons':
                dest = prefix / 'share/icons'
            else:
                dest = prefix / 'share/doc' / name / path.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            path.rename(dest)
    if not any(p.is_file() for p in (prefix / 'bin').iterdir()):
        raise ValueError(f'{archive} contains no binaries')
    return prefix


def linked_libraries(files, machine):
    needed, bundled = set(), set()
    for path in files:
        if path.is_symlink():
            continue
        with path.open('rb') as stream:
            header = stream.read(20)
        if not header.startswith(b'\x7fELF'):
            continue
        if header[4:6] != b'\x02\x01' or int.from_bytes(header[18:20], 'little') != machine:
            raise ValueError(f'ELF architecture differs from package target: {path}')
        dynamic = output('readelf', '-d', path)
        needed.update(re.findall(r'\bNEEDED\b.*?\[([^\]]+)\]', dynamic))
        bundled.update(re.findall(r'\bSONAME\b.*?\[([^\]]+)\]', dynamic))
    return needed - bundled


def dependencies(libs, arch, extras):
    """Look up ports deps in the installed packages or the actual cross-build cache."""
    sysroot = CROSS / 'sysroot' if arch == 'aarch64' else Path('/')
    ports = {lib for lib in libs if not any((sysroot / base / lib).exists() for base in ('lib', 'usr/lib'))}
    deps = {}
    owners = {}

    def record(name, origin, version, provided):
        matches = ports.intersection(provided)
        for lib in matches:
            if lib in owners and owners[lib] != name:
                raise ValueError(f'ambiguous provider for {lib}: {owners[lib]}, {name}')
            owners[lib] = name
        if name in extras or matches:
            deps[name] = {'origin': origin, 'version': version}

    if arch == 'aarch64':
        for archive in sorted({p.resolve() for p in (CROSS / 'cache').glob('*.pkg')}):
            meta = json.loads(output('tar', '-xOqf', archive, '+COMPACT_MANIFEST'))
            if meta['abi'] == 'FreeBSD:15:aarch64':
                record(meta['name'], meta['origin'], meta['version'], meta.get('shlibs_provided', []))
    else:
        for row in output('pkg', 'query', '-a', '%n %o %v %b').splitlines():
            name, origin, version, lib = row.split()
            record(name, origin, version, [lib])
        for name in sorted(extras - deps.keys()):
            origin, version = output('pkg', 'query', '%o %v', name).split()
            record(name, origin, version, [])
    missing = (ports - owners.keys()) | (extras - deps.keys())
    if missing:
        raise ValueError('missing FreeBSD runtime dependencies: ' + ', '.join(sorted(missing)))
    return deps


def build(archive, arch, repository, extras):
    stem = archive.name.removesuffix('.tar.gz')
    identity = stem.removesuffix(f'-freebsd-{arch}')
    match = re.fullmatch(r'([a-zA-Z0-9][a-zA-Z0-9_.+-]*?)-(\d+\.\d+(?:\.\d+)*(?:[-+][a-zA-Z0-9.+-]+)?)', identity)
    if not match:
        raise ValueError(f'cannot determine package name and version from {archive.name}')
    name, version = match.groups()
    pkg_arch, machine = ARCHES[arch]
    abi = f'FreeBSD:15:{pkg_arch}'
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = work / 'stage'
        prefix = stage(archive, root, name)
        files = sorted(p for p in prefix.rglob('*') if p.is_symlink() or p.is_file())
        libs = linked_libraries(files, machine)
        www = f'https://github.com/{repository}'
        manifest = dict(name=name, version=version, origin=f'local/{name}', prefix='/usr/local',
                        abi=abi, comment=f'{name} for FreeBSD', desc=f'{name} release from {www}',
                        maintainer=www + '/issues', www=www, deps=dependencies(libs, arch, extras),
                        shlibs_required=sorted(libs),
                        files={'/' + str(p.relative_to(root)): '-' for p in files})
        metadata = work / 'manifest.json'
        metadata.write_text(json.dumps(manifest))
        pkg = ['pkg', '-o', f'ABI={abi}']
        subprocess.run([*pkg, 'create', '-M', metadata, '-r', root, '-o', work], check=True)
        package = work / f'{name}-{version}.pkg'
        actual = output(*pkg, 'query', '-F', package, '%n %v %q').strip()
        if actual != f'{name} {version} {abi}':
            raise ValueError(f'unexpected native package identity: {actual}')
        shutil.move(package, archive.with_suffix('').with_suffix('.pkg'))


def main(arch, repository):
    if not re.fullmatch(r'15\.1(?:-.*)?', output('freebsd-version', '-u').strip()):
        raise ValueError('expected FreeBSD 15.1 userland')
    extra_file = Path('packaging/freebsd/runtime-deps')
    extras = set(extra_file.read_text().split()) if extra_file.exists() else set()
    if any(not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.+-]*', name) for name in extras):
        raise ValueError(f'invalid package name in {extra_file}')
    archives = sorted(Path('dist/release').glob(f'*-freebsd-{arch}.tar.gz'))
    if not archives:
        raise ValueError(f'no FreeBSD {arch} tarball to package')
    for archive in archives:
        build(archive, arch, repository, extras)


if __name__ == '__main__':
    main(*sys.argv[1:])

"""Build native packages from the app tarballs inside the FreeBSD release guest."""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ARCHES = {'x86_64': ('amd64', 62), 'aarch64': ('aarch64', 183)}
# FreeBSD pkg(8) license identifiers recognized from top-level LICENSE-* files under share/doc/<app>/.
LICENSE_FILES = {
    'license-mit': 'MIT',
    'license-apache': 'APACHE20',
    'license-apache-2.0': 'APACHE20',
}
PORTAL_MESSAGE = (
    'Native file dialogs (Open, Save As) use the freedesktop desktop portal.\n'
    'If no file chooser opens on your desktop, install xdg-desktop-portal\n'
    'and a backend for your environment, such as xdg-desktop-portal-gtk or\n'
    'xdg-desktop-portal-kde.'
)
# Documentation and licence files of a flat archive: a known name, then optionally a
# licence qualifier (LICENSE-MIT, LICENSE_APACHE-2.0, THIRD-PARTY-LICENSES) and a
# documentation extension. A helper such as license-server matches neither part.
DOC_FILE = re.compile(
    r'(?:README|LICEN[CS]E|NOTICE|ATTRIBUTIONS?|COPYING|CHANGELOG|CHANGES|AUTHORS|CREDITS|THIRD[-_]PARTY)'
    r'(?:[-_](?:LICEN[CS]ES?|NOTICES?|MIT|APACHE|BSD|GPL|LGPL|AGPL|MPL|ISC|ZLIB|CC0|OFL|BSL|UNLICENSE|\d)[\w+-]*(?:\.\d+[\w+-]*)*)?'
    r'(?:\.(?:txt|md|markdown|rst|adoc|html?|pdf))?',
    re.I)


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
    flat = not (tree / 'bin').is_dir()
    for path in tree.rglob('*'):
        if path.is_symlink() and not path.resolve().is_relative_to(tree.resolve()):
            raise ValueError(f'link outside package prefix: {path}')
        if flat and path.is_symlink():
            raise ValueError(f'flat archive contains a symlink: {path}; stage a bin directory to preserve link targets')
    tree.rename(prefix)
    if flat:
        (prefix / 'bin').mkdir()
        for path in list(prefix.iterdir()):
            if path.name in {'bin', 'share', 'lib', 'libexec', 'etc', 'include'} and path.is_dir():
                continue
            if path.name in {name, name + '-cli'}:
                dest = prefix / 'bin' / path.name
            elif path.suffix == '.desktop':
                dest = prefix / 'share/applications' / path.name
            elif path.name == 'icons':
                dest = prefix / 'share/icons'
            elif (path.is_file() and DOC_FILE.fullmatch(path.name)) or (path.is_dir() and path.name.lower() == 'licenses'):
                dest = prefix / 'share/doc' / name / path.name
            else:
                raise ValueError(f'unrecognized flat archive entry: {path.name}; stage a bin directory and the runtime layout')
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
        for line in output('readelf', '-d', path).splitlines():
            fields = line.split(maxsplit=2)
            if len(fields) == 3 and fields[1].strip('()') in {'NEEDED', 'SONAME'}:
                lib = fields[2].split('[')[1].split(']')[0]
                (needed if fields[1].strip('()') == 'NEEDED' else bundled).add(lib)
    return needed - bundled


def dependencies(libs, arch, extras, cross):
    """Look up ports deps in the installed packages or the actual cross-build cache."""
    sysroot = cross / 'sysroot' if arch == 'aarch64' else Path('/')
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

    if arch == 'aarch64' and (ports or extras):
        owner = cross.stat()
        if cross.resolve() != cross or owner.st_mode & 0o022 or owner.st_uid not in (0, os.geteuid()):
            raise ValueError(f'expected a trusted cross toolchain directory: {cross}')
        for archive in sorted({p.resolve() for p in (cross / 'cache').glob('*.pkg')}):
            if archive.parent != cross / 'cache':
                raise ValueError(f'package cache symlink leaves build cache: {archive}')
            meta = json.loads(output('tar', '-xOqf', archive, '+COMPACT_MANIFEST'))
            if meta['abi'] in {'FreeBSD:15:aarch64', 'FreeBSD:15:*'}:
                record(meta['name'], meta['origin'], meta['version'], meta.get('shlibs_provided', []))
    elif arch != 'aarch64':
        for row in output('pkg', 'query', '-a', '%n %o %v %b').splitlines():
            name, origin, version, *provided = row.split()
            record(name, origin, version, provided)
        for name in sorted(extras - deps.keys()):
            try:
                origin, version = output('pkg', 'query', '%o %v', name).split()
            except (subprocess.CalledProcessError, ValueError):
                continue  # reported below with the other missing names
            record(name, origin, version, [])
    # Runtime-only dependencies may be absent from the build image. Query the
    # same target catalogue used to populate the build sysroot.
    unresolved = sorted(extras - deps.keys())
    target, query_flags = [], []
    if arch == 'aarch64' and unresolved:
        osversion = output('uname', '-U').strip()
        target = ['-o', 'ABI=FreeBSD:15:aarch64', '-o', f'OSVERSION={osversion}',
                  '-o', f'PKG_DBDIR={cross / "db"}']
        query_flags = ['-U']  # The cross-build already populated this catalogue.
    for name in unresolved:
        row = output('pkg', *target, 'rquery', *query_flags, '%n %o %v', name).strip()
        if not row:
            continue
        actual, origin, version = row.split()
        if actual == name:
            record(name, origin, version, [])
    missing = (ports - owners.keys()) | (extras - deps.keys())
    if missing:
        raise ValueError('missing FreeBSD runtime dependencies: ' + ', '.join(sorted(missing)))
    return deps


def detect_licenses(files, prefix):
    """Return sorted FreeBSD pkg(8) license IDs for staged top-level LICENSE-* files under share/doc/<app>/."""
    doc_root = prefix / 'share/doc'
    found = set()
    for path in files:
        if path.is_symlink() or path.parent.parent != doc_root:
            continue
        stem = path.stem if path.suffix.lower() in {'.txt', '.md'} else path.name
        key = stem.lower().replace('_', '-')
        if key in LICENSE_FILES:
            found.add(LICENSE_FILES[key])
    return sorted(found)


def has_desktop_entry(files, prefix):
    apps_dir = prefix / 'share/applications'
    return any(path.parent == apps_dir and path.suffix == '.desktop' for path in files)


def build(archive, arch, repository, extras, cross, mode="release"):
    stem = archive.name.removesuffix('.tar.gz')
    identity = stem.removesuffix(f'-freebsd-{arch}')
    parts = re.split(r'-(?=[0-9]+\.[0-9])', identity, maxsplit=1)
    if len(parts) == 1 and mode == 'check':
        print(f'Validated tarball {archive.name} has no version for pkg(8).')
        return
    if len(parts) != 2 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]*', parts[0]) or not re.fullmatch(r'[0-9][0-9A-Za-z.+-]*', parts[1]):
        raise ValueError(f'cannot determine package name and version from {archive.name}')
    app, version = parts
    name = app + '-nightly' if '-nightly.' in version else app
    pkg_arch, machine = ARCHES[arch]
    abi = f'FreeBSD:15:{pkg_arch}'
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = work / 'stage'
        prefix = stage(archive, root, app)
        files = sorted(p for p in prefix.rglob('*') if p.is_symlink() or p.is_file())
        libs = linked_libraries(files, machine)
        www = f'https://github.com/{repository}'
        manifest = dict(name=name, version=version, origin=f'local/{name}', prefix='/usr/local',
                        abi=abi, comment=f'{name} for FreeBSD', desc=f'{name} release from {www}',
                        maintainer=www + '/issues', www=www, categories=['local'],
                        deps=dependencies(libs, arch, extras, cross),
                        shlibs_required=sorted(libs),
                        files={'/' + str(p.relative_to(root)): '-' for p in files})
        licenses = detect_licenses(files, prefix)
        if licenses:
            manifest['licenses'] = licenses
            manifest['licenselogic'] = 'single' if len(licenses) == 1 else 'or'
        if has_desktop_entry(files, prefix):
            manifest['messages'] = [{'type': 'install', 'message': PORTAL_MESSAGE}]
        metadata = work / 'manifest.json'
        metadata.write_text(json.dumps(manifest))
        pkg = ['pkg', '-o', f'ABI={abi}']
        subprocess.run([*pkg, 'create', '-M', metadata, '-r', root, '-o', work], check=True)
        package = work / f'{name}-{version}.pkg'
        actual = output(*pkg, 'query', '-F', package, '%n %v %q').strip()
        if actual != f'{name} {version} {abi}':
            raise ValueError(f'unexpected native package identity: {actual}')
        shutil.move(package, archive.with_suffix('').with_suffix('.pkg'))


def main(arch, repository, cross, mode="release"):
    release = output('freebsd-version', '-u').strip()
    if not re.fullmatch(r'15\.1(?:-.*)?', release):
        print(f'Keeping the tarball-only release for FreeBSD {release}.')
        return
    extra_file = Path('packaging/freebsd/runtime-deps')
    extras = set(extra_file.read_text().split()) if extra_file.exists() else set()
    if any(not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.+-]*', name) for name in extras):
        raise ValueError(f'invalid package name in {extra_file}')
    archives = sorted(Path('dist/release').glob(f'*-freebsd-{arch}.tar.gz'))
    if not archives:
        raise ValueError(f'no FreeBSD {arch} tarball to package')
    for archive in archives:
        build(archive, arch, repository, extras, Path(cross), mode)


if __name__ == '__main__':
    main(*sys.argv[1:])

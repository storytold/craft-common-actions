"""Build the app's workspace CLI alongside the GUI and add it to the ordinary nightly."""
import argparse
import json
import os
import plistlib
import re
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


def build_cli(app, target):
    metadata = json.loads(subprocess.check_output([
        'cargo', 'metadata', '--locked', '--no-deps', '--format-version', '1',
    ]))
    name = app + '-cli'
    matches = [(package, binary) for package in metadata['packages']
               if package['id'] in metadata['workspace_members']
               for binary in package['targets'] if binary['name'] == name and 'bin' in binary['kind']]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError(f'multiple workspace binaries named {name}')
    package, binary = matches[0]
    command = ['cargo', 'build', '--release', '--locked', '--package', package['name'], '--bin', name]
    if target:
        command.extend(['--target', target])
    if features := binary.get('required-features', []) + release_features(package):
        command.extend(['--features', ','.join(dict.fromkeys(features))])
    subprocess.run(command, check=True)
    filename = name + ('.exe' if target.endswith('-windows-msvc') else '')
    return Path(metadata['target_directory']) / target / 'release' / filename, package['version']


def release_features(package):
    # Optional features the app's official builds enable, declared on the CLI package as
    # [package.metadata.craft] release-features = [...], so the nightly CLI matches them.
    features = ((package.get('metadata') or {}).get('craft') or {}).get('release-features', [])
    if not isinstance(features, list) or not all(
            isinstance(feature, str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_/-]*', feature) for feature in features):
        raise ValueError(f"{package['name']} has invalid release-features metadata")
    return features


def enabled():
    # Off unless the caller opts in with the nightly-cli input: Launchers before CLI support
    # refuse an archive with an extra executable.
    return os.environ.get('NIGHTLY_CLI') == 'true'


def update_zip(archive, binary, member_name, cli_version=None):
    with tempfile.TemporaryDirectory(dir=archive.parent) as temporary:
        replacement = Path(temporary) / archive.name
        with zipfile.ZipFile(archive) as source:
            plist_name = PurePosixPath(member_name).parents[1] / 'Info.plist' if cli_version else None
            if cli_version or member_name in source.namelist():
                with zipfile.ZipFile(replacement, 'w') as output:
                    for member in source.infolist():
                        if member.filename != member_name:
                            if plist_name and member.filename == plist_name.as_posix():
                                info = plistlib.loads(source.read(member))
                                info['CraftNightlyCLIVersion'] = cli_version
                                output.writestr(member, plistlib.dumps(info))
                                continue
                            with source.open(member) as src, output.open(member, 'w') as dst:
                                shutil.copyfileobj(src, dst)
            else:
                shutil.copyfile(archive, replacement)
        with zipfile.ZipFile(replacement, 'a', compression=zipfile.ZIP_DEFLATED) as output:
            output.write(binary, member_name)
        replacement.replace(archive)


def update_linux_archive(archive, binary, app, version):
    import nightly_unix as unix

    with tempfile.TemporaryDirectory(dir=archive.parent) as temporary:
        tree = Path(temporary).resolve() / 'payload'
        inventory = unix.verify_archive(None, 'linux-x86_64', archive, version, tree, app=app)
        gui = PurePosixPath(inventory.get('binary', inventory['entrypoint']))
        shutil.copy2(binary, tree / gui.with_name(app + '-cli'))
        replacement = tree.parent / archive.name
        def portable_mode(info):
            info.mode = 0o755 if info.isdir() or info.mode & 0o111 else 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            return info

        with tarfile.open(replacement, 'w:gz') as output:
            for path in sorted(tree.iterdir()):
                output.add(path, arcname=path.name, filter=portable_mode)
        unix.verify_archive(None, 'linux-x86_64', replacement, version, app=app)
        replacement.replace(archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('platform', choices=('freebsd', 'linux-x86_64', 'macos-aarch64',
                                              'macos-x86_64', 'windows-x86_64'))
    parser.add_argument("--freebsd-output", type=Path)
    args = parser.parse_args()
    if args.platform == 'freebsd':
        built = enabled() and build_cli(os.environ['APP'], os.environ.get('CARGO_BUILD_TARGET', ''))
        if built:
            binary, _ = built
            destination = args.freebsd_output or Path('.craft-nightly/stage/bin') / (os.environ['APP'] + '-nightly-cli')
            shutil.copy2(binary, destination)
        return

    # The FreeBSD guest only needs this script; other jobs have the full shared checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import nightly_app as apps
    import nightly_unix as unix
    app = apps.current(registry=apps.macos_registry(apps.load_registry(), apps.current_name(), [args.platform]))
    version = os.environ[app.prefix + '_VERSION']
    os.environ[app.prefix + '_OVERRIDE_VERSION'] = version
    archive = Path(os.environ['DIST']) / app.asset(version, args.platform)
    if args.platform == 'windows-x86_64':
        target = 'x86_64-pc-windows-msvc'
        os.environ.setdefault('CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUSTFLAGS', '-C target-feature=+crt-static')
        archive = archive.with_suffix('.unsigned.zip')
    else:
        target = unix.pending_contract(None, args.platform, app.app)['rust_target']
        if 'CARGO_TARGET_DIR' in os.environ:
            os.environ['CARGO_TARGET_DIR'] = str(Path(os.environ['CARGO_TARGET_DIR']) / 'nightly-v1' / args.platform)
    built = build_cli(app.app, target) if enabled() else None
    if built is None:
        if args.platform != 'windows-x86_64':
            unix.verify_archive(None, args.platform, archive, version, app=app.app)
        return
    binary, package_version = built
    if args.platform == 'linux-x86_64':
        update_linux_archive(archive, binary, app.app, version)
        return
    cli_version = None
    if args.platform.startswith('macos-'):
        from nightly_macos_smoke import version_query
        unix.verify_archive(None, args.platform, archive, version, app=app.app)
        with tempfile.TemporaryDirectory() as home:
            cli_version = version_query(binary, [], {'HOME': home, 'TMPDIR': home, 'PATH': '/usr/bin:/bin'})
        verify_cli_version(cli_version, package_version, version)
    member = PurePosixPath(app.binary(args.platform)).with_name(binary.name)
    update_zip(archive, binary, member.as_posix(), cli_version)


def verify_cli_version(output, package_version, nightly_version):
    # Some CLIs display their Cargo package version and others display the full nightly identity.
    expected = (re.escape(package_version), re.escape(nightly_version))
    pattern = r'(?<![\w.+-])(?:' + '|'.join(expected) + r')(?![\w.+-])'
    if not output.splitlines() or not re.search(pattern, output.splitlines()[0]):
        raise ValueError('built CLI reports an unexpected version')


if __name__ == '__main__':
    main()

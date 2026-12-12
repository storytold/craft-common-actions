"""Build the app's workspace CLI alongside the GUI and add it to the ordinary nightly."""
import argparse
import json
import os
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
    if features := binary.get('required-features'):
        command.extend(['--features', ','.join(features)])
    subprocess.run(command, check=True)
    filename = name + ('.exe' if target.endswith('-windows-msvc') else '')
    return Path(metadata['target_directory']) / target / 'release' / filename


def add_to_archive(archive, binary, member_name):
    # Create the replacement beside the original, so a failed copy leaves the GUI archive intact.
    with tempfile.TemporaryDirectory(dir=archive.parent) as temporary:
        replacement = Path(temporary) / archive.name
        if archive.suffix == '.zip':
            with zipfile.ZipFile(archive) as source:
                if member_name in source.namelist():
                    with zipfile.ZipFile(replacement, 'w') as output:
                        for member in source.infolist():
                            if member.filename != member_name:
                                with source.open(member) as src, output.open(member, 'w') as dst:
                                    shutil.copyfileobj(src, dst)
                else:
                    shutil.copyfile(archive, replacement)
            with zipfile.ZipFile(replacement, 'a', compression=zipfile.ZIP_DEFLATED) as output:
                output.write(binary, member_name)
        else:
            with tarfile.open(archive, 'r:gz') as source, tarfile.open(replacement, 'w:gz') as output:
                for member in source:
                    if PurePosixPath(member.name) == PurePosixPath(member_name):
                        continue
                    if member.isfile():
                        with source.extractfile(member) as contents:
                            output.addfile(member, contents)
                    else:
                        output.addfile(member)
                output.add(binary, arcname=member_name, recursive=False)
        replacement.replace(archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('platform', choices=('freebsd', 'linux-x86_64', 'macos-aarch64',
                                              'macos-x86_64', 'windows-x86_64'))
    args = parser.parse_args()
    if args.platform == 'freebsd':
        binary = build_cli(os.environ['APP'], os.environ.get('CARGO_BUILD_TARGET', ''))
        if binary:
            destination = Path('.craft-nightly/stage/bin') / (os.environ['APP'] + '-nightly-cli')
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
        unix.verify_archive(None, args.platform, archive, version, app=app.app)
        if 'CARGO_TARGET_DIR' in os.environ:
            os.environ['CARGO_TARGET_DIR'] = str(Path(os.environ['CARGO_TARGET_DIR']) / 'nightly-v1' / args.platform)
    binary = build_cli(app.app, target)
    if binary is not None:
        member = PurePosixPath(app.binary(args.platform)).with_name(binary.name)
        add_to_archive(archive, binary, member.as_posix())


if __name__ == '__main__':
    main()

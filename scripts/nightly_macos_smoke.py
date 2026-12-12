"""Run version queries on the exact verified macOS download in the keyless smoke job."""
import argparse
import os
import plistlib
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nightly_app as apps
import nightly_feed as feed
import nightly_signing as signing
import nightly_unix as unix


def version_query(binary, arguments, environment):
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        subprocess.run([binary, *arguments, '--version'], check=True, timeout=15,
                       env=environment, stdout=stdout, stderr=stderr)
        feed.require(0 < stdout.tell() <= 4096 and stderr.tell() == 0, 'unexpected version query output')
        stdout.seek(0)
        return stdout.read().decode('utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--platform', required=True, choices=('macos-aarch64', 'macos-x86_64'))
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--team', required=True)
    args = parser.parse_args()
    name = apps.current_name()
    app = apps.App(name, apps.macos_registry(apps.load_registry(), name, [args.platform]))
    version = args.input.name.removeprefix(name + '-').removesuffix('-' + args.platform + '-nightly.zip')
    unix.canonical_version(version)
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as temporary:
        root = Path(temporary)
        payload = root / 'payload'
        signing.mac_verify(args.input, version, None, {**os.environ, 'NIGHTLY_APPLE_TEAM_ID': args.team}, payload, args.platform)
        for path in ('home', 'tmp', 'profile'):
            (root / path).mkdir(mode=0o700)
        environment = {'HOME': str(root / 'home'), 'TMPDIR': str(root / 'tmp'), 'PATH': '/usr/bin:/bin'}
        gui = payload / app.binary(args.platform)
        for flags in ([], ['--launch-profile', apps.CHANNEL, '--profile-root', str(root / 'profile')]):
            unix.verify_version_output(version_query(gui, flags, environment), version, name)
        cli = gui.with_name(name + '-cli')
        with (gui.parent.parent / 'Info.plist').open('rb') as stream:
            expected = plistlib.load(stream).get('CraftNightlyCLIVersion')
        if cli.is_file() or expected is not None:
            feed.require(cli.is_file() and expected == version_query(cli, [], environment),
                         'signed CLI version differs from the nightly build')


if __name__ == '__main__':
    main()

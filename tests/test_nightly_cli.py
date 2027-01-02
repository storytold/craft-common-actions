"""Original workspace and archive fixtures for the shared nightly compiler."""
import io
import json
import os
import plistlib
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import nightly_cli as cli


class NightlyCliTests(unittest.TestCase):
    def test_builds_the_workspace_target_for_the_requested_architecture(self):
        package = {'id': 'tools', 'name': 'command-tools', 'version': '1.2.3',
                   'metadata': {'craft': {'release-features': ['heif', 'commands']}},
                   'targets': [{'name': 'studio-cli', 'kind': ['bin'], 'required-features': ['commands']}]}
        metadata = {'workspace_members': ['tools'], 'packages': [package], 'target_directory': '/build'}
        target = 'aarch64-apple-darwin'
        with patch.object(cli.subprocess, 'check_output', side_effect=lambda *_: json.dumps(metadata)), \
                patch.object(cli.subprocess, 'run') as run:
            self.assertIsNone(cli.build_cli('unrelated', target))
            run.assert_not_called()
            self.assertEqual(cli.build_cli('studio', target), (Path('/build') / target / 'release/studio-cli', '1.2.3'))
            run.assert_called_once_with(['cargo', 'build', '--release', '--locked', '--package', 'command-tools',
                                         '--bin', 'studio-cli', '--target', target, '--features', 'commands,heif'],
                                        check=True)
            package['metadata']['craft']['release-features'] = 'heif --all-features'
            with self.assertRaisesRegex(ValueError, 'release-features'):
                cli.build_cli('studio', target)

    def test_cli_is_added_only_when_the_caller_opts_in(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(sys, 'argv', ['nightly_cli.py', 'freebsd']), \
                patch.object(cli, 'build_cli', return_value=(Path(temporary) / 'studio-cli', '1.2.3')) as build:
            for value in (None, 'false'):
                environment = {'APP': 'studio'} | ({'NIGHTLY_CLI': value} if value else {})
                with patch.dict(os.environ, environment, clear=True):
                    cli.main()
            build.assert_not_called()
            with patch.dict(os.environ, {'APP': 'studio', 'NIGHTLY_CLI': 'true'}, clear=True), \
                    patch.object(cli.shutil, 'copy2') as copy:
                cli.main()
            build.assert_called_once_with('studio', '')
            copy.assert_called_once()

    def test_freebsd_cli_build_can_be_handed_to_the_packaging_guest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / 'studio-cli'
            binary.write_bytes(b'compiled cli fixture')
            binary.chmod(0o755)
            output = root / 'studio-version-freebsd-aarch64-cli'
            with patch.object(sys, 'argv', ['nightly_cli.py', 'freebsd', '--freebsd-output', str(output)]), \
                    patch.dict(os.environ, {'APP': 'studio', 'NIGHTLY_CLI': 'true', 'CARGO_BUILD_TARGET': 'aarch64-unknown-freebsd'}, clear=True), \
                    patch.object(cli, 'build_cli', return_value=(binary, '1.2.3')) as build:
                cli.main()
            build.assert_called_once_with('studio', 'aarch64-unknown-freebsd')
            self.assertEqual(output.read_bytes(), binary.read_bytes())
            self.assertTrue(os.access(output, os.X_OK))

    def test_ordinary_archives_keep_the_gui_and_one_current_cli_across_rebuilds(self):
        for suffix, location in (('.tar.gz', ''), ('.zip', ''), ('.zip', 'Studio Nightly.app/Contents/MacOS/')):
            with self.subTest(suffix=suffix, location=location), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / ('nightly' + suffix)
                version = '1.2.3-nightly.20261212.1.1.gabcdefabcdef'
                gui = location + 'studio'
                binary = root / 'studio-cli'
                member = location + binary.name
                if suffix == '.zip':
                    with zipfile.ZipFile(archive, 'w') as output:
                        output.writestr(gui, b'GUI')
                else:
                    archive = root / f'photocraft-{version}-linux-x86_64-nightly.tar.gz'
                    gui = 'photocraft'
                    member = 'photocraft-cli'
                    with tarfile.open(archive, 'w:gz') as output:
                        info = tarfile.TarInfo(gui)
                        elf = b'\x7fELF\x02\x01\x01' + bytes(9) + b'\x02\0\x3e\0' + bytes(44)
                        info.size = len(elf)
                        info.mode = 0o755
                        output.addfile(info, io.BytesIO(elf))
                        for name, mode in (('helper', 0o751), ('NOTICE', 0o644)):
                            member_info = tarfile.TarInfo(name)
                            member_info.mode = mode
                            output.addfile(member_info)
                for contents in (b'first', b'rebuilt'):
                    if suffix == '.zip':
                        binary.write_bytes(contents)
                        cli.update_zip(archive, binary, member)
                    else:
                        binary.write_bytes(elf + contents)
                        binary.chmod(0o755)
                        with patch.dict(os.environ, RUNNER_TEMP=temporary):
                            cli.update_linux_archive(archive, binary, 'photocraft', version)
                if suffix == '.zip':
                    with zipfile.ZipFile(archive) as output:
                        self.assertCountEqual(output.namelist(), [gui, member])
                        self.assertEqual((output.read(gui), output.read(member)), (b'GUI', b'rebuilt'))
                else:
                    with tarfile.open(archive) as output:
                        self.assertCountEqual(output.getnames(), [gui, member, 'helper', 'NOTICE'])
                        self.assertTrue(output.getmember('helper').mode & 0o111)
                        self.assertFalse(output.getmember('NOTICE').mode & 0o111)
                        self.assertEqual((output.extractfile(gui).read(), output.extractfile(member).read()), (elf, elf + b'rebuilt'))

    def test_linux_repack_places_the_cli_next_to_a_nested_gui(self):
        import nightly_unix as unix

        # Patch the verifier’s module instance; full discovery can re-import nightly_app.
        apps = unix.apps
        version = '1.2.3-nightly.20261212.1.1.gabcdefabcdef'
        registry = apps.load_registry()
        registry['apps']['photocraft']['entrypoints']['linux-x86_64'] = {
            'entrypoint': 'photocraft', 'binary': 'libexec/photocraft',
        }
        elf = b'\x7fELF\x02\x01\x01' + bytes(9) + b'\x02\0\x3e\0' + bytes(44)
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, RUNNER_TEMP=temporary):
            root = Path(temporary)
            archive = root / f'photocraft-{version}-linux-x86_64-nightly.tar.gz'
            binary = root / 'photocraft-cli'
            binary.write_bytes(elf + b'CLI')
            binary.chmod(0o755)
            launcher = apps.render_launcher('photocraft', registry=registry)
            with patch.object(apps, 'load_registry', return_value=registry):
                with tarfile.open(archive, 'w:gz') as output:
                    for name, contents in (('photocraft', launcher), ('libexec/photocraft', elf)):
                        info = tarfile.TarInfo(name)
                        info.size = len(contents)
                        info.mode = 0o755
                        output.addfile(info, io.BytesIO(contents))
                cli.update_linux_archive(archive, binary, 'photocraft', version)
                unix.verify_archive(None, 'linux-x86_64', archive, version, app='photocraft')
                with tarfile.open(archive) as output:
                    self.assertNotIn('photocraft-cli', output.getnames())
                    self.assertEqual(output.extractfile('libexec/photocraft-cli').read(), elf + b'CLI')

    def test_linux_repack_preserves_original_when_gui_inventory_is_invalid(self):
        version = '1.2.3-nightly.20261212.1.1.gabcdefabcdef'
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, RUNNER_TEMP=temporary):
            root = Path(temporary)
            archive = root / f'photocraft-{version}-linux-x86_64-nightly.tar.gz'
            with tarfile.open(archive, 'w:gz') as output:
                output.addfile(tarfile.TarInfo('LICENSE'))
            original = archive.read_bytes()
            with self.assertRaisesRegex(ValueError, 'GUI'):
                cli.update_linux_archive(archive, root / 'photocraft-cli', 'photocraft', version)
            self.assertEqual(archive.read_bytes(), original)

    def test_signed_bundle_records_the_validated_cli_version(self):
        name = 'Studio Nightly.app/Contents/'
        expected = 'studio-cli 1.2.3 (build metadata)\n'
        nightly = '1.2.3-nightly.20261212.1.1.gabcdefabcdef'
        cli.verify_cli_version(expected, '1.2.3', nightly)
        cli.verify_cli_version('studio-cli ' + nightly, '1.2.3', nightly)
        for wrong in ('studio-cli 1.2.30', 'studio-cli ' + nightly + '0', 'unrelated'):
            with self.assertRaises(ValueError):
                cli.verify_cli_version(wrong, '1.2.3', nightly)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'bundle.zip'
            binary = Path(tmp) / 'studio-cli'
            binary.write_bytes(b'CLI')
            with zipfile.ZipFile(archive, 'w') as bundle:
                bundle.writestr(name + 'Info.plist', plistlib.dumps({'CFBundleExecutable': 'Studio'}))
            cli.update_zip(archive, binary, name + 'MacOS/studio-cli', expected)
            with zipfile.ZipFile(archive) as bundle:
                info = plistlib.loads(bundle.read(name + 'Info.plist'))
                self.assertEqual(info, {'CFBundleExecutable': 'Studio', 'CraftNightlyCLIVersion': expected})

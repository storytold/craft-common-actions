"""Original tar and ELF fixtures for FreeBSD package layout and target dependency tests."""
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'actions/freebsd-package/package.py'
spec = importlib.util.spec_from_file_location('freebsd_package', SCRIPT)
pkg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pkg)


class NativePackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.archive = self.work / 'studio-1.2.3-freebsd-x86_64.tar.gz'

    def stage(self, files):
        with tarfile.open(self.archive, 'w:gz') as tar:
            for name, data in files.items():
                member = tarfile.TarInfo('studio-1.2.3-freebsd-x86_64/' + name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        return pkg.stage(self.archive, self.work / 'stage', 'studio')

    def test_fallback_installs_both_commands_and_desktop_metadata(self):
        files = {'studio': b'gui', 'studio-cli': b'cli', 'LICENSE-MIT': b'license',
                 'studio.desktop': b'desktop', 'icons/hicolor/icon.png': b'icon'}
        prefix = self.stage(files)
        for src, dest in [('studio', 'bin/studio'), ('studio-cli', 'bin/studio-cli'),
                          ('LICENSE-MIT', 'share/doc/studio/LICENSE-MIT'),
                          ('studio.desktop', 'share/applications/studio.desktop'),
                          ('icons/hicolor/icon.png', 'share/icons/hicolor/icon.png')]:
            self.assertEqual((prefix / dest).read_bytes(), files[src])

    def test_flat_symlink_requires_a_staged_prefix(self):
        with tarfile.open(self.archive, 'w:gz') as tar:
            tar.addfile(tarfile.TarInfo('libexec/studio/gui'))
            link = tarfile.TarInfo('studio')
            link.type = tarfile.SYMTYPE
            link.linkname = 'libexec/studio/gui'
            tar.addfile(link)
        root = self.work / 'stage'
        with self.assertRaisesRegex(ValueError, 'stage a bin directory'):
            pkg.stage(self.archive, root, 'studio')
        self.assertFalse((root / 'usr/local').exists())

    def test_app_staging_preserves_paths_and_rejects_wrong_target_elf(self):
        elf = b'\x7fELF\x02\x01' + bytes(12) + (62).to_bytes(2, 'little')
        prefix = self.stage({'bin/studio': elf, 'share/studio/preset one': b'music'})
        self.assertEqual((prefix / 'share/studio/preset one').read_bytes(), b'music')
        with self.assertRaisesRegex(ValueError, 'architecture'):
            pkg.linked_libraries([prefix / 'bin/studio'], 183)

    def test_cross_dependencies_come_from_arm_cache_and_exclude_base(self):
        base = self.work / 'sysroot/lib'
        base.mkdir(parents=True)
        (base / 'libc.so.7').touch()
        cache = self.work / 'cache'
        cache.mkdir()
        for arch, version in [('amd64', '2.3'), ('aarch64', '1.9')]:
            data = json.dumps(dict(name='audio', version=version, origin='audio/audio',
                                   abi=f'FreeBSD:15:{arch}', shlibs_provided=['libaudio.so.1'])).encode()
            with tarfile.open(cache / f'{arch}.pkg', 'w') as tar:
                member = tarfile.TarInfo('+COMPACT_MANIFEST')
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))

        def manifest(command, flags, archive, name):
            with tarfile.open(archive) as tar:
                return tar.extractfile(name).read().decode()

        with patch.object(pkg, 'output', side_effect=manifest):
            deps = pkg.dependencies({'libc.so.7', 'libaudio.so.1'}, 'aarch64', set(), self.work)
            self.assertEqual(deps, {'audio': {'origin': 'audio/audio', 'version': '1.9'}})
            with self.assertRaisesRegex(ValueError, 'libunknown.so'):
                pkg.dependencies({'libunknown.so'}, 'aarch64', set(), self.work)

    def test_missing_runtime_package_uses_the_arm_catalogue(self):
        with patch.object(pkg, 'output', side_effect=['1501000\n', 'server audio/server 2.0']) as query:
            deps = pkg.dependencies(set(), 'aarch64', {'server'}, self.work)
        self.assertEqual(deps, {'server': {'origin': 'audio/server', 'version': '2.0'}})
        self.assertIn(f'PKG_DBDIR={self.work / "db"}', query.call_args.args)
        self.assertEqual(query.call_args_list[0].args, ('uname', '-U'))
        self.assertIn('OSVERSION=1501000', query.call_args.args)
        self.assertIn('-U', query.call_args.args)

    def test_qualified_license_cannot_hide_an_executable_extension(self):
        prefix = self.stage({'studio': b'gui', 'LICENSE-APACHE-2.0.txt': b'terms'})
        self.assertEqual((prefix / 'share/doc/studio/LICENSE-APACHE-2.0.txt').read_bytes(), b'terms')
        self.assertIsNone(pkg.DOC_FILE.fullmatch('LICENSE-MIT.sh'))

    def test_flat_helper_requires_an_explicit_install_path(self):
        with self.assertRaisesRegex(ValueError, 'stage a bin directory'):
            self.stage({'studio': b'gui', 'studio-server': b'helper'})

    def test_versionless_archive_is_accepted_only_for_tarball_validation(self):
        archive = self.work / 'studio-freebsd-x86_64.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            tar.addfile(tarfile.TarInfo('studio'))
        pkg.build(archive, 'x86_64', 'storytold/studio', set(), None, 'check')
        self.assertTrue(archive.is_file())
        self.assertFalse(list(self.work.glob('*.pkg')))
        with self.assertRaisesRegex(ValueError, 'package name and version'):
            pkg.build(archive, 'x86_64', 'storytold/studio', set(), None)

    def test_native_manifest_and_asset_round_trip(self):
        self.check_round_trip('1.2.3', 'studio', flat=False)

    def test_flat_nightly_has_its_own_package_identity_and_finds_the_app_binary(self):
        self.check_round_trip('1.2.3-nightly.1', 'studio-nightly', flat=True)

    def check_round_trip(self, version, package, flat):
        self.archive = self.work / f'studio-{version}-freebsd-x86_64.tar.gz'
        # pkg is only available inside the VM. Capture its manifest at the command
        # boundary to check what users would install, including the real file map.
        contents = {'bin/studio': b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\0',
                    'share/applications/studio.desktop': b'desktop'}
        with tarfile.open(self.archive, 'w:gz') as tar:
            for path, data in contents.items():
                entry = tarfile.TarInfo(f'{self.archive.name[:-7]}/{Path(path).name if flat else path}')
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
        original = self.archive.read_bytes()

        def read(*args):
            if args[0] == 'readelf':
                return ' 0x0001 NEEDED Shared library: [libstudio.so.1]\n'
            if '-F' in args:
                return f'{package} {version} FreeBSD:15:amd64\n'
            if '-a' in args:
                return 'studio-lib audio/studio-lib 3.2 libstudio.so.1\n'
            return 'audio/server 1.5\n'

        def create(command, check):
            manifest = json.loads(Path(command[command.index('-M') + 1]).read_text())
            self.assertEqual(manifest['deps'], {'studio-lib': {'origin': 'audio/studio-lib', 'version': '3.2'},
                                                'server': {'origin': 'audio/server', 'version': '1.5'}})
            self.assertEqual(manifest['shlibs_required'], ['libstudio.so.1'])
            self.assertEqual(manifest['abi'], 'FreeBSD:15:amd64')
            self.assertEqual(manifest['name'], package)
            self.assertEqual(manifest['categories'], ['local'])
            self.assertEqual(manifest['messages'], [{'type': 'install', 'message': pkg.PORTAL_MESSAGE}])
            self.assertNotIn('licenses', manifest)
            root = Path(command[command.index('-r') + 1])
            self.assertEqual({p: (root / p.lstrip('/')).read_bytes() for p in manifest['files']},
                             {'/usr/local/' + p: data for p, data in contents.items()})
            (Path(command[-1]) / f'{package}-{version}.pkg').write_bytes(b'package')

        with patch.object(pkg, 'output', side_effect=read), patch.object(pkg.subprocess, 'run', side_effect=create):
            pkg.build(self.archive, 'x86_64', 'storytold/studio', {'server'}, None)
        self.assertEqual(self.archive.read_bytes(), original)
        self.assertEqual(self.work.joinpath(f'studio-{version}-freebsd-x86_64.pkg').read_bytes(), b'package')

    def capture_manifest(self, contents):
        archive = self.work / 'studio-1.2.3-freebsd-x86_64.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            for path, data in contents.items():
                entry = tarfile.TarInfo(f'studio-1.2.3-freebsd-x86_64/{path}')
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
        captured = {}

        def read(*args):
            if args[0] == 'readelf':
                return ''
            if '-F' in args:
                return 'studio 1.2.3 FreeBSD:15:amd64\n'
            return ''

        def create(command, check):
            captured.update(json.loads(Path(command[command.index('-M') + 1]).read_text()))
            (Path(command[-1]) / 'studio-1.2.3.pkg').write_bytes(b'package')

        with patch.object(pkg, 'output', side_effect=read), patch.object(pkg.subprocess, 'run', side_effect=create):
            pkg.build(archive, 'x86_64', 'storytold/studio', set(), None)
        return captured

    def test_desktop_package_manifest_populates_licenses_and_portal_message(self):
        elf = b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\0'
        manifest = self.capture_manifest({
            'bin/studio': elf,
            'share/applications/studio.desktop': b'[Desktop Entry]\n',
            'share/doc/studio/LICENSE-MIT': b'MIT',
            'share/doc/studio/LICENSE-APACHE': b'Apache-2.0',
            'share/doc/studio/OFL-font.txt': b'OFL',
        })
        self.assertEqual(manifest['categories'], ['local'])
        self.assertEqual(manifest['licenses'], ['APACHE20', 'MIT'])
        self.assertEqual(manifest['licenselogic'], 'or')
        self.assertEqual(manifest['messages'], [{'type': 'install', 'message': pkg.PORTAL_MESSAGE}])

    def test_single_license_uses_single_logic_and_cli_only_omits_portal_message(self):
        elf = b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\0'
        manifest = self.capture_manifest({
            'bin/studio-cli': elf,
            'share/doc/studio/LICENSE-MIT.txt': b'MIT',
        })
        self.assertEqual(manifest['categories'], ['local'])
        self.assertEqual(manifest['licenses'], ['MIT'])
        self.assertEqual(manifest['licenselogic'], 'single')
        self.assertNotIn('messages', manifest)

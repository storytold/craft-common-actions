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
        self.work = Path(temp.name)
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

        with patch.object(pkg, 'CROSS', self.work), patch.object(pkg, 'output', side_effect=manifest):
            deps = pkg.dependencies({'libc.so.7', 'libaudio.so.1'}, 'aarch64', set())
            self.assertEqual(deps, {'audio': {'origin': 'audio/audio', 'version': '1.9'}})
            with self.assertRaisesRegex(ValueError, 'libunknown.so'):
                pkg.dependencies({'libunknown.so'}, 'aarch64', set())

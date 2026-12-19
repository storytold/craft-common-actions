"""The FreeBSD nightly's desktop entry, metainfo and icon, from an original app fixture."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zlib

SCRIPT = Path(__file__).resolve().parents[1] / 'actions/freebsd-package/nightly-desktop.sh'
VERSION = '1.2.3-nightly.20261214.4.1.gabcdefabcdef'
IDENTITY = 'ai.storyteller.studio.nightly'


def png(width, height):
    """A real PNG header so file(1) reports its size."""
    def chunk(kind, data):
        return len(data).to_bytes(4, 'big') + kind + data + zlib.crc32(kind + data).to_bytes(4, 'big')
    ihdr = width.to_bytes(4, 'big') + height.to_bytes(4, 'big') + bytes([8, 6, 0, 0, 0])
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IEND', b'')


@unittest.skipUnless(shutil.which('file'), 'file(1) reads the icon size')
class NightlyDesktopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Path(temp.name) / 'studio'
        linux = self.app / 'packaging/linux'
        linux.mkdir(parents=True)
        (linux / 'ai.storyteller.studio.desktop').write_text(
            '[Desktop Entry]\nType=Application\nName=Studio\nName[fr]=Atelier\nExec=studio %F\n'
            'TryExec=studio\nIcon=ai.storyteller.studio\nStartupWMClass=ai.storyteller.studio\n'
            'MimeType=application/x-studio;\n\n[Desktop Action new]\nName=New window\nExec=studio --new\n')
        (linux / 'ai.storyteller.studio.metainfo.xml.in').write_text(
            '<component type="desktop-application">\n  <id>ai.storyteller.studio</id>\n'
            '  <name>Studio</name>\n  <developer id="ai.storyteller">\n    <name>Maker</name>\n'
            '  </developer>\n  <launchable type="desktop-id">ai.storyteller.studio.desktop</launchable>\n'
            '  <icon type="stock">ai.storyteller.studio</icon>\n'
            '  <releases>\n    <release version="@VERSION@" date="@DATE@"/>\n  </releases>\n</component>\n')
        icons = self.app / 'assets/app-icon'
        icons.mkdir(parents=True)
        (icons / 'studio-nightly.png').write_bytes(png(512, 512))
        self.prefix = Path(temp.name) / 'stage'
        self.binary = Path(temp.name) / 'gui'

    def run_script(self, binary_text):
        self.binary.write_bytes(binary_text.encode())
        env = dict(os.environ, APP='studio', VERSION=VERSION, IDENTITY=IDENTITY)
        subprocess.run(['sh', str(SCRIPT), str(self.binary), str(self.prefix)], cwd=self.app, env=env, check=True)

    def test_entry_takes_the_window_id_and_drops_file_associations(self):
        self.run_script('...ai.storyteller.studio.nightly-v1...')
        window = 'ai.storyteller.studio.nightly-v1'
        entry = (self.prefix / f'share/applications/{window}.desktop').read_text()
        self.assertNotIn('MimeType=', entry)
        self.assertIn(f'StartupWMClass={window}\n', entry)
        self.assertEqual(entry.count('StartupWMClass='), 1)
        self.assertIn(f'Icon={window}\n', entry)
        self.assertIn('Exec=studio-nightly %F\n', entry)
        self.assertIn('TryExec=studio-nightly\n', entry)
        self.assertIn('Exec=studio-nightly --new\n', entry)
        self.assertIn('Name=Studio Nightly\n', entry)
        self.assertIn('Name[fr]=Atelier Nightly\n', entry)
        self.assertIn('Name=New window\n', entry, 'an action keeps its own name')
        info = (self.prefix / f'share/metainfo/{window}.metainfo.xml').read_text()
        self.assertIn(f'<id>{window}</id>', info)
        self.assertIn(f'>{window}.desktop</launchable>', info)
        self.assertIn(f'>{window}</icon>', info)
        self.assertIn('<name>Studio Nightly</name>', info)
        self.assertIn('<name>Maker</name>', info, 'the developer keeps its name')
        self.assertIn(f'version="{VERSION}" date="2026-12-14"', info)
        self.assertTrue((self.prefix / f'share/icons/hicolor/512x512/apps/{window}.png').is_file())

    def test_a_nightly_without_its_own_window_id_uses_the_package_identity(self):
        self.run_script('...ai.storyteller.studio.nightly...')
        self.assertTrue((self.prefix / f'share/applications/{IDENTITY}.desktop').is_file())
        self.assertTrue((self.prefix / f'share/icons/hicolor/512x512/apps/{IDENTITY}.png').is_file())

    def test_quoted_and_absolute_commands_run_the_installed_nightly_launcher(self):
        (self.app / 'packaging/linux/ai.storyteller.studio.desktop').write_text(
            '[Desktop Entry]\nType=Application\nName=Studio\nExec="studio" %F\nTryExec=/usr/bin/studio\n'
            'Icon=ai.storyteller.studio\n\n[Desktop Action new]\nName=New window\nExec="/usr/bin/studio" --new "%f"\n'
            '\n[Desktop Action other]\nName=Other\nExec=studio-helper --x\n')
        self.run_script('...ai.storyteller.studio.nightly-v1...')
        entry = (self.prefix / 'share/applications/ai.storyteller.studio.nightly-v1.desktop').read_text()
        self.assertIn('Exec=studio-nightly %F\n', entry)
        self.assertIn('TryExec=studio-nightly\n', entry)
        self.assertIn('Exec=studio-nightly --new "%f"\n', entry)
        self.assertIn('Exec=studio-helper --x\n', entry, 'another command is left alone')
        self.assertNotIn('/usr/bin/', entry)

    def test_developer_names_are_kept_whatever_the_xml_layout(self):
        (self.app / 'packaging/linux/ai.storyteller.studio.metainfo.xml.in').write_text(
            '<component type="desktop-application"><id>ai.storyteller.studio</id><name>Studio</name>'
            '<developer id="ai.storyteller"><name>Maker</name></developer>\n'
            '  <name xml:lang="fr">\n    Atelier\n  </name>\n'
            '  <developer\n      id="ai.storyteller.other">\n    <name>Other Maker</name>\n  </developer>\n'
            '  <developer_name>Legacy Maker</developer_name>\n</component>\n')
        self.run_script('...ai.storyteller.studio.nightly-v1...')
        info = (self.prefix / 'share/metainfo/ai.storyteller.studio.nightly-v1.metainfo.xml').read_text()
        self.assertIn('<name>Studio Nightly</name><developer', info)
        self.assertIn('<name xml:lang="fr">\n    Atelier Nightly\n  </name>', info)
        self.assertIn('<name>Maker</name>', info)
        self.assertIn('<name>Other Maker</name>', info)
        self.assertIn('<developer_name>Legacy Maker</developer_name>', info)
        self.assertEqual(info.count('Nightly'), 2)

    def test_comments_do_not_decide_which_name_is_the_apps(self):
        (self.app / 'packaging/linux/ai.storyteller.studio.metainfo.xml.in').write_text(
            '<component type="desktop-application">\n  <id>ai.storyteller.studio</id>\n'
            '  <!-- The app name comes first; the <developer> block below\n'
            '       names who makes it. -->\n'
            '  <name>Studio</name>\n  <developer id="ai.storyteller">\n'
            '    <!-- This <name> is the maker\'s, not the app\'s: keep it\n'
            '         as the website spells it, up to </developer>. -->\n'
            '    <name>Maker</name>\n  </developer>\n'
            '  <launchable type="desktop-id">ai.storyteller.studio.desktop</launchable>\n</component>\n')
        self.run_script('...ai.storyteller.studio.nightly-v1...')
        info = (self.prefix / 'share/metainfo/ai.storyteller.studio.nightly-v1.metainfo.xml').read_text()
        self.assertIn('<name>Studio Nightly</name>', info)
        self.assertIn('<name>Maker</name>', info, 'the developer keeps its name')
        self.assertEqual(info.count('Nightly'), 1, 'only the app name is suffixed')
        self.assertIn('names who makes it. -->\n', info)
        self.assertIn('up to </developer>. -->\n', info)

    def test_an_app_without_a_desktop_entry_gets_none(self):
        (self.app / 'packaging/linux/ai.storyteller.studio.desktop').unlink()
        self.run_script('')
        self.assertFalse((self.prefix / 'share').exists())


if __name__ == '__main__':
    unittest.main()

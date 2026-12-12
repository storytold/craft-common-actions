"""Original workspace and archive fixtures for the shared nightly compiler."""
import io
import json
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
        package = {'id': 'tools', 'name': 'command-tools',
                   'targets': [{'name': 'studio-cli', 'kind': ['bin'], 'required-features': ['commands']}]}
        metadata = {'workspace_members': ['tools'], 'packages': [package], 'target_directory': '/build'}
        target = 'aarch64-apple-darwin'
        with patch.object(cli.subprocess, 'check_output', return_value=json.dumps(metadata)), patch.object(cli.subprocess, 'run') as run:
            self.assertIsNone(cli.build_cli('unrelated', target))
            run.assert_not_called()
            self.assertEqual(cli.build_cli('studio', target), Path('/build') / target / 'release/studio-cli')
            run.assert_called_once_with(['cargo', 'build', '--release', '--locked', '--package', 'command-tools',
                                         '--bin', 'studio-cli', '--target', target, '--features', 'commands'], check=True)

    def test_ordinary_archives_keep_the_gui_and_one_current_cli_across_rebuilds(self):
        for suffix, location in (('.tar.gz', ''), ('.zip', ''), ('.zip', 'Studio Nightly.app/Contents/MacOS/')):
            with self.subTest(suffix=suffix, location=location), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / ('nightly' + suffix)
                gui = location + 'studio'
                binary = root / 'studio-cli'
                member = location + binary.name
                if suffix == '.zip':
                    with zipfile.ZipFile(archive, 'w') as output:
                        output.writestr(gui, b'GUI')
                else:
                    with tarfile.open(archive, 'w:gz') as output:
                        info = tarfile.TarInfo(gui)
                        info.size = 3
                        output.addfile(info, io.BytesIO(b'GUI'))
                for contents in (b'first', b'rebuilt'):
                    binary.write_bytes(contents)
                    cli.add_to_archive(archive, binary, member)
                if suffix == '.zip':
                    with zipfile.ZipFile(archive) as output:
                        self.assertCountEqual(output.namelist(), [gui, member])
                        self.assertEqual((output.read(gui), output.read(member)), (b'GUI', b'rebuilt'))
                else:
                    with tarfile.open(archive) as output:
                        self.assertCountEqual(output.getnames(), [gui, member])
                        self.assertEqual((output.extractfile(gui).read(), output.extractfile(member).read()), (b'GUI', b'rebuilt'))

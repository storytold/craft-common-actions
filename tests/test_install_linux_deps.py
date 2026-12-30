"""The Linux build and packaging dependencies action: the system libraries the apps' Rust crates
build against are installed."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / 'actions/install-linux-deps/action.yml'


def install_script():
    steps = yaml.load(ACTION.read_text(), Loader=yaml.BaseLoader)['runs']['steps']
    return next(s for s in steps if s.get('name') == 'Install build and packaging tools')['run']


class InstallLinuxDepsTests(unittest.TestCase):
    def test_pipewire_headers_are_installed(self):
        # pipewire-sys (screen capture) finds libpipewire-0.3 through pkg-config at build time.
        self.assertIn('libpipewire-0.3-dev', install_script().split())

    def test_the_existing_libraries_stay(self):
        installed = install_script().split()
        for package in ['libxkbcommon-dev', 'libwayland-dev', 'libx11-dev', 'libgl1-mesa-dev', 'libasound2-dev', 'libdbus-1-dev', 'pkg-config']:
            with self.subTest(package=package):
                self.assertIn(package, installed)

    def test_recommends_stay_off(self):
        self.assertIn('install -y --no-install-recommends', install_script())


if __name__ == '__main__':
    unittest.main()

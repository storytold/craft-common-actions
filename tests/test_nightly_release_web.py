import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import nightly_web_package


class BrowserArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixtures = Path(directory.name)
        self.fonts = fixtures / "craft-fonts"
        license_file = self.fonts / "fonts/example/OFL.txt"
        license_file.parent.mkdir(parents=True)
        license_file.write_text("example licence")
        self.zip = fixtures / "site.zip"
        self.root = "app-web-0.1.0"

    def write(self, names):
        with zipfile.ZipFile(self.zip, "w") as archive:
            for name in names:
                archive.writestr(name, "test content")

    def test_packaged_site_and_font_notice(self):
        self.write([f"{self.root}/{name}" for name in ("index.html", "app.wasm", "OFL-example.txt")])
        nightly_web_package.validate(self.zip, self.root, self.fonts)

    def test_missing_font_notice_is_not_signable(self):
        self.write([f"{self.root}/index.html"])
        with self.assertRaisesRegex(ValueError, "missing .*OFL-example"):
            nightly_web_package.validate(self.zip, self.root, self.fonts)

    def test_site_requires_expected_root_and_entry_point(self):
        self.write(["other-site/index.html"])
        with self.assertRaisesRegex(ValueError, "unsafe member"):
            nightly_web_package.validate(self.zip, self.root, self.fonts)
        self.write([f"{self.root}/app.wasm", f"{self.root}/OFL-example.txt"])
        with self.assertRaisesRegex(ValueError, "missing its application entry point"):
            nightly_web_package.validate(self.zip, self.root, self.fonts)

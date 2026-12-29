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
        nightly_web_package.prepare(self.zip, self.root, self.fonts)

    def test_missing_font_notice_is_added_from_the_pinned_checkout(self):
        self.write([f"{self.root}/index.html"])
        nightly_web_package.prepare(self.zip, self.root, self.fonts)
        # Preparing again must not duplicate or replace existing members.
        nightly_web_package.prepare(self.zip, self.root, self.fonts)
        with zipfile.ZipFile(self.zip) as package:
            name = f"{self.root}/OFL-example.txt"
            self.assertEqual(package.namelist().count(name), 1)
            self.assertEqual(package.read(name), b"example licence")
            self.assertEqual(package.read(f"{self.root}/index.html"), b"test content")

    def test_missing_pinned_font_licences_fail_before_modification(self):
        self.write([f"{self.root}/index.html"])
        before = self.zip.read_bytes()
        with self.assertRaisesRegex(ValueError, "missing licence files"):
            nightly_web_package.prepare(self.zip, self.root, self.fonts / "missing")
        self.assertEqual(self.zip.read_bytes(), before)

    def test_reserved_notice_path_cannot_be_an_implicit_directory(self):
        self.write([f"{self.root}/index.html", f"{self.root}/OFL-example.txt/readme.txt"])
        before = self.zip.read_bytes()
        with self.assertRaisesRegex(ValueError, "licence path is not a file"):
            nightly_web_package.prepare(self.zip, self.root, self.fonts)
        self.assertEqual(self.zip.read_bytes(), before)

    def test_notice_cannot_overwrite_a_name_with_different_case(self):
        self.write([f"{self.root}/index.html", f"{self.root}/ofl-example.txt"])
        before = self.zip.read_bytes()
        with self.assertRaisesRegex(ValueError, "licence path collides"):
            nightly_web_package.prepare(self.zip, self.root, self.fonts)
        self.assertEqual(self.zip.read_bytes(), before)

    def test_archive_names_must_be_portable(self):
        self.write([f"{self.root}/index.html", f"{self.root}/Style.css", f"{self.root}/style.css"])
        with self.assertRaisesRegex(ValueError, "paths that collide"):
            nightly_web_package.prepare(self.zip, self.root, self.fonts)

    def test_site_requires_expected_root_and_entry_point(self):
        self.write(["other-site/index.html"])
        with self.assertRaisesRegex(ValueError, "unsafe member"):
            nightly_web_package.prepare(self.zip, self.root, self.fonts)
        self.write([f"{self.root}/app.wasm", f"{self.root}/OFL-example.txt"])
        with self.assertRaisesRegex(ValueError, "missing its application entry point"):
            nightly_web_package.prepare(self.zip, self.root, self.fonts)

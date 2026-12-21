"""actions/install-wasm-bindgen: which release it builds, and that a failed build leaves Trunk's own.

test-install-wasm-bindgen.yml builds the real one on a runner and compares its output."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'actions/install-wasm-bindgen/install.sh'
BASH = shutil.which('bash')
LOCK = '''[[package]]
name = "wasm-bindgen"
version = "0.2.129"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "wasm-bindgen-futures"
version = "0.4.79"
'''
# Stands in for every crate: the folder holds nothing, since `patch` is a stand-in too.
TAR = 'n=$(basename "$2" .crate); case $n in wasm-bindgen-cli) v=0.2.129 ;; walrus) v=0.27.3 ;; *) v=2.3.0 ;; esac; mkdir "$n-$v"'
CURL = '''while [ "$1" != -o ]; do shift; done
echo '{"vers":"0.2.129","cksum":"aa"}' > "$2"'''
CARGO = '''echo "cargo $*" >> "$CALLS"
mkdir -p "$CARGO_TARGET_DIR"
[ "$1" = "$FAIL" ] && exit 101
if [ "$1" = build ]; then
  mkdir -p "$CARGO_TARGET_DIR/release"
  printf '#!/bin/sh\\necho wasm-bindgen %s\\n' "$REPORTS" > "$CARGO_TARGET_DIR/release/wasm-bindgen"
  chmod +x "$CARGO_TARGET_DIR/release/wasm-bindgen"
fi
exit 0'''


class InstallWasmBindgenTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.calls = self.root / 'calls'
        self.path = self.root / 'path'
        self.path.touch()
        self.stub('curl', CURL)
        self.stub('jq', 'echo "${4:+' + 'a' * 64 + '}"')
        self.stub('sha256sum', 'exit 0')
        self.stub('tar', TAR)
        self.stub('patch', 'exit 0')
        self.stub('timeout', 'shift; exec "$@"')
        self.stub('cargo', CARGO)

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8', newline='\n')
        path.chmod(0o755)

    def run_script(self, lock=LOCK, fail='', reports='0.2.129'):
        lockfile = self.root / 'Cargo.lock'
        if lock is not None:
            lockfile.write_text(lock, encoding='utf-8', newline='\n')
        env = dict(os.environ, PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}', CALLS=self.calls.as_posix(),
                   RUNNER_TEMP=self.root.as_posix(), GITHUB_PATH=self.path.as_posix(),
                   LOCKFILE=lockfile.as_posix(), FAIL=fail, REPORTS=reports)
        result = subprocess.run([BASH, str(SCRIPT)], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        added = self.path.read_text(encoding='utf-8').split()
        return result, added

    def test_the_build_goes_on_path(self):
        result, added = self.run_script()
        self.assertNotIn('::warning::', result.stdout, result.stderr)
        self.assertEqual(len(added), 1)
        self.assertTrue((Path(added[0]) / 'wasm-bindgen').is_file() or os.name == 'nt')

    def test_a_failed_step_leaves_trunk_to_download_the_release(self):
        for fail in ('update', 'build'):
            with self.subTest(fail=fail):
                result, added = self.run_script(fail=fail)
                self.assertIn('::warning::could not build wasm-bindgen 0.2.129', result.stdout)
                self.assertEqual(added, [])
                self.assertEqual(list(self.root.glob('wasm-bindgen.*/target')), [])

    def test_a_wrong_checksum_is_not_built(self):
        self.stub('sha256sum', 'exit 1')
        result, added = self.run_script()
        self.assertIn('::warning::', result.stdout)
        self.assertEqual(added, [])
        self.assertFalse(self.calls.exists())

    def test_a_binary_that_reports_another_version_is_not_used(self):
        result, added = self.run_script(reports='0.2.1290')
        self.assertIn('::warning::', result.stdout)
        self.assertEqual(added, [])

    def test_an_app_without_wasm_bindgen_builds_nothing(self):
        for lock in (None, '[[package]]\nname = "wasm-bindgen-futures"\nversion = "0.4.79"\n'):
            with self.subTest(lock=lock):
                result, added = self.run_script(lock=lock)
                self.assertNotIn('::warning::', result.stdout)
                self.assertEqual(added, [])
                self.assertFalse(self.calls.exists())


if __name__ == '__main__':
    unittest.main()

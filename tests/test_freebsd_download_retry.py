"""Exercise actual download helper with deterministic network/clock shims, no VM."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def cross_script(name):
    data = yaml.load((ROOT / '.github/workflows' / name).read_text(), Loader=yaml.BaseLoader)
    return next(s['run'] for s in data['jobs']['freebsd']['steps']
                if s.get('name') == 'Set up the aarch64 cross toolchain')


class FreeBSDDownloadRetryTests(unittest.TestCase):
    def run_download(self, failures):
        script = cross_script('freebsd.yml')
        helper = script[script.index('fetch_release_file() {'):script.index('if fetch_release_file "$base/MANIFEST"')]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            tools = work / 'tools'
            tools.mkdir()
            curl = tools / 'curl'
            curl.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
p = pathlib.Path('calls.jsonl')
calls = p.read_text().splitlines() if p.exists() else []
args = sys.argv[1:]
with p.open('a') as f: f.write(json.dumps(args) + '\\n')
dest = pathlib.Path(args[args.index('-o') + 1])
# A failed attempt leaves dest so the next curl can resume with -C -.
dest.write_text('partial' if len(calls) < int(os.environ['FAILURES']) else 'complete')
sys.exit(28 if len(calls) < int(os.environ['FAILURES']) else 0)
''')
            curl.chmod(0o755)
            sleep = tools / 'sleep'
            sleep.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> sleeps\n')
            sleep.chmod(0o755)
            destination = work / 'file with spaces'
            destination.write_text('old')
            result = subprocess.run(['/bin/sh', '-eu', '-c', helper + '\nfetch_release_file https://download.freebsd.org/fixture "$DEST"\necho reached > continued\n'],
                                    cwd=work, env={**os.environ, 'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                                                   'DEST': str(destination), 'FAILURES': str(failures)},
                                    text=True, capture_output=True, timeout=10)
            return (result, [json.loads(line) for line in (work / 'calls.jsonl').read_text().splitlines()],
                    (work / 'sleeps').read_text().splitlines() if (work / 'sleeps').exists() else [],
                    destination.read_text(), (work / 'file with spaces.part').exists(), (work / 'continued').exists())

    def test_first_success_has_no_backoff(self):
        result, calls, sleeps, content, partial, continued = self.run_download(0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(content, 'complete')
        self.assertFalse(partial)
        self.assertTrue(continued)

    def test_partial_failures_retry_with_bounded_backoff(self):
        result, calls, sleeps, content, partial, continued = self.run_download(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, ['5', '10'])
        for args in calls:
            self.assertEqual(args[:9], ['-fL', '--proto', '=https', '--proto-redir', '=https', '--connect-timeout', '20', '--max-time', '600'])
            self.assertEqual(args[9:11], ['-C', '-'])
            self.assertEqual(args[-1], 'https://download.freebsd.org/fixture')
        self.assertEqual(content, 'complete')
        self.assertFalse(partial)
        self.assertTrue(continued)

    def test_exhaustion_fails_closed_without_stale_fallback(self):
        result, calls, sleeps, content, partial, continued = self.run_download(99)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, ['5', '10'])
        self.assertEqual(content, 'old')
        self.assertFalse(partial)
        self.assertFalse(continued)

    def run_release_download(self, statuses):
        """Run the step from the mirror URL to the checksum check; statuses maps a URL to its HTTP status per attempt."""
        script = cross_script('freebsd.yml')
        start = script.index('base=https://download.freebsd.org/releases/arm64/aarch64/$release')
        end = script.index('tar -xf "$X/base.txz"')
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            served = work / 'served'
            served.mkdir()
            (served / 'base.txz').write_text('base system')
            (served / 'MANIFEST').write_text('base.txz\tdigest-of-base\t1\tbase\tBase system\ton\n')
            (work / 'statuses.json').write_text(json.dumps(statuses))
            tools = work / 'tools'
            tools.mkdir()
            curl = tools / 'curl'
            curl.write_text('''#!/usr/bin/env python3
import json, pathlib, shutil, sys
args = sys.argv[1:]
url = args[-1]
log = pathlib.Path('urls')
calls = log.read_text().splitlines() if log.exists() else []
with log.open('a') as f: f.write(url + '\\n')
with pathlib.Path('calls.jsonl').open('a') as f: f.write(json.dumps(args) + '\\n')
statuses = json.loads(pathlib.Path('statuses.json').read_text()).get(url, ['200'])
status = statuses[min(calls.count(url), len(statuses) - 1)]
if '-w' in args:
    sys.stdout.write(status)
if status != '200':
    sys.exit(28 if status == '000' else 22)
shutil.copy(pathlib.Path('served') / url.rsplit('/', 1)[1], args[args.index('-o') + 1])
''')
            curl.chmod(0o755)
            for name, body in [('sleep', 'printf "%s\\n" "$1" >> sleeps'),
                               ('sha256', 'cat "$2" > /dev/null && echo digest-of-base')]:
                tool = tools / name
                tool.write_text('#!/bin/sh\n' + body + '\n')
                tool.chmod(0o755)
            out = work / 'out'
            out.mkdir()
            result = subprocess.run(['/bin/sh', '-eu', '-c', script[start:end] + 'echo verified > verified\n'], cwd=work,
                                    env={**os.environ, 'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                                         'X': str(out), 'release': '14.3-RELEASE'},
                                    text=True, capture_output=True)
            for line in (work / 'calls.jsonl').read_text().splitlines():
                args = json.loads(line)
                expected_limit = '60' if args[-1].endswith('/MANIFEST') else '600'
                self.assertEqual(args[args.index('--max-time') + 1], expected_limit)
            return (result, (work / 'urls').read_text().splitlines(),
                    (work / 'sleeps').read_text().splitlines() if (work / 'sleeps').exists() else [],
                    (work / 'verified').exists())

    MIRROR = 'https://download.freebsd.org/releases/arm64/aarch64/14.3-RELEASE'
    ARCHIVE = 'https://archive.freebsd.org/old-releases/arm64/aarch64/14.3-RELEASE'

    def test_a_release_missing_from_the_mirror_uses_the_archive_for_both_files(self):
        result, urls, sleeps, verified = self.run_release_download({f'{self.MIRROR}/MANIFEST': ['404']})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(urls, [f'{self.MIRROR}/MANIFEST', f'{self.ARCHIVE}/MANIFEST', f'{self.ARCHIVE}/base.txz'])
        self.assertEqual(sleeps, [])
        self.assertTrue(verified)

    def test_a_404_after_the_first_manifest_request_is_retried(self):
        for name, statuses, expected in [
            ('mirror base.txz', {f'{self.MIRROR}/base.txz': ['404', '200']},
             [f'{self.MIRROR}/MANIFEST', f'{self.MIRROR}/base.txz', f'{self.MIRROR}/base.txz']),
            ('archive base.txz', {f'{self.MIRROR}/MANIFEST': ['404'], f'{self.ARCHIVE}/base.txz': ['404', '200']},
             [f'{self.MIRROR}/MANIFEST', f'{self.ARCHIVE}/MANIFEST', f'{self.ARCHIVE}/base.txz', f'{self.ARCHIVE}/base.txz']),
        ]:
            with self.subTest(name):
                result, urls, sleeps, verified = self.run_release_download(statuses)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(urls, expected)
                self.assertEqual(len(sleeps), 1)
                self.assertTrue(verified)

    def test_a_failed_archive_request_retries_the_mirror(self):
        for status, archive_attempts, archive_sleeps in (('404', 1, 0), ('503', 3, 2)):
            with self.subTest(archive_http_status=status):
                result, urls, sleeps, verified = self.run_release_download(
                    {f'{self.MIRROR}/MANIFEST': ['404', '200'], f'{self.ARCHIVE}/MANIFEST': [status]})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(urls, [f'{self.MIRROR}/MANIFEST'] + [f'{self.ARCHIVE}/MANIFEST'] * archive_attempts
                                 + [f'{self.MIRROR}/MANIFEST', f'{self.MIRROR}/base.txz'])
                self.assertEqual(len(sleeps), archive_sleeps)
                self.assertTrue(verified)

        result, urls, sleeps, verified = self.run_release_download(
            {f'{self.MIRROR}/MANIFEST': ['404'], f'{self.ARCHIVE}/MANIFEST': ['404']})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f'error: could not fetch {self.MIRROR}/MANIFEST after 3 attempts', result.stderr)
        self.assertEqual(urls, [f'{self.MIRROR}/MANIFEST', f'{self.ARCHIVE}/MANIFEST'] + [f'{self.MIRROR}/MANIFEST'] * 3)
        self.assertEqual(len(sleeps), 2)
        self.assertFalse(verified)

    def test_a_failed_archive_base_download_retries_both_files_from_the_mirror(self):
        result, urls, sleeps, verified = self.run_release_download(
            {f'{self.MIRROR}/MANIFEST': ['404', '200'], f'{self.ARCHIVE}/base.txz': ['503']})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(urls, [f'{self.MIRROR}/MANIFEST', f'{self.ARCHIVE}/MANIFEST']
                         + [f'{self.ARCHIVE}/base.txz'] * 3
                         + [f'{self.MIRROR}/MANIFEST', f'{self.MIRROR}/base.txz'])
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(verified)

    def test_other_mirror_failures_retry_and_fail_without_using_the_archive(self):
        for status in ('503', '000'):
            with self.subTest(http_status=status):
                result, urls, sleeps, verified = self.run_release_download({f'{self.MIRROR}/MANIFEST': [status]})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f'error: could not fetch {self.MIRROR}/MANIFEST after 3 attempts', result.stderr)
                self.assertEqual(urls, [f'{self.MIRROR}/MANIFEST'] * 3)
                self.assertEqual(len(sleeps), 2)
                self.assertFalse(verified)

    def test_checksum_mismatch_stops_before_extraction(self):
        script = cross_script('freebsd.yml')
        start = script.index('if [ "$(awk')
        end = script.index('# The libraries the prepare step installs')
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / 'MANIFEST').write_text('base.txz expected\n')
            (work / 'base.txz').write_text('untrusted bytes')
            tools = work / 'tools'
            tools.mkdir()
            for name, body in [('sha256', 'echo incorrect'), ('tar', 'touch extracted')]:
                tool = tools / name
                tool.write_text('#!/bin/sh\n' + body + '\n')
                tool.chmod(0o755)
            result = subprocess.run(['/bin/sh', '-eu', '-c', script[start:end]], cwd=work,
                                    env={**os.environ, 'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                                         'X': str(work), 'S': str(work / 'sysroot')},
                                    text=True, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('does not match its MANIFEST', result.stderr)
            self.assertFalse((work / 'extracted').exists())

    def test_release_and_ci_keep_identical_checksum_before_extraction(self):
        script = cross_script('freebsd.yml')
        self.assertEqual(script, cross_script('release.yml'))
        checksum = 'if [ "$(awk \'$1 == "base.txz" { print $2 }\' "$X/MANIFEST")" != "$(sha256 -q "$X/base.txz")" ]; then'
        self.assertIn(checksum + '\n  echo "error: arm64 base.txz does not match its MANIFEST" >&2\n  exit 1\nfi', script)
        self.assertLess(script.index(checksum), script.index('tar -xf "$X/base.txz"'))
        self.assertIn('if ! rustup target add --toolchain "${sysroot##*/}" "$target"; then', script)


if __name__ == '__main__':
    unittest.main()

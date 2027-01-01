"""The cached apt install action: pinned actions, PR runs that never write the cache, and the
mirror list that keeps apt working when ubuntu.com is down."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / 'actions/install-apt-packages/action.yml'
SCRIPT = ROOT / 'actions/install-apt-packages/install.sh'
MIRRORS = ROOT / 'actions/configure-apt-mirrors/configure-apt-mirrors.sh'


def steps():
    return yaml.load(ACTION.read_text(), Loader=yaml.BaseLoader)['runs']['steps']


class InstallAptPackagesTests(unittest.TestCase):
    def test_every_used_action_is_pinned_to_a_commit(self):
        for step in steps():
            if 'uses' in step:
                with self.subTest(step=step.get('name')):
                    self.assertRegex(step['uses'], r'@[0-9a-f]{40}$')

    def test_restore_and_save_use_the_same_key_and_path(self):
        restore = next(s for s in steps() if s.get('id') == 'restore')
        save = next(s for s in steps() if 'cache/save' in s.get('uses', ''))
        self.assertEqual(restore['with']['key'], save['with']['key'])
        self.assertEqual(restore['with']['path'], save['with']['path'])

    def test_by_default_only_pushes_to_the_default_branch_save(self):
        save = next(s for s in steps() if 'cache/save' in s.get('uses', ''))
        condition = re.sub(r'\s+', ' ', save['if'])
        self.assertIn("github.event_name == 'push'", condition)
        self.assertIn('github.ref_name == github.event.repository.default_branch', condition)
        self.assertIn("cache-hit != 'true'", condition)

    def test_without_a_cache_nothing_is_restored_or_saved(self):
        for step in steps():
            if 'actions/cache' in step.get('uses', ''):
                with self.subTest(step=step['name']):
                    self.assertTrue(re.match(r"inputs\.cache == 'true'(\s+&&|$)", step['if']), step['if'])

    def test_cache_takes_only_true_or_false(self):
        for cache in ('true', 'false'):
            with self.subTest(cache=cache):
                self.assertEqual(self._run_key_step('curl', cache)[0].returncode, 0)
        for cache in ('', 'no', 'True'):
            with self.subTest(cache=cache):
                res, outputs = self._run_key_step('curl', cache)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(outputs, {})
                self.assertIn("::error::install-apt-packages: cache must be 'true' or 'false'", res.stdout)

    def _run_key_step(self, packages, cache='true'):
        key_step = next(s for s in steps() if s.get('id') == 'key')
        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "output"
            res = subprocess.run(
                ['bash', '-euo', 'pipefail', '-c', key_step['run']],
                env={**os.environ, 'PACKAGES': packages, 'CACHE': cache, 'GITHUB_OUTPUT': str(out_file)},
                capture_output=True,
                text=True,
            )
            outputs = {}
            if out_file.exists():
                for line in out_file.read_text().splitlines():
                    if '=' in line:
                        k, v = line.split('=', 1)
                        outputs[k] = v
            return res, outputs

    def test_valid_packages_accepted(self):
        cases = [
            ("curl", "curl "),
            ("curl git build-essential", "build-essential curl git "),
            ("libx11-dev:amd64 pkg-config=1.8.0-1", "libx11-dev:amd64 pkg-config=1.8.0-1 "),
            ("curl\ngit\nbuild-essential", "build-essential curl git "),
        ]
        for packages, expected_list in cases:
            with self.subTest(packages=packages):
                res, outputs = self._run_key_step(packages)
                self.assertEqual(res.returncode, 0, f"{res.stderr}\n{res.stdout}")
                self.assertEqual(outputs.get('list'), expected_list)

    def test_invalid_package_names_rejected(self):
        invalid_cases = [
            "-o APT::Update=1",
            "--config",
            "-y",
            "../traversal.deb",
            "/tmp/evil.deb",
            "curl; touch injected",
            "curl && touch injected",
            "curl | touch injected",
            "$(touch injected)",
            "`touch injected`",
            "curl>injected",
            "",
            "   \n  \t  ",
        ]
        for bad_pkg in invalid_cases:
            with self.subTest(bad_pkg=bad_pkg):
                res, _ = self._run_key_step(bad_pkg)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("::error::install-apt-packages:", res.stdout + res.stderr)



# apt-get that logs its operation and stalls (sends nothing, never exits) while STALLS says so, or
# exits with APT_EXIT instead of stalling.
FAKE_APT = """#!/bin/bash
op=update
for arg in "$@"; do case "$arg" in update|install|autoclean) op=$arg ;; --download-only) op=download ;; esac; done
echo "$op" >> "$APT_LOG"
echo "$*" >> "$ARGUMENT_LOG"
n=$(grep -c "^$op$" "$APT_LOG")
if [ "$op" = "${STALL_OP:-}" ] && [ "$n" -le "${STALLS:-0}" ]; then
  if [ -n "${APT_EXIT:-}" ]; then exit "$APT_EXIT"; fi
  exec /usr/bin/sleep 60
fi
"""


# Stands in for configure-apt-mirrors: logs each call with its arguments, and fails when
# MIRRORS_FAIL is set.
FAKE_MIRRORS = """#!/bin/bash
echo "mirrors$(printf %s "$@")" >> "$APT_LOG"
[ -z "${MIRRORS_FAIL:-}" ]
"""

# The real timeout, with the limit of each apt-get call logged. The wait for cloud-init, the only
# call without --kill-after, goes to the operation log with its limit.
FAKE_TIMEOUT = """#!/bin/bash
if [[ "$1" == --kill-after=* ]]; then
  echo "$2" >> "$LIMIT_LOG"
else
  echo "cloud-init:$1" >> "$APT_LOG"
fi
exec /usr/bin/timeout "$@"
"""


class StalledMirrorTests(unittest.TestCase):
    """The install step against a fake apt-get, with a one-second limit per mirror download."""

    def run_install(self, stall_op='', stalls=0, mirrors_fail=False, keep_mirror_calls=False, exit_code='',
                    cache='true', short_limits=True, limit_overrides=None):
        install_step = next(s for s in steps() if s.get('name') == 'Install packages')
        limits = {'APT_NETWORK_TIMEOUT': '1', 'APT_NETWORK_LAST_TIMEOUT': '2'}
        env = {name: value for name, value in os.environ.items() if name not in limits}
        if short_limits:
            env.update(limits)
        env.update(limit_overrides or {})
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = Path(tmpdir) / 'bin'
            bin_dir.mkdir()
            # Keep the action's system-only man-db cleanup inside the fixture too.
            for name, body in [
                ('apt-get', FAKE_APT.replace('/usr/bin/sleep', shutil.which('sleep'))),
                ('configure-apt-mirrors', FAKE_MIRRORS),
                ('timeout', FAKE_TIMEOUT.replace('/usr/bin/timeout', shutil.which('timeout') or '/usr/bin/timeout')),
                ('cloud-init', '#!/bin/bash\n'),
                ('sudo', '#!/bin/bash\n: > "$SUDO_LOG"\nexec "$@"\n'),
                ('sleep', '#!/bin/bash\n'),
                ('rm', '#!/bin/bash\nprintf "%s\\n" "$*" >> "$RM_LOG"\n[[ "$*" == "-f /var/lib/man-db/auto-update" ]]\n'),
            ]:
                (bin_dir / name).write_text(body, newline='\n')
                (bin_dir / name).chmod(0o755)
            log = Path(tmpdir) / 'apt.log'
            rm_log = Path(tmpdir) / 'rm.log'
            sudo_log = Path(tmpdir) / 'sudo.log'
            limit_log = Path(tmpdir) / 'limit.log'
            argument_log = Path(tmpdir) / 'arguments.log'
            for path in (log, rm_log, limit_log, argument_log):
                path.touch()
            res = subprocess.run(
                ['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', install_step['run']],
                env={**env, 'PATH': f"{bin_dir}{os.pathsep}{os.environ['PATH']}", 'HOME': tmpdir,
                     'GITHUB_ACTION_PATH': str(ACTION.parent), 'CACHE': cache, 'SUDO_LOG': str(sudo_log),
                     'PACKAGE_LIST': 'curl git ', 'LIMIT_LOG': str(limit_log), 'APT_EXIT': exit_code,
                     'ARGUMENT_LOG': str(argument_log),
                     'APT_LOG': str(log), 'RM_LOG': str(rm_log), 'STALL_OP': stall_op, 'STALLS': str(stalls),
                     'CRAFT_CONFIGURE_MIRRORS': str(bin_dir / 'configure-apt-mirrors'),
                     'CRAFT_CLOUD_INIT': str(bin_dir / 'cloud-init'),
                     'MIRRORS_FAIL': '1' if mirrors_fail else ''},
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.sudo_called = sudo_log.exists()
            if self.sudo_called:
                self.assertEqual(rm_log.read_text().splitlines(), ['-f /var/lib/man-db/auto-update'])
            self.limits = limit_log.read_text().split()
            self.arguments = argument_log.read_text()
            self.assertEqual({line.rsplit(' -- ', 1)[1] for line in self.arguments.splitlines() if ' install ' in line},
                             {'curl git'} if 'download' in log.read_text() else set())
            self.log = log.read_text().split()
            ops = [op.replace('--no-cloud-init-wait', '') for op in self.log if not op.startswith('cloud-init')]
            if not keep_mirror_calls:
                ops = [op for op in ops if not op.startswith('mirrors')]
            return res, ops

    def test_invalid_limits_are_rejected_before_sudo_or_apt(self):
        for name in ('APT_NETWORK_TIMEOUT', 'APT_NETWORK_LAST_TIMEOUT'):
            for value in ('', '0', '00', '01', '5m', '-1'):
                with self.subTest(name=name, value=value):
                    res, ops = self.run_install(limit_overrides={name: value})
                    self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                    self.assertIn(f'::error::install-apt-packages: {name} must be a positive decimal integer',
                                  res.stdout)
                    self.assertFalse(self.sudo_called)
                    self.assertEqual(ops, [])

    def test_a_stalled_update_is_retried(self):
        res, ops = self.run_install('update', stalls=1)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['update', 'update', 'download', 'install', 'autoclean'])
        self.assertIn('apt-get update attempt 1 exited 124', res.stdout)

    def test_a_stalled_download_is_retried(self):
        res, ops = self.run_install('download', stalls=2)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['update', 'download', 'download', 'download', 'install', 'autoclean'])

    def test_an_update_that_keeps_failing_continues_with_a_warning(self):
        res, ops = self.run_install('update', stalls=99)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['update', 'update', 'update', 'download', 'install', 'autoclean'])
        self.assertIn('::warning::install-apt-packages: apt-get update failed 3 times', res.stdout)

    def test_a_download_that_keeps_stalling_fails_before_installing(self):
        res, ops = self.run_install('download', stalls=99)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(ops, ['update', 'download', 'download', 'download'])
        self.assertIn('::error::install-apt-packages: downloading the packages failed 3 times', res.stdout)

    def test_a_failed_final_install_stops_before_autoclean(self):
        res, ops = self.run_install('install', stalls=1, exit_code='100')
        self.assertEqual(res.returncode, 100, res.stdout + res.stderr)
        self.assertEqual(ops, ['update', 'download', 'install'])

    def test_the_mirrors_are_checked_before_every_download_attempt(self):
        res, ops = self.run_install('update', stalls=1, keep_mirror_calls=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['mirrors', 'update', 'mirrors--lead-was-slow', 'update', 'mirrors', 'download',
                               'install', 'autoclean'])

    def test_cloud_init_is_waited_for_once_before_the_first_mirror_check(self):
        for op in ('update', 'download'):
            with self.subTest(op=op):
                self.run_install(op, stalls=99, exit_code='124')
                self.assertEqual(self.log[:2], ['cloud-init:1', 'mirrors--no-cloud-init-wait'])
                self.assertEqual([entry for entry in self.log[1:] if entry.startswith('cloud-init')], [])
                checks = [entry for entry in self.log if entry.startswith('mirrors')]
                self.assertEqual(len(checks), 4)
                self.assertEqual([entry for entry in checks if '--no-cloud-init-wait' not in entry], [])

    def test_an_update_that_keeps_running_out_of_time_marks_the_mirror_for_the_download(self):
        _, ops = self.run_install('update', stalls=99, keep_mirror_calls=True)
        self.assertEqual(ops[-4:], ['mirrors--lead-was-slow', 'download', 'install', 'autoclean'])

    def test_apt_killed_after_its_time_limit_marks_the_mirror(self):
        _, ops = self.run_install('download', stalls=1, exit_code='137', keep_mirror_calls=True)
        self.assertEqual(ops[2:6], ['mirrors', 'download', 'mirrors--lead-was-slow', 'download'])

    def test_a_download_that_fails_within_its_time_does_not_mark_the_mirror(self):
        _, ops = self.run_install('download', stalls=1, exit_code='100', keep_mirror_calls=True)
        self.assertEqual(ops[2:6], ['mirrors', 'download', 'mirrors', 'download'])

    def test_only_the_last_attempt_at_the_packages_gets_the_longer_limit(self):
        self.run_install('update', stalls=99)
        self.assertEqual(self.limits, ['1', '1', '1', '1'])
        self.run_install('download', stalls=2)
        self.assertEqual(self.limits, ['1', '1', '1', '2'])

    def test_a_failed_mirror_check_keeps_the_sources_and_installs(self):
        res, ops = self.run_install(mirrors_fail=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['update', 'download', 'install', 'autoclean'])
        self.assertIn('::warning::install-apt-packages: configuring the apt mirrors failed', res.stdout)

    def test_without_a_cache_apt_uses_its_own_download_folder(self):
        res, ops = self.run_install(cache='false')
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['update', 'download', 'install'])
        self.assertNotIn('Dir::Cache::Archives', self.arguments)
        self.run_install()
        self.assertIn('Dir::Cache::Archives=', self.arguments)

    def test_downloads_get_five_minutes_and_the_last_one_ten_by_default(self):
        self.run_install('download', stalls=2, exit_code='100', short_limits=False)
        self.assertEqual(self.limits, ['300', '300', '300', '600'])

    def test_the_script_needs_packages_and_a_folder_to_keep(self):
        for args, message in (([], 'no packages given'), (['--keep-debs'], '--keep-debs needs a directory'),
                              (['--keep-debs', '/tmp/debs'], 'no packages given')):
            with self.subTest(args=args):
                res = subprocess.run(['bash', str(SCRIPT), *args], capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 2)
                self.assertIn(f'::error::install-apt-packages: {message}', res.stdout)

    def test_the_mirror_script_sits_where_the_script_looks(self):
        self.assertIn('$(dirname "${BASH_SOURCE[0]}")/../configure-apt-mirrors/configure-apt-mirrors.sh',
                      SCRIPT.read_text())
        self.assertTrue(MIRRORS.is_file())

    def test_a_partly_failed_update_is_an_error_so_it_is_retried(self):
        self.assertIn('network update -o APT::Update::Error-Mode=any', SCRIPT.read_text())


class PlainAptTests(unittest.TestCase):
    """A plain apt-get install has no time limit and stays on a slow mirror."""

    # The two scripts that set the limits and run the final install.
    LIMITED = {'actions/install-apt-packages/install.sh', 'actions/install-riscv64-cross/install.sh'}
    PLAIN = re.compile(r'^(?!\s*#).*\bapt(-get)?\s.*?\b(update|install)\b')
    TIMED = re.compile(r'\btimeout\s+--kill-after=\S+\s+\S+\s+apt-get\s')

    def test_packages_are_installed_through_a_script_with_time_limits(self):
        found = {}
        for folder in ('actions', '.github/workflows', 'scripts'):
            for path in sorted((ROOT / folder).rglob('*')):
                if path.suffix not in ('.yml', '.yaml', '.sh', '.py'):
                    continue
                for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                    if 'sudo' in line and self.PLAIN.search(line) and not self.TIMED.search(line):
                        found.setdefault(path.relative_to(ROOT).as_posix(), []).append(f'{number}: {line.strip()}')
        plain = {name: lines for name, lines in found.items() if name not in self.LIMITED}
        self.assertEqual(plain, {}, 'install these packages with actions/install-apt-packages')
        # A renamed script would otherwise leave a stale name in the list.
        self.assertEqual(set(found), self.LIMITED)

    def test_the_limits_use_at_most_two_thirds_of_the_shortest_timeout(self):
        """The wait for cloud-init and the downloads add up to at most two thirds of the shortest timeout.

        The remaining third is for the mirror checks, the pauses between attempts and the rest of the job.
        """
        checked = 0
        for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
            for name, job in yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)['jobs'].items():
                for step in job.get('steps', []):
                    called = step.get('uses', '') + step.get('run', '')
                    if not re.search(
                            r'actions/(install-(apt-packages|linux-deps|riscv64-cross)|freebsd-host-build|'
                            r'windows-cross-build|packaging-lint|sign-rpms|draft-release)(/install\.sh|@|$)', called):
                        continue
                    timeouts = [int(minutes) for minutes in (job.get('timeout-minutes', ''),
                                                             step.get('timeout-minutes', ''))
                                if minutes.isdigit()]
                    if not timeouts:
                        continue
                    with self.subTest(workflow=path.name, job=name, step=step.get('name', called)):
                        env = step.get('env', {})
                        limit = int(env.get('APT_NETWORK_TIMEOUT', '300'))
                        last = int(env.get('APT_NETWORK_LAST_TIMEOUT', '600'))
                        # One wait for cloud-init and five downloads take up to `limit`, the last download `last`.
                        self.assertLessEqual(6 * limit + last, min(timeouts) * 60 * 2 / 3)
                        checked += 1
        self.assertGreater(checked, 5)

    def test_only_the_final_install_runs_without_a_time_limit(self):
        for name in sorted(self.LIMITED):
            if not name.endswith('.sh'):
                continue
            with self.subTest(script=name):
                lines = [line for line in (ROOT / name).read_text().splitlines()
                         if re.match(r'\s*sudo .*\bapt-get\b', line) and 'autoclean' not in line]
                unlimited = [line for line in lines if ' timeout --kill-after=30 ' not in line]
                self.assertEqual(len(unlimited), 1, unlimited)
                self.assertEqual(unlimited, lines[-1:])
                self.assertIn(' --no-download ', unlimited[0])


# curl that fails, as an unresolvable name does, for the hosts in DOWN, and logs what it fetched.
# The hosts in SLOW answer, but the speed check's Packages.gz runs out of time after 1.5 MB; the
# hosts in NO_RANGES run out of time while sending the whole file, after 9 MB; the hosts in
# NO_INDEX do not have that file.
FAKE_CURL = """#!/bin/bash
url=${@: -1}
echo "$url" >> "$CURL_LOG"
host=${url#*://}
host=${host%%/*}
for down in ${DOWN:-}; do
  if [ "$host" = "$down" ]; then
    echo "curl: (6) Could not resolve host: $host" >&2
    exit 6
  fi
done
finish_download() {
  if [[ -n "$write_size" ]]; then
    printf '%s' "$1"
  fi
  if [[ -n "$max_time" ]]; then
    exit 28
  fi
  exit 0
}
case "$url" in
  */Packages.gz)
    max_time=
    write_size=
    while [[ "$#" -gt 1 ]]; do
      case "$1" in
        --max-time) max_time=1 ;;
        -w)
          if [[ "$2" == '%{size_download}' ]]; then
            write_size=1
          fi
          shift
          ;;
      esac
      shift
    done
    for slow in ${SLOW:-}; do if [ "$host" = "$slow" ]; then finish_download 1500000; fi; done
    for whole in ${NO_RANGES:-}; do if [ "$host" = "$whole" ]; then finish_download 9000000; fi; done
    for missing in ${NO_INDEX:-}; do if [ "$host" = "$missing" ]; then exit 22; fi; done
    ;;
esac
"""

# cloud-init that, like the real one on 11 Nov 2026, writes the image's ubuntu.sources (from
# IMAGE_SOURCES) just before `status --wait` returns.
FAKE_CLOUD_INIT = """#!/bin/bash
[ "$*" = "status --wait" ] || exit 2
sleep "${CLOUD_INIT_DELAY:-0}"
cp "$IMAGE_SOURCES" "$CRAFT_APT_ROOT/etc/apt/sources.list.d/ubuntu.sources"
"""

UBUNTU_HOSTS = 'azure.archive.ubuntu.com archive.ubuntu.com security.ubuntu.com ports.ubuntu.com'

NOBLE_SOURCES = """Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: noble noble-updates noble-backports
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: noble-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
"""

PORTS_SOURCES = """Types: deb
URIs: http://ports.ubuntu.com/ubuntu-ports/
Suites: noble noble-updates noble-backports noble-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
"""

JAMMY_SOURCES_LIST = """# deb-src lines are commented out
deb mirror+file:/etc/apt/apt-mirrors.txt jammy main restricted
deb mirror+file:/etc/apt/apt-mirrors.txt jammy-updates main restricted
deb http://security.ubuntu.com/ubuntu jammy-security main restricted
deb https://esm.ubuntu.com/apps/ubuntu jammy-apps-security main
"""

IMAGE_MIRRORS = """http://azure.archive.ubuntu.com/ubuntu/\tpriority:1
https://archive.ubuntu.com/ubuntu/\tpriority:2
https://security.ubuntu.com/ubuntu/\tpriority:3
"""

# What install-riscv64-cross adds: its amd64 source must stay paired with its riscv64 source.
RISCV_LIST = 'deb [arch=amd64] https://archive.ubuntu.com/ubuntu noble main universe\n'


class ConfigureAptMirrorsTests(unittest.TestCase):
    """configure-apt-mirrors.sh against a fake /etc and a fake curl."""

    def configure(self, files, arch='amd64', codename='noble', down='', runs=1, cloud_init=False,
                  slow='', no_ranges='', no_index='', first_args=(), later_args=()):
        """Runs the script with `first_args` on the first run and `later_args` after that."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / 'root'
            files = {'etc/os-release': f'NAME="Ubuntu"\nVERSION_CODENAME={codename}\n', **files}
            for name, body in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(body, newline='\n')
            bin_dir = Path(tmpdir) / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'curl').write_text(FAKE_CURL, newline='\n')
            (bin_dir / 'curl').chmod(0o755)
            curl_log = Path(tmpdir) / 'curl.log'
            curl_log.touch()
            (bin_dir / 'cloud-init').write_text(FAKE_CLOUD_INIT, newline='\n')
            (bin_dir / 'cloud-init').chmod(0o755)
            image_sources = Path(tmpdir) / 'image.sources'
            image_sources.write_text(NOBLE_SOURCES, newline='\n')
            for run in range(runs):
                res = subprocess.run(
                    ['bash', str(MIRRORS), *(later_args if run else first_args)],
                    env={**os.environ, 'PATH': f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                         'CRAFT_APT_ROOT': str(root), 'CRAFT_APT_ARCH': arch, 'DOWN': down,
                         'SLOW': slow, 'NO_RANGES': no_ranges, 'NO_INDEX': no_index,
                         'CURL_LOG': str(curl_log), 'IMAGE_SOURCES': str(image_sources),
                         'CRAFT_CLOUD_INIT': str(bin_dir / 'cloud-init') if cloud_init else 'no-cloud-init-here'},
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            mirror_list = root / 'etc/apt/craft-apt-mirrors.txt'
            result = {name: (root / name).read_text() for name in files}
            result['list'] = mirror_list.read_text().splitlines() if mirror_list.exists() else None
            slow_list = root / 'etc/apt/craft-apt-slow-mirrors.txt'
            result['slow'] = slow_list.read_text().splitlines() if slow_list.exists() else []
            result['curl'] = curl_log.read_text().split()
            srv = root / 'etc/apt/apt.conf.d/99craft-no-srv'
            result['srv'] = srv.read_text() if srv.exists() else None
            return res, result

    def test_healthy_mirrors_keep_the_image_order_then_the_fallbacks(self):
        res, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                   'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES})
        self.assertEqual(out['list'], [
            'http://azure.archive.ubuntu.com/ubuntu/\tpriority:1',
            'https://archive.ubuntu.com/ubuntu/\tpriority:2',
            'https://security.ubuntu.com/ubuntu/\tpriority:3',
            'https://mirrors.edge.kernel.org/ubuntu/\tpriority:4',
            'https://mirrors.dotsrc.org/ubuntu/\tpriority:5',
        ])
        self.assertIn('https://mirrors.edge.kernel.org/ubuntu/dists/noble/InRelease', out['curl'])
        self.assertNotIn('::warning::', res.stdout)
        self.assertEqual(out['srv'], 'Acquire::EnableSrvRecords "false";\n')

    def test_mirrors_outside_ubuntu_com_lead_when_it_is_down(self):
        res, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                   'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES},
                                  down=UBUNTU_HOSTS)
        self.assertEqual([line.split('\t')[0] for line in out['list']], [
            'https://mirrors.edge.kernel.org/ubuntu/',
            'https://mirrors.dotsrc.org/ubuntu/',
            'http://azure.archive.ubuntu.com/ubuntu/',
            'https://archive.ubuntu.com/ubuntu/',
            'https://security.ubuntu.com/ubuntu/',
        ])
        self.assertIn('::notice::configure-apt-mirrors: http://azure.archive.ubuntu.com/ubuntu/ did not serve '
                      'noble/InRelease (curl: (6) Could not resolve host: azure.archive.ubuntu.com', res.stdout)
        self.assertNotIn('::warning::', res.stdout)

    def test_no_mirror_answering_is_a_warning(self):
        res, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                   'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES},
                                  down=f'{UBUNTU_HOSTS} mirrors.edge.kernel.org mirrors.dotsrc.org')
        self.assertEqual([line.split('\t')[0] for line in out['list']], [
            'http://azure.archive.ubuntu.com/ubuntu/',
            'https://archive.ubuntu.com/ubuntu/',
            'https://security.ubuntu.com/ubuntu/',
            'https://mirrors.edge.kernel.org/ubuntu/',
            'https://mirrors.dotsrc.org/ubuntu/',
        ])
        self.assertEqual(res.stdout.count('::warning::configure-apt-mirrors: '), 5)
        self.assertIn('::warning::configure-apt-mirrors: https://mirrors.dotsrc.org/ubuntu/ did not serve '
                      'noble/InRelease (curl: (6) Could not resolve host: mirrors.dotsrc.org', res.stdout)
        self.assertNotIn('::notice::', res.stdout)

    def hosts(self, **options):
        res, out = self.configure({'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES}, **options)
        return res, out, [re.sub(r'^https?://|/ubuntu/\t.*$', '', line) for line in out['list']]

    def test_a_mirror_that_answers_but_sends_slowly_goes_behind_the_others(self):
        res, out, hosts = self.hosts(slow='azure.archive.ubuntu.com')
        self.assertEqual(hosts, ['archive.ubuntu.com', 'security.ubuntu.com', 'mirrors.edge.kernel.org',
                                 'mirrors.dotsrc.org', 'azure.archive.ubuntu.com'])
        self.assertIn('::notice::configure-apt-mirrors: http://azure.archive.ubuntu.com/ubuntu/ did not send', res.stdout)
        # Only the mirrors up to the first fast one are measured.
        self.assertEqual([url for url in out['curl'] if url.endswith('Packages.gz')], [
            'http://azure.archive.ubuntu.com/ubuntu/dists/noble/universe/binary-amd64/Packages.gz',
            'https://archive.ubuntu.com/ubuntu/dists/noble/universe/binary-amd64/Packages.gz'])

    def test_a_slow_mirror_stays_ahead_of_one_that_does_not_answer(self):
        _, _, hosts = self.hosts(slow='azure.archive.ubuntu.com', down='archive.ubuntu.com')
        self.assertEqual(hosts[-2:], ['azure.archive.ubuntu.com', 'archive.ubuntu.com'])

    def test_a_mirror_without_the_measured_file_keeps_its_place(self):
        _, _, hosts = self.hosts(no_index='azure.archive.ubuntu.com')
        self.assertEqual(hosts[0], 'azure.archive.ubuntu.com')

    def test_a_fast_mirror_that_sends_the_whole_file_keeps_its_place(self):
        _, _, hosts = self.hosts(no_ranges='azure.archive.ubuntu.com')
        self.assertEqual(hosts[0], 'azure.archive.ubuntu.com')

    def test_every_mirror_slow_keeps_the_image_order_and_measures_once(self):
        everything = f'{UBUNTU_HOSTS} mirrors.edge.kernel.org mirrors.dotsrc.org'
        _, out, hosts = self.hosts(slow=everything, runs=2)
        self.assertEqual(hosts, ['azure.archive.ubuntu.com', 'archive.ubuntu.com', 'security.ubuntu.com',
                                 'mirrors.edge.kernel.org', 'mirrors.dotsrc.org'])
        self.assertEqual(sum(url.endswith('Packages.gz') for url in out['curl']), len(hosts))

    def test_each_download_that_ran_out_of_time_moves_on_to_another_mirror(self):
        _, _, hosts = self.hosts(runs=3, later_args=['--lead-was-slow'])
        self.assertEqual(hosts, ['security.ubuntu.com', 'mirrors.edge.kernel.org', 'mirrors.dotsrc.org',
                                 'azure.archive.ubuntu.com', 'archive.ubuntu.com'])
        # After all five were slow, the one marked longest ago leads again.
        _, _, hosts = self.hosts(runs=7, later_args=['--lead-was-slow'])
        self.assertEqual(hosts, ['archive.ubuntu.com', 'security.ubuntu.com', 'mirrors.edge.kernel.org',
                                 'mirrors.dotsrc.org', 'azure.archive.ubuntu.com'])

    def test_lead_was_slow_without_an_earlier_list_keeps_the_image_order(self):
        _, out, hosts = self.hosts(first_args=['--lead-was-slow'])
        self.assertEqual(hosts, ['azure.archive.ubuntu.com', 'archive.ubuntu.com', 'security.ubuntu.com',
                                 'mirrors.edge.kernel.org', 'mirrors.dotsrc.org'])
        self.assertEqual(out['slow'], [])

    def test_a_timed_out_mirror_goes_last_when_none_answers(self):
        everything = f'{UBUNTU_HOSTS} mirrors.edge.kernel.org mirrors.dotsrc.org'
        _, _, hosts = self.hosts(down=everything, runs=2, later_args=['--lead-was-slow'])
        self.assertEqual((hosts[0], hosts[-1]), ('archive.ubuntu.com', 'azure.archive.ubuntu.com'))

    def test_unknown_arguments_are_an_error(self):
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, 'CRAFT_APT_ROOT': root, 'CRAFT_APT_ARCH': 'amd64',
                   'CRAFT_CLOUD_INIT': 'no-cloud-init-here'}
            for args in [('--slow',), ('',), ('--lead-was-slow', '--lead-was-slow')]:
                with self.subTest(args=args):
                    res = subprocess.run(['bash', str(MIRRORS), *args], env=env,
                                         capture_output=True, text=True, timeout=10)
                    self.assertEqual(res.returncode, 2)
                    self.assertIn(f'::error::configure-apt-mirrors: unknown arguments: {" ".join(args)}',
                                  res.stdout)

    def test_cloud_init_rewriting_the_sources_is_waited_out(self):
        res, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                   'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES},
                                  cloud_init=True)
        self.assertEqual(out['etc/apt/sources.list.d/ubuntu.sources'], NOBLE_SOURCES.replace(
            'mirror+file:/etc/apt/apt-mirrors.txt', 'mirror+file:/etc/apt/craft-apt-mirrors.txt'))

    def test_a_caller_that_waited_for_cloud_init_skips_the_wait(self):
        # The fake cloud-init writes the image's sources, without the comment, when it is asked to wait.
        sources = 'etc/apt/sources.list.d/ubuntu.sources'
        for args, kept in (((), False), (('--no-cloud-init-wait',), True),
                           (('--no-cloud-init-wait', '--lead-was-slow'), True)):
            with self.subTest(args=args):
                _, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                         sources: '# kept\n' + NOBLE_SOURCES}, cloud_init=True, first_args=args)
                self.assertEqual('# kept' in out[sources], kept)
                self.assertIn('mirror+file:/etc/apt/craft-apt-mirrors.txt', out[sources])

    def test_the_slow_lead_is_marked_without_a_wait_for_cloud_init(self):
        _, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                 'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES},
                                runs=2, later_args=['--no-cloud-init-wait', '--lead-was-slow'])
        self.assertEqual(out['slow'], ['http://azure.archive.ubuntu.com/ubuntu/'])

    def test_deb822_sources_read_the_new_list_and_keep_their_other_fields(self):
        _, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                 'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES})
        self.assertEqual(out['etc/apt/sources.list.d/ubuntu.sources'], NOBLE_SOURCES.replace(
            'mirror+file:/etc/apt/apt-mirrors.txt', 'mirror+file:/etc/apt/craft-apt-mirrors.txt'))

    def test_one_line_sources_change_only_the_ubuntu_archive(self):
        _, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                 'etc/apt/sources.list': JAMMY_SOURCES_LIST}, codename='jammy')
        self.assertEqual(out['etc/apt/sources.list'], """# deb-src lines are commented out
deb mirror+file:/etc/apt/craft-apt-mirrors.txt jammy main restricted
deb mirror+file:/etc/apt/craft-apt-mirrors.txt jammy-updates main restricted
deb mirror+file:/etc/apt/craft-apt-mirrors.txt jammy-security main restricted
deb https://esm.ubuntu.com/apps/ubuntu jammy-apps-security main
""")
        self.assertIn('https://mirrors.edge.kernel.org/ubuntu/dists/jammy/InRelease', out['curl'])

    def test_arm_reads_ports_mirrors(self):
        _, out = self.configure({'etc/apt/sources.list.d/ubuntu.sources': PORTS_SOURCES},
                                arch='arm64', down=UBUNTU_HOSTS)
        self.assertEqual([line.split('\t')[0] for line in out['list']], [
            'https://mirrors.dotsrc.org/ubuntu-ports/',
            'https://ftp.tu-chemnitz.de/pub/linux/ubuntu-ports/',
            'https://ports.ubuntu.com/ubuntu-ports/',
        ])
        self.assertIn('URIs: mirror+file:/etc/apt/craft-apt-mirrors.txt\n',
                      out['etc/apt/sources.list.d/ubuntu.sources'])

    def test_several_archive_uris_in_one_field_become_one(self):
        sources = PORTS_SOURCES.replace(
            'URIs: http://ports.ubuntu.com/ubuntu-ports/',
            'URIs: http://ports.ubuntu.com/ubuntu-ports/ https://ports.ubuntu.com/ubuntu-ports')
        _, out = self.configure({'etc/apt/sources.list.d/ubuntu.sources': sources}, arch='arm64')
        self.assertIn('URIs: mirror+file:/etc/apt/craft-apt-mirrors.txt\n',
                      out['etc/apt/sources.list.d/ubuntu.sources'])

    def test_lists_other_actions_add_keep_their_sources(self):
        _, out = self.configure({'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                                 'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES,
                                 'etc/apt/sources.list.d/amd64-primary.list': RISCV_LIST})
        self.assertEqual(out['etc/apt/sources.list.d/amd64-primary.list'], RISCV_LIST)

    def test_running_again_checks_anew_and_changes_nothing_else(self):
        files = {'etc/apt/apt-mirrors.txt': IMAGE_MIRRORS,
                 'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES}
        _, once = self.configure(files)
        _, twice = self.configure(files, runs=2)
        self.assertEqual(once['etc/apt/sources.list.d/ubuntu.sources'],
                         twice['etc/apt/sources.list.d/ubuntu.sources'])
        self.assertEqual(once['list'], twice['list'])
        self.assertEqual(len(twice['curl']), 2 * len(once['curl']))

    def test_without_the_image_sources_nothing_changes(self):
        res, out = self.configure({})
        self.assertIsNone(out['list'])
        self.assertIn('::warning::configure-apt-mirrors: no sources.list or ubuntu.sources', res.stdout)


class AllowedMirrorTests(unittest.TestCase):
    """Every job that blocks egress and allows the Ubuntu archive also allows the fallbacks."""

    def test_block_mode_jobs_allow_the_fallback_mirrors(self):
        fallbacks = set(re.findall(r'https://([^/]+)/ubuntu/$', MIRRORS.read_text(), re.M))
        self.assertEqual(fallbacks, {'archive.ubuntu.com', 'security.ubuntu.com',
                                     'mirrors.edge.kernel.org', 'mirrors.dotsrc.org'})
        fallbacks -= {'archive.ubuntu.com', 'security.ubuntu.com'}
        checked = 0
        for workflow in sorted((ROOT / '.github/workflows').glob('*.yml')):
            jobs = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader).get('jobs', {})
            for name, job in jobs.items():
                for step in job.get('steps', []):
                    allowed = step.get('with', {}).get('allowed-endpoints', '').split()
                    if 'harden-runner' in step.get('uses', '') and 'archive.ubuntu.com:443' in allowed:
                        checked += 1
                        for host in sorted(fallbacks):
                            with self.subTest(workflow=workflow.name, job=name, host=host):
                                self.assertIn(f'{host}:443', allowed)
        self.assertGreaterEqual(checked, 8)


WAIT = ROOT / 'actions/configure-apt-mirrors/wait-for-cloud-init.sh'


class WaitForCloudInitTests(unittest.TestCase):
    def wait(self, body, limit='300', *, elapsed=None):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake = Path(tmpdir) / 'cloud-init'
            fake.write_text('#!/bin/bash\n' + body, newline='\n')
            fake.chmod(0o755)
            env = {**os.environ, 'CRAFT_CLOUD_INIT': str(fake), 'CRAFT_CLOUD_INIT_TIMEOUT': limit}
            if elapsed is not None:
                self.assertIn(elapsed, (0, 1))
                clock = Path(tmpdir) / 'clock.bash'
                # Unsetting SECONDS removes its special clock behavior. Delegate
                # to the real timeout and preserve its exit status, but set exact
                # elapsed ticks before the helper reads its diagnostic clock.
                clock.write_text('unset SECONDS\nSECONDS=0\n'
                                 'timeout() {\n  local result\n  command timeout "$@"\n'
                                 '  result=$?\n  SECONDS=' + str(elapsed) + '\n  return "$result"\n}\n',
                                 newline='\n')
                env['BASH_ENV'] = str(clock)
            return subprocess.run(['bash', str(WAIT)], capture_output=True, text=True, timeout=60, env=env)

    def test_waits_until_cloud_init_is_done(self):
        res = self.wait('[ "$*" = "status --wait" ] && sleep 2\n')
        self.assertEqual(res.returncode, 0)
        self.assertRegex(res.stdout, r'Waited [23]s for cloud-init')

    def test_a_cloud_init_that_never_finishes_only_warns(self):
        res = self.wait('sleep 30\n', limit='1')
        self.assertEqual(res.returncode, 0)
        self.assertIn('::warning::cloud-init was still running after 1s', res.stdout)

    def test_a_cloud_init_that_reports_an_error_does_not_fail_the_job(self):
        # A fast failure may cross a one-second clock tick: both diagnostics are
        # valid, independently of wall-clock phase or runner scheduling.
        for elapsed in (0, 1):
            with self.subTest(elapsed=elapsed):
                res = self.wait('exit 1\n', elapsed=elapsed)
                self.assertEqual(res.returncode, 0)
                expected = '' if elapsed == 0 else 'Waited 1s for cloud-init to finish before changing the apt sources.\n'
                self.assertEqual(res.stdout, expected)

    def test_without_cloud_init_it_returns_at_once(self):
        res = subprocess.run(['bash', str(WAIT)], capture_output=True, text=True, timeout=10,
                             env={**os.environ, 'CRAFT_CLOUD_INIT': 'no-cloud-init-here'})
        self.assertEqual((res.returncode, res.stdout), (0, ''))


if __name__ == '__main__':
    unittest.main()

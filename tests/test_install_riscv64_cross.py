"""install-riscv64-cross: amd64 and riscv64 come from one pair of mirrors serving one snapshot."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / 'actions/install-riscv64-cross/action.yml'
SCRIPT = ROOT / 'actions/install-riscv64-cross/select-mirrors.sh'

# curl that fails, as an unresolvable name does, for the hosts in DOWN, and otherwise writes an
# InRelease whose Date is OLD_DATE for the URL prefixes in STALE and NEW_DATE for the rest.
FAKE_CURL = """#!/bin/bash
out=
while [ $# -gt 1 ]; do
  if [ "$1" = -o ]; then out=$2; shift; fi
  shift
done
url=$1
host=${url#*://}
host=${host%%/*}
for down in ${DOWN:-}; do
  if [ "$host" = "$down" ]; then
    echo "curl: (6) Could not resolve host: $host" >&2
    exit 6
  fi
done
date="Wed, 11 Nov 2026  9:35:45 UTC"
for stale in ${STALE:-}; do
  case "$url" in "$stale"*) date="Sun, 08 Nov 2026  0:30:00 UTC" ;; esac
done
printf 'Origin: Ubuntu\\nDate: %s\\n %s main/binary-riscv64/Packages.xz\\n' "$date" "$RANDOM" > "$out"
"""

# cloud-init that, like the real one on 11 Nov 2026, writes the image's ubuntu.sources (from
# IMAGE_SOURCES) just before `status --wait` returns.
FAKE_CLOUD_INIT = """#!/bin/bash
[ "$*" = "status --wait" ] || exit 2
sleep "${CLOUD_INIT_DELAY:-0}"
cp "$IMAGE_SOURCES" "$CRAFT_APT_ROOT/etc/apt/sources.list.d/ubuntu.sources"
"""

UBUNTU_HOSTS = 'archive.ubuntu.com security.ubuntu.com ports.ubuntu.com azure.archive.ubuntu.com'
ALL_HOSTS = UBUNTU_HOSTS + ' mirrors.dotsrc.org mirrors.edge.kernel.org ftp.tu-chemnitz.de'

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

COMPONENTS = 'main universe restricted multiverse'


def lists(amd64, security, ports):
    return {
        'amd64-primary.list': f'deb [arch=amd64] {amd64} noble {COMPONENTS}\n'
                              f'deb [arch=amd64] {amd64} noble-updates {COMPONENTS}\n',
        'amd64-security.list': f'deb [arch=amd64] {security} noble-security {COMPONENTS}\n',
        'riscv64.list': f'deb [arch=riscv64] {ports} noble {COMPONENTS}\n'
                        f'deb [arch=riscv64] {ports} noble-updates {COMPONENTS}\n'
                        f'deb [arch=riscv64] {ports} noble-security {COMPONENTS}\n',
    }


UBUNTU = lists('https://archive.ubuntu.com/ubuntu', 'https://security.ubuntu.com/ubuntu',
               'https://ports.ubuntu.com/ubuntu-ports')
DOTSRC = lists('https://mirrors.dotsrc.org/ubuntu', 'https://mirrors.dotsrc.org/ubuntu',
               'https://mirrors.dotsrc.org/ubuntu-ports')
KERNEL = lists('https://mirrors.edge.kernel.org/ubuntu', 'https://mirrors.edge.kernel.org/ubuntu',
               'https://ftp.tu-chemnitz.de/pub/linux/ubuntu-ports')


class SelectMirrorsTests(unittest.TestCase):
    def select(self, files=None, down='', stale='', calls=((),), cloud_init=False, failing_tool=None):
        files = {'etc/apt/sources.list.d/ubuntu.sources': NOBLE_SOURCES} if files is None else files
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / 'root'
            files = {'etc/os-release': 'NAME="Ubuntu"\nVERSION_CODENAME=noble\n', **files}
            for name, body in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(body, newline='\n')
            # A second name for each file: it keeps the old text when the script replaces the file as a whole.
            old = {name: Path(tmpdir) / f'old-{i}' for i, name in enumerate(files)}
            for name, link in old.items():
                (root / name).chmod(0o600)
                os.link(root / name, link)
            bin_dir = Path(tmpdir) / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'curl').write_text(FAKE_CURL, newline='\n')
            (bin_dir / 'curl').chmod(0o755)
            (bin_dir / 'cloud-init').write_text(FAKE_CLOUD_INIT, newline='\n')
            (bin_dir / 'cloud-init').chmod(0o755)
            if failing_tool:
                (bin_dir / failing_tool).write_text('#!/bin/bash\necho "no $(basename "$0") here" >&2\nexit 1\n',
                                                    newline='\n')
                (bin_dir / failing_tool).chmod(0o755)
            image_sources = Path(tmpdir) / 'image.sources'
            image_sources.write_text(NOBLE_SOURCES, newline='\n')
            for i, args in enumerate(calls):
                res = subprocess.run(
                    ['bash', str(SCRIPT), *args],
                    env={**os.environ, 'PATH': f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                         'CRAFT_APT_ROOT': str(root), 'DOWN': down if isinstance(down, str) else down[i],
                         'STALE': stale,
                         'IMAGE_SOURCES': str(image_sources),
                         'CRAFT_CLOUD_INIT': str(bin_dir / 'cloud-init') if cloud_init else 'no-cloud-init-here'},
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 1 if failing_tool else 0, res.stdout + res.stderr)
            parts =root / 'etc/apt/sources.list.d'
            written = {name: (parts / name).read_text() for name in UBUNTU}
            image = {name: (root / name).read_text() for name in files}
            for name, link in old.items():
                self.assertEqual((root / name).stat().st_mode, link.stat().st_mode, name)
                if not cloud_init:
                    self.assertEqual(link.read_text(), files[name], name)
            apt = root / 'etc/apt'
            staging_files = [path.relative_to(apt) for pattern in ('ubuntu.sources.*', 'sources.list.*')
                             for path in apt.rglob(pattern) if path.is_file()]
            self.assertEqual(staging_files, [])
            return res, written, image

    def test_ubuntu_itself_when_it_answers(self):
        res, written, _ = self.select()
        self.assertEqual(written, UBUNTU)
        self.assertNotIn('::warning::', res.stdout)

    def test_dotsrc_for_both_architectures_when_ubuntu_com_is_down(self):
        res, written, _ = self.select(down=UBUNTU_HOSTS)
        self.assertEqual(written, DOTSRC)
        self.assertIn('::warning::install-riscv64-cross: no noble InRelease for amd64 from pair 1 '
                      '(curl: (6) Could not resolve host: archive.ubuntu.com', res.stdout)

    def test_a_pair_with_mismatched_snapshots_is_passed_over(self):
        res, written, _ = self.select(down=UBUNTU_HOSTS, stale='https://mirrors.dotsrc.org/ubuntu-ports/')
        self.assertEqual(written, KERNEL)
        self.assertIn('::warning::install-riscv64-cross: pair 2 serves different amd64 and riscv64 snapshots',
                      res.stdout)

    def test_without_a_matching_pair_the_first_that_answers_is_used(self):
        res, written, _ = self.select(down=UBUNTU_HOSTS, stale='https://mirrors.dotsrc.org/ubuntu-ports/ '
                                                                 'https://ftp.tu-chemnitz.de/')
        self.assertEqual(written, DOTSRC)
        self.assertIn('no mirror pair serves one snapshot for both architectures; using pair 2', res.stdout)

    def test_with_nothing_answering_ubuntu_itself_is_kept(self):
        res, written, _ = self.select(down=ALL_HOSTS)
        self.assertEqual(written, UBUNTU)
        self.assertIn('using pair 1', res.stdout)

    def test_the_image_sources_are_disabled_once(self):
        _, _, image = self.select(calls=[[], []])
        sources = image['etc/apt/sources.list.d/ubuntu.sources']
        self.assertEqual(sources.count('Enabled: no'), 2)
        self.assertEqual(sources.replace('Enabled: no\n', ''), NOBLE_SOURCES)

    def test_cloud_init_re_enabling_the_image_sources_is_waited_out(self):
        _, _, image = self.select(cloud_init=True)
        self.assertEqual(image['etc/apt/sources.list.d/ubuntu.sources'].count('Enabled: no'), 2)

    def test_a_caller_that_waited_for_cloud_init_skips_the_wait(self):
        # The fake cloud-init writes the image's sources, without the comment, when it is asked to wait.
        sources = 'etc/apt/sources.list.d/ubuntu.sources'
        for args, kept in (([], False), (['--no-cloud-init-wait'], True)):
            with self.subTest(args=args):
                _, _, image = self.select({sources: '# kept\n' + NOBLE_SOURCES}, calls=[args], cloud_init=True)
                self.assertEqual('# kept' in image[sources], kept)
                self.assertEqual(image[sources].count('Enabled: no'), 2)

    def test_a_failed_pair_is_marked_without_a_wait_for_cloud_init(self):
        self.assertEqual(self.select(calls=[[], ['--no-cloud-init-wait', '--pair-failed']])[1], DOTSRC)

    def test_one_line_image_sources_are_commented_out(self):
        _, _, image = self.select({'etc/apt/sources.list': '# comment\n'
                                   'deb mirror+file:/etc/apt/apt-mirrors.txt noble main\n'
                                   'deb-src mirror+file:/etc/apt/apt-mirrors.txt noble main\n'})
        self.assertEqual(image['etc/apt/sources.list'], '# comment\n'
                         '# install-riscv64-cross: deb mirror+file:/etc/apt/apt-mirrors.txt noble main\n'
                         '# install-riscv64-cross: deb-src mirror+file:/etc/apt/apt-mirrors.txt noble main\n')

    def test_a_failed_replacement_keeps_the_image_sources_and_leaves_no_staged_file(self):
        for name, body in (('etc/apt/sources.list.d/ubuntu.sources', NOBLE_SOURCES),
                           ('etc/apt/sources.list', 'deb mirror+file:/etc/apt/apt-mirrors.txt noble main\n')):
            for tool in ('cp', 'cat', 'mv'):
                with self.subTest(name=name, tool=tool):
                    res, written, image = self.select({name: body}, failing_tool=tool)
                    self.assertEqual(res.stderr, f'no {tool} here\n')
                    self.assertEqual(written, UBUNTU)
                    self.assertEqual(image[name], body)

    def test_a_failed_pair_comes_after_the_others_for_the_rest_of_the_job(self):
        failed = ['--pair-failed']
        res, written, _ = self.select(calls=[[], failed])
        self.assertEqual(written, DOTSRC)
        self.assertIn('::notice::install-riscv64-cross: a download from pair 1 failed', res.stdout)
        self.assertEqual(self.select(calls=[[], failed, []])[1], DOTSRC)
        self.assertEqual(self.select(calls=[[], failed, failed])[1], KERNEL)
        # Once every pair failed, the one that failed first is next.
        self.assertEqual(self.select(calls=[[], failed, failed, failed])[1], UBUNTU)

    def test_a_failed_pair_is_kept_when_no_other_serves_one_snapshot(self):
        _, written, _ = self.select(calls=[[], ['--pair-failed']], down='mirrors.dotsrc.org',
                                    stale='https://ftp.tu-chemnitz.de/')
        self.assertEqual(written, UBUNTU)

    def test_when_no_pair_answers_after_a_failure_the_next_pair_is_written(self):
        res, written, _ = self.select(calls=[[], ['--pair-failed']], down=['', ALL_HOSTS])
        self.assertEqual(written, DOTSRC)
        self.assertIn('using pair 2', res.stdout)

    def test_a_failure_without_an_earlier_choice_changes_nothing(self):
        self.assertEqual(self.select(calls=[['--pair-failed']])[1], UBUNTU)

    def test_unknown_arguments_are_refused(self):
        for args in (['--failed'], ['--pair-failed', 'extra']):
            with self.subTest(args=args):
                res = subprocess.run(['bash', str(SCRIPT), *args], capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 2)
                self.assertIn(f'::error::install-riscv64-cross: unknown arguments: {" ".join(args)}', res.stdout)


INSTALL = ROOT / 'actions/install-riscv64-cross/install.sh'

# apt-get that logs its operation, and exits with APT_EXIT the first STALLS times it runs STALL_OP.
# 124 is what timeout reports for a command that ran out of time.
FAKE_APT = """#!/bin/bash
op=update
for arg in "$@"; do case "$arg" in install) op=install ;; --download-only) op=download ;; esac; done
echo "$op" >> "$APT_LOG"
if [ "$op" = install ] || [ "$op" = download ]; then
  [[ " $* " == *" --allow-downgrades "* ]] || exit 3
else
  [[ " $* " == *" APT::Update::Error-Mode=any "* ]] || exit 3
fi
n=$(grep -c "^$op$" "$APT_LOG")
if [ "$op" = "$STALL_OP" ] && [ "$n" -le "$STALLS" ]; then exit "$APT_EXIT"; fi
"""

# Stands in for the scripts that sit beside install.sh: logs the call with its long options, and
# writes empty lists.
FAKE_HELPER = """#!/bin/bash
options=
for arg in "$@"; do [[ "$arg" == --* ]] && options+=$arg; done
echo "$(basename "$0" .sh)$options" >> "$APT_LOG"
touch "$CRAFT_APT_ROOT"/etc/apt/sources.list.d/{amd64-primary,amd64-security,riscv64}.list
"""

# Stands in for wait-for-cloud-init.sh: logs the call with its limit.
FAKE_WAIT = """#!/bin/bash
echo "cloud-init:${CRAFT_CLOUD_INIT_TIMEOUT:-}" >> "$APT_LOG"
"""


class InstallTests(unittest.TestCase):
    """install.sh with a fake apt-get and fake mirror and version scripts beside it."""

    def install(self, stall_op='', stalls=0, exit_code='124', limit_overrides=None, args=(), match_exit=0):
        env = {name: value for name, value in os.environ.items()
               if name not in ('APT_NETWORK_TIMEOUT', 'APT_NETWORK_LAST_TIMEOUT')}
        env.update(limit_overrides or {})
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            (tmp / 'root/etc/apt/sources.list.d').mkdir(parents=True)
            bin_dir = tmp / 'bin'
            bin_dir.mkdir()
            here = tmp / 'install-riscv64-cross'
            here.mkdir()
            (tmp / 'configure-apt-mirrors').mkdir()
            for path, body in ((bin_dir / 'apt-get', FAKE_APT),
                               (bin_dir / 'sudo', '#!/bin/bash\n: > "$SUDO_LOG"\nexec "$@"\n'),
                               (bin_dir / 'dpkg', '#!/bin/bash\necho "dpkg$1" >> "$APT_LOG"\n'),
                               (bin_dir / 'sleep', '#!/bin/bash\n'),
                               (bin_dir / 'timeout', '#!/bin/bash\necho "$2" >> "$LIMIT_LOG"\nshift 2\n"$@"\n'),
                               (tmp / 'configure-apt-mirrors/wait-for-cloud-init.sh', FAKE_WAIT),
                               (here / 'select-mirrors.sh', FAKE_HELPER),
                               (here / 'match-versions.sh', FAKE_HELPER + f'exit {match_exit}\n'),
                               (here / 'install.sh', INSTALL.read_text())):
                path.write_text(body, newline='\n')
                path.chmod(0o755)
            log = tmp / 'apt.log'
            limit_log = tmp / 'limit.log'
            sudo_log = tmp / 'sudo.log'
            log.touch()
            limit_log.touch()
            res = subprocess.run(
                [str(here / 'install.sh'), *args],
                env={**env, 'PATH': f"{bin_dir}{os.pathsep}{os.environ['PATH']}", 'APT_LOG': str(log),
                     'LIMIT_LOG': str(limit_log), 'CRAFT_APT_ROOT': str(tmp / 'root'), 'STALL_OP': stall_op,
                     'STALLS': str(stalls), 'APT_EXIT': exit_code, 'SUDO_LOG': str(sudo_log)},
                capture_output=True, text=True, timeout=60)
            self.sudo_called = sudo_log.exists()
            self.limits = limit_log.read_text().split()
            self.log = log.read_text().split()
            return res, [op.replace('--no-cloud-init-wait', '') for op in self.log if not op.startswith('cloud-init')]

    def test_cloud_init_is_waited_for_once_before_the_first_mirror_choice(self):
        for op in ('update', 'download'):
            with self.subTest(op=op):
                self.install(op, stalls=99, limit_overrides={'APT_NETWORK_TIMEOUT': '90'})
                self.assertEqual(self.log[:3], ['dpkg--add-architecture', 'cloud-init:90',
                                                'select-mirrors--no-cloud-init-wait'])
                self.assertEqual([entry for entry in self.log[2:] if entry.startswith('cloud-init')], [])
                self.assertEqual([entry for entry in self.log if entry.startswith('select-mirrors')][1:],
                                 ['select-mirrors--no-cloud-init-wait--pair-failed'] * 2)

    def test_unknown_arguments_are_rejected_before_sudo(self):
        res, ops = self.install(args=['--pair-failed', 'extra'])
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('::error::install-riscv64-cross: unknown arguments: --pair-failed extra', res.stdout)
        self.assertFalse(self.sudo_called)
        self.assertEqual(ops, [])

    def test_invalid_limits_are_rejected_before_sudo_or_apt(self):
        for name in ('APT_NETWORK_TIMEOUT', 'APT_NETWORK_LAST_TIMEOUT'):
            for value in ('', '0', '00', '01', '5m', '-1'):
                with self.subTest(name=name, value=value):
                    res, ops = self.install(limit_overrides={name: value})
                    self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                    self.assertIn(f'::error::install-riscv64-cross: {name} must be a positive decimal integer',
                                  res.stdout)
                    self.assertFalse(self.sudo_called)
                    self.assertEqual(ops, [])

    def test_the_versions_are_held_between_the_update_and_the_download(self):
        res, ops = self.install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops, ['dpkg--add-architecture', 'select-mirrors', 'update', 'match-versions', 'download',
                               'install'])
        self.assertEqual(self.limits, ['300', '300'])

    def test_a_failed_version_match_ends_the_step_before_downloading(self):
        res, ops = self.install(match_exit=1)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertEqual(ops, ['dpkg--add-architecture', 'select-mirrors', 'update', 'match-versions'])

    def test_a_failed_download_starts_again_with_another_pair(self):
        for exit_code in ('124', '137', '100'):
            with self.subTest(exit_code=exit_code):
                res, ops = self.install('download', stalls=1, exit_code=exit_code)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(ops[4:], ['download', 'select-mirrors--pair-failed', 'update', 'match-versions',
                                           'download', 'install'])

    def test_a_failed_update_starts_again_with_another_pair(self):
        res, ops = self.install('update', stalls=1)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(ops[1:4], ['select-mirrors', 'update', 'select-mirrors--pair-failed'])

    def test_an_update_that_keeps_failing_ends_the_step_before_matching_versions(self):
        res, ops = self.install('update', stalls=99)
        self.assertEqual(res.returncode, 1)
        self.assertIn('::error::install-riscv64-cross: updating the package indexes failed on attempt 3', res.stdout)
        self.assertEqual(ops, ['dpkg--add-architecture', 'select-mirrors', 'update',
                               'select-mirrors--pair-failed', 'update', 'select-mirrors--pair-failed', 'update'])

    def test_a_download_that_keeps_failing_ends_the_step_before_installing(self):
        res, ops = self.install('download', stalls=99)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(ops.count('download'), 3)
        self.assertNotIn('install', ops)
        self.assertEqual(self.limits, ['300', '300', '300', '300', '300', '600'])
        self.assertIn('::error::install-riscv64-cross: downloading the packages failed on attempt 3', res.stdout)

    def test_a_failed_final_install_ends_the_step(self):
        res, ops = self.install('install', stalls=1, exit_code='100')
        self.assertEqual(res.returncode, 100, res.stdout + res.stderr)
        self.assertEqual(ops, ['dpkg--add-architecture', 'select-mirrors', 'update', 'match-versions', 'download',
                               'install'])

    def test_the_action_runs_the_script(self):
        run = yaml.load(ACTION.read_text(), Loader=yaml.BaseLoader)['runs']['steps'][0]['run']
        self.assertEqual(run, '"$GITHUB_ACTION_PATH/install.sh"')
        self.assertTrue(os.access(INSTALL, os.X_OK))


MATCH = ROOT / 'actions/install-riscv64-cross/match-versions.sh'

# dpkg-query that lists INSTALLED ("<package> <architecture> <multi-arch>" lines) as the
# script's -f format does.
FAKE_DPKG_QUERY = """#!/bin/bash
cat "$INSTALLED"
"""

# apt-cache show that prints one record for every "<package> <architecture> <version>" line of
# RECORDS whose package and architecture an argument names, and fails as apt-cache does when an
# argument matches nothing.
FAKE_APT_CACHE = """#!/bin/bash
[ "$1" = show ] || exit 2
shift
status=0
for arg in "$@"; do
  found=0
  while read -r p a v; do
    if [ "$p:$a" = "$arg" ]; then
      printf 'Package: %s\\nArchitecture: %s\\nVersion: %s\\nMulti-Arch: same\\n\\n' "$p" "$a" "$v"
      found=1
    fi
  done < "$RECORDS"
  if [ "$found" = 0 ]; then
    echo "E: No packages found" >&2
    status=100
  fi
done
exit $status
"""

# dpkg on an amd64 runner; version comparisons go to the real dpkg.
FAKE_DPKG = """#!/bin/bash
if [ "$1" = --print-architecture ]; then
  echo amd64
  exit 0
fi
exec /usr/bin/dpkg "$@"
"""

OLD = '14.2.0-4ubuntu2~24.04.1'
NEW = '14.2.0-4ubuntu2~24.04.2'


@unittest.skipUnless(Path('/usr/bin/dpkg').exists(), 'needs dpkg to compare Debian versions')
class MatchVersionsTests(unittest.TestCase):
    def match(self, installed, records):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / 'root'
            root.mkdir()
            bin_dir = Path(tmpdir) / 'bin'
            bin_dir.mkdir()
            for name, body in (('dpkg-query', FAKE_DPKG_QUERY), ('apt-cache', FAKE_APT_CACHE),
                               ('dpkg', FAKE_DPKG)):
                (bin_dir / name).write_text(body, newline='\n')
                (bin_dir / name).chmod(0o755)
            (Path(tmpdir) / 'installed').write_text(''.join(f'{line}\n' for line in installed), newline='\n')
            (Path(tmpdir) / 'records').write_text(''.join(f'{line}\n' for line in records), newline='\n')
            res = subprocess.run(
                ['bash', str(MATCH)],
                env={**os.environ, 'PATH': f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                     'CRAFT_APT_ROOT': str(root), 'INSTALLED': str(Path(tmpdir) / 'installed'),
                     'RECORDS': str(Path(tmpdir) / 'records')},
                capture_output=True, text=True, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            pins = root / 'etc/apt/preferences.d/install-riscv64-cross'
            return res, pins.read_text() if pins.exists() else ''

    def test_an_upload_that_reached_amd64_alone_is_held_back(self):
        # 11 Dec 2026: gcc-14 ~24.04.2 in noble-security for amd64, its riscv64 build failed.
        res, pins = self.match(
            ['libgcc-s1 amd64 same', 'libc6 amd64 same'],
            [f'libgcc-s1 amd64 {OLD}', f'libgcc-s1 amd64 {NEW}', f'libgcc-s1 riscv64 {OLD}',
             'libc6 amd64 2.39-0ubuntu8.13', 'libc6 riscv64 2.39-0ubuntu8.13'])
        self.assertEqual(pins, f'Package: libgcc-s1:amd64\nPin: version {OLD}\nPin-Priority: 1001\n\n'
                               f'Package: libgcc-s1:riscv64\nPin: version {OLD}\nPin-Priority: 1001\n\n')
        self.assertIn(f'holding libgcc-s1 at {OLD} (amd64 has {NEW}, riscv64 has {OLD})', res.stdout)

    def test_an_installed_version_riscv64_lacks_is_moved_back(self):
        res, pins = self.match(['libstdc++6 amd64 same'],
                               [f'libstdc++6 amd64 {NEW}', f'libstdc++6 riscv64 {OLD}', f'libstdc++6 amd64 {OLD}'])
        self.assertIn(f'Package: libstdc++6:amd64\nPin: version {OLD}\n', pins)

    def test_a_riscv64_upload_ahead_of_amd64_is_held_back(self):
        _, pins = self.match(['libatomic1 amd64 same'],
                             [f'libatomic1 amd64 {OLD}', f'libatomic1 riscv64 {OLD}', f'libatomic1 riscv64 {NEW}'])
        self.assertIn(f'Package: libatomic1:riscv64\nPin: version {OLD}\n', pins)

    def test_matching_versions_and_other_packages_are_left_alone(self):
        res, pins = self.match(
            ['libc6 amd64 same', 'coreutils amd64 foreign', 'zlib1g i386 same', 'amd64-only amd64 same'],
            ['libc6 amd64 2.39-0ubuntu8.13', 'libc6 riscv64 2.39-0ubuntu8.13', 'libc6 amd64 2.39-0ubuntu8',
             'libc6 riscv64 2.39-0ubuntu8', f'coreutils amd64 {NEW}', f'coreutils riscv64 {OLD}',
             f'zlib1g i386 {NEW}', f'zlib1g riscv64 {OLD}', f'amd64-only amd64 {NEW}'])
        self.assertEqual(pins, '')
        self.assertNotIn('::', res.stdout)

    def test_apt_cache_failure_with_no_records_is_reported(self):
        res, pins = self.match(['libgcc-s1 amd64 same'], [])
        self.assertEqual(pins, '')
        self.assertEqual(res.stderr, '')
        self.assertEqual(len(res.stdout.splitlines()), 1)
        self.assertIn('::warning::install-riscv64-cross: apt-cache show returned no versions '
                      '(E: No packages found', res.stdout)

    def test_a_package_with_no_shared_version_is_reported(self):
        res, pins = self.match(['libfoo1 amd64 same'], [f'libfoo1 amd64 {NEW}', f'libfoo1 riscv64 {OLD}'])
        self.assertEqual(pins, '')
        self.assertIn('::warning::install-riscv64-cross: libfoo1 has no version that both amd64 and riscv64 have',
                      res.stdout)


if __name__ == '__main__':
    unittest.main()

"""Exercise release fallback packaging and explicit copyback with an isolated guest."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
DATA = yaml.load((ROOT / '.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
STEPS = DATA['jobs']['freebsd']['steps']
BUILD = next(step['run'] for step in STEPS if step.get('name') == 'Build and package')
COPY = next(step['run'] for step in STEPS if step.get('name') == 'Copy release archives from the VM')


@unittest.skipUnless(shutil.which('rsync'), 'rsync required')
class FreeBSDReleaseTests(unittest.TestCase):
    def run_release(self, fail_build=False, with_cli=False, arch='x86_64', package_arch=None, input_version='',
                    with_cross_env=None):
        """Return (exit code, complete archive copied to the host, stale partial file left, cargo log, output).

        arch='aarch64' writes the cross environment the toolchain step leaves behind,
        unless with_cross_env is False.
        package_arch makes a packaging/freebsd/package.sh that names its archive after it.
        """
        if with_cross_env is None:
            with_cross_env = arch == 'aarch64'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guest, host, tools = (root / name for name in ('guest', 'host', 'tools'))
            for path in (guest, host, tools):
                path.mkdir()
            target = guest / 'craft-target'
            (target / 'release').mkdir(parents=True)
            (target / 'release/partial').write_text('failed restore')
            if with_cross_env:
                (guest / 'craft-cross').mkdir()
                (guest / 'craft-cross/env').write_text('export CARGO_BUILD_TARGET=aarch64-unknown-freebsd\n')
            if package_arch:
                (guest / 'packaging/freebsd').mkdir(parents=True)
                (guest / 'packaging/freebsd/package.sh').write_text(
                    f'mkdir -p dist/release && echo archive > dist/release/fixture-$VERSION-freebsd-{package_arch}.tar.gz\n')
            log = root / 'cargo.log'
            cargo = tools / 'cargo'
            cargo.write_text('''#!/bin/sh
set -eu
echo "$1|${CARGO_BUILD_TARGET:-}" >> "$CARGO_LOG"
if [ "$1" = metadata ]; then
  if [ "$WITH_CLI" = true ]; then echo '{"packages":[{"name":"fixture-cli"}]}'; else echo '{"packages":[]}'; fi
  exit 0
fi
if [ "$1" = xtask ]; then exit 0; fi
[ "$FAIL_BUILD" = false ] || exit 31
out="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release"
mkdir -p "$out"
echo binary > "$out/fixture"
if [ "$WITH_CLI" = true ]; then echo cli > "$out/fixture-cli"; fi
''')
            cargo.chmod(0o755)
            git = tools / 'git'
            git.write_text('#!/bin/sh\nexit 0\n')
            git.chmod(0o755)
            rsync = tools / 'rsync'
            rsync.write_text(f'#!{sys.executable}\n' + '''import os, subprocess, sys
args = []
items = iter(sys.argv[1:])
for arg in items:
    if arg == '-e': next(items)
    elif arg.startswith('--rsync-path='): continue
    else: args.append(arg.removeprefix('freebsd:'))
sys.exit(subprocess.run([os.environ['REAL_RSYNC'], *args]).returncode)
''')
            rsync.chmod(0o755)
            env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'],
                       CARGO_TARGET_DIR=str(target), GITHUB_WORKSPACE=str(guest),
                       REAL_RSYNC=shutil.which('rsync'), VERSION='1.0.0', INPUT_VERSION=input_version,
                       FAIL_BUILD=str(fail_build).lower(), WITH_CLI=str(with_cli).lower(), APP_NAME='fixture',
                       ARCH=arch, CARGO_LOG=str(log), HOST_BUILD='false')
            env.pop('CARGO_BUILD_TARGET', None)
            script = BUILD.replace('${{ inputs.app-name }}', 'fixture').replace('${{ matrix.arch }}', arch)
            script = script.replace('${{ steps.cargo-cache.outcome }}', 'failure')
            script = script.replace('/var/tmp/', str(guest) + '/')
            script = script.replace('. "$HOME/.cargo/env"', ': # isolated toolchain')
            result = subprocess.run(['sh', '-c', script], cwd=guest, env=env, capture_output=True, text=True)
            cargo_log = log.read_text().splitlines() if log.exists() else []
            if result.returncode:
                return result.returncode, False, (target / 'release/partial').exists(), cargo_log, result.stderr
            copied = subprocess.run(['bash', '-eu', '-c', COPY], cwd=host, env=env, capture_output=True, text=True)
            archive = host / f'dist/release/fixture-1.0.0-freebsd-{arch}.tar.gz'
            complete = archive.is_file()
            if complete and not package_arch:
                # The built-in packager's archive must hold the binaries it was asked for.
                with tarfile.open(archive) as packaged:
                    names = packaged.getnames()
                prefix = f'fixture-1.0.0-freebsd-{arch}/'
                complete = prefix + 'fixture' in names
                if with_cli:
                    complete = complete and prefix + 'fixture-cli' in names
            return copied.returncode, complete, (target / 'release/partial').exists(), cargo_log, result.stderr

    def test_failed_restore_rebuilds_and_copies_real_archive(self):
        self.assertEqual(self.run_release()[:3], (0, True, False))

    def test_optional_cli_is_packaged_from_cached_target(self):
        self.assertEqual(self.run_release(with_cli=True)[:3], (0, True, False))

    def test_aarch64_fallback_packages_the_cross_built_cli(self):
        self.assertEqual(self.run_release(with_cli=True, arch='aarch64')[:3], (0, True, False))

    def test_failed_build_never_delivers_archive(self):
        self.assertEqual(self.run_release(fail_build=True)[:3], (31, False, False))

    def test_aarch64_fallback_packages_the_cross_target(self):
        code, copied, _, log, output = self.run_release(arch='aarch64', input_version='1.0.0')
        self.assertEqual((code, copied), (0, True), output)
        # xtask runs on the guest; only the app is built for aarch64.
        self.assertEqual(log[0], 'xtask|', log)
        self.assertEqual(log[-1], 'build|aarch64-unknown-freebsd', log)

    def test_aarch64_fails_closed_without_the_cross_env(self):
        code, copied, _, log, output = self.run_release(arch='aarch64', with_cross_env=False)
        self.assertNotEqual(code, 0, output)
        self.assertIn('expected aarch64-unknown-freebsd', output)
        self.assertFalse(copied)
        self.assertEqual(log, [])

    def test_package_script_archive_must_match_the_matrix_arch(self):
        for arch, package_arch, code in (('x86_64', 'x86_64', 0), ('aarch64', 'aarch64', 0),
                                         ('aarch64', 'x86_64', 1), ('x86_64', 'aarch64', 1)):
            with self.subTest(arch=arch, package_arch=package_arch):
                result = self.run_release(arch=arch, package_arch=package_arch)
                self.assertEqual(result[0], code, result)
                if code:
                    self.assertIn('must honor CARGO_BUILD_TARGET', result[4])


class FreeBSDHostBuildTests(unittest.TestCase):
    """The steps that take the programs compiled on Linux into the guest and package them there."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.tools = self.root / 'tools'
        self.tools.mkdir()
        self.tool('git', 'exit 0')
        self.tool('ssh', 'shift; exec sh -c "$1"')  # ssh freebsd COMMAND
        self.tool('cargo', 'echo "$*" >> "$CARGO_LOG"')
        self.log = self.root / 'cargo.log'

    def tool(self, name, script):
        path = self.tools / name
        path.write_text(f'#!/bin/sh\n{script}\n')
        path.chmod(0o755)

    def run_step(self, name, shell, arch='x86_64', job='freebsd', **variables):
        script = next(step['run'] for step in DATA['jobs'][job]['steps'] if step.get('name') == name)
        script = script.replace('${{ steps.cargo-cache.outcome }}', 'skipped').replace('/var/tmp/', f'{self.root}/')
        env = dict(os.environ, HOME=str(self.root), PATH=f"{self.tools}{os.pathsep}{os.environ['PATH']}",
                   APP_NAME='fixture', ARCH=arch, VERSION='1.0.0', INPUT_VERSION='', HOST_BUILD='true',
                   CARGO_TARGET_DIR=str(self.root / 'craft-target'), CARGO_LOG=str(self.log))
        env.pop('CARGO_BUILD_TARGET', None)
        env.pop('CARGO_PROFILE_RELEASE_CODEGEN_UNITS', None)
        env.update(variables)
        return subprocess.run([shell, '-e', '-c', script], cwd=self.root, env=env, capture_output=True, text=True)

    def test_the_guest_packages_the_programs_compiled_on_linux(self):
        script = self.root / 'packaging/freebsd/package.sh'
        script.parent.mkdir(parents=True)
        self.assertIn('HOST_BUILD', VM['with']['envs'].split())  # The guest sees only forwarded variables.
        script.write_text('''set -eu
[ "$*" = --skip-build ] || cargo build
bin="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release"
[ -x "$bin/fixture" ] && [ -x "$bin/fixture-cli" ]
mkdir -p dist/release
tar -C "$bin" -czf "dist/release/fixture-$VERSION-freebsd-$ARCH.tar.gz" fixture fixture-cli
''')
        (self.root / 'craft-cross').mkdir()
        for arch in ('x86_64', 'aarch64'):
            with self.subTest(arch=arch):
                if arch == 'aarch64':
                    (self.root / 'craft-cross/env').write_text('export CARGO_BUILD_TARGET=aarch64-unknown-freebsd\n')
                programs = self.root / 'craft-freebsd-binaries'
                programs.mkdir()
                for name in ('fixture', 'fixture-cli'):
                    (programs / name).write_text(f'{name} for {arch}')
                copied = self.run_step('Copy the programs compiled on Linux to the guest', 'bash', arch)
                self.assertEqual(copied.returncode, 0, copied.stderr)
                packaged = self.run_step('Build and package', 'sh', arch)
                self.assertEqual(packaged.returncode, 0, packaged.stderr)
                with tarfile.open(self.root / f'dist/release/fixture-1.0.0-freebsd-{arch}.tar.gz') as archive:
                    self.assertEqual(archive.extractfile('fixture').read().decode(), f'fixture for {arch}')
                self.assertFalse(self.log.exists(), 'the guest compiled the programs again')
                shutil.rmtree(self.root / 'dist')
        # A script that accepts --skip-build and builds all the same.
        script.write_text('echo rebuilt > "$CARGO_TARGET_DIR/$CARGO_BUILD_TARGET/release/fixture"\n' + script.read_text())
        rebuilt = self.run_step('Build and package', 'sh', 'aarch64')
        self.assertNotEqual(rebuilt.returncode, 0)
        self.assertIn('changed the programs', rebuilt.stderr)

    def test_a_failed_copy_to_the_guest_fails_the_step(self):
        (self.root / 'craft-freebsd-binaries').mkdir()
        (self.root / 'craft-freebsd-binaries/fixture').touch()
        self.tool('ssh', 'cat >/dev/null; exit 255')
        result = self.run_step('Copy the programs compiled on Linux to the guest', 'bash')
        self.assertNotEqual(result.returncode, 0)

    def test_a_program_that_does_not_start_on_freebsd_stops_the_release(self):
        release = self.root / 'craft-target/release'
        release.mkdir(parents=True)
        (release / 'fixture').touch()
        cli = release / 'fixture-cli'
        found = 'echo "libc.so.7 => /lib/libc.so.7 (0x1)"'
        missing = 'case "$1" in *-cli) ;; *) echo "libgtk-3.so.0 => not found (0)" ;; esac'
        for name, ldd, status, expected in (('starts', found, 0, True), ('missing library', missing, 0, False),
                                            ('ldd fails', 'exit 1', 0, False), ('CLI fails', found, 3, False)):
            with self.subTest(name):
                self.tool('ldd', ldd)
                cli.write_text(f'#!/bin/sh\nexit {status}\n')
                cli.chmod(0o755)
                result = self.run_step('Start the programs compiled on Linux', 'sh')
                self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)

    def test_an_app_that_cannot_package_prebuilt_programs_fails_before_the_compile(self):
        script = self.root / 'packaging/freebsd/package.sh'
        script.parent.mkdir(parents=True)
        for arch, text, expected in (('x86_64', None, False), ('x86_64', 'cargo build', False),
                                     ('riscv64', '--skip-build) SKIP=1', False), ('aarch64', '--skip-build) SKIP=1', True)):
            with self.subTest(arch=arch, text=text):
                if text is not None:
                    script.write_text(text + '\n')
                result = self.run_step('Check the FreeBSD host build inputs', 'bash', arch, job='freebsd-build')
                self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)

    def test_the_linux_build_uses_the_guests_codegen_units(self):
        self.tool('cargo', 'echo "$CARGO_PROFILE_RELEASE_CODEGEN_UNITS" > "$CARGO_LOG"')
        release = self.root / 'target/x86_64-unknown-freebsd/release'
        release.mkdir(parents=True)
        (release / 'fixture').touch()
        name = 'CARGO_PROFILE_RELEASE_CODEGEN_UNITS'
        # The upload would accept one program without the other.
        self.assertNotEqual(self.run_step('Build the FreeBSD programs', 'bash', job='freebsd-build',
                                          CARGO_BUILD_TARGET='x86_64-unknown-freebsd').returncode, 0)
        (release / 'fixture-cli').touch()
        for given, expected in (({}, '16'), ({name: '4'}, '4')):
            with self.subTest(given=given):
                result = self.run_step('Build the FreeBSD programs', 'bash', job='freebsd-build',
                                       CARGO_BUILD_TARGET='x86_64-unknown-freebsd', **given)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.log.read_text().strip(), expected)

    def test_the_version_override_runs_on_the_linux_machine(self):
        self.tool('cargo', 'echo "${CARGO_BUILD_TARGET:-host} $*" >> "$CARGO_LOG"; [ "$1" = run ]')
        result = self.run_step('Apply version override', 'bash', job='freebsd-build',
                               CARGO_BUILD_TARGET='x86_64-unknown-freebsd')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(),
                         ['host xtask version set 1.0.0', 'host run --locked -q -p xtask -- version set 1.0.0'])


VM = next(step for step in STEPS if str(step.get('uses', '')).startswith('step-security/freebsd-vm@'))
CI = yaml.load((ROOT / '.github/workflows/freebsd.yml').read_text(), Loader=yaml.BaseLoader)
CI_VM = next(step for step in CI['jobs']['freebsd']['steps'] if str(step.get('uses', '')).startswith('step-security/freebsd-vm@'))


def arc_block(prepare):
    """The guest memory guard: from the ARC comment through its closing fi."""
    start = prepare.index('if [ "$(uname -s)" = FreeBSD ]; then')
    return prepare[start:prepare.index('\nfi\n', start)+4]


class FreeBSDReleaseMemoryTests(unittest.TestCase):
    def test_release_guest_caps_the_zfs_arc_like_ci_before_any_build(self):
        prepare = VM['with']['prepare']
        self.assertIn('sysctl vfs.zfs.arc_max=1073741824', prepare)
        self.assertIn('sysctl vm.pageout_oom_seq=120', arc_block(prepare))
        self.assertEqual(arc_block(prepare), arc_block(CI_VM['with']['prepare']))
        self.assertLess(prepare.index('vfs.zfs.arc_max'), prepare.index('pkg install'))
        self.assertLess(prepare.index('vm.pageout_oom_seq'), prepare.index('pkg install'))

    def test_only_freebsd_codegen_units_override_reaches_the_guest(self):
        # The one release-profile change: codegen units for the FreeBSD guest's lower link memory,
        # 16 unless the codegen-units input is set (test_release_inputs runs the guest step).
        env = DATA['jobs']['freebsd']['env']
        overrides = [key for key in env if key.startswith('CARGO_PROFILE_')]
        self.assertEqual(overrides, ['CARGO_PROFILE_RELEASE_CODEGEN_UNITS'])
        self.assertIn('CARGO_PROFILE_RELEASE_CODEGEN_UNITS', VM['with']['envs'].split())
        self.assertEqual([name for name in VM['with']['envs'].split() if name.startswith('CARGO_PROFILE_')],
                         ['CARGO_PROFILE_RELEASE_CODEGEN_UNITS'])
        # No other job sets a profile override, and the FreeBSD job has no LTO override.
        for name, job in DATA['jobs'].items():
            keys = [key for key in (job.get('env') or {}) if key.startswith('CARGO_PROFILE_')]
            self.assertEqual(keys, ['CARGO_PROFILE_RELEASE_CODEGEN_UNITS'] if name == 'freebsd' else [], name)
            for step in job.get('steps', []):
                self.assertFalse([key for key in (step.get('env') or {}) if key.startswith('CARGO_PROFILE_')], name)
        self.assertNotIn('LTO', ' '.join(env))

    def test_vm_size_build_jobs_and_release_profile_are_unchanged(self):
        self.assertEqual((VM['with']['cpu'], VM['with']['mem']), ('4', '20480'))
        self.assertEqual(DATA['jobs']['freebsd']['env']['CARGO_BUILD_JOBS'], '4')
        for text in (VM['with']['prepare'], BUILD):
            text = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
            for forbidden in ('mdconfig', 'swapon', 'CARGO_PROFILE_RELEASE', 'codegen-units', 'lto', 'thinlto'):
                self.assertNotIn(forbidden, text)  # No ZFS-backed swap file; LTO settings stay the app's.

    def test_host_swap_backs_the_guest_memory_in_both_workflows(self):
        # The 20 GB guest is larger than the runner's RAM: a host swap file on ext4 must be
        # enabled before the VM starts, in the release job and in the shared CI job.
        for steps, vm in ((STEPS, VM), (CI['jobs']['freebsd']['steps'], CI_VM)):
            self.assertEqual(vm['with']['mem'], '20480')
            names = [step.get('name') for step in steps]
            swap = names.index('Add host swap for the VM')
            self.assertLess(swap, steps.index(vm))
            # Unused toolchains are reclaimed before the swap file takes 16 GB of the root filesystem.
            self.assertLess(names.index('Reclaim unused hosted toolchains'), swap)
            # The whole script, in order: the file is formatted and enabled, and nothing else runs.
            lines = [line.strip() for line in steps[swap]['run'].splitlines() if line.strip()]
            self.assertEqual(lines, [
                'set -euo pipefail',
                'sudo fallocate -l 16G /craft-vm-swap',
                'sudo chmod 600 /craft-vm-swap',
                'sudo mkswap /craft-vm-swap >/dev/null',
                'sudo swapon /craft-vm-swap',
                'swapon --show',
                'free -b',
            ])

if __name__ == '__main__':
    unittest.main()

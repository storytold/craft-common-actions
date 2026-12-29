#!/usr/bin/env python3
"""Isolated nightly signing boundaries; never execute downloaded application code.

Windows Authenticode changes the executable and ZIP. Receipts bind the original
build hash, immutable identity, defining tooling and final signed package hash.
Linux uses the existing release OpenPGP detached .asc route. Mac signs and notarizes the app bundle using the reviewed app entitlements.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import zipfile
import nightly_app as apps
import nightly_artifacts as a
import nightly_feed as n
import nightly_unix as u

RECEIPT = 'nightly-signing.json'
PLATFORMS = {'windows-x86_64': 'authenticode', 'macos-aarch64': 'developer-id-notarized', 'macos-x86_64': 'developer-id-notarized',
             'linux-x86_64': 'openpgp-detached'}
WINDOWS_SECRETS = ('WINDOWS_CERTIFICATE', 'WINDOWS_CERTIFICATE_PASSWORD')
AZURE_SECRETS = ('AZURE_TENANT_ID', 'AZURE_CLIENT_ID', 'AZURE_CLIENT_SECRET',
                 'AZURE_SIGNING_ENDPOINT', 'AZURE_SIGNING_ACCOUNT', 'AZURE_CERT_PROFILE')
# Longest exact Windows publisher subject the native signer accepts; release
# policy validation uses the same bound so a bad subject refuses before artifact work.
WINDOWS_PUBLISHER_SUBJECT_MAX = 1024
APPLE_SECRETS = ('APPLE_CERTIFICATE', 'APPLE_CERTIFICATE_PASSWORD', 'KEYCHAIN_PASSWORD',
                 'APPLE_ID', 'APPLE_PASSWORD', 'APPLE_TEAM_ID')
# Never handed to verification tools; signing calls alone receive their own credentials.
SECRET_NAMES = frozenset(WINDOWS_SECRETS + AZURE_SECRETS + APPLE_SECRETS +
                         ('LINUX_SIGNING_KEY', 'GH_TOKEN', 'GITHUB_TOKEN', 'ACTIONS_RUNTIME_TOKEN',
                          'ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'ACTIONS_ID_TOKEN_REQUEST_URL'))
FIELDS = {'schema', 'platform', 'method', 'identity_sha256', 'unsigned_sha256', 'final_sha256',
          'source_commit', 'tooling_revision', 'run_id', 'run_attempt', 'asset', 'signer', 'verified', 'support'}


def command(argv, *, stdin=None, env=None, timeout=3900):
    # Only fixed trusted system tools/app source scripts, never payload executables.
    tools = {'pwsh', '/bin/bash', '/usr/bin/ditto', '/usr/bin/lipo', '/usr/bin/codesign',
             '/usr/bin/xcrun', '/usr/sbin/spctl', '/usr/bin/gpg', '/usr/bin/gpgv', '/usr/bin/gpgconf'}
    arguments = [str(value.absolute()) if isinstance(value, Path) else str(value) for value in argv]
    n.require(arguments and arguments[0] in tools, 'unreviewed signing executable')
    n.require(all(not any(char in value for char in '\0\r\n') for value in arguments),
              'signing arguments contain control characters')
    if arguments[:2] == ['/bin/bash', str(MAC_SIGN_SCRIPT)]:
        with subprocess.Popen(arguments, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # The entire group exited as the timeout fired.
                raise
            result = subprocess.CompletedProcess(arguments, process.returncode, stdout, stderr)
            result.check_returncode()
    else:
        result = subprocess.run(arguments, input=stdin, env=env, check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    n.require(len(result.stdout) <= n.MAX_JSON_BYTES and len(result.stderr) <= n.MAX_JSON_BYTES,
              'signing tool output exceeds bound')
    return result.stdout.decode('utf-8-sig').strip()


# Stapler and Gatekeeper look the notarization ticket up in Apple's CloudKit service, which can lag or
# drop the connection for minutes right after notarization. A failed lookup is retried within a shared
# deadline; a verdict that is read is never retried, so every content check below stays strict.
LOOKUP_ATTEMPTS = 6
LOOKUP_WAIT = 30  # seconds before the 2nd attempt; each later wait is one step longer (30+60+...+150 s)
LOOKUP_TIMEOUT = 120  # seconds per stapler or spctl attempt
LOOKUP_BUDGET = 900  # shared seconds across stapler and spctl so both fit inside the 20-minute verify jobs


def _lookup_timeout(deadline, last_error):
    if deadline is None:
        return LOOKUP_TIMEOUT
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise last_error if last_error is not None else subprocess.TimeoutExpired(['apple_lookup'], 0)
    return min(LOOKUP_TIMEOUT, remaining)


def apple_lookup(run, *, deadline=None):
    """run(timeout) with retries on a failed or timed-out process, bounded by a shared deadline."""
    last_error = None
    for attempt in range(1, LOOKUP_ATTEMPTS + 1):
        try:
            return run(_lookup_timeout(deadline, last_error))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            last_error = error
            wait = LOOKUP_WAIT * attempt
            if attempt == LOOKUP_ATTEMPTS or (deadline is not None and deadline - time.monotonic() - wait < 1):
                raise
            print(f'Apple ticket lookup failed (attempt {attempt}/{LOOKUP_ATTEMPTS}: {type(error).__name__}); '
                  f'retrying in {wait} s', flush=True)
            time.sleep(wait)


def _spctl_assess(app, env, timeout):
    # spctl reports its verdict on stderr and exits 3 on a completed policy denial (never retried);
    # other nonzero exits or timeouts are lookup failures.
    result = subprocess.run(['/usr/sbin/spctl', '--assess', '--type', 'execute', '-vv', str(app)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, env=env)
    if result.returncode not in (0, 3):
        result.check_returncode()
    return result


def verification_env(environment=None):
    """Explicit subprocess env for verification: the caller's environment minus every signing secret/token.

    Passing env= always (never None) stops tools inheriting a signer process's ambient credentials.
    """
    source = os.environ if environment is None else environment
    return {key: value for key, value in source.items() if isinstance(value, str) and key not in SECRET_NAMES and
            not re.search(r'(TOKEN|SECRET|PASSWORD|PRIVATE_KEY|CERTIFICATE)', key.upper())}


def sha(path):
    path = Path(path)
    return n.digest_file(path.parent, path.name)[1]


def pending_metadata(path):
    """PhotoCraft's old pending file when given (validated against the registry row), else None."""
    return n.bounded_json(path) if path else None


def windows_names():
    app = apps.current()
    return app.binary('windows-x86_64'), app.product_name


def context(environment):
    n.require(environment.get('GITHUB_REPOSITORY') == apps.current(environment).repository and
              environment.get('GITHUB_REF') == 'refs/heads/main' and
              environment.get('GITHUB_EVENT_NAME') in ('schedule', 'workflow_dispatch'),
              'signing requires literal Photo/main schedule or dispatch context')
    for key, pattern in (('GITHUB_SHA', n.HEX40), ('TOOLING_REVISION', n.HEX40),
                         ('GITHUB_RUN_ID', re.compile('[1-9][0-9]{0,19}')),
                         ('GITHUB_RUN_ATTEMPT', re.compile('[1-9][0-9]{0,19}'))):
        value = environment.get(key, '')
        n.require(isinstance(value, str) and pattern.fullmatch(value) and value != '0'*40,
                  'missing immutable signing context: '+key)


def require_config(platform, environment):
    n.require(platform in PLATFORMS, 'unsupported signing platform')
    if platform == 'windows-x86_64':
        # Match sign.ps1 precedence: any PFX selects that route, so reject partial
        # PFX even if Azure is complete rather than silently changing backends.
        if environment.get('WINDOWS_CERTIFICATE'):
            n.require(all(environment.get(key) for key in WINDOWS_SECRETS), 'complete Windows PFX pair required')
        else:
            n.require(all(environment.get(key) for key in AZURE_SECRETS), 'complete Windows PFX pair or six Azure values required')
        publisher = environment.get('NIGHTLY_WINDOWS_PUBLISHER_SUBJECT', '')
        n.require(isinstance(publisher, str) and 0 < len(publisher) <= WINDOWS_PUBLISHER_SUBJECT_MAX and
                  not any(c in publisher for c in '\r\n\0'), 'configured exact Windows publisher subject required')
    elif platform in ('macos-aarch64', 'macos-x86_64'):
        n.require(all(environment.get(key) for key in APPLE_SECRETS), 'all six Apple signing/notarization secrets required')
        team = environment.get('NIGHTLY_APPLE_TEAM_ID', '')
        n.require(re.fullmatch('[A-Z0-9]{10}', team) and team == environment.get('APPLE_TEAM_ID'),
                  'reviewed Apple team must match configured signing team')
    else:
        n.require(environment.get('LINUX_SIGNING_KEY'), 'LINUX_SIGNING_KEY required; no unsigned fallback')
        n.require(re.fullmatch(r'(?:[A-F0-9]{40}|[A-F0-9]{64})', environment.get('NIGHTLY_LINUX_SIGNING_FINGERPRINT', '')),
                  'independently reviewed full Linux primary fingerprint required')
    return True


def adapter(platform, source):
    source = n.owned_path(source)
    required = {'windows-x86_64': ('packaging/windows/sign.ps1',),
                'macos-aarch64': ('packaging/macos/entitlements.plist',),
                'linux-x86_64': ('.github/nightly-linux-signing-key.asc',)}['macos-aarch64' if platform == 'macos-x86_64' else platform]
    for name in required:
        path = n.owned_path(source/name)
        n.require(path.is_file() and not path.is_symlink() and source in path.resolve().parents,
                  'missing actual reviewed signing adapter/configuration: '+name)
    return True


def producer_adapter(platform, source):
    """Check the app packaging script in the secret-free macOS producer checkout."""
    n.require(platform in ('macos-aarch64', 'macos-x86_64'), 'unsupported macOS producer adapter')
    source = n.owned_path(source)
    script = n.owned_path(source / 'packaging/macos/nightly.sh')
    n.require(script.is_file() and source in script.resolve().parents,
              'missing macOS producer packaging/macos/nightly.sh')
    return True


def windows_unpack(archive, output):
    """Validate the app and optional console CLI before signing the flat ZIP."""
    exe = windows_names()[0]
    cli = apps.current_name() + "-cli.exe"
    archive, output = n.owned_path(archive), n.owned_path(output)
    n.require(not output.exists() and not output.is_symlink(), 'unpack output must be new')
    stream, info = n.regular_file(archive.parent, archive.name)
    with stream:
        u.zip_metadata_bound(stream, info.st_size)
        with zipfile.ZipFile(stream) as container:
            entries = container.infolist()
            n.require(0 < len(entries) <= 128, 'Windows ZIP inventory exceeds bound')
            names = set(); total = 0
            for member in entries:
                name = member.filename
                mode = member.external_attr >> 16
                n.require(not member.is_dir() and not member.flag_bits & 1 and
                          stat.S_IFMT(mode) in (0, stat.S_IFREG), 'non-regular/encrypted Windows ZIP member')
                n.require(re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,127}', name) and
                          name.casefold() not in names, 'unsafe/duplicate Windows ZIP member')
                n.require(name in {exe, cli, 'README.md', 'LICENSE', 'LICENSE-MIT', 'LICENSE-APACHE',
                                  'NOTICE', 'ATTRIBUTION.md', 'ASSETS.md', 'COPYRIGHT'} or re.fullmatch('OFL-[A-Za-z0-9._-]+[.]txt', name),
                          'unexpected Windows ZIP payload')
                names.add(name.casefold()); total += member.file_size
                n.require(0 < member.file_size <= n.MAX_ASSET_BYTES and total <= n.MAX_TOTAL_BYTES,
                          'Windows ZIP expanded bytes exceed bound')
            n.require(exe in {entry.filename for entry in entries}, 'missing exact nightly GUI')
            output.mkdir(parents=True, exist_ok=False)
            for member in entries:
                with container.open(member) as src, (output/member.filename).open('xb') as dst:
                    count = 0
                    while block := src.read(1024*1024):
                        count += len(block)
                        n.require(count <= member.file_size, 'Windows ZIP member exceeds size')
                        dst.write(block)
                    n.require(count == member.file_size, 'truncated Windows ZIP member')
    verify_windows_binary(output/exe, 2)
    if (output/cli).is_file():
        verify_windows_binary(output/cli, 3)
    return output


def verify_windows_binary(pe, subsystem):
    with pe.open('rb') as stream:
        header = stream.read(64)
        n.require(len(header) == 64 and header[:2] == b'MZ', 'not a PE executable')
        offset = int.from_bytes(header[60:64], 'little')
        n.require(64 <= offset <= pe.stat().st_size-94, 'invalid PE header offset')
        stream.seek(offset); header = stream.read(94)
        n.require(header[:4] == b'PE\0\0' and header[4:6] == b'\x64\x86' and
                  int.from_bytes(header[92:94], 'little') == subsystem,
                  f'{pe.name} must be an x86_64 PE with subsystem {subsystem}')


def windows_verify(root, environment, version):
    publisher = environment.get('NIGHTLY_WINDOWS_PUBLISHER_SUBJECT', '')
    n.require(publisher and not any(c in publisher for c in '\r\n\0'), 'configured exact Windows publisher subject required')
    script = Path(__file__).with_name('nightly_signing_windows.ps1').resolve()
    exe, product = windows_names()
    return command(['pwsh', '-NoProfile', '-File', script, '-Mode', 'verify', '-Root', n.owned_path(root),
                    '-ExpectedPublisher', publisher, '-ExpectedVersion', version,
                    '-ExeName', exe, '-CliName', apps.current_name() + '-cli.exe', '-ProductName', product], env=verification_env(environment))


def repack_windows(root, archive):
    root, archive = n.owned_path(root), n.owned_path(archive)
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as container:
        for path in sorted(Path(root).iterdir()):
            n.require(path.is_file() and not path.is_symlink(), 'nonregular signed payload')
            container.write(path, path.name)


def hardened_runtime(details):
    """Read the codesign flags field in linear time, without overlapping regex scans."""
    for line in details.splitlines():
        if not line.startswith('CodeDirectory '):
            continue
        for field in line.split()[1:]:
            if not field.startswith('flags=0x'):
                continue
            value, separator, names = field[8:].partition('(')
            if not separator or not names.endswith(')') or not re.fullmatch('[0-9a-f]+', value):
                return False
            return bool(int(value, 16) & 0x10000) and 'runtime' in names[:-1].split(',')
    return False


MAC_SIGN_TIMEOUT = 5400
MAC_SIGN_SCRIPT = Path(__file__).with_name('nightly_signing_macos.sh').resolve()


def sign_mac(platform, source, archive, output, environment):
    name = apps.current_name(environment)
    app = apps.App(name, apps.macos_registry(apps.load_registry(), name, [platform]))
    with tempfile.TemporaryDirectory(dir=n.owned_path(environment['RUNNER_TEMP']), prefix='nightly-macos.') as temporary:
        try:
            command(['/bin/bash', MAC_SIGN_SCRIPT, app.binary(platform), name + '-cli',
                     Path(source).resolve()/'packaging/macos/entitlements.plist', '--input', Path(archive).resolve(),
                     '--output', Path(output).resolve(), temporary], env=environment, timeout=MAC_SIGN_TIMEOUT)
        finally:
            for keychain in Path(temporary).glob('craft-signing.*/signing.keychain-db'):
                subprocess.run(['/usr/bin/security', 'delete-keychain', str(keychain)], check=True,
                               env=verification_env(environment), timeout=30, capture_output=True)


def verify_mac_signature(signed_path, identifier, team, clean):
    # codesign -d writes details to stderr, merged explicitly in this one tool.
    details = subprocess.run(['/usr/bin/codesign', '-d', '--verbose=4', str(signed_path)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True, timeout=60, env=clean).stdout.decode()
    n.require(len(details) <= n.MAX_JSON_BYTES and
              (identifier is None or '\nIdentifier='+identifier+'\n' in '\n'+details+'\n') and
              '\nAuthority=Developer ID Application:' in '\n'+details and
              '\nTeamIdentifier='+team+'\n' in '\n'+details and
              re.search(r'^Timestamp=.+$', details, re.M) and
              hardened_runtime(details),
              'Mac requires nightly identifier, Developer ID, exact team, secure timestamp and hardened runtime')


def mac_verify(archive, version, pending, environment, output, platform='macos-aarch64'):
    # Inventory is not signature proof; system tools below verify separately.
    u.verify_archive(pending, platform, archive, version, app=apps.current_name(environment))
    team = environment.get('NIGHTLY_APPLE_TEAM_ID', '')
    n.require(re.fullmatch('[A-Z0-9]{10}', team), 'configured reviewed Apple team required')
    # inventory has already forbidden links, traversal, extra roots and special files.
    output = n.owned_path(output)
    n.require(not output.exists(), 'Mac verification directory must be new')
    clean = verification_env(environment)  # Keeps PATH/HOME/TMPDIR/LANG/DEVELOPER_DIR, never signing secrets.
    # Unpack like the Launcher: no resource forks or extended attributes restored.
    command(['/usr/bin/ditto', '-x', '-k', '--norsrc', '--noextattr', archive, output], env=clean)
    name = apps.current_name(environment)
    names = apps.App(name, apps.macos_registry(apps.load_registry(), name, [platform]))
    app = Path(output)/names.bundle
    executable = Path(output)/names.binary(platform)
    cpu = {'macos-aarch64': 'arm64', 'macos-x86_64': 'x86_64'}[platform]
    n.require(command(['/usr/bin/lipo', '-archs', executable], env=clean) == cpu, f'Mac GUI must be thin {cpu}')
    command(['/usr/bin/codesign', '--verify', '--strict', '--deep', app], env=clean)
    verify_mac_signature(app, names.identity, team, clean)
    cli = executable.with_name(name + '-cli')
    if cli.is_file():
        command(['/usr/bin/codesign', '--verify', '--strict', cli], env=clean)
        verify_mac_signature(cli, None, team, clean)
    deadline = time.monotonic() + LOOKUP_BUDGET
    apple_lookup(lambda timeout: command(['/usr/bin/xcrun', 'stapler', 'validate', app], env=clean, timeout=timeout),
                 deadline=deadline)
    # Require Gatekeeper's notarized source from the reviewed team, not just exit 0.
    result = apple_lookup(lambda timeout: _spctl_assess(app, clean, timeout), deadline=deadline)
    assessment = result.stdout.decode() if result.returncode == 0 and len(result.stdout) <= n.MAX_JSON_BYTES else ''
    lines = assessment.splitlines()
    n.require(result.returncode == 0 and len(result.stdout) <= n.MAX_JSON_BYTES and
              lines and lines[0].endswith(': accepted') and
              'source=Notarized Developer ID' in lines and
              any(line.startswith('origin=Developer ID Application: ') and line.endswith('('+team+')') for line in lines),
              'Gatekeeper must accept the app as notarized Developer ID from the reviewed team')
    return team


def receipt_data(platform, asset, identity_sha256, unsigned_sha256, final_sha256, signer, environment, support=None):
    context(environment)
    for value in (identity_sha256, unsigned_sha256, final_sha256):
        n.require(isinstance(value, str) and a.SHA256.fullmatch(value), 'independent signing hash required')
    n.require(isinstance(signer, str) and 0 < len(signer) <= 2048 and '\n' not in signer and '\r' not in signer,
              'verified signer identity required')
    return {'schema': 'craft-nightly-signing/v1', 'platform': platform, 'method': PLATFORMS[platform],
            'identity_sha256': identity_sha256, 'unsigned_sha256': unsigned_sha256, 'final_sha256': final_sha256,
            'source_commit': environment['GITHUB_SHA'], 'tooling_revision': environment['TOOLING_REVISION'],
            'run_id': environment['GITHUB_RUN_ID'], 'run_attempt': environment['GITHUB_RUN_ATTEMPT'],
            'asset': asset, 'signer': signer, 'verified': True, 'support': support or {}}


def verify_receipt(directory, expected_sha256, platform, asset, identity_sha256, unsigned_sha256, final_sha256, environment):
    directory = n.owned_path(directory)
    n.require(directory.is_dir() and not directory.is_symlink(), 'unexpected signing receipt directory')
    names = set()
    for path in directory.iterdir():
        n.require(not names and path.name == RECEIPT, 'unexpected signing receipt inventory')
        names.add(path.name)
    n.require(names == {RECEIPT}, 'missing signing receipt')
    n.require(a.SHA256.fullmatch(expected_sha256 or '') and sha(directory/RECEIPT) == expected_sha256,
              'signing receipt differs from independent signer output')
    data = n.bounded_json(directory/RECEIPT)
    n.fields(data, FIELDS, 'signing receipt')
    expected = receipt_data(platform, asset, identity_sha256, unsigned_sha256, final_sha256, data['signer'], environment, data['support'])
    n.require(data == expected and data['verified'] is True, 'signing receipt identity/unsigned/final binding mismatch')
    required = {asset+'.asc', 'release-signing-key.asc'} if platform == 'linux-x86_64' else set()
    n.require(isinstance(data['support'], dict) and set(data['support']) == required, 'signing support inventory mismatch')
    for name, item in data['support'].items():
        n.fields(item, {'size', 'sha256'}, 'signing support binding')
        n.require(type(item['size']) is int and 0 < item['size'] <= (16384 if name.endswith('.asc') and name != 'release-signing-key.asc' else n.MAX_JSON_BYTES) and
                  isinstance(item['sha256'], str) and a.SHA256.fullmatch(item['sha256']), 'invalid signing support binding')
    if platform == 'windows-x86_64':
        n.require(data['signer'] == environment.get('NIGHTLY_WINDOWS_PUBLISHER_SUBJECT') and data['signer'],
                  'signer differs from configured exact Windows publisher')
    if platform in ('macos-aarch64', 'macos-x86_64'):
        n.require(data['signer'] == environment.get('NIGHTLY_APPLE_TEAM_ID') and data['signer'], 'signer differs from Apple team')
    if platform == 'linux-x86_64':
        n.require(data['signer'] == environment.get('NIGHTLY_LINUX_SIGNING_FINGERPRINT') and data['signer'],
                  'signer differs from independently reviewed full Linux fingerprint')
    return data


def verify_package(directory, receipt, source, environment, *, packet=False):
    """Recheck all final/support bytes; Linux public trust is checked-out policy."""
    directory = n.owned_path(directory)
    n.require(directory.is_dir() and not directory.is_symlink(), 'signed package directory required')
    expected = {receipt['asset'], *receipt['support']}
    if packet:
        expected |= {'NIGHTLY.json','SHA256SUMS.txt'}
    actual = set()
    for path in directory.iterdir():
        n.require(len(actual) < len(expected) and path.name in expected, 'unexpected signed package inventory')
        actual.add(path.name)
    n.require(actual == expected, 'missing signed package or detached signature support')
    n.require(sha(directory/receipt['asset']) == receipt['final_sha256'], 'final package differs from signer receipt')
    for name, binding in receipt['support'].items():
        path = directory/name
        n.require(path.stat().st_size == binding['size'] and sha(path) == binding['sha256'], 'signature support differs from signer receipt')
    if receipt['platform'] == 'linux-x86_64':
        adapter('linux-x86_64', source)
        n.require(receipt['signer'] == environment.get('NIGHTLY_LINUX_SIGNING_FINGERPRINT'),
                  'Linux signer differs from independently reviewed public key/fingerprint')
        # No automatic key retrieval, no trust in downloaded release-signing-key.asc.
        verify_linux_signature(Path(source)/'.github/nightly-linux-signing-key.asc', directory/(receipt['asset']+'.asc'),
                               directory/receipt['asset'], receipt['signer'], environment)
    return True


LINUX_HASH_ALGORITHMS = {'8', '9', '10'}  # OpenPGP SHA-256, SHA-384, SHA-512 only.


def stop_gpg_agent(homedir):
    """Never leave an agent (possibly holding the signing key) behind a temporary homedir."""
    try:
        command(['/usr/bin/gpgconf', '--homedir', Path(homedir), '--kill', 'all'], env=verification_env())
    except (OSError, subprocess.SubprocessError, n.InvalidNightly):
        pass  # Best effort: the homedir is removed next, which also ends a live agent.


def linux_public_keyring(public_key, fingerprint, homedir, environment=None):
    """Import exactly one reviewed public primary into a fresh homedir; return a gpgv keyring.

    Trust comes from reviewed source and the independently reviewed fingerprint,
    never from a downloaded release-signing-key.asc. No automatic key retrieval.
    """
    public_key, homedir = n.owned_path(public_key), Path(homedir)
    n.require(re.fullmatch(r'(?:[A-F0-9]{40}|[A-F0-9]{64})', fingerprint or ''),
              'independently reviewed full Linux primary fingerprint required')
    n.require(public_key.is_file() and not public_key.is_symlink() and
              0 < public_key.stat().st_size <= n.MAX_JSON_BYTES, 'reviewed Linux public key missing or exceeds bound')
    clean = verification_env(environment)
    command(['/usr/bin/gpg', '--homedir', homedir, '--batch', '--import', public_key], env=clean)
    listing = command(['/usr/bin/gpg', '--homedir', homedir, '--batch', '--with-colons', '--list-keys'], env=clean)
    lines = listing.splitlines()
    primaries = [lines[index+1].split(':')[9] for index, line in enumerate(lines)
                 if line.startswith('pub:') and index+1 < len(lines) and lines[index+1].startswith('fpr:')]
    n.require(sum(line.startswith('pub:') for line in lines) == 1 and primaries == [fingerprint],
              'Linux signer differs from independently reviewed public key/fingerprint')
    keyring = homedir/'trusted.gpg'
    binary = subprocess.run(['/usr/bin/gpg', '--homedir', str(homedir), '--batch', '--export', fingerprint],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60, env=clean).stdout
    n.require(0 < len(binary) <= n.MAX_JSON_BYTES, 'reviewed Linux public key export missing or exceeds bound')
    keyring.write_bytes(binary)
    return keyring


def _check_linux_gpgv_status(status, fingerprint):
    records = [line.split()[1:] for line in status.splitlines() if line.startswith('[GNUPG:] ')]
    kinds = [record[0] for record in records if record]
    n.require(not {'BADSIG', 'ERRSIG', 'EXPSIG', 'EXPKEYSIG', 'REVKEYSIG', 'NO_PUBKEY'} & set(kinds) and
              kinds.count('NEWSIG') <= 1 and kinds.count('GOODSIG') == 1 and kinds.count('VALIDSIG') == 1,
              'exactly one good, unexpired, unrevoked Linux signature required')
    valid = next(record for record in records if record and record[0] == 'VALIDSIG')
    n.require(len(valid) == 11 and valid[10] == fingerprint and valid[8] in LINUX_HASH_ALGORITHMS and valid[9] == '00',
              'Linux signature is not a binary-document signature by the reviewed primary with SHA-2')
    return fingerprint


def verify_linux_signature(public_key, signature, payload, fingerprint, environment, *, binary=False):
    """gpgv over exact bytes with only the reviewed key; one good signature bound to the primary."""
    signature = n.owned_path(signature)
    n.require(signature.is_file() and not signature.is_symlink() and 0 < signature.stat().st_size <= 16384,
              'Linux detached signature missing or exceeds 16KiB')
    raw = signature.read_bytes()
    if not binary:
        n.require(raw.startswith(b'-----BEGIN PGP SIGNATURE-----') and raw.rstrip().endswith(b'-----END PGP SIGNATURE-----') and
                  all(byte < 128 for byte in raw), 'expected ASCII-armored detached OpenPGP signature')
    with tempfile.TemporaryDirectory(prefix='nightly-gpgv-', dir=n.owned_path(environment['RUNNER_TEMP'])) as temporary:
        homedir = Path(temporary)/'public'; homedir.mkdir(mode=0o700)
        try:
            keyring = linux_public_keyring(public_key, fingerprint, homedir, environment)
            status = command(['/usr/bin/gpgv', '--homedir', homedir, '--status-fd', '1', '--keyring', keyring,
                              signature, n.owned_path(payload)], env=verification_env(environment))
        finally:
            stop_gpg_agent(homedir)
    return _check_linux_gpgv_status(status, fingerprint)


def verify_oci_signature(public_key, signature, manifest, expected_reference, fingerprint, environment):
    """Verify a containers/image simple-signing .oci.sig against the reviewed key and manifest SHA-256."""
    signature = n.owned_path(signature)
    manifest = n.owned_path(manifest)
    n.require(signature.is_file() and not signature.is_symlink() and 0 < signature.stat().st_size <= 16384,
              'OCI signature missing or exceeds 16KiB')
    _, manifest_sha256 = n.digest_file(manifest.parent, manifest.name)
    with tempfile.TemporaryDirectory(prefix='nightly-gpgv-oci-', dir=n.owned_path(environment['RUNNER_TEMP'])) as temporary:
        homedir = Path(temporary)/'public'; homedir.mkdir(mode=0o700)
        out_json = Path(temporary)/'oci-payload.json'
        try:
            keyring = linux_public_keyring(public_key, fingerprint, homedir, environment)
            status = command(['/usr/bin/gpgv', '--homedir', homedir, '--status-fd', '1', '--keyring', keyring,
                              '--output', out_json, signature], env=verification_env(environment))
        finally:
            stop_gpg_agent(homedir)
        _check_linux_gpgv_status(status, fingerprint)
        payload = n.bounded_json(out_json)
    critical = payload.get('critical', {}) if isinstance(payload, dict) else {}
    n.require(isinstance(critical, dict) and critical.get('type') == 'atomic container signature',
              'invalid OCI signature type')
    identity, image = critical.get('identity'), critical.get('image')
    n.require(isinstance(identity, dict) and identity.get('docker-reference') == expected_reference,
              'OCI signature docker-reference mismatch')
    n.require(isinstance(image, dict) and image.get('docker-manifest-digest') == f'sha256:{manifest_sha256}',
              'OCI signature manifest digest mismatch')
    return fingerprint


def sign_windows(source, archive, output, environment, version):
    with tempfile.TemporaryDirectory(prefix='nightly-sign-', dir=n.owned_path(environment['RUNNER_TEMP'])) as temporary:
        payload = windows_unpack(archive, Path(temporary)/'payload')
        unsigned_members = {path.name for path in payload.iterdir()}
        command(['pwsh', '-NoProfile', '-File', Path(__file__).with_name('nightly_signing_windows.ps1').resolve(),
                 '-Mode', 'sign', '-Root', payload, '-Signer', Path(source).resolve()/'packaging/windows/sign.ps1',
                 '-ExpectedPublisher', environment['NIGHTLY_WINDOWS_PUBLISHER_SUBJECT'], '-ExpectedVersion', version,
                 '-ExeName', windows_names()[0], '-CliName', apps.current_name() + '-cli.exe', '-ProductName', windows_names()[1]], env=environment)
        n.require({path.name for path in payload.iterdir()} == unsigned_members,
                  'Windows signing changed the package inventory')
        signer = windows_verify(payload, environment, version)
        repack_windows(payload, output)
        # Verify signatures in final repacked package as well, without execution.
        final = windows_unpack(output, Path(temporary)/'final')
        n.require(windows_verify(final, environment, version) == signer, 'final ZIP signer changed')
        return signer


def sign_linux(source, archive, output, environment):
    """Existing stable route: .asc signature of literal tar.gz, not a new scheme."""
    archive, output = n.owned_path(archive), n.owned_path(output)
    trusted_key = n.owned_path(Path(source)/'.github/nightly-linux-signing-key.asc')
    n.require(trusted_key.stat().st_size <= n.MAX_JSON_BYTES, 'reviewed Linux public key exceeds bound')
    fingerprint = environment.get('NIGHTLY_LINUX_SIGNING_FINGERPRINT', '')
    with tempfile.TemporaryDirectory(prefix='nightly-gpg-', dir=n.owned_path(environment['RUNNER_TEMP'])) as temporary:
        secret, public = Path(temporary)/'secret', Path(temporary)/'public'
        secret.mkdir(mode=0o700); public.mkdir(mode=0o700)
        env = {**environment, 'GNUPGHOME': str(secret)}
        try:
            # Public trust is reviewed app source, NEVER downloaded from artifact/release.
            linux_public_keyring(trusted_key, fingerprint, public, environment)
            command(['/usr/bin/gpg', '--batch', '--import'], stdin=environment['LINUX_SIGNING_KEY'].encode(), env=env)
            shutil.copyfile(archive, output)
            signature = Path(str(output)+'.asc')
            command(['/usr/bin/gpg', '--batch', '--yes', '--pinentry-mode', 'error', '--local-user', fingerprint,
                     '--armor', '--detach-sign', '-o', signature, output], env=env)
            # Verification never uses the secret keyring: only the reviewed public key.
            verify_linux_signature(trusted_key, signature, output, fingerprint, environment)
            armored = command(['/usr/bin/gpg', '--homedir', public, '--batch', '--armor', '--export', fingerprint],
                              env=verification_env(environment))
            (Path(output).parent/'release-signing-key.asc').write_text(armored+'\n')
        finally:
            stop_gpg_agent(secret); stop_gpg_agent(public)
        return fingerprint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('config', 'adapter', 'producer-adapter', 'hash', 'sign', 'verify-receipt'))
    parser.add_argument('--platform', required=True, choices=tuple(PLATFORMS))
    parser.add_argument('--source', default='.')
    parser.add_argument('--archive'); parser.add_argument('--output'); parser.add_argument('--asset')
    parser.add_argument('--identity-directory'); parser.add_argument('--identity-sha256')
    parser.add_argument('--unsigned-sha256'); parser.add_argument('--final-sha256')
    parser.add_argument('--receipt-directory'); parser.add_argument('--receipt-sha256'); parser.add_argument('--package-directory')
    parser.add_argument('--registry'); parser.add_argument('--policy'); parser.add_argument('--pending'); parser.add_argument('--version')
    args = parser.parse_args()
    try:
        if args.mode == 'config': require_config(args.platform, os.environ); return
        if args.mode == 'adapter': adapter(args.platform, args.source); return
        if args.mode == 'producer-adapter': producer_adapter(args.platform, args.source); return
        if args.mode == 'hash':
            n.require(Path(args.archive).name == args.asset and n.NAME.fullmatch(args.asset), 'exact archive name required')
            digest = sha(args.archive)
            if destination := os.environ.get('GITHUB_OUTPUT'):
                with open(destination, 'a', encoding='utf-8') as stream: stream.write('sha256='+digest+'\n')
            print(digest); return
        context(os.environ)
        if args.mode == 'verify-receipt':
            data = verify_receipt(args.receipt_directory, args.receipt_sha256, args.platform, args.asset,
                                  args.identity_sha256, args.unsigned_sha256, args.final_sha256, os.environ)
            if args.package_directory: verify_package(args.package_directory, data, args.source, os.environ)
            return
        require_config(args.platform, os.environ); adapter(args.platform, args.source)
        a.verify(args.identity_directory, 'identity', args.identity_sha256)
        prepared = n.bounded_json(Path(args.identity_directory)/'nightly-identity.json')
        policy = n.bounded_json(Path(args.identity_directory)/'nightly-producer-policy.json')
        registry = n.bounded_json(args.registry)
        import nightly_windows as w
        w.validate_prepared(registry, apps.current_name(), prepared, Path(args.source)/'Cargo.toml', args.version, os.environ, policy)
        suffix = {'windows-x86_64': 'windows-x86_64-nightly.zip', 'macos-aarch64': 'macos-aarch64-nightly.zip',
                  'macos-x86_64': 'macos-x86_64-nightly.zip',
                  'linux-x86_64': 'linux-x86_64-nightly.tar.gz'}[args.platform]
        asset = apps.current_name()+'-'+prepared['version']+'-'+suffix
        unsigned_name = asset[:-4]+'.unsigned.zip' if args.platform == 'windows-x86_64' else asset
        n.require(Path(args.archive).name == unsigned_name and args.asset == asset, 'signing asset differs from immutable identity')
        n.require(a.SHA256.fullmatch(args.unsigned_sha256 or '') and sha(args.archive) == args.unsigned_sha256,
                  'unsigned bytes differ from independent build output')
        # Optional: without --pending the app's registry row is the producer contract.
        pending = pending_metadata(args.pending)
        if args.platform in ('linux-x86_64', 'macos-aarch64', 'macos-x86_64'):
            u.verify_archive(pending, args.platform, args.archive, args.version, app=apps.current_name())
        output = n.owned_path(args.output)
        receipt_directory = n.owned_path(args.receipt_directory)
        n.require(not output.exists() and output.name == asset, 'final signed output must be new and exact-named')
        output.parent.mkdir(parents=True, exist_ok=False)
        if args.platform == 'windows-x86_64': signer = sign_windows(args.source, args.archive, output, dict(os.environ), args.version)
        elif args.platform == 'linux-x86_64': signer = sign_linux(args.source, args.archive, output, dict(os.environ))
        else:
            sign_mac(args.platform, args.source, args.archive, output, dict(os.environ))
            with tempfile.TemporaryDirectory(prefix='nightly-mac-verify-', dir=n.owned_path(os.environ['RUNNER_TEMP'])) as temporary:
                signer = mac_verify(output, args.version, pending, os.environ, Path(temporary)/'payload', args.platform)
        n.require(sha(args.archive) == args.unsigned_sha256, 'original unsigned build bytes changed during signing')
        final = sha(output)
        if args.platform != 'linux-x86_64': n.require(final != args.unsigned_sha256, 'signing did not change package; unsigned fallback refused')
        receipt_directory = n.owned_path(receipt_directory)
        receipt_directory.mkdir(parents=True, exist_ok=False)
        support = {}
        if args.platform == 'linux-x86_64':
            for name in (asset+'.asc', 'release-signing-key.asc'):
                path = output.parent/name
                support[name] = {'size': path.stat().st_size, 'sha256': sha(path)}
        data = receipt_data(args.platform, asset, args.identity_sha256, args.unsigned_sha256, final, signer, os.environ, support)
        n.owned_path(receipt_directory/RECEIPT).write_text(json.dumps(data, sort_keys=True)+'\n')
        verify_package(output.parent, data, args.source, os.environ)
        receipt_hash = sha(receipt_directory/RECEIPT)
        verify_receipt(receipt_directory, receipt_hash, args.platform, asset, args.identity_sha256,
                       args.unsigned_sha256, final, os.environ)
        if destination := os.environ.get('GITHUB_OUTPUT'):
            with open(destination, 'a', encoding='utf-8') as stream:
                stream.write('sha256='+final+'\nreceipt-sha256='+receipt_hash+'\nasset='+asset+'\n')
        print(json.dumps({'asset':asset, 'sha256':final, 'receipt_sha256':receipt_hash}, sort_keys=True))
    except (n.InvalidNightly, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        # CalledProcessError's default string includes argv; never echo arguments
        # from app adapters/notary tools that might contain credentials.
        message = 'signing/verification process failed' if isinstance(error, subprocess.SubprocessError) else str(error)
        parser.exit(1, 'nightly signing refused: '+message+'\n')


if __name__ == '__main__': main()

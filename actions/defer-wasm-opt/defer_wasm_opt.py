"""Run a Trunk web build's wasm-opt in a later job.

`prepare` writes a `wasm-opt` stand-in for Trunk to find on PATH. The stand-in copies its input to
its output and records the call. `build` runs the app's packaging command with the stand-in on
PATH. It runs the command again without the stand-in when the command fails, or when a recorded
call's file is not in `dist/` where Trunk put it with the bytes the stand-in copied. `finish` moves
`dist/` into a folder for upload when calls were recorded. `replay` downloads the Binaryen release
Trunk would have used, runs each recorded call on its file in `dist/`, and updates the subresource
integrity values that hashed the file's earlier contents. `check-names` compares the packaged
files' names with the ones `finish` recorded.
"""
import argparse
import base64
from glob import escape as glob_escape
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

STATE_ENV = 'DEFER_WASM_OPT_STATE'
# Trunk's wasm-opt version when no Trunk.toml names one (`Application::WasmOpt.default_version`).
TRUNK_DEFAULT_WASM_OPT = {'0.21.14': 'version_123'}
SKIP_DIRS = {'.git', 'target', 'dist', 'node_modules', 'craft-fonts', 'craft-i18n'}
SRI_ALGORITHMS = ('sha256', 'sha384', 'sha512')
MAX_DIGEST_PASSES = 8
# Trunk's `-O<level>` argument: plain `-O` for a release build with no data-wasm-opt.
LEVELS = {'-O', '-O0', '-O1', '-O2', '-O3', '-O4', '-Os', '-Oz'}
# A flag without a value (`--enable-simd`, `-g`): a flag with one may name a file the web-optimize
# job does not have, and `replay` passes on no other argument.
PLAIN_FLAG = re.compile(r'--?[A-Za-z0-9][A-Za-z0-9_-]*')
# The test every Craft app's packaging/web/package.sh makes before its build:
# `if [[ "${1:-}" != "--skip-build" ]]; then ... trunk build ...`, with [[ ]] or [ ].
SKIP_BUILD = re.compile(r'\[\[?\s*"\$\{1:-\}"\s*!=\s*"--skip-build"\s*\]\]?')
# Configuration files Trunk reads besides Trunk.toml; this script reads only Trunk.toml.
OTHER_TRUNK_CONFIGS = {'.trunk.toml', 'Trunk.yaml', 'Trunk.yml', '.trunk.yaml', '.trunk.yml', 'Trunk.json', '.trunk.json'}
BINARYEN_URL = 'https://github.com/WebAssembly/binaryen/releases/download/{v}/binaryen-{v}-{arch}-linux.tar.gz'


def warn(message):
    print(f'::warning::{message}', flush=True)


def output(name, value):
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(f'{name}={value}\n')


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def version_number(version):
    """`version_133` -> `133`; None for any other text."""
    match = re.fullmatch(r'version_([0-9]+)', version) if isinstance(version, str) else None
    return match[1] if match else None


def trunk_configs(root):
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if name == 'Trunk.toml' or name in OTHER_TRUNK_CONFIGS:
                yield Path(directory, name)


def wasm_opt_version(root, trunk_version):
    """The Binaryen version every Trunk build in `root` runs, and '' or the reason there is none."""
    override = os.environ.get('TRUNK_TOOLS_WASM_OPT')
    if override:
        if version_number(override) is None:
            return None, f'TRUNK_TOOLS_WASM_OPT={override!r} is not version_<n>'
        return override, ''
    pinned, unpinned = set(), []
    configs = list(trunk_configs(root))
    if not configs:
        return None, 'the repository has no Trunk.toml'
    for path in configs:
        name = path.relative_to(root).as_posix()
        if path.name != 'Trunk.toml':
            return None, f'{name} is a Trunk configuration this action does not read'
        try:
            data = tomllib.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            return None, f'{name} could not be read: {error}'
        tools = data.get('tools')
        value = tools.get('wasm_opt') if isinstance(tools, dict) else None
        if value is None:
            unpinned.append(name)
        elif version_number(value) is None:
            return None, f'{name} sets tools.wasm_opt to {value!r}, not version_<n>'
        else:
            pinned.add(value)
    if len(pinned) > 1:
        return None, f'the Trunk.toml files pin different wasm-opt versions: {", ".join(sorted(pinned))}'
    if pinned and unpinned:
        return None, f'{", ".join(unpinned)} pin no wasm-opt version and another Trunk.toml pins {next(iter(pinned))}'
    if pinned:
        return pinned.pop(), ''
    # Unpinned, Trunk runs any wasm-opt on PATH before it downloads its default.
    installed = shutil.which('wasm-opt')
    if installed:
        return None, f'no Trunk.toml pins a wasm-opt version and Trunk would run {installed}'
    default = TRUNK_DEFAULT_WASM_OPT.get(trunk_version)
    if default is None:
        return None, f'no Trunk.toml pins a wasm-opt version and Trunk {trunk_version} has no known default here'
    return default, ''


def prepare(args):
    state = Path(args.state).resolve()
    root = Path(args.root).resolve()
    if state.exists():
        shutil.rmtree(state)
    (state / 'bin').mkdir(parents=True)
    package = root / 'packaging' / 'web' / 'package.sh'
    if args.enabled != 'true':
        version, reason = None, 'web-defer-wasm-opt is false'
    elif os.environ.get('TRUNK_CONFIG'):
        version, reason = None, 'TRUNK_CONFIG chooses the Trunk configuration'
    elif not package.is_file() or not SKIP_BUILD.search(package.read_text(encoding='utf-8', errors='replace')):
        version, reason = None, 'packaging/web/package.sh does not test for --skip-build as its first argument'
    else:
        version, reason = wasm_opt_version(root, args.trunk_version)
    (state / 'config.json').write_text(json.dumps({'version': version, 'reason': reason}), encoding='utf-8')
    python = shlex.quote(sys.executable)
    script = shlex.quote(str(Path(__file__).resolve()))
    shim = state / 'bin' / 'wasm-opt'
    shim.write_text(f'#!/bin/sh\n{STATE_ENV}={shlex.quote(str(state))} exec {python} {script} shim "$@"\n', encoding='utf-8')
    shim.chmod(0o755)
    build = state / 'build'
    build.write_text(f'#!/bin/sh\nexec {python} {script} build --state {shlex.quote(str(state))} '
                     f'--root {shlex.quote(str(root))} -- "$@"\n', encoding='utf-8')
    build.chmod(0o755)
    env = os.environ.get('GITHUB_ENV')
    if env:
        with open(env, 'a', encoding='utf-8') as f:
            f.write(f'DEFER_WASM_OPT_BUILD={build}\n')
    if version:
        print(f'wasm-opt ({version}) runs in the web-optimize job')
    else:
        print(f'wasm-opt runs in this job: {reason}')
    return 0


def shim(argv):
    state = Path(os.environ[STATE_ENV])
    config = json.loads((state / 'config.json').read_text(encoding='utf-8'))
    if argv == ['--version']:
        print(f'wasm-opt version {version_number(config["version"])} (run later by defer-wasm-opt)')
        return 0
    # Trunk runs `wasm-opt --output=<out> -O[<level>] <dist>/.stage/<file> [flags...]` and then
    # moves <dist>/.stage/<file> to <dist>/<file>. Anything else is refused, and `build` then runs
    # the packaging command again with the real wasm-opt.
    source = Path(argv[2]).absolute() if len(argv) >= 3 else None
    parts = source.parts if source else ()
    plain = all(PLAIN_FLAG.fullmatch(arg) for arg in argv[3:])
    if (source is None or not argv[0].startswith('--output=') or argv[1] not in LEVELS
            or not source.is_file() or parts.count('.stage') != 1 or not plain):
        print(f'defer-wasm-opt: unexpected wasm-opt arguments: {shlex.join(argv)}', file=sys.stderr)
        return 2
    shutil.copyfile(source, argv[0].removeprefix('--output='))
    record = {'version': config['version'], 'level': argv[1], 'flags': argv[3:],
              'site_path': str(Path(*(p for p in parts if p != '.stage'))),
              'size': source.stat().st_size, 'sha256': file_sha256(source)}
    # One short write per call with O_APPEND, so calls Trunk runs at the same time do not interleave.
    with open(state / 'calls.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps(record) + '\n')
    return 0


def records(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def site_files(dist):
    release = dist / 'release'
    for directory, dirs, files in os.walk(dist):
        if Path(directory) == dist:
            dirs[:] = [d for d in dirs if Path(directory, d) != release]
        for name in files:
            yield Path(directory, name)


def unchanged(path, record):
    """Whether `path` still holds the bytes the stand-in copied."""
    return path.is_file() and path.stat().st_size == record['size'] and file_sha256(path) == record['sha256']


def site_index(root):
    """The site's files that the upload places where they are, keyed by their path relative to `root`.

    Built by walking dist/, never from a recorded path: a recorded path only selects an entry, so a
    `..` or a link (dist/ itself, or one in it) that leads elsewhere finds none."""
    root = Path(root).absolute()
    dist = root / 'dist'
    try:
        real_dist = root.resolve() / 'dist'
    except RuntimeError:  # a link loop: Python before 3.13 raises where os.path.realpath returned a path
        return {}
    index = {}
    for path in site_files(dist):
        try:
            real = path.resolve()
        except RuntimeError:  # a link loop, as above: not a file the upload places
            continue
        if real == real_dist / path.relative_to(dist):
            index[path.relative_to(root).as_posix()] = real
    return index


def site_path(root, record, index=None):
    """The recorded call's file in dist/, relative to `root`, or None when it is not in the site."""
    if index is None:
        index = site_index(root)
    path = Path(record['site_path'])
    if not path.is_relative_to(Path(root).absolute()):
        return None
    key = path.relative_to(Path(root).absolute()).as_posix()
    real = index.get(key)
    if real is None or not unchanged(real, record):
        return None
    return key


def build(args):
    state = Path(args.state)
    root = Path(args.root)
    config = json.loads((state / 'config.json').read_text(encoding='utf-8'))
    calls = state / 'calls.jsonl'
    command = args.command
    if not command:
        print('defer-wasm-opt build: no command given', file=sys.stderr)
        return 2
    if config['version']:
        calls.unlink(missing_ok=True)
        env = dict(os.environ, PATH=f'{state / "bin"}{os.pathsep}{os.environ.get("PATH", "")}')
        code = subprocess.run(command, env=env, check=False).returncode
        if code == 0:
            deferred = records(calls)
            index = site_index(root)
            paths = [site_path(root, r, index) for r in deferred]
            # Each call's file must be where Trunk put it, with the bytes the stand-in copied: a
            # post_build hook that renamed or rewrote it would name or hash the unoptimized wasm.
            # A sidecar named after it (<file>.gz, <file>.br) holds the unoptimized bytes too. Two
            # calls on identical bytes would make their integrity values indistinguishable.
            sidecars = [p for p in paths if p and any(root.joinpath(p).parent.glob(glob_escape(Path(p).name) + '.*'))]
            if (None not in paths and len(set(paths)) == len(paths) and not sidecars
                    and len({r['sha256'] for r in deferred}) == len(deferred)):
                with open(calls, 'w', encoding='utf-8') as f:
                    for record, path in zip(deferred, paths):
                        f.write(json.dumps(dict(record, site_path=path)) + '\n')
                (state / 'result.json').write_text(json.dumps({'deferred': bool(deferred)}), encoding='utf-8')
                print(f'{len(deferred)} wasm-opt call(s) recorded for the web-optimize job')
                return 0
            warn(f'{paths.count(None)} of {len(deferred)} wasm-opt output(s) are not in dist/ where Trunk '
                 f'put them, {len(sidecars)} have a sidecar file, or two calls had the same input; '
                 'building again with wasm-opt in this job')
        else:
            warn(f'the build exited {code} with wasm-opt deferred; building again with wasm-opt in this job')
        calls.unlink(missing_ok=True)
    code = subprocess.run(command, check=False).returncode
    (state / 'result.json').write_text(json.dumps({'deferred': False}), encoding='utf-8')
    return code


def finish(args):
    state = Path(args.state)
    root = Path(args.root)
    out = Path(args.out)
    result = state / 'result.json'
    if not result.exists():
        print('defer-wasm-opt finish: the build step did not run', file=sys.stderr)
        return 1
    deferred = json.loads(result.read_text(encoding='utf-8'))['deferred']
    if deferred:
        dist = root / 'dist'
        release = dist / 'release'
        names = sorted(p.name for p in release.iterdir() if p.is_file()) if release.is_dir() else []
        if release.exists():
            shutil.rmtree(release)
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        shutil.move(str(dist), str(out / 'dist'))
        shutil.copyfile(state / 'calls.jsonl', out / 'calls.jsonl')
        (out / 'release-names.txt').write_text(''.join(f'{n}\n' for n in names), encoding='utf-8')
    output('deferred', 'true' if deferred else 'false')
    output('path', str(out))
    return 0


def fetch(url, attempts=4):
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                return response.read()
        except OSError as error:
            if attempt == attempts:
                raise
            warn(f'download of {url} failed ({error}); retrying')
            time.sleep(5 * attempt)
    raise AssertionError('unreachable')


def binaryen(version, cache):
    """Path of Binaryen `version`'s wasm-opt, downloaded and checked against its published SHA-256."""
    number = version_number(version)
    if number is None:
        raise SystemExit(f'defer-wasm-opt: {version!r} is not a Binaryen version')
    version = f'version_{number}'
    tool = cache / f'binaryen-{version}' / 'bin' / 'wasm-opt'
    if not tool.exists():
        arch = {'x86_64': 'x86_64', 'amd64': 'x86_64', 'aarch64': 'aarch64', 'arm64': 'aarch64'}[platform.machine().lower()]
        url = BINARYEN_URL.format(v=version, arch=arch)
        archive = fetch(url)
        expected = fetch(url + '.sha256').decode().split()[0]
        actual = hashlib.sha256(archive).hexdigest()
        if actual != expected:
            raise SystemExit(f'defer-wasm-opt: {url} has SHA-256 {actual}, its .sha256 file says {expected}')
        path = cache / f'binaryen-{version}.tar.gz'
        path.write_bytes(archive)
        with tarfile.open(path) as tar:
            tar.extractall(cache, filter='data')
    text = subprocess.run([tool, '--version'], capture_output=True, text=True, check=True).stdout
    if f'version {number}' not in text:
        raise SystemExit(f'defer-wasm-opt: {tool} reports {text.strip()!r}, expected version {number}')
    return tool


def digest_values(source):
    """SHA-2 digests of a file (a path) or of bytes, as subresource integrity values and as hex."""
    digests = {name: hashlib.new(name) for name in SRI_ALGORITHMS}
    if isinstance(source, bytes):
        for digest in digests.values():
            digest.update(source)
    else:
        with open(source, 'rb') as f:
            for block in iter(lambda: f.read(1 << 20), b''):
                for digest in digests.values():
                    digest.update(block)
    values = {}
    for name, d in digests.items():
        values[f'{name}-sri'] = f'{name}-{base64.b64encode(d.digest()).decode()}'.encode()
        values[f'{name}-hex'] = d.hexdigest().encode()
    return values


def replay(args):
    root = Path(args.root)
    out = Path(args.out)
    dist = root / 'dist'
    if dist.exists():
        print(f'defer-wasm-opt replay: {dist} already exists', file=sys.stderr)
        return 1
    shutil.move(str(out / 'dist'), str(dist))
    calls = records(out / 'calls.jsonl')
    if not calls:
        print('defer-wasm-opt replay: no recorded wasm-opt calls', file=sys.stderr)
        return 1
    replacements = {}
    with tempfile.TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        index = site_index(root)
        for record in calls:
            # calls.jsonl comes from the web job's artifact: each call is checked as the stand-in
            # checked it before anything is read or run. Its site path only selects a file found by
            # walking dist/, as in the build job.
            path = index.get(record['site_path'])
            if path is None or not unchanged(path, record):
                print(f'defer-wasm-opt replay: {record["site_path"]} is not the file the web job recorded', file=sys.stderr)
                return 1
            if (version_number(record['version']) is None or record['level'] not in LEVELS
                    or not all(isinstance(f, str) and PLAIN_FLAG.fullmatch(f) for f in record['flags'])):
                print(f'defer-wasm-opt replay: {record["site_path"]} has a wasm-opt call the stand-in would not record',
                      file=sys.stderr)
                return 1
            tool = Path(args.wasm_opt) if args.wasm_opt else binaryen(record['version'], scratch)
            optimized = scratch / 'optimized.wasm'
            command = [str(tool), f'--output={optimized}', record['level'], str(path), *record['flags']]
            print(f'$ {shlex.join(command)}', flush=True)
            started = time.monotonic()
            subprocess.run(command, check=True)
            before = digest_values(path)
            after = digest_values(optimized)
            for name, value in before.items():
                replacements[value] = after[name]
            shutil.copyfile(optimized, path)
            print(f'{record["site_path"]}: {record["size"]} -> {optimized.stat().st_size} bytes '
                  f'in {time.monotonic() - started:.0f} s', flush=True)
    # A file whose digests change here can itself be named by a digest elsewhere (a loader script
    # with an integrity value in index.html), so each pass replaces the digests of the files the
    # pass before it changed. Within a pass every value is replaced once.
    for _ in range(MAX_DIGEST_PASSES):
        if not replacements:
            return 0
        pattern = re.compile(b'|'.join(re.escape(old) for old in replacements))
        changed_files = {}
        for path in site_files(dist):
            if path.suffix == '.wasm':
                continue
            data = path.read_bytes()
            changed = pattern.sub(lambda match: replacements[match.group(0)], data)
            if changed != data:
                path.write_bytes(changed)
                print(f'updated digests in {path.relative_to(root).as_posix()}')
                before, after = digest_values(data), digest_values(changed)
                changed_files.update({value: after[name] for name, value in before.items()})
        replacements = changed_files
    # The last pass's changes need no further pass when no file names their earlier digests.
    pending = re.compile(b'|'.join(re.escape(old) for old in replacements)) if replacements else None
    if pending is None or not any(pending.search(p.read_bytes()) for p in site_files(dist) if p.suffix != '.wasm'):
        return 0
    print(f'defer-wasm-opt replay: digests still changing after {MAX_DIGEST_PASSES} passes', file=sys.stderr)
    return 1


def check_names(args):
    expected = Path(args.out, 'release-names.txt').read_text(encoding='utf-8').splitlines()
    release = Path(args.root) / 'dist' / 'release'
    actual = sorted(p.name for p in release.iterdir() if p.is_file()) if release.is_dir() else []
    if actual != sorted(expected):
        print(f'defer-wasm-opt: packaged {actual}, the web job packaged {sorted(expected)}', file=sys.stderr)
        return 1
    print(f'packaged {", ".join(actual)}')
    return 0


def main(argv):
    if argv[:1] == ['shim']:
        return shim(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('--state', required=True)
    p.add_argument('--root', required=True)
    p.add_argument('--trunk-version', required=True)
    p.add_argument('--enabled', default='true')
    p.set_defaults(func=prepare)
    p = sub.add_parser('build')
    p.add_argument('--state', required=True)
    p.add_argument('--root', required=True)
    p.add_argument('command', nargs=argparse.REMAINDER)
    p.set_defaults(func=build)
    for name, func in (('finish', finish), ('replay', replay), ('check-names', check_names)):
        p = sub.add_parser(name)
        p.add_argument('--root', required=True)
        p.add_argument('--out', required=True)
        if name == 'finish':
            p.add_argument('--state', required=True)
        if name == 'replay':
            p.add_argument('--wasm-opt', default='', help='a wasm-opt to run instead of downloading Binaryen')
        p.set_defaults(func=func)
    args = parser.parse_args(argv)
    if getattr(args, 'command', None) and args.command[0] == '--':
        args.command = args.command[1:]
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

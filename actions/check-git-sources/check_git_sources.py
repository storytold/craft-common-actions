#!/usr/bin/env python3
"""Check that a Cargo workspace builds only from the sources its Cargo.lock names, and that every
git dependency in it comes from an allowed place (by default github.com/storytold).

Fails when:
  - the workspace is outside the job's checkout, also through a link;
  - Cargo.lock is missing;
  - .cargo/config.toml or the legacy .cargo/config, in the workspace or a folder above it up to the
    top of the checkout, replaces, patches or overrides a source (none of that shows up in
    Cargo.lock, so the lock file alone would not tell) or includes another file;
  - Cargo.lock names a git source outside the allowed prefix;
  - Cargo.lock is out of date with the manifests (`cargo metadata --locked`), or that cannot be
    checked: rustup has no usable toolchain, or cargo does not finish in time;
  - the cargo, rustup or rustc that would run is inside the checkout.

Usage: check_git_sources.py [--directory DIR] [--allowed-prefix PREFIX] [--metadata-seconds SECONDS]
The cargo binary is $CARGO, or `cargo` on PATH. When it is rustup's, the toolchain the workspace
builds with is installed or updated first.

cargo looks for its config in the current directory and the folders above it, wherever the manifest
is (https://doc.rust-lang.org/cargo/reference/config.html#hierarchical-structure). Every program
therefore runs in a new, empty folder outside the checkout, where no config of the checkout applies.
"""
import argparse
import contextlib
import filecmp
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rust-channel"))
import channel  # noqa: E402

DEFAULT_PREFIX = "git+https://github.com/storytold/"
CONFIGS = (".cargo/config", ".cargo/config.toml")
INSTALL_SECONDS = 120
QUERY_SECONDS = 30
# For the installation and every query of rustup together.
TOOLCHAIN_SECONDS = 180


class CheckError(Exception):
    """Cargo.lock cannot be checked, or is out of date; the message is the check's problem."""


def checkout_of(root):
    """The top folder of the checkout: GITHUB_WORKSPACE, or outside a job the folder with .git, else
    the workspace. A workspace outside GITHUB_WORKSPACE is refused."""
    folders = (root, *root.parents)
    if os.environ.get("GITHUB_WORKSPACE"):
        checkout = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
        if checkout not in folders:
            raise CheckError(f"the working directory {root} is outside the checkout {checkout}")
        return checkout
    return next((folder for folder in folders if (folder / ".git").exists()), root)


def config_problems(root, checkout):
    problems = []
    # The app's build runs in the workspace, so it reads the config of the folders above it too.
    folders = [folder for folder in (root, *root.parents) if folder.is_relative_to(checkout)]
    for path in [folder / name for folder in folders for name in CONFIGS]:
        if not path.is_file():
            continue
        name = Path(os.path.relpath(path, root)).as_posix()
        try:
            config = tomllib.loads(path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            problems.append(f"{name} is not valid TOML: {error}")
            continue
        # Parsed rather than grepped: TOML has many spellings of one key.
        replaced = sorted(source_name for source_name, source in config.get("source", {}).items()
                          if isinstance(source, dict) and "replace-with" in source)
        if replaced:
            problems.append(f"{name} replaces the source {', '.join(replaced)}")
        if "patch" in config:
            problems.append(f"{name} patches dependencies ([patch])")
        if "paths" in config:
            problems.append(f"{name} overrides dependencies with local paths (paths = ...)")
        if "include" in config:
            problems.append(f"{name} includes other config files (include = ...)")
    return problems


def lock_problems(root, prefix):
    try:
        lock = tomllib.loads((root / "Cargo.lock").read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        return [f"Cargo.lock is not valid TOML: {error}"]
    outside = sorted({package["source"] for package in lock.get("package", [])
                      if isinstance(package.get("source"), str)
                      and package["source"].startswith("git+")
                      and not package["source"].startswith(prefix)})
    return [f"git dependency outside {prefix.removeprefix('git+')}: {source}" for source in outside]


def run(command, seconds, **options):
    """`subprocess.run`, whose limit also ends the processes the command started: one left behind
    could keep downloading. On Linux and macOS that is the command's process group. On Windows it is
    the processes taskkill still finds below the command, which leaves out the children of one that
    has already exited."""
    with subprocess.Popen(command, start_new_session=os.name != "nt", **options) as process:
        try:
            stdout, stderr = process.communicate(timeout=seconds)
        except BaseException:
            if os.name == "nt":
                # Windows looks for it in the current directory first, which is the empty folder.
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                process.kill()
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def inside(path, checkout):
    """Whether a path is in the checkout as written, with its folder's links followed, or its own too."""
    return any(place.is_relative_to(checkout)
               for place in (Path(os.path.normpath(path)), path.parent.resolve() / path.name, path.resolve()))


def program(name, checkout):
    """The path of a program, or None. One in the checkout is refused."""
    path = shutil.which(name)
    if path and inside(Path(path).absolute(), checkout):
        raise CheckError(f"{name} is not run from {path}, which is in the checkout")
    return path


def is_proxy(cargo, rustup):
    """Whether this cargo is rustup's, which is a link to rustup or a copy of it."""
    return os.path.samefile(cargo, rustup) or filecmp.cmp(cargo, rustup, shallow=False)


def usable_toolchain(root, rustup):
    """Installs or updates the toolchain cargo would use in the workspace. Returns the first of it,
    rustup's default and stable whose cargo and rustc start, and those before it."""
    end = time.monotonic() + TOOLCHAIN_SECONDS

    def query(*args):
        """What rustup prints, or None when it fails or takes too long."""
        try:
            result = run([rustup, *args], max(0, min(QUERY_SECONDS, end - time.monotonic())),
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout if result.returncode == 0 else None

    # As in rustup, a job that sets the variable does not have rust-toolchain.toml read.
    wanted = os.environ.get("RUSTUP_TOOLCHAIN")
    if not wanted:
        try:
            wanted = channel.resolve(channel.find(root), "", "", "")[0]
        except SystemExit as error:
            raise CheckError(str(error)) from error
    names = [name for name in dict.fromkeys([wanted, *(query("default") or "").split()[:1], "stable"]) if name]
    # An older cargo than the app builds with can fail to read a newer manifest or lock file. A job
    # still gets the check when static.rust-lang.org is slow or its network access leaves it out.
    try:
        installed = run([rustup, "toolchain", "install", names[0], "--profile", "minimal", "--no-self-update"],
                        INSTALL_SECONDS).returncode == 0
    except subprocess.TimeoutExpired:
        installed = False
    if not installed:
        print(channel.escaped(f"::warning::rustup could not install or update {names[0]}, "
                              "so the check needs a toolchain that is already installed"), flush=True)
    for index, name in enumerate(names):
        # `rustup run` fails for a toolchain that is not installed. The cargo and rustc on PATH are
        # rustup's proxies, and they install it.
        if all(query("run", name, tool, "--version") is not None for tool in ("cargo", "rustc")):
            return name, names[:index]
    raise CheckError(f"No installed Rust toolchain can check Cargo.lock (tried {', '.join(names)})")


def check_lock(root, checkout, seconds):
    """Runs `cargo metadata --locked` in the current directory, a new folder."""
    # cargo looks for a config above this folder, and in its home.
    home = Path(os.environ.get("CARGO_HOME") or os.path.expanduser("~/.cargo")).absolute()
    for folder in (Path.cwd(), *(home for name in ("config", "config.toml") if (home / name).is_file())):
        if inside(folder, checkout):
            raise CheckError(f"cargo would read a config of the checkout, because {folder} is in it")
    name = os.environ.get("CARGO") or "cargo"
    cargo, rustup = program(name, checkout), program("rustup", checkout)
    if cargo is None:
        raise CheckError(f"cargo not found ({name})")
    # cargo starts these, and reads each variable under both names. An empty first one still counts:
    # it turns the wrapper off.
    for variable in ("RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"):
        program(os.environ.get(variable, os.environ.get(f"CARGO_BUILD_{variable}")) or "rustc", checkout)
    environment, using = dict(os.environ), ""
    if rustup and is_proxy(cargo, rustup):
        environment["RUSTUP_TOOLCHAIN"], unusable = usable_toolchain(root, rustup)
        using = f" with the {environment['RUSTUP_TOOLCHAIN']} toolchain"
        skipped = f" (not usable: {', '.join(unusable)})" if unusable else ""
        print(channel.escaped(f"Checking Cargo.lock{using}{skipped}"), flush=True)
    try:
        result = run([cargo, "metadata", "--locked", "--format-version", "1", "--manifest-path", str(root / "Cargo.toml")],
                     seconds, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except subprocess.TimeoutExpired:
        raise CheckError(f"cargo metadata --locked did not finish within {seconds:g} seconds{using}, "
                         "so Cargo.lock was not checked") from None
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise CheckError(f"Cargo.lock is out of date with the manifests (cargo metadata --locked failed{using})"
                         + (f": {detail[-1]}" if detail else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--directory", default=".", help="the workspace root (default: .)")
    parser.add_argument("--allowed-prefix", default=DEFAULT_PREFIX,
                        help=f"the Cargo.lock source prefix git dependencies must have (default: {DEFAULT_PREFIX})")
    parser.add_argument("--metadata-seconds", type=float, default=300,
                        help="how long cargo metadata may take, its git fetches included (default: 300)")
    args = parser.parse_args(argv)
    root = Path(args.directory).resolve()
    if not args.allowed_prefix.startswith("git+") or "\n" in args.allowed_prefix or "\r" in args.allowed_prefix:
        parser.error("--allowed-prefix must be one line starting with git+")

    try:
        checkout = checkout_of(root)
        if not (root / "Cargo.lock").is_file():
            raise CheckError("Cargo.lock is missing")
        problems = config_problems(root, checkout) + lock_problems(root, args.allowed_prefix)
        if not problems:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, contextlib.chdir(folder):
                check_lock(root, checkout, args.metadata_seconds)
    except CheckError as error:
        problems = [str(error)]

    for problem in problems:
        print(channel.error_line(problem))
    if problems:
        return 1
    print(channel.escaped(f"Git dependencies all come from {args.allowed_prefix.removeprefix('git+')}, and Cargo.lock is up to date"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

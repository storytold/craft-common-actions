#!/usr/bin/env python3
"""Check that a Cargo workspace builds only from the sources its Cargo.lock names, and that every
git dependency in it comes from an allowed place (by default github.com/storytold).

Fails when:
  - Cargo.lock is missing;
  - .cargo/config.toml or the legacy .cargo/config replaces, patches or overrides a source
    (none of that shows up in Cargo.lock, so the lock file alone would not tell);
  - Cargo.lock names a git source outside the allowed prefix;
  - Cargo.lock is out of date with the manifests (`cargo metadata --locked`), or that cannot be
    checked: rustup has no usable toolchain installed, or cargo does not finish in time.

Usage: check_git_sources.py [--directory DIR] [--allowed-prefix PREFIX] [--metadata-seconds SECONDS]
The cargo binary is $CARGO, or `cargo` on PATH. rustup's cargo runs with a toolchain that is
already installed; this script installs none.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import deadline

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rust-channel"))
import channel  # noqa: E402

DEFAULT_PREFIX = "git+https://github.com/storytold/"
CONFIGS = (".cargo/config", ".cargo/config.toml")
RUSTUP_SECONDS = 30


class ToolchainError(Exception):
    """No toolchain to run cargo with; the message is the check's problem."""


def config_problems(root):
    problems = []
    for name in CONFIGS:
        path = root / name
        if not path.is_file():
            continue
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


def workspace_channel(root):
    """The channel of the nearest rust-toolchain.toml, as rust-channel/install.sh finds it, or ""."""
    directory = root.resolve()
    file = next((folder / "rust-toolchain.toml" for folder in (directory, *directory.parents)
                 if (folder / "rust-toolchain.toml").is_file()), directory / "rust-toolchain.toml")
    try:
        name = channel.resolve(file, "", "", "")[0]
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ToolchainError(f"rust-toolchain.toml is not valid TOML: {error}") from error
    if not isinstance(name, str) or name.startswith("-"):
        raise ToolchainError(f"rust-toolchain.toml names no usable channel: {name!r}")
    return name


def rustup_output(rustup, *args):
    """What rustup prints, or None when it fails or takes longer than RUSTUP_SECONDS."""
    try:
        result = deadline.run([rustup, *args], RUSTUP_SECONDS, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def candidate_toolchains(root, rustup):
    # As in rustup, a job that sets the variable does not have rust-toolchain.toml read.
    yield os.environ.get("RUSTUP_TOOLCHAIN")
    yield workspace_channel(root)
    yield from (rustup_output(rustup, "default") or "").split()[:1]
    yield "stable"


def installed_toolchain(root, rustup):
    """The toolchain cargo runs with, the first candidate that is installed and whose cargo and rustc
    start, and the candidates before it."""
    tried = []
    for name in candidate_toolchains(root, rustup):
        if not name or name in tried:
            continue
        # `rustup run` fails for a toolchain that is not installed. The cargo and rustc on PATH are
        # rustup's proxies, and they install it.
        if all(rustup_output(rustup, "run", name, tool, "--version") is not None for tool in ("cargo", "rustc")):
            return name, tried
        tried.append(name)
    raise ToolchainError(f"No installed Rust toolchain can check Cargo.lock (tried {', '.join(tried)})")


def is_proxy(cargo, rustup):
    """Whether this cargo is rustup's: a link to rustup, or a copy that rustup keeps beside itself."""
    path = shutil.which(cargo)
    return path is not None and (os.path.samefile(path, rustup) or os.path.samefile(Path(path).parent, Path(rustup).parent))


def metadata_problem(root, seconds):
    cargo = os.environ.get("CARGO") or "cargo"
    environment = dict(os.environ)
    using = ""
    rustup = shutil.which("rustup")
    if rustup and shutil.which(cargo):
        # Only newer releases of rustup read this one.
        environment["RUSTUP_AUTO_INSTALL"] = "0"
        try:
            toolchain, unusable = installed_toolchain(root, rustup)
        except ToolchainError as error:
            # A cargo that did not come from rustup works without a toolchain of rustup's.
            if is_proxy(cargo, rustup):
                return str(error)
        else:
            # Naming the toolchain keeps rustup from reading rust-toolchain.toml, so cargo and the
            # rustc it starts install neither the file's channel nor its components.
            environment["RUSTUP_TOOLCHAIN"] = toolchain
            if is_proxy(cargo, rustup):
                using = f" with the {toolchain} toolchain"
                print(f"Checking Cargo.lock{using}" + (f" (not usable: {', '.join(unusable)})" if unusable else ""), flush=True)
    try:
        result = deadline.run([cargo, "metadata", "--locked", "--format-version", "1"], seconds, cwd=root, env=environment,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        return f"cargo not found ({cargo})"
    except subprocess.TimeoutExpired:
        return f"cargo metadata --locked did not finish within {seconds:g} seconds{using}, so Cargo.lock was not checked"
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        return f"Cargo.lock is out of date with the manifests (cargo metadata --locked failed{using})" + (
            f": {detail[-1]}" if detail else "")
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--directory", default=".", help="the workspace root (default: .)")
    parser.add_argument("--allowed-prefix", default=DEFAULT_PREFIX,
                        help=f"the Cargo.lock source prefix git dependencies must have (default: {DEFAULT_PREFIX})")
    parser.add_argument("--metadata-seconds", type=float, default=300,
                        help="how long cargo metadata may take, its git fetches included (default: 300)")
    args = parser.parse_args(argv)
    root = Path(args.directory)
    if not args.allowed_prefix.startswith("git+") or "\n" in args.allowed_prefix or "\r" in args.allowed_prefix:
        parser.error("--allowed-prefix must be one line starting with git+")

    if not (root / "Cargo.lock").is_file():
        problems = ["Cargo.lock is missing"]
    else:
        problems = config_problems(root) + lock_problems(root, args.allowed_prefix)
        if not problems:
            problem = metadata_problem(root, args.metadata_seconds)
            problems = [problem] if problem else []

    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    for problem in problems:
        print(f"::error::{problem}" if annotate else f"error: {problem}")
    if problems:
        return 1
    print(f"Git dependencies all come from {args.allowed_prefix.removeprefix('git+')}, and Cargo.lock is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())

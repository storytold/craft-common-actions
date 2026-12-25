#!/usr/bin/env python3
"""Check that a Cargo workspace builds only from the sources its Cargo.lock names, and that every
git dependency in it comes from an allowed place (by default github.com/storytold).

Fails when:
  - Cargo.lock is missing;
  - .cargo/config.toml or the legacy .cargo/config replaces, patches or overrides a source
    (none of that shows up in Cargo.lock, so the lock file alone would not tell), names a credential
    provider, includes another file, or sets PATH or a dynamic loader's variable;
  - Cargo.lock names a git source outside the allowed prefix;
  - Cargo.lock is out of date with the manifests (`cargo metadata --locked`), or that cannot be
    checked: rustup has no usable toolchain installed, or cargo does not finish in time;
  - rust-toolchain.toml names something other than a release channel, or the cargo, rustup or rustc
    that would run is inside the checkout.

Usage: check_git_sources.py [--directory DIR] [--allowed-prefix PREFIX] [--metadata-seconds SECONDS]
       check_git_sources.py --programs-only [--directory DIR]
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


class RefusedError(ToolchainError):
    """The checkout names a toolchain or holds a program that must not be used."""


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
        # A credential provider is a program that cargo runs, and an included file is not read here.
        registries = config.get("registries", {})
        tables = [config.get("registry"), *(registries.values() if isinstance(registries, dict) else ())]
        if "credential-alias" in config or any(
                key in table for table in tables if isinstance(table, dict)
                for key in ("credential-provider", "global-credential-providers")):
            problems.append(f"{name} names a credential provider")
        if "include" in config:
            problems.append(f"{name} includes other config files (include = ...)")
        # cargo sets these for the rustc it starts, which would find its libraries and programs there.
        searched = sorted(variable for variable in config.get("env", {})
                          if variable.upper() == "PATH" or variable.upper().startswith(("LD_", "DYLD_")))
        if searched:
            problems.append(f"{name} sets {', '.join(searched)} ([env])")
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
    """The channel of the toolchain file, as rust-channel/install.sh reads it, or ""."""
    try:
        return channel.resolve(channel.find(root), "", "", "")[0]
    except SystemExit as error:
        raise RefusedError(str(error)) from error


def located(name, root):
    """The path of the first program PATH finds, or None, and whether an absolute folder provides it."""
    folder, base = os.path.split(name)
    for entry in [folder] if folder else os.environ.get("PATH", "").split(os.pathsep):
        absolute = os.path.isabs(entry)
        # cargo and rustup run in `root`, so a relative folder is looked up there as well as here.
        for place in [entry] if absolute else [str(root.absolute() / entry), entry or os.curdir]:
            for suffix in ("", ".exe") if os.name == "nt" else ("",):
                file = f"{base}{suffix}"
                # On Windows a name without a folder is found in the current directory first.
                path = shutil.which(os.path.join(place, file)) if folder else shutil.which(file, path=place)
                if path:
                    return path, absolute and os.path.isabs(path)
    return None, False


def program(name, root):
    """The full path of a program, or None. One that a relative PATH entry, the current directory
    (which Windows searches first) or the checkout provides is refused."""
    path, absolute = located(name, root)
    if path is None:
        return None
    found = Path(path)
    checkouts = {base for folder in (root, os.environ.get("GITHUB_WORKSPACE")) if folder
                 for base in (Path(folder).absolute(), Path(folder).resolve())}
    # The path as written, its folder without links and its file without links.
    places = (Path(os.path.normpath(found)), found.parent.resolve() / found.name, found.resolve())
    if not absolute or any(place.is_relative_to(base) for place in places for base in checkouts):
        raise RefusedError(f"{name} is not run from {path}: it must be on an absolute PATH entry outside the checkout")
    return path


def rustup_output(rustup, *args):
    """What rustup prints, or None when it fails or takes longer than RUSTUP_SECONDS."""
    try:
        result = deadline.run([rustup, *args], RUSTUP_SECONDS, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def candidate_toolchains(root, rustup):
    # As in rustup, a job that sets the variable does not have rust-toolchain.toml read. The job sets
    # it, not the checkout, so it can name a custom toolchain or an absolute path, as rustup allows.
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
    return os.path.samefile(cargo, rustup) or os.path.samefile(Path(cargo).parent, Path(rustup).parent)


def metadata_problem(root, seconds):
    name = os.environ.get("CARGO") or "cargo"
    environment = dict(os.environ)
    # cargo starts rustc, and a Cargo config of the checkout can name another one, a wrapper or flags.
    # These variables come before the config, and an empty one means none. The job's own values stay.
    # https://doc.rust-lang.org/cargo/reference/environment-variables.html
    for variable, value in (("RUSTC", "rustc"), ("RUSTC_WRAPPER", ""), ("RUSTC_WORKSPACE_WRAPPER", ""), ("RUSTFLAGS", "")):
        # Cargo's own name for the setting (CARGO_BUILD_RUSTC) counts as the job's value too.
        environment[variable] = environment.get(variable) or environment.get(f"CARGO_BUILD_{variable}") or value
    using = ""
    try:
        cargo, rustup = program(name, root), program("rustup", root)
        for variable in ("RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"):
            if environment[variable]:
                program(environment[variable], root)
    except RefusedError as error:
        return str(error)
    if cargo is None:
        return f"cargo not found ({name})"
    if rustup:
        # Only newer releases of rustup read this one.
        environment["RUSTUP_AUTO_INSTALL"] = "0"
        try:
            toolchain, unusable = installed_toolchain(root, rustup)
        except ToolchainError as error:
            # A cargo that did not come from rustup works without a toolchain of rustup's, but the
            # rustc it starts can be rustup's, which reads the toolchain file itself.
            if isinstance(error, RefusedError) or is_proxy(cargo, rustup):
                return str(error)
        else:
            # Naming the toolchain keeps rustup from reading rust-toolchain.toml, so cargo and the
            # rustc it starts install neither the file's channel nor its components.
            environment["RUSTUP_TOOLCHAIN"] = toolchain
            if is_proxy(cargo, rustup):
                using = f" with the {toolchain} toolchain"
                skipped = f" (not usable: {', '.join(unusable)})" if unusable else ""
                print(channel.escaped(f"Checking Cargo.lock{using}{skipped}"), flush=True)
    try:
        result = deadline.run([cargo, "metadata", "--locked", "--format-version", "1"], seconds, cwd=root, env=environment,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        return f"cargo did not start ({cargo})"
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
    parser.add_argument("--programs-only", action="store_true",
                        help="only exit with 1 when cargo or rustup would run from the checkout")
    args = parser.parse_args(argv)
    root = Path(args.directory)
    if args.programs_only:
        try:
            for name in (os.environ.get("CARGO") or "cargo", "rustup"):
                program(name, root)
        except RefusedError:
            return 1
        return 0
    if not args.allowed_prefix.startswith("git+") or "\n" in args.allowed_prefix or "\r" in args.allowed_prefix:
        parser.error("--allowed-prefix must be one line starting with git+")

    if not (root / "Cargo.lock").is_file():
        problems = ["Cargo.lock is missing"]
    else:
        problems = config_problems(root) + lock_problems(root, args.allowed_prefix)
        if not problems:
            problem = metadata_problem(root, args.metadata_seconds)
            problems = [problem] if problem else []

    for problem in problems:
        print(channel.error_line(problem))
    if problems:
        return 1
    print(channel.escaped(f"Git dependencies all come from {args.allowed_prefix.removeprefix('git+')}, and Cargo.lock is up to date"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

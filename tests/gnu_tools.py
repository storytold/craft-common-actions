"""Stand-ins for the GNU and util-linux tools that Linux scripts call, for a computer without them.

A test that runs such a script calls `add_missing(folder, name, ...)` and puts the folder first on
PATH. Where the computer has the real tool, nothing is added and the script runs that one. Each
stand-in knows only the options that the scripts here use, and refuses the others.
"""
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import time

# A call that succeeds only with the real tool.
PROBES = {
    "cp": ("cp", "--version"),
    "flock": ("flock", "--version"),
    "ln": ("ln", "--version"),
    "realpath": ("realpath", "-m", "/"),
    "stat": ("stat", "-Lc", "%a", "/"),
}


def missing(name):
    try:
        return subprocess.run(PROBES[name], capture_output=True).returncode != 0
    except FileNotFoundError:
        return True


def add_missing(folder, *names):
    """Write a stand-in into `folder` for each tool that this computer does not have."""
    for name in names:
        if missing(name):
            tool = Path(folder, name)
            tool.unlink(missing_ok=True)
            tool.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -B "{Path(__file__).resolve()}" {name} "$@"\n')
            tool.chmod(0o755)


def cp(args):
    if args[:2] == ["-dr", "--no-preserve=ownership"]:
        os.execv("/bin/cp", ["cp", "-RP", *args[2:]])
    if args[:3] == ["--remove-destination", "-P", "-t"]:
        folder, *files = args[3:]
        for file in files:
            Path(folder, Path(file).name).unlink(missing_ok=True)
        os.execv("/bin/cp", ["cp", "-P", *files, folder])
    if any(arg.startswith("--") for arg in args):
        sys.exit(f"cp: no stand-in for {args}")
    os.execv("/bin/cp", ["cp", *args])


def flock(args):
    """`flock [-w SECONDS] FD`: lock a file the calling shell has open; the lock stays with the shell."""
    deadline = None
    if args[:1] == ["-w"]:
        deadline = time.monotonic() + float(args[1])
        args = args[2:]
    [descriptor] = args
    while True:
        try:
            fcntl.flock(int(descriptor), fcntl.LOCK_EX | (0 if deadline is None else fcntl.LOCK_NB))
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                sys.exit(1)
            time.sleep(0.01)


def ln(args):
    """`ln -T FILE NAME`: a hard link that never goes into a folder called NAME."""
    option, file, name = args
    if option != "-T":
        sys.exit(f"ln: no stand-in for {args}")
    try:
        os.link(file, name)
    except OSError as error:
        sys.exit(f"ln: {error}")


def realpath(args):
    """`realpath [-m] [--] PATH`: only -m accepts a path that does not exist."""
    strict = "-m" not in args
    [path] = [arg for arg in args if arg not in ("-m", "--")]
    try:
        print(os.path.realpath(path, strict=strict))
    except OSError as error:
        sys.exit(f"realpath: {error}")


def stat(args):
    """`stat -Lc %a PATH`: the permissions in octal."""
    option, form, path = args
    if (option, form) != ("-Lc", "%a"):
        sys.exit(f"stat: no stand-in for {args}")
    print(f"{os.stat(path).st_mode & 0o7777:o}")


if __name__ == "__main__":
    {"cp": cp, "flock": flock, "ln": ln, "realpath": realpath, "stat": stat}[sys.argv[1]](sys.argv[2:])

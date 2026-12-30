"""The parts of handover.sh that read Cargo's metadata and the file times of the workspace.

  folders <restored-build>  read `cargo metadata` from stdin and print the target and build folders
                            that exist, one on each line. Fail if one of them holds files, unless
                            restored-build is true
  record <times>            write the time of each workspace file and folder that is not OLD. Leave
                            out the build folders, read from stdin as `folders` prints them
  apply <times>             give the files and folders in the list these times again

The only caller is handover.sh, which checks the arguments.
The lists are UTF-8, which is not Python's default for stdin and stdout on Windows.
"""
import json
import os
from pathlib import Path
import sys

OLD = 978307200 * 10**9  # 2001-01-01 in nanoseconds, the time that handover.sh prepare sets


def folders(restored_build):
    """Print existing Cargo output folders. Refuse populated folders unless restored_build is true."""
    metadata = json.load(sys.stdin.buffer)
    for key in ("target_directory", "build_directory"):
        folder = metadata.get(key)
        if folder and Path(folder).is_dir():
            if restored_build != "true" and any(Path(folder).iterdir()):
                sys.exit(f"::error::{folder} already holds a build")
            sys.stdout.buffer.write(f"{folder}\n".encode())


def record(output):
    """Save workspace file and folder times, leaving out build folders and the old time."""
    build_folders = [os.stat(line) for line in sys.stdin.buffer.read().decode().split("\n") if line]
    times = {}

    def add(path):
        time = os.lstat(path).st_mtime_ns
        if time != OLD:
            times[Path(path).as_posix()] = time

    def fail(error):
        raise error

    add(".")
    for parent, directories, files in os.walk(".", onerror=fail):
        directories[:] = [name for name in directories
                          if not any(os.path.samestat(os.lstat(os.path.join(parent, name)), folder)
                                     for folder in build_folders)]
        for name in directories + files:
            add(os.path.join(parent, name))
    Path(output).write_text(json.dumps(times), encoding="utf-8")
    print(f"recorded the times of {len(times)} files and folders")


def apply(source):
    """Restore recorded times, skipping paths missing from this checkout and links on systems
    that cannot set the time of a link itself."""
    links = os.utime in os.supports_follow_symlinks
    for path, time in json.loads(Path(source).read_text(encoding="utf-8")).items():
        # The other job can have files that no commit holds, such as the names of Git packs. Cargo
        # reads the time of a link's target, which has its own entry.
        if os.path.lexists(path) and (links or not os.path.islink(path)):
            os.utime(path, ns=(time, time), **({"follow_symlinks": False} if links else {}))


if __name__ == "__main__":
    {"folders": folders, "record": record, "apply": apply}[sys.argv[1]](sys.argv[2])

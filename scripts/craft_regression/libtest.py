"""Run exact named checks from a Rust test binary built by an existing CI job."""

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .manifest import Invalid, require


def check(binary, work, cases, evidence):
    if not cases or any(not name or name.startswith("-") or not name.isprintable() for name in cases):
        raise Invalid("Rust test names must be nonempty, printable, and must not start with '-'")
    if os.name == "nt":
        # Windows can interpret batch files with a shell even when subprocess is shell-free.
        require(binary.suffix.lower() == ".exe", "Windows Rust test binaries must have an .exe extension")

    # Artifacts extracted by workflow runners can lose their execute bit. Keep
    # the staged bytes and metadata untouched.
    executable = Path(tempfile.mkdtemp(prefix="libtest-", dir=work.resolve())) / binary.name
    shutil.copyfile(binary, executable)
    executable.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    inventory = subprocess.run([executable, "--list"], check=True, capture_output=True, text=True)
    # Resolve requests to names reported by the compiled harness.
    listed_names = {}
    for line in inventory.stdout.splitlines():
        if line.endswith(": test"):
            name = line.removesuffix(": test")
            listed_names[name] = name
    missing = set(cases) - listed_names.keys()
    require(not missing, f"compiled test binary is missing {', '.join(sorted(missing))}")

    results = []
    for requested in cases:
        name = listed_names[requested]
        started = time.monotonic()
        reply = subprocess.run([executable, "--exact", "--color", "never", "--", name],
                               check=False, capture_output=True, text=True)
        print(reply.stdout, end="")
        print(reply.stderr, file=sys.stderr, end="")
        successes = {f"test {name} ... ok", f"test {name} - should panic ... ok"}
        passed = reply.returncode == 0 and not successes.isdisjoint(reply.stdout.splitlines())
        results.append({"test": name, "passed": passed, "seconds": round(time.monotonic() - started, 6)})
        (evidence / "rust-tests.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    failed = [row["test"] for row in results if not row["passed"]]
    require(not failed, f"Rust checks failed: {', '.join(failed)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("tests", nargs="+")
    args = parser.parse_args()
    try:
        require(len(set(args.tests)) == len(args.tests), "duplicate Rust test names")
        check(args.binary, args.work, args.tests, Path(os.environ["CRAFT_REGRESSION_EVIDENCE"]))
        verdict = {"version": 1, "status": "passed"}
    except (Invalid, OSError, ValueError, subprocess.SubprocessError) as error:
        verdict = {"version": 1, "status": "failed", "message": str(error)}
    Path(os.environ["CRAFT_REGRESSION_RESULT"]).write_text(json.dumps(verdict) + "\n", encoding="utf-8")
    return int(verdict["status"] == "failed")


if __name__ == "__main__":
    sys.exit(main())

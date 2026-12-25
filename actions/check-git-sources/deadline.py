#!/usr/bin/env python3
"""Run a command with a time limit, on every runner (macOS has no `timeout` command).

Usage: deadline.py SECONDS COMMAND [ARGUMENT ...]
Exits with the command's status, or with 124 when the limit ended it, as `timeout` does.
"""
import os
import signal
import subprocess
import sys


def stop(process):
    """Ends the command and the processes it started: a child left behind could keep downloading."""
    if os.name == "nt":
        # By its full path: Windows looks for a bare name in the current directory, which can be the
        # checkout, before its system folder.
        taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        subprocess.run([taskkill, "/T", "/F", "/PID", str(process.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run(command, seconds, **options):
    """`subprocess.run` that also ends the command's children when it raises TimeoutExpired."""
    with subprocess.Popen(command, start_new_session=os.name != "nt", **options) as process:
        try:
            stdout, stderr = process.communicate(timeout=seconds)
        except BaseException:
            stop(process)
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def main(argv):
    seconds, *command = argv
    try:
        status = run(command, float(seconds)).returncode
    except subprocess.TimeoutExpired:
        print(f"{command[0]} did not finish within {seconds} seconds", file=sys.stderr)
        return 124
    # A command ended by a signal has a negative status here and 128 + the signal in a shell.
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Run a regression adapter against a private, read-only macOS disk image."""

import argparse
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .manifest import file_identity, file_within, relative_path, require


@contextmanager
def mounted_disk_image(image, work):
    image = image.resolve(strict=True)
    require(image.is_file() and image.suffix.lower() == ".dmg", "macOS candidate must be a regular DMG file")
    work = work.resolve(strict=True)
    # A private copy prevents hdiutil from reusing a developer's existing mount.
    private_image = work / "candidate.dmg"
    with image.open("rb") as source, private_image.open("xb") as destination:
        original = file_identity(os.fstat(source.fileno()))
        shutil.copyfileobj(source, destination, length=1024 * 1024)
        require(original == file_identity(os.fstat(source.fileno())) == file_identity(image.stat()),
                "staged DMG changed while copying it for the regression run")
    mount = Path(tempfile.mkdtemp(prefix="craft-regression-dmg-", dir=work.parent))
    try:
        # The runner has already checked the staged SHA-256. A second disk-image
        # checksum on attach can time out on busy workers.
        subprocess.run(
            ["/usr/bin/hdiutil", "attach", "-noverify", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", mount, private_image],
            check=True, timeout=30,
        )
        yield mount
    finally:
        with defer_interrupt():
            # Locate this clone even if attach timed out after creating a device.
            # Cleanup commands have their own deadlines and must survive the adapter group's SIGTERM.
            listing = subprocess.check_output(["/usr/bin/hdiutil", "info", "-plist"], timeout=10, start_new_session=True)
            for item in plistlib.loads(listing).get("images", []):
                if item.get("image-path") == str(private_image):
                    device = next((entry["dev-entry"] for entry in item.get("system-entities", [])
                                   if re.fullmatch(r"/dev/disk[0-9]+", entry.get("dev-entry", ""))), None)
                    require(device is not None, "could not identify the private regression disk device")
                    # Eject this private read-only clone even if a test left a file open.
                    subprocess.run(["/usr/bin/hdiutil", "detach", "-force", device], check=True, timeout=15, start_new_session=True)
                    break
            mount.rmdir()


def interrupt(_signum, _frame):
    raise InterruptedError("macOS regression adapter was terminated")


@contextmanager
def defer_interrupt():
    requested = False

    def remember_interrupt(_signum, _frame):
        nonlocal requested
        requested = True

    previous = signal.signal(signal.SIGTERM, remember_interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
    if requested:
        interrupt(signal.SIGTERM, None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("bundle")
    parser.add_argument("revision_key")
    parser.add_argument("revision")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error("an adapter command is required")

    result = Path(os.environ["CRAFT_REGRESSION_RESULT"])
    signal.signal(signal.SIGTERM, interrupt)
    try:
        bundle_path = relative_path(args.bundle, "macOS bundle")
        with mounted_disk_image(args.image, args.work) as mount:
            root = mount.resolve(strict=True)
            bundle = (root / bundle_path).resolve(strict=True)
            require(root in bundle.parents and bundle.is_dir(), "macOS bundle must be inside the staged DMG")
            info = plistlib.loads(file_within(bundle, bundle / "Contents/Info.plist", "macOS build info").read_bytes())
            if info.get(args.revision_key) != args.revision:
                raise ValueError("macOS bundle build commit differs from the candidate checkout")
            env = dict(os.environ, CRAFT_REGRESSION_BUNDLE=str(bundle), CRAFT_REGRESSION_FIXTURE=str(args.fixture))
            return subprocess.call(args.command, env=env)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        verdict = {"version": 1, "status": "failed", "message": str(error)}
        result.write_text(json.dumps(verdict) + "\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())

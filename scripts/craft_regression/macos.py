"""Run a regression adapter against a private, read-only macOS disk image."""

import argparse
import json
import os
import plistlib
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def mounted_disk_image(image, work):
    # Cloning prevents hdiutil from reusing a developer's existing mount of this DMG.
    private_image = work.resolve() / "candidate.dmg"
    subprocess.run(["/bin/cp", "-c", image, private_image], check=True, timeout=30)
    mount = Path(tempfile.mkdtemp(prefix="craft-regression-dmg-", dir=work.resolve().parent))
    try:
        # The runner has already checked the staged SHA-256. A second disk-image
        # checksum on attach can time out on busy workers.
        subprocess.run(
            ["hdiutil", "attach", "-noverify", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", mount, private_image],
            check=True, timeout=30,
        )
        yield mount
    finally:
        # Locate this clone even if attach timed out after creating a device.
        listing = subprocess.check_output(["hdiutil", "info", "-plist"], timeout=10)
        for item in plistlib.loads(listing)["images"]:
            if item["image-path"] == str(private_image):
                device = item["system-entities"][0]["dev-entry"]
                # The image is a private read-only clone. Eject it even if a
                # terminated test left a process holding a file open.
                subprocess.run(["hdiutil", "detach", "-force", device], check=True, timeout=15)
                break
        mount.rmdir()


def interrupt(_signum, _frame):
    raise InterruptedError("macOS regression adapter was terminated")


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
        with mounted_disk_image(args.image, args.work) as mount:
            bundle = mount / args.bundle
            info = plistlib.loads((bundle / "Contents" / "Info.plist").read_bytes())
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

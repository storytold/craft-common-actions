"""Check an unsigned browser ZIP before it enters the nightly release handoff."""

import stat
import sys
import zipfile
from pathlib import Path


def validate(archive: Path, root: str, fonts: Path) -> None:
    files = set()
    seen = set()
    with zipfile.ZipFile(archive) as package:
        for entry in package.infolist():
            name = entry.filename.removesuffix("/")
            parts = name.split("/")
            expected_kind = stat.S_IFDIR if entry.is_dir() else stat.S_IFREG
            kind = stat.S_IFMT(entry.external_attr >> 16) if entry.create_system == 3 else 0
            if (
                parts[0] != root
                or any(part in ("", ".", "..") for part in parts)
                or "\\" in name
                or ":" in name
                or kind not in (0, expected_kind)
                or name in seen
            ):
                raise ValueError("browser ZIP contains a duplicate or unsafe member")
            seen.add(name)
            if not entry.is_dir():
                files.add(name)
    if f"{root}/index.html" not in files:
        raise ValueError("browser ZIP is missing its application entry point")
    for license_path in sorted((fonts / "fonts").glob("*/OFL.txt")):
        name = f"{root}/OFL-{license_path.parent.name}.txt"
        if name not in files:
            raise ValueError(f"browser ZIP is missing {name}")


if __name__ == "__main__":
    try:
        validate(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        sys.exit(str(exc))

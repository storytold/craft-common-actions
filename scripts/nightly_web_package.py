"""Check an unsigned browser ZIP before it enters the nightly release handoff."""

import stat
import sys
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath


def _check_site(archive: Path, root: str) -> tuple[set[str], set[str]]:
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
                or (len(parts) == 1 and not entry.is_dir())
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
    directories = seen - files
    for name in seen:
        directories.update(str(parent) for parent in PurePosixPath(name).parents)
    if files & directories:
        raise ValueError("browser ZIP uses a member as both a file and directory")
    return files, directories


def _portable_path(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def prepare(archive: Path, root: str, fonts: Path) -> None:
    """Keep the existing web package and add pinned craft-font notices it does not carry."""
    files, directories = _check_site(archive, root)
    portable = {}
    for name in files | directories:
        key = _portable_path(name)
        if key in portable:
            raise ValueError("browser ZIP has paths that collide on case-insensitive filesystems")
        portable[key] = name
    licenses = sorted((fonts / "fonts").glob("*/OFL.txt"))
    if not licenses:
        raise ValueError("pinned craft-fonts checkout is missing licence files")
    missing = []
    for license_path in licenses:
        family = license_path.parent.name
        if not family or any(ch in family for ch in "\\:"):
            raise ValueError("unexpected craft-fonts licence name")
        name = f"{root}/OFL-{family}.txt"
        if name in directories:
            raise ValueError("browser ZIP licence path is not a file")
        key = _portable_path(name)
        if key in portable and portable[key] != name:
            raise ValueError("browser ZIP licence path collides on case-insensitive filesystems")
        if name not in files:
            portable[key] = name
            missing.append((license_path, name))
    if missing:
        with zipfile.ZipFile(archive, "a", compression=zipfile.ZIP_DEFLATED) as package:
            for license_path, name in missing:
                package.write(license_path, name)


if __name__ == "__main__":
    try:
        prepare(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        sys.exit(str(exc))

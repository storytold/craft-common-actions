"""The font folder and font licenses of a FreeBSD nightly package.

id <app> <program>
    Prints the id of the font folder that the program reads: the 16 lowercase hexadecimal digits after
    "<app>-font-folder-id:" in it. Prints nothing for a program without a font folder; one with its
    fonts compiled in can hold "embedded" in place of the digits.
record <app> <folder> <list>
    Writes the SHA-256 and path of every file in <folder>, which holds the font folder and the font
    licenses in the layout of the package, to <list>.
check <app> <folder> <list>
    Fails unless <folder> holds exactly the files of <list>.
packages <app> <id file> <list> <archive>...
    Fails unless the program in each finished .tar.gz and .pkg reads the font folder whose id is in
    <id file>, and the archive holds exactly the font files and licenses of <list>. With an empty
    <id file> the program must read no font folder."""
import hashlib
import mmap
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def program_ids(app, program):
    with open(program, "rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        found = set(re.findall(re.escape(app).encode() + rb"-font-folder-id:([0-9a-f]{16})", data))
    return sorted(folder.decode() for folder in found)


def packaged_font_files(app, root):
    """The paths of the font folder and the font licenses in a package's prefix."""
    fonts, docs = root / f"libexec/{app}-nightly/fonts", root / f"share/doc/{app}-nightly"
    # With the folder itself, so that a link in its place is refused.
    return [*fonts.parent.glob(fonts.name), *fonts.rglob("*"), *docs.glob("OFL-*.txt")]


def digests(root, paths, where=""):
    """The SHA-256 of each file in paths, by its path below root."""
    files = {}
    for path in sorted(paths):
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"{where}{name} is not a regular file")
        if path.is_file():
            files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def record(root, listing):
    files = digests(root, root.rglob("*"))
    empty = [name for name in files if not (root / name).stat().st_size]
    if empty:
        raise ValueError(f"empty font files: {', '.join(empty)}")
    if not any(name.lower().endswith((".ttf", ".otf", ".ttc", ".otc")) for name in files):
        raise ValueError("the font folder holds no fonts")
    listing.write_text("".join(f"{digest}  {name}\n" for name, digest in files.items()), encoding="utf-8")


def check(root, paths, listing, where):
    """Compares the files in paths, which are below root, with the list that record wrote."""
    if not listing.is_file():
        raise ValueError(f"{where}: the build wrote no list of its font files")
    wanted = {}
    for line in listing.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        wanted[name] = digest
    found = digests(root, paths, f"{where}: ")
    problems = [f"missing {name}" for name in sorted(wanted.keys() - found.keys())]
    problems += [f"unexpected {name}" for name in sorted(found.keys() - wanted.keys())]
    problems += [f"changed {name}" for name in sorted(wanted.keys() & found.keys()) if wanted[name] != found[name]]
    if problems or not wanted:
        raise ValueError(f"{where}: the font files differ from those the build wrote: {', '.join(problems) or 'empty list'}")


def check_package(app, archive, wanted, listing):
    with tempfile.TemporaryDirectory() as temp:
        # tar reads a pkg(8) package too, and removes the leading / of its paths.
        subprocess.run(["tar", "-C", temp, "-xf", archive], check=True)
        root = Path(temp) / "usr/local" if archive.suffix == ".pkg" else Path(temp)
        ids = program_ids(app, root / f"libexec/{app}-nightly/gui")
        if ids != wanted:
            raise ValueError(f"{archive.name}: the program reads font folder {', '.join(ids) or 'none'}, not {', '.join(wanted) or 'none'}")
        if wanted:
            check(root, packaged_font_files(app, root), listing, archive.name)


def main(command, app, *paths):
    paths = [Path(path) for path in paths]
    if command == "id":
        for folder in program_ids(app, *paths):
            print(folder)
    elif command == "record":
        record(*paths)
    elif command == "check":
        root, listing = paths
        check(root, root.rglob("*"), listing, "font folder")
    elif command == "packages":
        id_file, listing, *archives = paths
        if not archives:
            raise ValueError("no package to check")
        for archive in archives:
            check_package(app, archive, id_file.read_text(encoding="utf-8").split(), listing)
    else:
        raise ValueError(f"unknown command {command}")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"::error::{error}")

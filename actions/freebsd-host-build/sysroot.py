#!/usr/bin/env python3
"""Make a FreeBSD sysroot and compiler wrappers on a Linux host, without a FreeBSD guest.

Usage: sysroot.py --arch x86_64|aarch64 --release 15.1 --root DIR [--env-file FILE] PACKAGE...

DIR/sysroot gets the headers and libraries of the release's base.txz and of the named packages with
the packages they depend on. DIR/cc and DIR/c++ run clang for the target with that sysroot, and the
Cargo, cc and pkg-config settings go to the env file (GITHUB_ENV) as NAME=value lines.

Every download is checked before it is extracted. base.txz has to match the release's MANIFEST,
fetched over HTTPS. The package catalog has to carry the signature of the key whose fingerprint
base.txz ships in /usr/share/keys/pkg, as pkg(8) checks it, and every package has to match its
checksum in the catalog.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

# FreeBSD's names for each Rust architecture: the release directory and the package ABI.
ARCHES = {"x86_64": ("amd64/amd64", "amd64"), "aarch64": ("arm64/aarch64", "aarch64")}
RELEASES = "https://download.freebsd.org/releases"
ARCHIVE = "https://archive.freebsd.org/old-releases"
PACKAGES = "https://pkg.freebsd.org"
BASE_MEMBERS = ("./lib", "./usr/lib", "./usr/include", "./usr/libdata", "./usr/share/keys")
# pkg(8)'s base32 alphabet (pkg_checksum.c).
BASE32 = "ybndrfg8ejkmcpqxot1uwisza345h769"


class SysrootError(Exception):
    """A problem reported as one line."""


def release_version(value):
    """The release number of a freebsd-release input: 15.1, 15.1-RELEASE and 15.1-STABLE are 15.1."""
    match = re.fullmatch(r"(\d+)\.(\d+)(-RELEASE|-STABLE)?", value)
    if not match:
        raise SysrootError(f"{value!r} is not a FreeBSD release such as 15.1")
    return f"{match[1]}.{match[2]}"


def fetch(url, destination, missing_ok=False):
    """Download url to destination. Return False for HTTP 404 when missing_ok, else raise."""
    partial = Path(f"{destination}.part")
    result = subprocess.run(
        ["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--retry", "4", "--retry-all-errors",
         "--connect-timeout", "20", "--speed-limit", "20000", "--speed-time", "60", "--max-time", "900",
         "-w", "%{http_code}", "-o", str(partial), url], stdout=subprocess.PIPE, text=True, check=False)
    if result.returncode == 0:
        partial.replace(destination)
        return True
    partial.unlink(missing_ok=True)
    if missing_ok and result.returncode == 22 and result.stdout.strip().endswith("404"):
        return False
    raise SysrootError(f"could not fetch {url} (curl exit {result.returncode})")


def sha256(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def package_checksum(path):
    """pkg(8)'s checksum version 2: BLAKE2b in base32, five bits at a time from the low end."""
    with open(path, "rb") as file:
        digest = hashlib.file_digest(file, hashlib.blake2b).digest()
    number, length = int.from_bytes(digest, "little"), (len(digest) * 8 + 4) // 5
    return "2$" + "".join(BASE32[number >> 5 * index & 31] for index in range(length))


def check_package(path, expected):
    """Compare a package with its catalog checksum: "2$<base32>", or a plain SHA-256."""
    if expected.startswith("2$"):
        return package_checksum(path) == expected
    return re.fullmatch(r"[0-9a-f]{64}", expected) is not None and sha256(path) == expected


def extract(archive, destination, *arguments):
    """Extract with tar, which prints a line for each archive with absolute members: show it on failure only."""
    result = subprocess.run(["tar", "-xf", str(archive), "-C", str(destination), *arguments],
                            stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode:
        raise SysrootError(f"could not extract {Path(archive).name}: {result.stderr.strip()[-2000:]}")


def fetch_base(arch, version, work, sysroot):
    """Extract the release's base.txz after checking it against the MANIFEST of the same server."""
    directory = f"{ARCHES[arch][0]}/{version}-RELEASE"
    server = next((server for server in (RELEASES, ARCHIVE)
                   if fetch(f"{server}/{directory}/MANIFEST", work / "MANIFEST", missing_ok=True)), None)
    if server is None:
        raise SysrootError(f"no FreeBSD {version}-RELEASE for {arch} on {RELEASES} or {ARCHIVE}")
    sums = dict(line.split("\t")[:2] for line in (work / "MANIFEST").read_text().splitlines() if "\t" in line)
    fetch(f"{server}/{directory}/base.txz", work / "base.txz")
    if sums.get("base.txz") != sha256(work / "base.txz"):
        raise SysrootError(f"{arch} base.txz does not match its MANIFEST")
    extract(work / "base.txz", sysroot, *BASE_MEMBERS)
    (work / "base.txz").unlink()


def trusted_fingerprints(sysroot):
    folder = sysroot / "usr/share/keys/pkg/trusted"
    return {match[1] for path in sorted(folder.glob("*"))
            if (match := re.search(r'^\s*fingerprint:\s*"?([0-9a-f]{64})"?', path.read_text(), re.M))}


def check_signature(folder, fingerprints):
    """Check packagesite.yaml as pkg(8) does: the signature covers the hex SHA-256 of the file."""
    key = folder / "packagesite.yaml.pub"
    if sha256(key) not in fingerprints:
        raise SysrootError("the package catalog is signed with a key that base.txz does not list")
    signed = folder / "digest"
    signed.write_text(sha256(folder / "packagesite.yaml"))
    verified = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(key), "-signature",
                               str(folder / "packagesite.yaml.sig"), str(signed)], capture_output=True, check=False)
    if verified.returncode:
        raise SysrootError("the package catalog's signature does not match")


def read_catalog(lines):
    """The catalog's packages by name; a name can have more than one version."""
    catalog = {}
    for line in lines:
        package = json.loads(line)
        catalog.setdefault(package["name"], []).append(package)
    return catalog


def resolve(catalog, names):
    """The named packages and everything they depend on.

    A dependency's version is the one its dependent was built with. pkg(8) installs the repository's
    version when that one is gone, so the version only chooses between several in the catalog.
    """
    selected, queue = {}, [(name, None) for name in names]
    while queue:
        name, version = queue.pop()
        if name in selected:
            continue
        versions = catalog.get(name)
        if not versions:
            raise SysrootError(f"the FreeBSD package repository has no package named {name}")
        package = next((p for p in versions if p["version"] == version), versions[-1])
        selected[name] = package
        queue += [(dependency, details.get("version")) for dependency, details in package.get("deps", {}).items()]
    return [selected[name] for name in sorted(selected)]


def fetch_packages(arch, version, names, work, sysroot):
    repository = f"{PACKAGES}/FreeBSD:{version.split('.')[0]}:{ARCHES[arch][1]}/quarterly"
    folder = work / "packages"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    fetch(f"{repository}/packagesite.pkg", folder / "packagesite.pkg")
    extract(folder / "packagesite.pkg", folder, "packagesite.yaml", "packagesite.yaml.pub", "packagesite.yaml.sig")
    check_signature(folder, trusted_fingerprints(sysroot))
    with open(folder / "packagesite.yaml", encoding="utf-8") as lines:
        packages = resolve(read_catalog(lines), names)

    def download(package):
        path = folder / f"{package['name']}.archive"
        fetch(f"{repository}/{urllib.parse.quote(package['repopath'])}", path)
        if not check_package(path, package["sum"]):
            raise SysrootError(f"{package['name']}-{package['version']} does not match its catalog checksum")
        return path

    with ThreadPoolExecutor(8) as pool:
        paths = list(pool.map(download, packages))
    for path in paths:
        # A package's own metadata files start with "+". Its members are absolute paths, which tar
        # extracts below the sysroot.
        extract(path, sysroot, "--exclude", "+*")
    shutil.rmtree(folder)
    return packages


def write_wrappers(arch, version, root):
    """Compiler wrappers for the target, and the environment that makes cargo use them."""
    target, sysroot = f"{arch}-unknown-freebsd", root / "sysroot"
    for name, compiler in (("cc", "clang"), ("c++", "clang++")):
        wrapper = root / name
        wrapper.write_text(
            f'#!/bin/sh\nexec {compiler} --target={target}{version} --sysroot={sysroot} -fuse-ld=lld'
            f" -Wno-unused-command-line-argument -idirafter {sysroot}/usr/local/include -L{sysroot}/usr/local/lib"
            f' -Wl,-rpath-link,{sysroot}/usr/local/lib "$@"\n')
        wrapper.chmod(0o755)
    variable = target.replace("-", "_")
    folders = ("usr/local/libdata/pkgconfig", "usr/local/lib/pkgconfig", "usr/local/share/pkgconfig",
               "usr/share/pkgconfig", "usr/libdata/pkgconfig")
    search = ":".join(f"{sysroot}/{folder}" for folder in folders)
    return {
        "CARGO_BUILD_TARGET": target,
        f"CARGO_TARGET_{variable.upper()}_LINKER": f"{root}/cc",
        f"CC_{variable}": f"{root}/cc",
        f"CXX_{variable}": f"{root}/c++",
        f"AR_{variable}": "llvm-ar",
        # The pkg-config crate reads these for the target only; a build script's own dependencies, which
        # run on the host, keep the host's libraries.
        f"PKG_CONFIG_ALLOW_CROSS_{variable}": "1",
        f"PKG_CONFIG_SYSROOT_DIR_{variable}": str(sysroot),
        f"PKG_CONFIG_PATH_{variable}": search,
        f"PKG_CONFIG_LIBDIR_{variable}": search,
    }


def fill_sysroot(arch, version, names, root, sysroot):
    sysroot.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        work = Path(directory)
        fetch_base(arch, version, work, sysroot)
        return fetch_packages(arch, version, names, work, sysroot)


def make_sysroot(arch, release, root, names):
    version, sysroot = release_version(release), root / "sysroot"
    try:
        packages = fill_sysroot(arch, version, names, root, sysroot)
    except SysrootError as error:
        # A repository update between the catalog and the packages removes the files it lists. The
        # second attempt starts from an empty sysroot, so no file of the first package set is left.
        print(f"::warning::{error}; reading the package catalog again", file=sys.stderr)
        shutil.rmtree(sysroot)
        packages = fill_sysroot(arch, version, names, root, sysroot)
    print(f"FreeBSD {version} {arch} sysroot with {len(packages)} packages: "
          + " ".join(f"{package['name']}-{package['version']}" for package in packages))
    return write_wrappers(arch, version, root)


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--arch", required=True, choices=sorted(ARCHES))
    parser.add_argument("--release", required=True)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--env-file", type=Path, default=os.environ.get("GITHUB_ENV"))
    parser.add_argument("packages", nargs="+")
    options = parser.parse_args(arguments)
    try:
        environment = make_sysroot(options.arch, options.release, options.root.absolute(), options.packages)
    except (SysrootError, OSError) as error:
        print(f"::error title=FreeBSD sysroot::{error}", file=sys.stderr)
        return 1
    lines = "".join(f"{name}={value}\n" for name, value in environment.items())
    print(lines, end="")
    if options.env_file:
        with open(options.env_file, "a", encoding="utf-8") as file:
            file.write(lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

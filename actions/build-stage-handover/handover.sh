#!/usr/bin/env bash
# The commands of action.yml: handover.sh prepare|pack|unpack
#
#   prepare                    give the workspace files and folders one old file time
#   pack <folder> <archive>    write the folder to a compressed tar archive
#   unpack <folder> <archive>  put the folder back at the same path
set -euo pipefail

die() { printf '::error::%s\n' "$*" >&2; exit 1; }

# Cargo compares workspace file times. Build scripts can also watch folders.
prepare() {
  cargo metadata --no-deps --format-version 1 --locked | python3 -c '
import json
from pathlib import Path
import sys

metadata = json.load(sys.stdin)
for key in ("target_directory", "build_directory"):
    folder = metadata.get(key)
    if folder and Path(folder).is_dir() and any(Path(folder).iterdir()):
        sys.exit(f"::error::{folder} already holds a build")
'
  # -h sets the time of the symbolic link itself.
  TZ=UTC0 find "$PWD" -exec touch -h -t 200101010000 {} +
}

pack() {
  local folder="$1" archive="$2"
  [[ -d "$folder" ]] || die "$folder does not exist: run the stage that fills it first"
  mkdir -p "$(dirname "$archive")"
  # COPYFILE_DISABLE: macOS tar would add a ._ file for each file with extended attributes.
  COPYFILE_DISABLE=1 tar --format=pax -C "$folder" -cf - . |
    zstd -q -3 -T0 -f -o "$archive"
  du -sh "$folder" "$archive"
}

unpack() {
  local folder="$1" archive="$2"
  # Files that are already there could mix with those of the earlier stage.
  [[ ! -e "$folder" ]] || die "$folder already exists"
  mkdir -p "$folder"
  zstd -q -dc "$archive" | tar -C "$folder" -xpf -
  rm -f "$archive"
}

case "${1:-}" in
  prepare) prepare ;;
  pack | unpack)
    [[ $# -eq 3 ]] || die "$1 needs a folder and an archive"
    "$@"
    ;;
  *) die "mode must be prepare, save or restore" ;;
esac

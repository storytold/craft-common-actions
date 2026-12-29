#!/usr/bin/env bash
# The commands of action.yml: handover.sh prepare|pack|unpack
#
#   prepare <inputs> [target]           write the build's inputs to a file, then give the workspace
#                                       files and folders one old file time
#   pack <folder> <archive> <inputs>    write the folder to a compressed tar archive, and put the
#                                       inputs file beside it as inputs.txt
#   unpack <folder> <archive> <inputs>  put the folder back at the same path, if the inputs.txt
#                                       beside the archive is the same as the inputs file of this job
set -euo pipefail

die() { printf '::error::%s\n' "$*" >&2; exit 1; }

# The Rust target, the toolchain, and the commit of each Git checkout in the workspace. A branch or
# tag that moves between two jobs gives them different commits, which the file times do not show.
list_inputs() {
  local target="$1" entries entry commit
  [[ -e .git ]] || die "$PWD is not the root of a Git checkout"
  printf 'target: %s\n' "${target:-host}"
  rustc -vV
  entries="$(find . -name .git -prune -print | LC_ALL=C sort)"
  while IFS= read -r entry; do
    # With --git-dir, Git also reads a checkout of another user, as in a container job.
    commit="$(git --git-dir="$entry" rev-parse --verify HEAD)" || die "cannot read the commit of ${entry%/.git}"
    printf 'commit of %s: %s\n' "${entry%/.git}" "$commit"
  done <<<"$entries"
}

# Cargo compares workspace file times. Build scripts can also watch folders.
prepare() {
  local inputs="$1" target="${2:-}"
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
  list_inputs "$target" >"$inputs"
  cat "$inputs"
  # -h sets the time of the symbolic link itself.
  TZ=UTC0 find "$PWD" -exec touch -h -t 200101010000 {} +
}

pack() {
  local folder="$1" archive="$2" inputs="$3"
  [[ -d "$folder" ]] || die "$folder does not exist: run the stage that fills it first"
  [[ -s "$inputs" ]] || die "$inputs does not exist: run mode prepare first"
  mkdir -p "$(dirname "$archive")"
  cp "$inputs" "$(dirname "$archive")/inputs.txt"
  # COPYFILE_DISABLE: macOS tar would add a ._ file for each file with extended attributes.
  COPYFILE_DISABLE=1 tar --format=pax -C "$folder" -cf - . |
    zstd -q -3 -T0 -f -o "$archive"
  du -sh "$folder" "$archive"
}

unpack() {
  local folder="$1" archive="$2" inputs="$3" saved
  saved="$(dirname "$archive")/inputs.txt"
  # Files that are already there could mix with those of the earlier stage.
  [[ ! -e "$folder" ]] || die "$folder already exists"
  [[ -s "$inputs" ]] || die "$inputs does not exist: run mode prepare first"
  [[ -s "$saved" ]] || die "the artifact does not list the inputs of its build"
  if [[ "$(<"$saved")" != "$(<"$inputs")" ]]; then
    diff -u "$saved" "$inputs" >&2 || true
    die "the inputs of this job differ from those of the job that saved the folder. Rerun all jobs"
  fi
  mkdir -p "$folder"
  zstd -q -dc "$archive" | tar -C "$folder" -xpf -
  rm -f "$archive"
}

case "${1:-}" in
  prepare)
    [[ $# -eq 2 || $# -eq 3 ]] || die "prepare needs an inputs file and can take a target"
    "$@"
    ;;
  pack | unpack)
    [[ $# -eq 4 ]] || die "$1 needs a folder, an archive and an inputs file"
    "$@"
    ;;
  *) die "mode must be prepare, save or restore" ;;
esac

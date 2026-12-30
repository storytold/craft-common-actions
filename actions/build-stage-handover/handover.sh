#!/usr/bin/env bash
# The commands of action.yml: handover.sh prepare|pack|unpack, all run from the workspace root
#
#   prepare <inputs> [target] [restored-build]
#                                       write the build's inputs to a file, then give the workspace
#                                       files and folders one old file time. With restored-build
#                                       true, accept an existing build, leave the file times, and
#                                       write them to <inputs>.times
#   pack <folder> <archive> <inputs>    write the folder to a compressed tar archive, and put the
#                                       inputs file beside it as inputs.txt and the recorded file
#                                       times, if any, as times.json
#   unpack <folder> <archive> <inputs>  put the folder back at the same path, if the inputs.txt
#                                       beside the archive is the same as the inputs file of this
#                                       job, and set the file times of times.json
#
# On Windows this runs in Git Bash, with the tar and find of Git and the runner's zstd. A path can
# have the Windows form (D:\a\_temp/target).
set -euo pipefail

action="$(dirname "${BASH_SOURCE[0]}")"

die() { printf '::error::%s\n' "$*" >&2; exit 1; }

# On Windows, python3 can be a Microsoft Store alias even when python works.
workspace() {
  local python
  for python in python3 python; do
    if "$python" -c 'import sys; sys.exit(sys.version_info[0] != 3)' </dev/null >/dev/null 2>&1; then
      "$python" "$action/workspace.py" "$@"
      return
    fi
  done
  die "this action needs Python 3"
}

# The Rust target, the toolchain, and the commit of each Git checkout in the workspace. A branch or
# tag that moves between two jobs gives them different commits, which the file times do not show.
# The build folders are left out: only one of the two jobs can have a checkout there.
list_inputs() {
  local target="$1" folders="$2" folder entries entry commit
  local search=(.)
  [[ -e .git ]] || die "$PWD is not the root of a Git checkout"
  printf 'target: %s\n' "${target:-host}"
  rustc -vV
  while IFS= read -r folder; do
    [[ -z "$folder" ]] || search+=(-samefile "$folder" -prune -o)
  done <<<"$folders"
  search+=(-name .git -prune -print)
  entries="$(find "${search[@]}" | LC_ALL=C sort)"
  while IFS= read -r entry; do
    # With --git-dir, Git also reads a checkout of another user, as in a container job.
    commit="$(git --git-dir="$entry" rev-parse --verify HEAD)" || die "cannot read the commit of ${entry%/.git}"
    printf 'commit of %s: %s\n' "${entry%/.git}" "$commit"
  done <<<"$entries"
}

# Cargo compares workspace file times. Build scripts can also watch folders.
prepare() {
  local inputs="$1" target="${2:-}" restored="${3-false}" folders
  [[ "$restored" == true || "$restored" == false ]] || die "restored-build must be true or false, not '$restored'"
  folders="$(cargo metadata --no-deps --format-version 1 --locked | workspace folders "$restored")"
  list_inputs "$target" "$folders" >"$inputs"
  cat "$inputs"
  rm -f "$inputs.times" "$inputs.restored-build"
  if [[ "$restored" == true ]]; then
    # One old time would hide the files that changed after the restored build. The next job needs
    # these times too: the target folder can hold older outputs that this job does not build.
    workspace record "$inputs.times" <<<"$folders"
    : >"$inputs.restored-build"
    return
  fi
  # -h sets the time of the symbolic link itself.
  TZ=UTC0 find "$PWD" -exec touch -h -t 200101010000 {} +
}

# zstd gets its files through redirections: on Windows it does not know Git Bash paths (/d/a/_temp).
pack() {
  local folder="$1" archive="$2" inputs="$3" parent
  [[ -d "$folder" ]] || die "$folder does not exist: run the stage that fills it first"
  [[ -s "$inputs" ]] || die "$inputs does not exist: run mode prepare first"
  parent="$(dirname "$archive")"
  mkdir -p "$parent"
  cp "$inputs" "$parent/inputs.txt"
  rm -f "$parent/times.json"
  [[ ! -e "$inputs.times" ]] || cp "$inputs.times" "$parent/times.json"
  # COPYFILE_DISABLE: macOS tar would add a ._ file for each file with extended attributes.
  COPYFILE_DISABLE=1 tar --format=pax -C "$folder" -cf - . |
    zstd -q -3 -T0 -c >"$archive"
  du -sh "$folder" "$archive"
}

unpack() {
  local folder="$1" archive="$2" inputs="$3" saved times
  saved="$(dirname "$archive")/inputs.txt"
  times="$(dirname "$archive")/times.json"
  # Files that are already there could mix with those of the earlier stage.
  [[ ! -e "$folder" ]] || die "$folder already exists"
  [[ -s "$inputs" ]] || die "$inputs does not exist: run mode prepare first"
  # The files of this checkout would be newer than the artifact, and Cargo would compile them again.
  [[ ! -e "$inputs.restored-build" ]] || die "a job that runs mode restore must run mode prepare without restored-build"
  [[ -s "$saved" ]] || die "the artifact does not list the inputs of its build"
  if [[ "$(<"$saved")" != "$(<"$inputs")" ]]; then
    diff -u "$saved" "$inputs" >&2 || true
    die "the inputs of this job differ from those of the job that saved the folder. Rerun all jobs"
  fi
  [[ ! -e "$times" || -e .git ]] || die "$PWD is not the root of a Git checkout"
  mkdir -p "$folder"
  zstd -q -dc <"$archive" | tar -C "$folder" -xpf -
  rm -f "$archive"
  if [[ -e "$times" ]]; then
    # After the new folder has changed the time of its parent.
    workspace apply "$times"
    # For a later stage, if this job saves the folder too. Moved, because the next artifact that
    # this job restores may have no recorded times.
    mv -f "$times" "$inputs.times"
  fi
}

case "${1:-}" in
  prepare)
    [[ $# -ge 2 && $# -le 4 ]] || die "prepare needs an inputs file and can take a target and restored-build"
    "$@"
    ;;
  pack | unpack)
    [[ $# -eq 4 ]] || die "$1 needs a folder, an archive and an inputs file"
    "$@"
    ;;
  *) die "mode must be prepare, save or restore" ;;
esac

#!/usr/bin/env bash
# Rewrites a pacman.conf in place without its repository sections. The script filters the output of
# pacman-conf, which has every Include already expanded, and keeps only the [options] section, so
# repositories defined in an included file are removed too. When pacman-conf is not installed, the
# file is left unchanged and the script prints a notice.
#
# pacman-conf also prints every built-in default, such as `HookDir = /etc/pacman.d/hooks/`. pacman
# 7.1 resolves a RootDir, DBPath, CacheDir, HookDir or GPGDir that a file sets, and stops with
# "failed to resolve path" when that directory does not exist, while it does not check the same
# directory when the value is only the default. The script therefore compares each [options] key
# with the defaults and leaves out every key whose values match them, so the rewritten file sets
# only what the original file changed. The defaults come from pacman-conf for a file that sets only
# the original RootDir, because pacman derives the default DBPath and LogFile from RootDir. RootDir
# itself is always written.
#
# docker-entrypoint.sh runs this on the build container's /etc/pacman.conf. makepkg runs with
# --nodeps there and installs nothing, and the archlinux image ships with an empty
# /var/lib/pacman/sync. While core and extra are still listed, the `pacman -Qi` that makepkg runs
# to write .BUILDINFO prints "database file for 'core' does not exist" for each listed repository.
# `pacman -Qi` reads only the local database, so the "installed" list in .BUILDINFO is the same
# with or without the repository sections.
set -euo pipefail

conf="${1:?usage: offline-pacman-conf.sh <pacman.conf>}"
[[ -f "$conf" ]] || { echo "error: $conf is not a file" >&2; exit 1; }

if ! command -v pacman-conf >/dev/null 2>&1; then
  echo "notice: pacman-conf not found; $conf is left unchanged" >&2
  exit 0
fi

root_only="$(mktemp)"
defaults="$(mktemp)"
expanded="$(mktemp)"
tmp="$(mktemp)"
trap 'rm -f "$root_only" "$defaults" "$expanded" "$tmp"' EXIT

pacman-conf --config "$conf" > "$expanded"
root_dir="$(pacman-conf --config "$conf" RootDir)"
printf '[options]\nRootDir = %s\n' "$root_dir" > "$root_only"
pacman-conf --config "$root_only" > "$defaults"

# Each key's lines are joined in order; a key other than RootDir is written only when its lines
# differ from the defaults. Keys keep the order of their first line in the pacman-conf output.
awk -v defaults_file="$defaults" '
  FILENAME != current { current = FILENAME; keep = 0 }
  /^[[:space:]]*\[/ { keep = ($0 ~ /^[[:space:]]*\[options\][[:space:]]*$/); next }
  !keep || /^[[:space:]]*$/ { next }
  {
    key = $0
    sub(/^[[:space:]]+/, "", key)
    sub(/[[:space:]]*=.*$/, "", key)
    if (FILENAME == defaults_file) {
      default_lines[key] = default_lines[key] $0 "\n"
      next
    }
    if (!(key in lines)) order[++count] = key
    lines[key] = lines[key] $0 "\n"
  }
  END {
    print "[options]"
    for (i = 1; i <= count; i++) {
      key = order[i]
      if (key == "RootDir" || lines[key] != default_lines[key]) printf "%s", lines[key]
    }
  }
' "$defaults" "$expanded" > "$tmp"

cat "$tmp" > "$conf"

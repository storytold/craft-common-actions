#!/usr/bin/env bash
# Rewrites a pacman.conf in place without its repository sections. The script filters the output of
# pacman-conf, which has every Include already expanded, and keeps only the [options] section, so
# repositories defined in an included file are removed too. When pacman-conf is not installed, the
# file is left unchanged and the script prints a notice.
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

expanded="$(mktemp)"
tmp="$(mktemp)"
trap 'rm -f "$expanded" "$tmp"' EXIT

pacman-conf --config "$conf" > "$expanded"

awk '
  /^[[:space:]]*\[/ { keep = ($0 ~ /^[[:space:]]*\[options\][[:space:]]*$/) }
  keep
' "$expanded" > "$tmp"

cat "$tmp" > "$conf"

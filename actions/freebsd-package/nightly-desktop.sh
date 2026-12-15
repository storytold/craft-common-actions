#!/bin/sh
# Give a FreeBSD nightly the desktop integration the Linux nightly packages have: the app's own
# freedesktop entry, AppStream metainfo and nightly icon, under the nightly's identity, named
# "<App> Nightly", and with no MIME types (a nightly takes no file associations).
#
# Usage, from the app's checkout:
#   APP=<app> VERSION=<nightly version> IDENTITY=<package identity> nightly-desktop.sh <gui> <prefix>
# Reads packaging/linux/ai.storyteller.<app>.desktop and .metainfo.xml.in and
# assets/app-icon/<app>-nightly.png; an app without the desktop entry gets none.
set -eu
binary=$1
prefix=$2
stable="ai.storyteller.$APP"
desktop="packaging/linux/$stable.desktop"
if [ ! -f "$desktop" ]; then
  echo "nightly-desktop: no $desktop, so the nightly gets no desktop entry" >&2
  exit 0
fi

# Name everything after the id the nightly's window reports, so the desktop matches the window to
# its entry and icon. A nightly flavor that has its own window id names it <stable>.nightly-v1;
# one without it reports the package identity.
id=$IDENTITY
if grep -a -q -F "$stable.nightly-v1" "$binary"; then id="$stable.nightly-v1"; fi

mkdir -p "$prefix/share/applications"
awk -v app="$APP" -v id="$id" '
  /^\[/ { main = ($0 == "[Desktop Entry]") }
  /^\[Desktop Entry\]$/ { print; print "StartupWMClass=" id; next }
  /^(MimeType|StartupWMClass)=/ { next }
  /^(Exec|TryExec)=/ {
    at = index($0, "=")
    rest = substr($0, at + 1)
    cmd = rest; sub(/[ \t].*/, "", cmd)
    base = cmd; sub(/.*\//, "", base)
    if (base == app) { print substr($0, 1, at) substr(cmd, 1, length(cmd) - length(base)) app "-nightly" substr(rest, length(cmd) + 1); next }
  }
  main && /^Name(\[[^]]*\])?=/ && $0 !~ / Nightly$/ { print $0 " Nightly"; next }
  /^Icon=/ { print "Icon=" id; next }
  { print }
' "$desktop" > "$prefix/share/applications/$id.desktop"

metainfo="packaging/linux/$stable.metainfo.xml.in"
if [ -f "$metainfo" ]; then
  # The release date is the nightly's build date: <x.y.z>-nightly.<YYYYMMDD>.<run>...
  date=$(printf '%s\n' "$VERSION" | sed -n 's/.*-nightly\.\([0-9][0-9][0-9][0-9]\)\([0-9][0-9]\)\([0-9][0-9]\)\..*/\1-\2-\3/p')
  mkdir -p "$prefix/share/metainfo"
  awk -v stable="$stable" -v id="$id" -v app="$APP" -v version="$VERSION" -v date="$date" '
    function swap(s, from, to,    at) {
      at = index(s, from)
      return at ? substr(s, 1, at - 1) to substr(s, at + length(from)) : s
    }
    {
      line = $0
      while (index(line, "@VERSION@")) line = swap(line, "@VERSION@", version)
      while (index(line, "@DATE@")) line = swap(line, "@DATE@", date)
      line = swap(line, "<id>" stable "</id>", "<id>" id "</id>")
      line = swap(line, ">" stable ".desktop</launchable>", ">" id ".desktop</launchable>")
      line = swap(line, ">" stable "</icon>", ">" id "</icon>")
      line = swap(line, "<binary>" app "</binary>", "<binary>" app "-nightly</binary>")
      if (line ~ /<developer[ >]/) developer = 1
      if (!developer && line ~ /<name[ >]/ && line !~ / Nightly<\/name>/) sub(/<\/name>/, " Nightly</name>", line)
      if (line ~ /<\/developer>/) developer = 0
      print line
    }
  ' "$metainfo" > "$prefix/share/metainfo/$id.metainfo.xml"
fi

icon="assets/app-icon/$APP-nightly.png"
if [ -f "$icon" ]; then
  size=$(file -b "$icon" | sed -n 's/^PNG image data, \([0-9]*\) x \([0-9]*\),.*/\1x\2/p')
  if [ -n "$size" ]; then
    mkdir -p "$prefix/share/icons/hicolor/$size/apps"
    install -m 644 "$icon" "$prefix/share/icons/hicolor/$size/apps/$id.png"
  fi
fi

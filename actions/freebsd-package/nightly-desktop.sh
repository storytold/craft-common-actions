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
  # The command is the first word, or a double-quoted string. When it is the app, by name or by
  # any path, it becomes the nightly launcher the package installs on PATH (/usr/local/bin), and
  # its arguments stay as they are.
  /^(Exec|TryExec)=/ {
    at = index($0, "=")
    rest = substr($0, at + 1)
    if (substr(rest, 1, 1) == "\"") {
      end = 0
      for (i = 2; i <= length(rest); i++) {
        ch = substr(rest, i, 1)
        if (ch == "\\") { i++; continue }
        if (ch == "\"") { end = i; break }
      }
      cmd = end ? substr(rest, 1, end) : rest
      name = end ? substr(rest, 2, end - 2) : ""
    } else {
      cmd = rest; sub(/[ \t].*/, "", cmd)
      name = cmd
    }
    sub(/.*\//, "", name)
    if (name == app) { print substr($0, 1, at) app "-nightly" substr(rest, length(cmd) + 1); next }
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
  # The whole document at once, so the rewrite doesn't depend on how the XML is laid out: every
  # <name> outside <developer> (the app's name and its translations) gets " Nightly". A comment is
  # copied as opaque text, so tags written in it neither open nor close an element.
  awk -v stable="$stable" -v id="$id" -v app="$APP" -v version="$VERSION" -v date="$date" '
    function swap(s, from, to,    at, out) {
      out = ""
      while ((at = index(s, from)) > 0) {
        out = out substr(s, 1, at - 1) to
        s = substr(s, at + length(from))
      }
      return out s
    }
    { doc = doc $0 "\n" }
    END {
      doc = swap(doc, "@VERSION@", version)
      doc = swap(doc, "@DATE@", date)
      doc = swap(doc, "<id>" stable "</id>", "<id>" id "</id>")
      doc = swap(doc, ">" stable ".desktop</launchable>", ">" id ".desktop</launchable>")
      doc = swap(doc, ">" stable "</icon>", ">" id "</icon>")
      doc = swap(doc, "<binary>" app "</binary>", "<binary>" app "-nightly</binary>")
      out = ""; developer = 0; naming = 0
      while (match(doc, /<!--|<\/?(developer|name)[ \t\n\/>]/)) {
        out = out substr(doc, 1, RSTART - 1)
        doc = substr(doc, RSTART)
        if (substr(doc, 1, 4) == "<!--") {
          close_at = index(substr(doc, 5), "-->")
          if (!close_at) break
          out = out substr(doc, 1, close_at + 6)
          doc = substr(doc, close_at + 7)
          continue
        }
        close_at = index(doc, ">")
        if (!close_at) break
        tag = substr(doc, 1, close_at)
        doc = substr(doc, close_at + 1)
        if (tag ~ /^<developer/) { if (tag !~ /\/>$/) developer = 1 }
        else if (tag ~ /^<\/developer/) developer = 0
        else if (tag ~ /^<name/ && tag !~ /\/>$/ && !developer) { naming = 1; name_at = length(out tag) }
        else if (tag ~ /^<\/name/ && naming) {
          # The app name is everything since its <name> tag, comments included; " Nightly" goes
          # after it, before any trailing white space.
          naming = 0
          text = substr(out, name_at + 1)
          match(text, /[ \t\n]*$/)
          body = substr(text, 1, RSTART - 1); space = substr(text, RSTART)
          if (body !~ / Nightly$/) body = body " Nightly"
          out = substr(out, 1, name_at) body space
        }
        out = out tag
      }
      printf "%s", out doc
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

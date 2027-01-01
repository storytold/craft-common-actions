#!/usr/bin/env bash
# Usage: sdk.sh <folder>
# Puts the pinned Windows SDK and C runtime for x86-64 in <folder>, as crt/ and sdk/, with xwin.
#
# Every download is checked: xwin and the Visual Studio package manifest against the checksums below,
# and the packages against the checksums in that manifest. To move the pins, take the manifest's URL
# from https://aka.ms/vs/17/release/channel (the item of type Manifest) and hash the file it names. The
# checksum in that URL is not the file's.
set -euo pipefail

xwin_version=0.10.0
xwin_sha256=d870eb4b2f390878af6da1ccd3cf321d22fcb72720984853b4be732ae597fc88
sdk_version=10.0.26100
crt_version=14.44.17.14
manifest_id=f026598c793676fad0c8dfd413108f108123689687c6f04063d6d8119c11bcb4
manifest_url=https://download.visualstudio.microsoft.com/download/pr/818333a1-5ddd-4c7f-90ab-8c5c9d9fe944/$manifest_id/VisualStudio.vsman
manifest_sha256=bd78f6c7cb9edc1e9247ef071a42c47fb0a5fe5c5636a118744c8388d801dae1

out=${1:?usage: sdk.sh <folder>}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

download() { # <url> <file> <sha256>
  curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --retry-connrefused --connect-timeout 15 \
    --max-time 120 -o "$2" "$1"
  printf '%s  %s\n' "$3" "$2" | sha256sum -c -
}

name=xwin-$xwin_version-x86_64-unknown-linux-musl
download "https://github.com/Jake-Shadle/xwin/releases/download/$xwin_version/$name.tar.gz" "$work/xwin.tar.gz" "$xwin_sha256"
tar -xzf "$work/xwin.tar.gz" -C "$work"

# xwin reads a package manifest that is already in its cache folder and does not check it.
mkdir -p "$work/cache/dl"
download "$manifest_url" "$work/cache/dl/pkg_manifest_$manifest_id.vsman" "$manifest_sha256"
printf '{"channelItems":[{"id":"Microsoft.VisualStudio.Manifests.VisualStudio","version":"17.14","type":"Manifest","payloads":[{"fileName":"VisualStudio.vsman","sha256":"%s","size":1,"url":"%s"}]}]}\n' \
  "$manifest_id" "$manifest_url" > "$work/channel.json"

# The version options belong before `splat`. A folder left by a failed restore is replaced.
"$work/$name/xwin" --accept-license --log-level warn --http-retry 3 --cache-dir "$work/cache" \
  --manifest "$work/channel.json" --arch x86_64 --sdk-version "$sdk_version" --crt-version "$crt_version" \
  splat --output "$work/out"
rm -rf "$out"
mkdir -p "$(dirname "$out")"
mv "$work/out" "$out"
du -sh "$out"

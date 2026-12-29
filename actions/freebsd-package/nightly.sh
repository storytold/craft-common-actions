#!/bin/sh
# Run in the existing FreeBSD build guest, after receiving the reviewed build identity.
set -eu
# shellcheck source=/dev/null
. ./.craft-nightly/env
# shellcheck source=/dev/null
[ ! -f "$HOME/.cargo/env" ] || . "$HOME/.cargo/env"
# shellcheck source=/dev/null
[ ! -f /var/tmp/craft-cross/env ] || . /var/tmp/craft-cross/env
case "$ARCH:${CARGO_BUILD_TARGET:-}" in
  x86_64:|aarch64:aarch64-unknown-freebsd) ;;
  *) echo "unexpected FreeBSD build target" >&2; exit 1 ;;
esac
git config --global --add safe.directory "$PWD"
test "$(git rev-parse HEAD)" = "$SOURCE_COMMIT"
if [ -f .craft-nightly/program ]; then
  binary=.craft-nightly/program  # Compiled on a Linux runner.
else
  export CARGO_TARGET_DIR=/var/tmp/craft-target CARGO_HOME=/var/tmp/craft-cargo
  # The 20 GB guest runs on a 16 GB host whose swap backs it. At the default -j 4 the host
  # swapped so hard that the runner lost contact (photocraft x86_64, 2026-12-20 and 12-23).
  sh .craft-nightly/compile.sh -j 2
  binary="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release/$APP"
fi
prefix=".craft-nightly/stage"
mkdir -p "$prefix/bin" "$prefix/libexec/$APP-nightly" "$prefix/share/doc/$APP-nightly" dist/release
install -m 755 "$binary" "$prefix/libexec/$APP-nightly/gui"
install -m 755 .craft-nightly/launcher "$prefix/bin/$APP-nightly"
if [ "$ARCH" = x86_64 ]; then
  test "$("$prefix/bin/$APP-nightly" --version)" = "$APP_DISPLAY $VERSION (nightly-v1)"
fi
for notice in README.md LICENSE-MIT LICENSE-APACHE NOTICE ATTRIBUTION.md; do
  if [ -f "$notice" ]; then install -m 644 "$notice" "$prefix/share/doc/$APP-nightly/"; fi
done
# For a program that reads a font folder: the folder with that id, which compile.sh wrote, beside the
# program, and the licenses of its craft-fonts faces.
wanted=$(python3 -I .craft-nightly/font_folder_id.py "$APP" "$binary")
if [ -n "$wanted" ]; then
  if [ "$(cat .craft-nightly/fonts/id.txt 2>/dev/null)" != "$wanted" ]; then
    echo "::error::the $APP nightly for FreeBSD $ARCH reads font folder $wanted, which the build did not write" >&2
    exit 1
  fi
  fonts="$prefix/libexec/$APP-nightly/fonts"
  cp -R .craft-nightly/fonts "$fonts"
  chmod -R u=rwX,go=rX "$fonts"
  for license in craft-fonts/fonts/*/OFL.txt; do
    [ -f "$license" ] || continue
    family=$(basename "$(dirname "$license")")
    install -m 644 "$license" "$prefix/share/doc/$APP-nightly/OFL-$family.txt"
  done
fi
# The launcher entry, metainfo and icon, as the Linux nightly packages have them.
sh .craft-nightly/desktop.sh "$binary" "$prefix"
tar -C "$prefix" -czf "dist/release/$APP-$VERSION-freebsd-$ARCH.tar.gz" bin libexec share

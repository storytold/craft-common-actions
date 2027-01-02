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
  export CARGO_TARGET_DIR=/var/tmp/craft-target CARGO_HOME=/var/tmp/craft-cargo CARGO_BUILD_JOBS=2
  # The 20 GB guest runs on a 16 GB host whose swap backs it. At the default -j 4 the host
  # swapped so hard that the runner lost contact (photocraft x86_64, 2026-12-20 and 12-23).
  sh .craft-nightly/compile.sh -j 2
  binary="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release/$APP"
fi
prefix=".craft-nightly/stage"
mkdir -p "$prefix/bin" "$prefix/libexec/$APP-nightly" "$prefix/share/doc/$APP-nightly" dist/release
install -m 755 "$binary" "$prefix/libexec/$APP-nightly/gui"
if [ "${NIGHTLY_CLI:-false}" = true ] && [ -f .craft-nightly/program-cli ]; then
  install -m 755 .craft-nightly/program-cli "$prefix/bin/$APP-nightly-cli"
fi
install -m 755 .craft-nightly/launcher "$prefix/bin/$APP-nightly"
if [ "$ARCH" = x86_64 ]; then
  test "$("$prefix/bin/$APP-nightly" --version)" = "$APP_DISPLAY $VERSION (nightly-v1)"
fi
for notice in README.md LICENSE-MIT LICENSE-APACHE NOTICE ATTRIBUTION.md; do
  if [ -f "$notice" ]; then install -m 644 "$notice" "$prefix/share/doc/$APP-nightly/"; fi
done
# For a program that reads a font folder: the folder with that id beside the program, and the licenses
# of its craft-fonts faces. Both must be as compile.sh listed them.
wanted=$(python3 -I .craft-nightly/font_folder.py id "$APP" "$binary")
echo "$wanted" > .craft-nightly/font-folder-id  # The check of the finished packages reads it.
if [ -n "$wanted" ]; then
  files=.craft-nightly/fonts/files
  if [ "$(cat "$files/libexec/$APP-nightly/fonts/id.txt" 2>/dev/null)" != "$wanted" ]; then
    echo "::error::the $APP nightly for FreeBSD $ARCH reads font folder $wanted, which the build did not write" >&2
    exit 1
  fi
  python3 -I .craft-nightly/font_folder.py check "$APP" "$files" "$files.sha256"
  cp -R "$files/libexec" "$files/share" "$prefix/"
  chmod -R u=rwX,go=rX "$prefix/libexec/$APP-nightly/fonts" "$prefix/share/doc/$APP-nightly"
fi
# The launcher entry, metainfo and icon, as the Linux nightly packages have them.
sh .craft-nightly/desktop.sh "$binary" "$prefix"
tar -C "$prefix" -czf "dist/release/$APP-$VERSION-freebsd-$ARCH.tar.gz" bin libexec share

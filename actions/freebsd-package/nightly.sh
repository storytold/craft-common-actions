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
export CRAFT_FONTS_DIR="$PWD/craft-fonts" CRAFT_FONTS_REQUIRED=1
if [ -f craft-i18n.rev ]; then export CRAFT_I18N_DIR="$PWD/craft-i18n" CRAFT_I18N_REQUIRED=1; fi
export CARGO_TARGET_DIR=/var/tmp/craft-target CARGO_HOME=/var/tmp/craft-cargo
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
# The 20 GB guest runs on a 16 GB host whose swap backs it. At the default -j 4 the host
# swapped so hard that the runner lost contact (photocraft x86_64, 2026-12-20 and 12-23).
cargo build --locked --release -j 2 --bin "$APP"
binary="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release/$APP"
prefix=".craft-nightly/stage"
mkdir -p "$prefix/bin" "$prefix/libexec/$APP-nightly" "$prefix/share/doc/$APP-nightly" dist/release
install -m 755 "$binary" "$prefix/libexec/$APP-nightly/gui"
python3 .craft-nightly/nightly_cli.py freebsd
install -m 755 .craft-nightly/launcher "$prefix/bin/$APP-nightly"
if [ "$ARCH" = x86_64 ]; then
  test "$("$prefix/bin/$APP-nightly" --version)" = "$APP_DISPLAY $VERSION (nightly-v1)"
fi
for notice in README.md LICENSE-MIT LICENSE-APACHE NOTICE ATTRIBUTION.md; do
  if [ -f "$notice" ]; then install -m 644 "$notice" "$prefix/share/doc/$APP-nightly/"; fi
done
# The launcher entry, metainfo and icon, as the Linux nightly packages have them.
sh .craft-nightly/desktop.sh "$binary" "$prefix"
tar -C "$prefix" -czf "dist/release/$APP-$VERSION-freebsd-$ARCH.tar.gz" bin libexec share

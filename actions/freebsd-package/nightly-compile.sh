#!/bin/sh
# Compiles the nightly program in the app's checkout, in the FreeBSD guest or on a Linux runner.
# CARGO_BUILD_TARGET and CARGO_TARGET_DIR come from the caller; the arguments go to every cargo build.
# When the program reads its fonts from a folder, the app's `cargo xtask font-folder` writes that
# folder to .craft-nightly/fonts.
set -eu
# shellcheck source=/dev/null
. ./.craft-nightly/env
export CRAFT_FONTS_DIR="$PWD/craft-fonts" CRAFT_FONTS_REQUIRED=1
if [ -f craft-i18n.rev ]; then export CRAFT_I18N_DIR="$PWD/craft-i18n" CRAFT_I18N_REQUIRED=1; fi
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
cargo build --locked --release --bin "$APP" "$@"
program="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release/$APP"
folder_id=$(python3 -I .craft-nightly/font_folder_id.py "$APP" "$program")
if [ -n "$folder_id" ]; then
  # xtask runs on this machine, so it is built for it and not for CARGO_BUILD_TARGET. The command
  # fails when the program was built for another folder.
  host=$(rustc -vV | sed -n 's/^host: //p')
  [ -n "$host" ] || { echo "rustc -vV did not report the host target" >&2; exit 1; }
  cargo run --locked -p xtask --target "$host" "$@" -- font-folder --packaged "$PWD/.craft-nightly/fonts" "$program"
fi

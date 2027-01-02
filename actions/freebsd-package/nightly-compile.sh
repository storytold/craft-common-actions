#!/bin/sh
# Compiles the nightly program in the app's checkout, in the FreeBSD guest or on a Linux runner.
# CARGO_BUILD_TARGET and CARGO_TARGET_DIR come from the caller; the arguments go to every cargo build.
# When the program reads its fonts from a folder, the app's `cargo xtask font-folder` writes that
# folder below .craft-nightly/fonts/files, which has the layout of the package and also gets the
# licenses of the craft-fonts families. .craft-nightly/fonts/files.sha256 lists all these files.
set -eu
# shellcheck source=/dev/null
. ./.craft-nightly/env
export CRAFT_FONTS_DIR="$PWD/craft-fonts" CRAFT_FONTS_REQUIRED=1
if [ -f craft-i18n.rev ]; then export CRAFT_I18N_DIR="$PWD/craft-i18n" CRAFT_I18N_REQUIRED=1; fi
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
cargo build --locked --release --bin "$APP" "$@"
# Compile an opted-in CLI under the same prepared identity, target and font/i18n environment.
if [ "${NIGHTLY_CLI:-false}" = true ]; then
  python3 -I -B .craft-nightly/nightly_cli.py freebsd --freebsd-output .craft-nightly/program-cli
fi
program="$CARGO_TARGET_DIR/${CARGO_BUILD_TARGET:+$CARGO_BUILD_TARGET/}release/$APP"
folder_id=$(python3 -I .craft-nightly/font_folder.py id "$APP" "$program")
if [ -n "$folder_id" ]; then
  # xtask runs on this machine, so it is built for it and not for CARGO_BUILD_TARGET. The command
  # fails when the program was built for another folder.
  host=$(rustc -vV | sed -n 's/^host: //p')
  [ -n "$host" ] || { echo "rustc -vV did not report the host target" >&2; exit 1; }
  files="$PWD/.craft-nightly/fonts/files"
  licenses="$files/share/doc/$APP-nightly"
  mkdir -p "$licenses"
  cargo run --locked -p xtask --target "$host" "$@" -- font-folder --packaged "$files/libexec/$APP-nightly/fonts" "$program"
  for license in craft-fonts/fonts/*/OFL.txt; do
    [ -f "$license" ] || continue
    cp "$license" "$licenses/OFL-$(basename "$(dirname "$license")").txt"
  done
  python3 -I .craft-nightly/font_folder.py record "$APP" "$files" "$files.sha256"
fi

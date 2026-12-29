#!/bin/sh
# Compiles the nightly program in the app's checkout, in the FreeBSD guest or on a Linux runner.
# CARGO_BUILD_TARGET and CARGO_TARGET_DIR come from the caller; the arguments go to cargo build.
set -eu
# shellcheck source=/dev/null
. ./.craft-nightly/env
export CRAFT_FONTS_DIR="$PWD/craft-fonts" CRAFT_FONTS_REQUIRED=1
if [ -f craft-i18n.rev ]; then export CRAFT_I18N_DIR="$PWD/craft-i18n" CRAFT_I18N_REQUIRED=1; fi
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
cargo build --locked --release --bin "$APP" "$@"

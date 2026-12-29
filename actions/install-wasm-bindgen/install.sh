#!/usr/bin/env bash
# Builds the wasm-bindgen release an app's Cargo.lock names with walrus and id-arena changed to use
# less memory, and puts it on PATH for Trunk. See action.yml.
#
#   LOCKFILE  the app's Cargo.lock
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$here/../verified-tool-download/download.sh"

walrus=0.27.3
walrus_sha256=5691aeb3546554822fe2c13d63149c26a027cd07d900a72c7c7f37f4321bfaea
id_arena=2.3.0
id_arena_sha256=3d3067d79b975e8844ca9eb072e16b31c3c1c36928edf9c6789548c524d0d954

version=$(awk '$0 == "name = \"wasm-bindgen\"" { getline; gsub(/"/, "", $3); print $3; exit }' "$LOCKFILE" || true)
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "No wasm-bindgen release in $LOCKFILE; nothing to build."
  exit 0
fi

work=$(mktemp -d "$RUNNER_TEMP/wasm-bindgen.XXXXXX")

fetch_crate() {
  local name="$1" release="$2" sha256="$3"
  download_tool_file "${tool_download_retry_options[@]}" -o "$name.crate" \
    "https://static.crates.io/crates/$name/$name-$release.crate"
  check_tool_archive "$sha256" "$name.crate"
  tar -xzf "$name.crate"
}

build() {
  cd "$work"
  local sha256
  # Cargo checks a crate against this same index.
  download_tool_file "${tool_download_retry_options[@]}" -o index https://index.crates.io/wa/sm/wasm-bindgen-cli
  sha256=$(jq -r --arg v "$version" 'select(.vers == $v) | .cksum' index)
  fetch_crate wasm-bindgen-cli "$version" "$sha256"
  fetch_crate walrus "$walrus" "$walrus_sha256"
  fetch_crate id-arena "$id_arena" "$id_arena_sha256"
  patch -d "walrus-$walrus" -p1 < "$here/walrus-$walrus.patch"
  patch -d "id-arena-$id_arena" -p1 < "$here/id-arena-$id_arena.patch"

  # The app's build settings are not for this build.
  unset CARGO_ENCODED_RUSTFLAGS CARGO_BUILD_TARGET CARGO_PROFILE_RELEASE_CODEGEN_UNITS
  # Cargo hides the warnings of a registry crate, but not those of a patched one.
  export RUSTFLAGS=--cap-lints=allow CARGO_TARGET_DIR="$work/target"
  local patches=(
    --config "patch.crates-io.walrus.path='$work/walrus-$walrus'"
    --config "patch.crates-io.id-arena.path='$work/id-arena-$id_arena'"
  )
  cd "wasm-bindgen-cli-$version"
  # This fails when the release cannot use this walrus, and changes nothing else in its Cargo.lock.
  cargo update "${patches[@]}" -p walrus --precise "$walrus"
  timeout 15m cargo build "${patches[@]}" --release --locked --bin wasm-bindgen
  mkdir "$work/bin"
  cp "$work/target/release/wasm-bindgen" "$work/bin/"
  # Trunk uses the wasm-bindgen on PATH only when it reports the version the app needs.
  local reported
  reported=$("$work/bin/wasm-bindgen" --version)
  [[ "$reported" == "wasm-bindgen $version" ]]
}

# In a condition, bash would ignore a failing command inside build.
set +e
(set -e; build)
status=$?
set -e
# add-swap sizes the swap file by the free space.
rm -rf "$work/target"
if [[ "$status" -ne 0 ]]; then
  echo "::warning::could not build wasm-bindgen $version with lower memory use; Trunk downloads the released one"
  exit 0
fi
echo "$work/bin" >> "$GITHUB_PATH"

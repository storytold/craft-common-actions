#!/usr/bin/env bash
# Installs the channel of the nearest rust-toolchain.toml, else stable, and updates it when the runner
# image has an older copy. rustup fetches a missing toolchain on first use, but it never updates one
# that is installed. RUSTUP_TOOLCHAIN and a default set with `rustup default` are not read.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# rustup reads the file from the current directory or the nearest parent that has one.
directory=$PWD
while [ ! -f "$directory/rust-toolchain.toml" ] && [ "$directory" != "$(dirname "$directory")" ]; do
  directory=$(dirname "$directory")
done
# Without GITHUB_OUTPUT, channel.py only prints its values.
toolchain=$(GITHUB_OUTPUT='' INPUT_TOOLCHAIN=stable RUST_TOOLCHAIN_FILE="$directory/rust-toolchain.toml" \
  python3 "$here/channel.py" | sed -n 's/^toolchain=//p')
rustup toolchain install "$toolchain" --profile minimal --no-self-update

#!/usr/bin/env bash
# Installs the channel of the nearest rust-toolchain.toml or rust-toolchain, else stable, and updates it
# when the runner image has an older copy. rustup fetches a missing toolchain on first use, but it never
# updates one that is installed. RUSTUP_TOOLCHAIN and a default set with `rustup default` are not read.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# Without GITHUB_OUTPUT, channel.py only prints its values.
toolchain=$(GITHUB_OUTPUT='' INPUT_TOOLCHAIN=stable python3 "$here/channel.py" | sed -n 's/^toolchain=//p')
rustup toolchain install "$toolchain" --profile minimal --no-self-update

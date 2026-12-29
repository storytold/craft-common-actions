#!/usr/bin/env bash
# Adds a swap file and turns on zswap (see action.yml).
set -euo pipefail

zswap="${ZSWAP_PARAMETERS:-/sys/module/zswap/parameters}"
file=/craft-swap

df -h /
# In bytes: df rounds -B1G up.
size=$(( $(df --output=avail -B1 / | tail -n 1 | tr -dc '0-9') / 1073741824 - 20 ))
if [[ "$size" -gt 16 ]]; then size=16; fi
if [[ "$size" -lt 2 ]]; then
  echo "::warning::too little free space on / for a swap file; continuing without one"
else
  sudo fallocate -l "${size}G" "$file"
  sudo chmod 600 "$file"
  sudo mkswap "$file" >/dev/null
  sudo swapon "$file"
fi

set_zswap() {
  printf '%s\n' "$2" | sudo tee "$zswap/$1" >/dev/null
}

# The pool may take up to 40% of RAM. The shrinker would write pages to the disk before the pool is
# full. It is not in every kernel.
if [[ -d "$zswap" ]] && set_zswap max_pool_percent 40 &&
   { [[ ! -e "$zswap/shrinker_enabled" ]] || set_zswap shrinker_enabled N; } &&
   set_zswap enabled Y && [[ "$(cat "$zswap/enabled")" = Y ]]; then
  grep -H . "$zswap"/*
else
  echo "::warning::zswap could not be turned on; swapped memory goes to the disk uncompressed"
fi
swapon --show
free -b

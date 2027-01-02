#!/usr/bin/env bash
# Installs the riscv64 cross toolchain. Runs as the runner user and calls sudo itself.
# Takes no arguments.
#
# Every download has a time limit, as in install-apt-packages: apt never leaves a mirror that keeps
# the connection open and sends little or nothing. That script cannot install these packages,
# because amd64 and riscv64 have to come from one pair of mirrors. So an attempt here is the whole
# sequence: choose the pair, update, hold the versions and download. After an attempt that failed
# or ran out of time, the next one prefers another pair. Only downloads are limited; dpkg is never killed.
set -euo pipefail

if [[ "$#" -ne 0 ]]; then
  echo "::error::install-riscv64-cross: unknown arguments: $*"
  exit 2
fi

here=$(dirname "${BASH_SOURCE[0]}")
# Seconds the update and the download may each take, seconds the last download may take, and how
# many attempts are made. The wait for cloud-init gets as long as one update. Jobs with a short
# timeout set shorter ones.
timeout=${APT_NETWORK_TIMEOUT-300}
last_timeout=${APT_NETWORK_LAST_TIMEOUT-600}
attempts=3
if [[ ! "$timeout" =~ ^[1-9][0-9]*$ ]]; then
  echo "::error::install-riscv64-cross: APT_NETWORK_TIMEOUT must be a positive decimal integer"
  exit 2
fi
if [[ ! "$last_timeout" =~ ^[1-9][0-9]*$ ]]; then
  echo "::error::install-riscv64-cross: APT_NETWORK_LAST_TIMEOUT must be a positive decimal integer"
  exit 2
fi
# CRAFT_APT_ROOT stands in for / in tests.
lists=${CRAFT_APT_ROOT:-}/etc/apt/sources.list.d

packages=(
  gcc-riscv64-linux-gnu binutils-riscv64-linux-gnu libc6-dev-riscv64-cross libc6-dev:riscv64 qemu-user
  libxkbcommon-dev:riscv64 libwayland-dev:riscv64 libx11-dev:riscv64 libxrandr-dev:riscv64
  libxi-dev:riscv64 libgl1-mesa-dev:riscv64 libasound2-dev:riscv64 libdbus-1-dev:riscv64 pkg-config
  desktop-file-utils appstream
)

sudo dpkg --add-architecture riscv64
# Only the selected Ubuntu mirrors supply the cross toolchain. An unrelated feed on the runner
# (e.g. packages.microsoft.com) can fail the entire update with a 403.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
sources="$work/ubuntu.list"
apt_sources=(-o "Dir::Etc::sourcelist=$sources" -o Dir::Etc::sourceparts=-)
opts=("${apt_sources[@]}" -o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)

# cloud-init may still be about to write the image's apt sources. This waits once, not before every
# attempt: a cloud-init that never finishes would use up the job's time.
sudo env CRAFT_CLOUD_INIT_TIMEOUT="$timeout" "$here/../configure-apt-mirrors/wait-for-cloud-init.sh"

pair_failed=
for ((attempt = 1; ; attempt++)); do
  # amd64 and riscv64 from one pair of mirrors serving the same snapshot, with fallbacks outside
  # ubuntu.com; the script explains the choice.
  sudo "$here/select-mirrors.sh" --no-cloud-init-wait ${pair_failed:+--pair-failed}
  cat "$lists"/{amd64-primary,amd64-security,riscv64}.list > "$sources"
  limit=$timeout
  status=0
  operation='updating the package indexes'
  # Error-Mode=any: an index that failed to download fails the update; apt-get otherwise only warns,
  # and the versions below would be chosen from half of the indexes.
  # Leave the other feeds' cached indexes intact for subsequent steps.
  sudo timeout --kill-after=30 "$limit" apt-get update "${opts[@]}" -o APT::Update::Error-Mode=any \
    --no-list-cleanup || status=$?
  if [[ "$status" -eq 0 ]]; then
    # Multi-Arch: same packages held at a version both architectures have; the script explains.
    sudo "$here/match-versions.sh" "${apt_sources[@]}"
    if [[ "$attempt" -ge "$attempts" ]]; then
      limit=$last_timeout
    fi
    operation='downloading the packages'
    sudo timeout --kill-after=30 "$limit" apt-get install "${opts[@]}" -y --no-install-recommends \
      --allow-downgrades --download-only "${packages[@]}" || status=$?
  fi
  if [[ "$status" -eq 0 ]]; then
    break
  fi
  if [[ "$attempt" -ge "$attempts" ]]; then
    echo "::error::install-riscv64-cross: $operation failed on attempt $attempt"
    exit 1
  fi
  # apt has nowhere else to go when its only pair fails, so any failure moves on, not only one that
  # ran out of time.
  pair_failed=1
  echo "::warning::install-riscv64-cross: attempt $attempt exited $status (124: over ${limit}s); retrying"
  sleep 5
done
# Everything is downloaded: this only unpacks and configures. --no-download makes a missing file an
# error, because this command has no time limit.
sudo apt-get install "${opts[@]}" --no-download -y --no-install-recommends --allow-downgrades "${packages[@]}"

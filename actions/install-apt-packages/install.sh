#!/usr/bin/env bash
# Installs Ubuntu packages with apt-get, with a time limit on every download and another mirror
# after a slow one. Runs as the runner user and calls sudo itself.
#
# The other actions and the workflows here install their packages through this script or through
# the action beside it, never with a plain apt-get: apt has no limit on how long a download takes.
#
# Usage: install.sh [--keep-debs DIR] PACKAGE...
#   --keep-debs DIR  download the .deb files to DIR and leave the current ones there, owned by the
#                    calling user, for a cache.
set -euo pipefail

debs=
if [[ "${1-}" == --keep-debs ]]; then
  debs=${2-}
  if [[ -z "$debs" ]]; then
    echo "::error::install-apt-packages: --keep-debs needs a directory"
    exit 2
  fi
  shift 2
fi
if [[ "$#" -eq 0 ]]; then
  echo "::error::install-apt-packages: no packages given"
  exit 2
fi

# Seconds one attempt at a mirror download may take, seconds the last attempt at the packages may
# take, and how many attempts are made. The wait for cloud-init gets as long as one attempt. Jobs
# with a short timeout set shorter ones.
timeout=${APT_NETWORK_TIMEOUT-300}
last_timeout=${APT_NETWORK_LAST_TIMEOUT-600}
attempts=3
if [[ ! "$timeout" =~ ^[1-9][0-9]*$ ]]; then
  echo "::error::install-apt-packages: APT_NETWORK_TIMEOUT must be a positive decimal integer"
  exit 2
fi
if [[ ! "$last_timeout" =~ ^[1-9][0-9]*$ ]]; then
  echo "::error::install-apt-packages: APT_NETWORK_LAST_TIMEOUT must be a positive decimal integer"
  exit 2
fi
# CRAFT_CONFIGURE_MIRRORS stands in for the mirror script in tests.
configure_mirrors=${CRAFT_CONFIGURE_MIRRORS-$(dirname "${BASH_SOURCE[0]}")/../configure-apt-mirrors/configure-apt-mirrors.sh}

# The man-db trigger rebuilds the manual page index after every install; CI never reads it.
sudo rm -f /var/lib/man-db/auto-update
# A slow or stalled mirror connection is retried instead of holding the job for minutes.
opts=(-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30
      -o APT::Keep-Downloaded-Packages=true)
if [[ -n "$debs" ]]; then
  mkdir -p "$debs/partial"
  # The directory belongs to the runner user, so downloads run as root rather than as apt's _apt
  # sandbox user, which could not write there.
  opts+=(-o "Dir::Cache::Archives=$debs" -o APT::Sandbox::User=root)
fi

# cloud-init may still be about to write the image's apt sources. This waits once, not before every
# attempt: a cloud-init that never finishes would use up the job's time. If it writes them later, the
# next mirror check changes them again.
sudo env CRAFT_CLOUD_INIT_TIMEOUT="$timeout" "$(dirname "${BASH_SOURCE[0]}")/../configure-apt-mirrors/wait-for-cloud-init.sh"

# Acquire timeouts don't end a connection that stays open and sends nothing: one such stall held a
# job for 58 minutes until its own timeout. So each mirror download also has a wall-clock limit and
# is retried. Only downloads are limited; dpkg is never killed.
# Before each attempt the mirrors are checked again (configure-apt-mirrors): one that stopped
# answering moves to the end of the list, and mirrors outside ubuntu.com take over when no
# ubuntu.com host resolves. Without the check, every attempt spent its time on the same dead names.
# When a download times out, apt does not report which mirror it used. The first mirror in the list
# moves behind the other mirrors that answer. The packages downloaded so far are kept, and the last
# attempt at them gets more time.
lead_was_slow=
network() {
  local attempt status limit
  for ((attempt = 1; ; attempt++)); do
    sudo "$configure_mirrors" --no-cloud-init-wait ${lead_was_slow:+--lead-was-slow} || echo "::warning::install-apt-packages: configuring the apt mirrors failed; keeping the current sources"
    limit=$timeout
    if [[ "$1" == install ]] && [[ "$attempt" -ge "$attempts" ]]; then
      limit=$last_timeout
    fi
    status=0
    sudo timeout --kill-after=30 "$limit" apt-get "${opts[@]}" "$@" || status=$?
    lead_was_slow=
    # 124: out of time; 137: out of time, and apt had to be killed.
    if [[ "$status" -eq 124 ]] || [[ "$status" -eq 137 ]]; then
      lead_was_slow=1
    fi
    if [[ "$status" -eq 0 ]] || [[ "$attempt" -ge "$attempts" ]]; then
      return "$status"
    fi
    echo "::warning::install-apt-packages: apt-get $1 attempt $attempt exited $status (124: over ${limit}s); retrying"
    sleep 5
  done
}

# Error-Mode=any: an index that failed to download fails the update, so it is retried (apt-get
# update otherwise warns and exits 0). Indexes still missing after the last attempt are only a
# warning: often they belong to a repository the packages don't need, and a package that does need
# one fails the download below.
if ! network update -o APT::Update::Error-Mode=any; then
  echo "::warning::install-apt-packages: apt-get update failed $attempts times; continuing with the indexes it has"
fi
if ! network install -y --no-install-recommends --download-only -- "$@"; then
  echo "::error::install-apt-packages: downloading the packages failed $attempts times"
  exit 1
fi
# Everything is downloaded: this only unpacks and configures. --no-download makes a missing file an
# error, because this command has no time limit.
sudo apt-get "${opts[@]}" install --no-download -y --no-install-recommends -- "$@"
if [[ -n "$debs" ]]; then
  sudo apt-get "${opts[@]}" autoclean
  sudo chown -R "$(id -u):$(id -g)" "$debs"
fi

#!/usr/bin/env bash
# Holds every Multi-Arch: same package installed for the runner's architecture at a version that
# riscv64 also has. Runs as root, after `apt-get update`.
#
# A Multi-Arch: same package (libgcc-s1, libstdc++6, gcc-14-base, ...) must have the same version
# for every architecture it is installed for. Launchpad builds each architecture separately, so an
# upload can reach amd64 while its riscv64 build is still running or has failed. On 11 Dec 2026
# gcc-14 14.2.0-4ubuntu2~24.04.2 was published to noble-security for amd64 after its riscv64 build
# failed; ports kept 14.2.0-4ubuntu2~24.04.1, and apt reported "libgcc-s1:riscv64 ... is not going
# to be installed" and "held broken packages". Both sides came from one snapshot, so choosing the
# mirrors does not help.
#
# For each such package this pins both architectures to the newest version both have, when either
# architecture would otherwise take a version the other lacks. The pins have priority 1001, so apt
# also moves an installed package back to that version; install with --allow-downgrades.
set -euo pipefail

# CRAFT_APT_ROOT stands in for / in tests.
root=${CRAFT_APT_ROOT:-}
pins="$root/etc/apt/preferences.d/install-riscv64-cross"
native=$(dpkg --print-architecture)
foreign=riscv64

mkdir -p "$(dirname "$pins")"
rm -f "$pins"

mapfile -t packages < <(dpkg-query -W -f='${Package} ${Architecture} ${Multi-Arch}\n' \
  | awk -v arch="$native" '$2 == arch && $3 == "same" { print $1 }' | sort -u)
if [[ "${#packages[@]}" = 0 ]]; then
  exit 0
fi

args=()
for p in "${packages[@]}"; do
  args+=("$p:$native" "$p:$foreign")
done

apt_stderr=$(mktemp)
trap 'rm -f -- "$apt_stderr"' EXIT

# "<package> <architecture> <version>" for every version apt knows, installed ones included.
# apt-cache exits non-zero when one name has no package for an architecture; the others still print.
# Use the same source options as the update and install steps.
versions=$({ apt-cache show "$@" "${args[@]}" 2> "$apt_stderr" || true; } \
  | awk '/^Package: /{p=$2} /^Architecture: /{a=$2} /^Version: /{v=$2}
         /^$/{if (p != "" && a != "" && v != "") print p, a, v; p = a = v = ""}
         END{if (p != "" && a != "" && v != "") print p, a, v}' \
  | sort -u)

if [[ -z "$versions" ]]; then
  apt_error=$(head -n 3 "$apt_stderr" | paste -sd ' ' -)
  printf '::warning::install-riscv64-cross: apt-cache show returned no versions%s\n' "${apt_error:+ ($apt_error)}"
  exit 0
fi

# The newest of the versions given as arguments.
newest() {
  local best=""
  for v in "$@"; do
    if [[ -z "$best" ]] || dpkg --compare-versions "$v" gt "$best"; then
      best=$v
    fi
  done
  echo "$best"
}

for p in "${packages[@]}"; do
  mapfile -t own < <(awk -v p="$p" -v a="$native" '$1 == p && $2 == a { print $3 }' <<< "$versions")
  mapfile -t other < <(awk -v p="$p" -v a="$foreign" '$1 == p && $2 == a { print $3 }' <<< "$versions")
  if [[ "${#own[@]}" = 0 ]] || [[ "${#other[@]}" = 0 ]]; then
    continue
  fi
  mapfile -t both < <(printf '%s\n' "${own[@]}" | grep -Fxf <(printf '%s\n' "${other[@]}") || true)
  if [[ "${#both[@]}" = 0 ]]; then
    echo "::warning::install-riscv64-cross: $p has no version that both $native and $foreign have"
    continue
  fi
  own_newest=$(newest "${own[@]}")
  other_newest=$(newest "${other[@]}")
  shared=$(newest "${both[@]}")
  if [[ "$own_newest" = "$shared" ]] && [[ "$other_newest" = "$shared" ]]; then
    continue
  fi
  # A name without an architecture pins only the native one, so each architecture gets its own.
  for arch in "$native" "$foreign"; do
    printf 'Package: %s:%s\nPin: version %s\nPin-Priority: 1001\n\n' "$p" "$arch" "$shared" >> "$pins"
  done
  echo "::notice::install-riscv64-cross: holding $p at $shared ($native has $own_newest, $foreign has $other_newest)"
done

#!/usr/bin/env bash
# Chooses where install-riscv64-cross reads Ubuntu from, and writes those apt sources.
# Runs as root.
#
# Multi-Arch: same packages (libc6, linux-libc-dev, zlib1g, ...) must have the same version for
# amd64 and riscv64, so both architectures have to come from one snapshot of the archive. The
# runner's amd64 mirror (azure.archive.ubuntu.com) lags ports.ubuntu.com for hours, leaving apt
# without a matching pair: it reports "held broken packages" and names a dependency such as
# linux-libc-dev:riscv64 that "is not going to be installed". So this job reads amd64 and
# riscv64 from one pair of mirrors that serve the same snapshot, and nothing else.
#
# The pairs, in order: Ubuntu's own (archive and security.ubuntu.com, ports.ubuntu.com); dotsrc,
# which carries both trees; kernel.org with TU Chemnitz's ports. On 11 Nov 2026 no ubuntu.com
# name resolved on the runners, so the first pair alone left the job without riscv64 packages.
# A pair is used when both sides serve every suite and their InRelease files carry the same
# Date: Ubuntu signs one Release for archive and ports, so equal dates mean the same snapshot.
# When no pair matches, the first pair that answers is used anyway, with a warning.
#
# The image's own Ubuntu sources are disabled: the lists written here cover every suite the job
# installs from, and the image's mirrors would only add a second snapshot to mix in.
#
# Usage: select-mirrors.sh [--no-cloud-init-wait] [--pair-failed]
#   --no-cloud-init-wait  the caller has already waited for cloud-init.
#   --pair-failed  a download from the pair chosen last failed or ran out of time: for the rest of
#                  the job that pair comes after the others, the latest addition last. It is still
#                  used when no other pair serves one snapshot.
set -euo pipefail

cloud_init_wait=1
if [[ "${1-}" == --no-cloud-init-wait ]]; then
  cloud_init_wait=
  shift
fi
pair_failed=
if [[ "$#" -eq 1 && "${1-}" == --pair-failed ]]; then
  pair_failed=1
elif [[ "$#" -ne 0 ]]; then
  echo "::error::install-riscv64-cross: unknown arguments: $*"
  exit 2
fi

# cloud-init may still be about to write ubuntu.sources (and re-enable it); wait for it first.
if [[ -n "$cloud_init_wait" ]]; then
  "$(dirname "${BASH_SOURCE[0]}")/../configure-apt-mirrors/wait-for-cloud-init.sh"
fi

# CRAFT_APT_ROOT stands in for / in tests.
root=${CRAFT_APT_ROOT:-}
apt_dir="$root/etc/apt"
codename=$(sed -n 's/^VERSION_CODENAME=//p' "$root/etc/os-release" | tr -d '"')
components="main universe restricted multiverse"
suites=("$codename" "$codename-updates" "$codename-security")

# amd64 base, amd64 security pocket, riscv64 (ports) base.
pairs=(
  "https://archive.ubuntu.com/ubuntu https://security.ubuntu.com/ubuntu https://ports.ubuntu.com/ubuntu-ports"
  "https://mirrors.dotsrc.org/ubuntu https://mirrors.dotsrc.org/ubuntu https://mirrors.dotsrc.org/ubuntu-ports"
  "https://mirrors.edge.kernel.org/ubuntu https://mirrors.edge.kernel.org/ubuntu https://ftp.tu-chemnitz.de/pub/linux/ubuntu-ports"
)

tmp=$(mktemp -d)
staged=
trap 'rm -rf "$tmp" ${staged:+"$staged"}' EXIT

# Every InRelease of every pair at once, so dead mirrors cost one timeout in all.
for p in "${!pairs[@]}"; do
  read -r amd64 security ports <<< "${pairs[$p]}"
  for s in "${!suites[@]}"; do
    suite=${suites[$s]}
    base=$amd64
    if [[ "$suite" == *-security ]]; then
      base=$security
    fi
    for side in amd64 riscv64; do
      url="$base/dists/$suite/InRelease"
      if [[ "$side" = riscv64 ]]; then
        url="$ports/dists/$suite/InRelease"
      fi
      (
        if curl --proto '=https' -fsS --connect-timeout 5 --max-time 30 -o "$tmp/$p-$s-$side" "$url" \
          2> "$tmp/$p-$s-$side.err"; then
          touch "$tmp/$p-$s-$side.ok"
        fi
      ) &
    done
  done
done
wait

# The index of the pair chosen last, and those of the failed pairs, one per line, the latest
# addition last.
chosen_file="$apt_dir/craft-riscv64-pair.txt"
failed_file="$apt_dir/craft-riscv64-failed-pairs.txt"
touch "$failed_file"
if [[ -n "$pair_failed" ]] && [[ -s "$chosen_file" ]]; then
  last=$(cat "$chosen_file")
  { grep -vxF -- "$last" "$failed_file" || true; } > "$tmp/failed"
  echo "$last" >> "$tmp/failed"
  cat "$tmp/failed" > "$failed_file"
  echo "::notice::install-riscv64-cross: a download from pair $((last + 1)) failed; the other pairs come first now"
fi
order=()
for p in "${!pairs[@]}"; do
  if ! grep -qxF -- "$p" "$failed_file"; then
    order+=("$p")
  fi
done
while IFS= read -r p; do
  order+=("$p")
done < "$failed_file"

chosen=""
reachable=""
for p in "${order[@]}"; do
  answered=1
  same=1
  for s in "${!suites[@]}"; do
    for side in amd64 riscv64; do
      if [[ ! -e "$tmp/$p-$s-$side.ok" ]]; then
        answered=0
        echo "::warning::install-riscv64-cross: no ${suites[$s]} InRelease for $side from pair $((p + 1)) ($(tr '\n' ' ' < "$tmp/$p-$s-$side.err"))"
      fi
    done
    if [[ "$answered" = 1 ]]; then
      if ! grep -q 'main/binary-riscv64/Packages' "$tmp/$p-$s-riscv64"; then
        answered=0
        echo "::warning::install-riscv64-cross: pair $((p + 1)) lists no riscv64 packages for ${suites[$s]}"
      elif [[ "$(grep -m1 '^Date:' "$tmp/$p-$s-amd64")" != "$(grep -m1 '^Date:' "$tmp/$p-$s-riscv64")" ]]; then
        same=0
      fi
    fi
  done
  if [[ "$answered" = 1 ]] && [[ "$same" = 1 ]]; then
    chosen=$p
    break
  fi
  if [[ "$answered" = 1 ]]; then
    echo "::warning::install-riscv64-cross: pair $((p + 1)) serves different amd64 and riscv64 snapshots"
    if [[ -z "$reachable" ]]; then
      reachable=$p
    fi
  fi
done
if [[ -z "$chosen" ]]; then
  chosen=${reachable:-${order[0]}}
  echo "::warning::install-riscv64-cross: no mirror pair serves one snapshot for both architectures; using pair $((chosen + 1)), so apt may report held broken packages"
fi
read -r amd64 security ports <<< "${pairs[$chosen]}"
echo "$chosen" > "$chosen_file"

mkdir -p "$apt_dir/sources.list.d"
for suite in "$codename" "$codename-updates"; do
  echo "deb [arch=amd64] $amd64 $suite $components"
done > "$apt_dir/sources.list.d/amd64-primary.list"
echo "deb [arch=amd64] $security $codename-security $components" > "$apt_dir/sources.list.d/amd64-security.list"
for suite in "${suites[@]}"; do
  echo "deb [arch=riscv64] $ports $suite $components"
done > "$apt_dir/sources.list.d/riscv64.list"

# Puts $tmp/image in the place of the file $1 in one step, with the owner and the mode of $1.
# The EXIT trap removes the staged file when a command here fails.
replace_source() {
  staged=$(mktemp "$1.XXXXXX")
  cp -p -- "$1" "$staged"
  cat "$tmp/image" > "$staged"
  mv -f -- "$staged" "$1"
}

# The image's Ubuntu sources: deb822 stanzas get Enabled: no, one-line entries are commented out.
if [[ -f "$apt_dir/sources.list.d/ubuntu.sources" ]] && ! grep -q '^Enabled: no' "$apt_dir/sources.list.d/ubuntu.sources"; then
  awk '{ print } /^Types: / { print "Enabled: no" }' "$apt_dir/sources.list.d/ubuntu.sources" > "$tmp/image"
  replace_source "$apt_dir/sources.list.d/ubuntu.sources"
fi
if [[ -f "$apt_dir/sources.list" ]]; then
  sed -E 's/^(deb|deb-src)([[:space:]])/# install-riscv64-cross: \1\2/' "$apt_dir/sources.list" > "$tmp/image"
  replace_source "$apt_dir/sources.list"
fi

echo "Ubuntu sources for amd64 and riscv64 (pair $((chosen + 1))):"
cat "$apt_dir/sources.list.d/amd64-primary.list" "$apt_dir/sources.list.d/amd64-security.list" \
  "$apt_dir/sources.list.d/riscv64.list" | sed 's/^/  /'

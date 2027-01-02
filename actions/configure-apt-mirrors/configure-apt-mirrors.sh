#!/usr/bin/env bash
# Points the runner's Ubuntu archive sources at a mirror list that does not depend on ubuntu.com
# alone, with the mirrors that answer right now first. Runs as root; safe to run again.
#
# The runner images read the archive from azure.archive, archive and security.ubuntu.com
# (through mirror+file:/etc/apt/apt-mirrors.txt), or on arm from ports.ubuntu.com. All of them
# sit in the ubuntu.com DNS zone: on 11 Nov 2026 none of them resolved for half an hour, apt
# spent each retry on 20-second lookups of the same dead names, and the jobs failed. So the list
# keeps the image's mirrors in the image's order and adds two full mirrors outside ubuntu.com.
# Each mirror is checked first: the ones that serve this release's InRelease keep their order,
# the others move to the end, where apt still falls back to them. Every mirror carries the same
# archive signed with Ubuntu's key, which apt checks wherever the files come from.
#
# A mirror can also answer and then send almost nothing: on 29 Dec 2026 azure.archive sent less
# than 200 kB a second for a quarter of an hour, and apt, which only leaves a mirror that fails,
# read everything from it. If the first mirror runs out of time (10 seconds) before sending 3 MiB
# of the release's universe package index, it is written to craft-apt-slow-mirrors.txt and the next
# mirror is measured. A missing index file leaves the mirror in place. The mirrors in that file
# come after the other answering ones for the rest of the job, the latest addition last.
#
# Usage: configure-apt-mirrors.sh [--no-cloud-init-wait] [--lead-was-slow]
#   --no-cloud-init-wait  the caller has already waited for cloud-init.
#   --lead-was-slow  a download from the current list ran out of time: its first mirror counts as
#                    slow, whatever it sends now.
#
# Only the image's own source files change. A list another action adds keeps its own URIs:
# install-riscv64-cross pins amd64 and riscv64 to one pair of mirrors so both architectures match.
#
# A job whose Harden-Runner policy blocks egress must allow these hosts on port 443:
#   amd64: mirrors.edge.kernel.org, mirrors.dotsrc.org (the workflows allow *.kernel.org, *.dotsrc.org)
#   arm64: mirrors.dotsrc.org, ftp.tu-chemnitz.de
# A blocked mirror only fails its check and goes to the end of the list. apt's SRV lookups
# (_https._tcp.<host>) are turned off: Harden-Runner blocks those names, and apt does not need them.
set -euo pipefail

cloud_init_wait=1
if [[ "${1-}" == --no-cloud-init-wait ]]; then
  cloud_init_wait=
  shift
fi
lead_was_slow=
if [[ "$#" -eq 1 && "${1-}" == --lead-was-slow ]]; then
  lead_was_slow=1
elif [[ "$#" -ne 0 ]]; then
  echo "::error::configure-apt-mirrors: unknown arguments: $*"
  exit 2
fi

# cloud-init may still be about to write ubuntu.sources; changing it before then is undone.
if [[ -n "$cloud_init_wait" ]]; then
  "$(dirname "${BASH_SOURCE[0]}")/wait-for-cloud-init.sh"
fi

# CRAFT_APT_ROOT and CRAFT_APT_ARCH stand in for / and the dpkg architecture in tests.
root=${CRAFT_APT_ROOT:-}
apt_dir="$root/etc/apt"
list_name=craft-apt-mirrors.txt
list_uri="mirror+file:/etc/apt/$list_name"
arch=${CRAFT_APT_ARCH:-$(dpkg --print-architecture)}
codename=$(sed -n 's/^VERSION_CODENAME=//p' "$root/etc/os-release" | tr -d '"')
if [[ -z "$codename" ]]; then
  echo "::warning::configure-apt-mirrors: no VERSION_CODENAME in /etc/os-release; apt sources left as they are"
  exit 0
fi

case "$arch" in
  amd64 | i386)
    mirrors=(
      http://azure.archive.ubuntu.com/ubuntu/
      https://archive.ubuntu.com/ubuntu/
      https://security.ubuntu.com/ubuntu/
      https://mirrors.edge.kernel.org/ubuntu/
      https://mirrors.dotsrc.org/ubuntu/
    )
    ;;
  *)
    mirrors=(
      https://ports.ubuntu.com/ubuntu-ports/
      https://mirrors.dotsrc.org/ubuntu-ports/
      https://ftp.tu-chemnitz.de/pub/linux/ubuntu-ports/
    )
    ;;
esac

# The image's sources: one-line entries in sources.list (22.04) or the deb822 ubuntu.sources
# (24.04 and later).
sources=()
for file in "$apt_dir/sources.list" "$apt_dir/sources.list.d/ubuntu.sources"; do
  if [[ -f "$file" ]]; then
    sources+=("$file")
  fi
done
if [[ "${#sources[@]}" -eq 0 ]]; then
  echo "::warning::configure-apt-mirrors: no sources.list or ubuntu.sources; apt sources left as they are"
  exit 0
fi

# Check every mirror at once, so a dead one costs one timeout rather than one per mirror.
results=$(mktemp -d)
trap 'rm -rf "$results"' EXIT
for i in "${!mirrors[@]}"; do
  (
    if curl --proto '=http,https' -fsS -o /dev/null -r 0-0 --connect-timeout 5 --max-time 10 \
      "${mirrors[$i]}dists/$codename/InRelease" 2> "$results/$i.err"; then
      touch "$results/$i.ok"
    fi
  ) &
done
wait

# The slow mirrors, one per line, the latest addition last.
slow_file="$apt_dir/craft-apt-slow-mirrors.txt"
touch "$slow_file"
is_slow() {
  grep -qxF -- "$1" "$slow_file"
}
mark_slow() {
  { grep -vxF -- "$1" "$slow_file" || true; } > "$results/slow"
  echo "$1" >> "$results/slow"
  install -m 0644 "$results/slow" "$slow_file"
}
# Fails only when the mirror runs out of time before it has sent 3 MiB (one that ignores the range
# may send more). Any other answer, such as a missing file, says nothing about its speed.
fast_enough() {
  local status=0 bytes
  bytes=$(curl --proto '=http,https' -fsS -o /dev/null -w '%{size_download}' -r 0-3145727 \
    --connect-timeout 5 --max-time 10 \
    "$1dists/$codename/universe/binary-$arch/Packages.gz" 2> /dev/null) || status=$?
  [[ "$status" -ne 28 ]] || [[ "${bytes%%[!0-9]*}" -ge 3145728 ]]
}

if [[ -n "$lead_was_slow" ]] && [[ -s "$apt_dir/$list_name" ]]; then
  lead=$(head -n 1 "$apt_dir/$list_name" | cut -f 1)
  mark_slow "$lead"
  echo "::notice::configure-apt-mirrors: A download ran out of time while $lead was first in the list; apt now tries the other mirrors first"
fi

ordered=()
late=()
for i in "${!mirrors[@]}"; do
  mirror=${mirrors[$i]}
  if is_slow "$mirror"; then
    continue
  elif [[ ! -e "$results/$i.ok" ]]; then
    late+=("$i")
  # Once a mirror has led the list, the ones behind it are not measured.
  elif [[ "${#ordered[@]}" -gt 0 ]] || fast_enough "$mirror"; then
    ordered+=("$mirror")
  else
    mark_slow "$mirror"
    echo "::notice::configure-apt-mirrors: $mirror did not send 3 MiB in 10 seconds; apt tries it after the other mirrors that answer"
  fi
done
# The slow mirrors go behind their peers: the answering ones here, the others at the end.
while IFS= read -r mirror; do
  for i in "${!mirrors[@]}"; do
    if [[ "${mirrors[$i]}" != "$mirror" ]]; then
      continue
    elif [[ -e "$results/$i.ok" ]]; then
      ordered+=("$mirror")
    else
      late+=("$i")
    fi
  done
done < "$slow_file"
# A mirror that fails while another one answers is a notice: apt reads from the one that answered.
# When none answers, apt has nothing to read from first, and that is a warning.
level=warning
if [[ "${#ordered[@]}" -gt 0 ]]; then
  level=notice
fi
# With set -u, bash before 4.4 reports a plain "${late[@]}" as unbound when it is empty.
for i in ${late[@]+"${late[@]}"}; do
  reason=$(tr '\n' ' ' < "$results/$i.err")
  echo "::$level::configure-apt-mirrors: ${mirrors[$i]} did not serve $codename/InRelease (${reason:-no answer}); apt tries it last"
  ordered+=("${mirrors[$i]}")
done

{
  for i in "${!ordered[@]}"; do
    printf '%s\tpriority:%d\n' "${ordered[$i]}" "$((i + 1))"
  done
} > "$results/list"
install -m 0644 "$results/list" "$apt_dir/$list_name"
mkdir -p "$apt_dir/apt.conf.d"
echo 'Acquire::EnableSrvRecords "false";' > "$apt_dir/apt.conf.d/99craft-no-srv"

# Each Ubuntu archive URI (or the image's own mirror list) becomes the new list. A deb822 URIs
# field naming several of them keeps one copy. Brackets, not backslashes: awk -v would eat those.
pattern='^(mirror[+]file:/etc/apt/apt-mirrors[.]txt|https?://(azure[.]archive|([a-z][a-z][.])?archive|security|([a-z][a-z][.])?ports)[.]ubuntu[.]com/ubuntu(-ports)?/?)$'
for file in "${sources[@]}"; do
  awk -v pattern="$pattern" -v list="$list_uri" '
    /^[[:space:]]*(deb|deb-src)[[:space:]]/ || /^URIs:/ {
      out = ""
      seen = 0
      for (i = 1; i <= NF; i++) {
        field = $i
        if (field ~ pattern) {
          if (seen) continue
          field = list
          seen = 1
        }
        out = out (i > 1 ? " " : "") field
      }
      print out
      next
    }
    { print }
  ' "$file" > "$results/source"
  if ! cmp -s "$results/source" "$file"; then
    cat "$results/source" > "$file"
  fi
done

echo "apt mirrors for $codename ($arch), in the order apt tries them:"
sed 's/^/  /' "$apt_dir/$list_name"

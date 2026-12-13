# The calling action supplies the pinned release identity and checksum.
# Cache archives record paths relative to the workspace. Match that layout when sharing.
prepare_tool_archive() {
  local tool="$1" version="$2" asset="$3" digest="$4" cache_root layout identity key path
  cache_root=".cache/craft-tool-archives"
  layout=$(realpath -ms --relative-to="$GITHUB_WORKSPACE" -- "$HOME/$cache_root")
  identity=$(printf '%s\n' "$tool" "$version" "$asset" "$digest" "$layout" | sha256sum)
  key="craft-tool-archive-v1-$RUNNER_OS-$RUNNER_ARCH-${identity%% *}"
  path="$cache_root/$key"
  printf 'key=%s\npath=~/%s\narchive=%s/%s\ndigest=%s\n' \
    "$key" "$path" "$HOME" "$path" "$digest" >> "$GITHUB_OUTPUT"
}

tool_download_retry_options=(--retry 3 --retry-connrefused --retry-max-time 120 --connect-timeout 15 --max-time 60)

download_tool_file() {
  curl --proto '=https' --proto-redir =https -fsSL "$@"
}

check_tool_archive() {
  if [[ ! "$1" =~ ^[[:xdigit:]]{64}$ ]]; then
    echo "::error::Expected one SHA-256 checksum for the tool archive"
    return 1
  fi
  printf '%s  %s\n' "$1" "$2" | sha256sum -c -
}

download_cached_tool_file() {
  local retry_http_618="$1" destination="$2" url="$3"
  shift 3
  if [[ "$retry_http_618" == 'true' ]]; then
    source "${BASH_SOURCE[0]%/*}/../download-release-asset.sh" || return
    fetch_release_asset "$url" "$destination" "$@"
  else
    download_tool_file "$@" -o "$destination" "$url"
  fi
}

fetch_verified_tool_archive() {
  local archive="$1" digest="$2" url="$3" retry_http_618="$4" temporary status quarantine
  shift 4
  if [[ -f "$archive" && ! -L "$archive" ]] && check_tool_archive "$digest" "$archive"; then
    return
  fi
  if [[ -e "$archive" || -L "$archive" ]]; then
    echo "::warning::Invalid tool archive in cache; downloading the official archive"
    if [[ -d "$archive" && ! -L "$archive" ]]; then
      quarantine=$(mktemp -d "${archive}.invalid.XXXXXX") || return
      mv -T -- "$archive" "$quarantine" || return
    else
      rm -f -- "$archive" || return
    fi
  fi
  mkdir -p -- "${archive%/*}" || return
  temporary=$(mktemp "${archive}.XXXXXX") || return
  if download_cached_tool_file "$retry_http_618" "$temporary" "$url" "$@" &&
    check_tool_archive "$digest" "$temporary" && mv -T -- "$temporary" "$archive"; then
    return
  else
    status=$?
    rm -f -- "$temporary"
    return "$status"
  fi
}

#!/usr/bin/env bash

# A failed HTTP 618 can be the final response of a signed release redirect.
# Start the retry at the original URL so GitHub can issue another redirect.
fetch_release_asset() (
    local url=$1 destination=$2 temporary status rc
    shift 2
    temporary=$(mktemp -- "$destination.download.XXXXXXXX") || return
    trap 'rm -f -- "$temporary"' EXIT

    local -a options=(--proto '=https' --proto-redir '=https' -fsSL --output "$temporary")
    if status=$(curl "$@" "${options[@]}" --write-out '%{response_code}' -- "$url"); then
        mv -f -- "$temporary" "$destination"
        return
    else
        rc=$?
    fi

    if [[ $rc != 22 || $status != 618 ]]; then
        return "$rc"
    fi

    printf '%s\n' 'Release asset returned HTTP 618. Retrying once from the original release URL.' >&2
    : > "$temporary" || return
    # A caller's transfer timeout takes precedence over the recovery default.
    curl --max-time 120 "$@" "${options[@]}" -- "$url" || return
    mv -f -- "$temporary" "$destination"
)

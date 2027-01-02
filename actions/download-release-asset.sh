#!/usr/bin/env bash

# A failed HTTP 618 can be the final response of a signed release redirect.
# Start the retry at the original URL so GitHub can issue another redirect.
fetch_release_asset() (
    local url=$1 destination=$2 temporary status rc
    shift 2
    temporary=$(mktemp -- "$destination.download.XXXXXXXX") || return
    trap 'rm -f -- "$temporary"' EXIT

    local -a options=(--proto '=https' --proto-redir '=https' -fsSL --output "$temporary" --write-out '%{response_code}')
    # Sets rc to the exit status of curl and status to the last response code.
    request() {
        rc=0
        status=$(curl "$@" "${options[@]}" -- "$url") || rc=$?
        status=${status: -3}
        # curl 8.14.1, the curl of macOS, ends with status 0 after an HTTP error when --retry is set.
        if [[ $rc == 0 && $status == [4-9][0-9][0-9] ]]; then
            rc=22
        fi
    }

    request "$@"
    if [[ $rc == 22 && $status == 618 ]]; then
        printf '%s\n' 'Release asset returned HTTP 618. Retrying once from the original release URL.' >&2
        : > "$temporary" || return
        # A caller's transfer timeout takes precedence over the recovery default.
        request --max-time 120 "$@"
    fi
    if [[ $rc != 0 ]]; then
        return "$rc"
    fi
    mv -f -- "$temporary" "$destination"
)

#!/usr/bin/env bash
# Bash parses the entire group before starting, even when read from a pipe.
{
    set -euo pipefail
    umask 077
    unset TAR_OPTIONS GZIP

    fail() {
        printf 'rve install: %s\n' "$*" >&2
        exit 1
    }

    case $# in
        0) ;;
        1) [[ $1 == --no-modify-path || $1 == --help ]] || fail 'Unknown option.' ;;
        *) fail 'Expected at most one option.' ;;
    esac
    [[ $(uname -s):$(uname -m) == Linux:x86_64 ]] || fail 'Linux x86_64 is required.'
    [[ ${HOME:-} == /* ]] || fail 'HOME must be absolute.'
    [[ ${TMPDIR:-/tmp} == /* ]] || fail 'TMPDIR must be absolute.'

    scratch=$(mktemp -d "${TMPDIR:-/tmp}/rve-online.XXXXXXXX")
    trap 'rm -rf -- "$scratch"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    cd -P -- "$scratch"
    curl -q --fail --silent --show-error --location --globoff \
        --proto '=https' --proto-redir '=https' --output bundle.tar.gz \
        -- '@ARCHIVE_URL@' </dev/null
    actual=$(sha256sum < bundle.tar.gz)
    [[ ${actual%% *} == '@ARCHIVE_SHA256@' ]] || fail 'Release SHA-256 mismatch.'
    tar -xzf bundle.tar.gz --no-same-owner --no-same-permissions
    sh ./install.sh "$@" </dev/null
}

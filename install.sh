#!/bin/sh
# Run from a trusted source checkout or an authenticated offline bundle.
# When sourced by Bash, isolate all installer options, traps and variables.
if [ -n "${BASH_SOURCE:-}" ] && [ "$BASH_SOURCE" != "$0" ]; then
    if [ "$#" -ne 0 ]; then
        /bin/sh -- "$BASH_SOURCE" "$@" || return $?
        return 0
    fi
    RVE_INSTALL_SOURCED=1 /bin/sh -- "$BASH_SOURCE" || return $?
    case ":${PATH-}:" in
        *":$HOME/.local/bin:"*) ;;
        *) export PATH="${PATH:+$PATH:}$HOME/.local/bin" ;;
    esac
    eval "$("$HOME/.local/bin/rve" completion bash)"
    return $?
fi

set -eu
umask 077
unset TAR_OPTIONS GZIP

fail() {
    printf 'rve install: %s\n' "$*" >&2
    exit 1
}

usage() {
    printf '%s\n' '用法  source ./install.sh  或  bash install.sh [--no-modify-path]' \
        '  默认安装到当前用户目录，配置 ~/.bashrc 中的 PATH 和 RVE 补全。' \
        '  --no-modify-path    保留现有终端配置。' \
        '  --build-bundle DIR  从源码生成离线发行目录，不安装。'
}

output=
case "$#:${1-}" in
    0:|1:--no-modify-path) ;;
    1:-h|1:--help) usage; exit 0 ;;
    2:--build-bundle) output=$2; [ -n "$output" ] || fail 'Missing bundle directory.' ;;
    *) usage >&2; exit 2 ;;
esac

[ "$(uname -s):$(uname -m)" = Linux:x86_64 ] || fail 'Linux x86_64 is required.'
case ${HOME:-} in
    /*) ;;
    *) fail 'HOME must be an absolute directory.' ;;
esac

bundle=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
manifest="$bundle/packaging/release.json"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/rve-install.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
scratch=$(CDPATH='' cd -- "$scratch" && pwd -P)

verify() {
    actual=$(sha256sum < "$1")
    if [ "${actual%% *}" != "$2" ]; then
        [ "${1##*/}" != runtime.tar.gz ] || fail 'Runtime SHA-256 mismatch.'
        fail "SHA-256 mismatch for ${1##*/}."
    fi
}

download() {
    case $1 in https://*) ;; *) fail 'HTTPS required.' ;; esac
    curl -q --fail --silent --show-error --location --globoff --proto '=https' --proto-redir '=https' \
        --retry 2 --connect-timeout 20 --max-time 300 --output "$2" "$1" ||
        fail "下载失败，请检查网络后重试，或使用离线包。文件 ${2##*/}"
    verify "$2" "$3"
}

if [ -f "$manifest" ]; then
    [ -z "$output" ] || fail '--build-bundle requires a source checkout.'
    # Read the digest before executing any bundled Python.
    expected=$(sed -n 's/^  "runtime_sha256": "\([0-9a-f][0-9a-f]*\)",$/\1/p' "$manifest")
    printf '%s\n' '正在校验本地安装包…'
    cp -- "$bundle/packaging/runtime.tar.gz" "$scratch/runtime.tar.gz"
    verify "$scratch/runtime.tar.gz" "$expected"
else
    lock="$bundle/packaging/bootstrap.lock"
    [ -f "$lock" ] && [ -f "$bundle/scripts/build_release.py" ] &&
        [ -f "$bundle/src/env_management/__init__.py" ] ||
        fail '请使用完整的 RVE 源码目录或离线发行包。'
    command -v curl >/dev/null || fail '源码安装需要 curl，也可以使用离线包。'
    printf '%s\n' '正在下载并校验 RVE 运行时和依赖…'
    mkdir "$scratch/downloads"
    {
        read -r expected url
        download "$url" "$scratch/runtime.tar.gz" "$expected"
        while read -r hash url; do
            filename=${url##*/}
            case $filename in *.whl) ;; *) fail 'Invalid bootstrap wheel.' ;; esac
            download "$url" "$scratch/downloads/$filename" "$hash"
        done
    } < "$lock"
fi

mkdir "$scratch/runtime"
tar -xzf "$scratch/runtime.tar.gz" --no-same-owner --no-same-permissions -C "$scratch/runtime"
# Upstream standalone CPython archives use a python/ directory.
if [ ! -f "$scratch/runtime/bin/python3" ] && [ -f "$scratch/runtime/python/bin/python3" ]; then
    mv "$scratch/runtime" "$scratch/unpacked"
    mv "$scratch/unpacked/python" "$scratch/runtime"
fi
python=$(realpath -e -- "$scratch/runtime/bin/python3") || fail 'Missing bundled Python.'
case $python in
    "$scratch/runtime/"*) ;;
    *) fail 'Bundled Python must stay within its runtime.' ;;
esac

run_python() {
    env -u LD_PRELOAD -u LD_LIBRARY_PATH "$scratch/runtime/bin/python3" -IB "$@"
}

if [ ! -f "$manifest" ]; then
    printf '%s\n' '正在构建 RVE…'
    run_python "$bundle/scripts/build_release.py" --from-source --runtime "$scratch/runtime.tar.gz" \
        --wheels "$scratch/downloads" --output "${output:-$scratch/bundle}"
    if [ -n "$output" ]; then
        printf '离线发行目录已生成  %s\n' "$output"
        exit 0
    fi
    bundle="$scratch/bundle"
fi
printf '%s\n' '正在安装并自检…'
run_python "$bundle/packaging/install.py" "$bundle" "$scratch" "$expected" "$@"

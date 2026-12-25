"""Exercise the generated Bash bootstrap without a network or a system Python."""

import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from wheelhouse import make_wheel

REPO = Path(__file__).resolve().parents[1]
URL = "https://downloads.example.test:8443/linux/rve-1.0.tar.gz"


def build(bundle, output, url=URL):
    return subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO / "scripts/build_online_installer.py"),
            "--bundle",
            bundle,
            "--url",
            url,
            "--output",
            output,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.fixture
def bundle(tmp_path, wheels):
    for name in ("rve-robotics", "pip", "uv", "packaging", "tomlkit"):
        make_wheel(wheels, name, "1.0")
    runtime = tmp_path / "runtime.tar.gz"
    with tarfile.open(runtime, "w:gz") as archive:
        archive.addfile(tarfile.TarInfo("bin/python3"))
    bundle = tmp_path / "offline bundle"
    subprocess.run(
        [
            sys.executable,
            REPO / "scripts/build_release.py",
            "--runtime",
            runtime,
            "--wheels",
            wheels,
            "--output",
            bundle,
        ],
        check=True,
    )
    # Keep the real bundle layout, but observe the handoff without running Python.
    (bundle / "install.sh").write_text(
        """#!/bin/sh
set -eu
test -f packaging/bash_setup.py
test -f packaging/install.py
test -f packaging/release.json
test -f packaging/runtime.tar.gz
test "$(stat -c %a .)" = 700
printf '%s\\n' "$@" > "$HOME/args"
exit "${INSTALL_STATUS:-0}"
"""
    )
    (bundle / "private").write_text("must not be published")
    return bundle


@pytest.fixture
def online(tmp_path, bundle):
    output = tmp_path / "online files"
    result = build(bundle, output)
    assert result.returncode == 0, result.stderr
    archive = output / "rve-1.0.tar.gz"
    assert set(output.iterdir()) == {archive, output / "install.sh"}
    with tarfile.open(archive) as release:
        assert "private" not in release.getnames()
        assert sum(name.endswith(".whl") for name in release.getnames()) == 5

    tools = tmp_path / "tools"
    tools.mkdir()
    for command in ("sh", "uname", "mktemp", "rm", "sha256sum", "gzip", "stat", "cp", "mkdir"):
        (tools / command).symlink_to("/usr/bin/" + command)
    curl = tools / "curl"
    curl.write_text(
        """#!/bin/sh
set -eu
printf '%s\\n' "$@" > "$HOME/curl"
while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then cp "$ARCHIVE" "$2"; fi
    shift
done
exit "${CURL_STATUS:-0}"
"""
    )
    curl.chmod(0o755)
    tar = tools / "tar"
    tar.write_text('#!/bin/sh\necho tar > "$HOME/tar"\nexec /usr/bin/tar "$@"\n')
    tar.chmod(0o755)
    scratch = tmp_path / "temporary files"
    scratch.mkdir()
    script = output / "install.sh"

    def run(*args, pipe=False, **overrides):
        env = {
            "HOME": os.environ["HOME"],
            "TMPDIR": str(scratch),
            "PATH": str(tools),
            "ARCHIVE": str(archive),
        }
        env.update(overrides)
        result = subprocess.run(
            ["/bin/bash", *(["-s", "--"] if pipe else [script]), *args],
            check=False,
            cwd=tmp_path,
            env=env,
            input=script.read_text() if pipe else "",
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert not list(scratch.iterdir())
        return result

    return run, Path.home(), archive, script


@pytest.mark.parametrize("pipe", [True, False])
def test_online_handoff(online, pipe):
    run, home, _, _ = online
    result = run("--no-modify-path", pipe=pipe)
    assert result.returncode == 0, result.stderr
    assert (home / "args").read_text() == "--no-modify-path\n"
    args = (home / "curl").read_text().splitlines()
    assert args[0] == "-q"
    assert args[-1] == URL
    for option in ("--proto", "--proto-redir"):
        assert args[args.index(option) + 1] == "=https"
    assert {"--fail", "--location", "--globoff"} <= set(args)


def test_online_bad_digest_never_extracts(online):
    run, home, archive, _ = online
    with archive.open("ab") as stream:
        stream.write(b"changed")
    result = run(pipe=True)
    assert result.returncode and "SHA-256" in result.stderr
    assert not (home / "tar").exists()
    assert not (home / "args").exists()


def test_online_propagates_failure_status(online):
    run, home, _, _ = online
    assert run(CURL_STATUS="22").returncode == 22
    assert not (home / "tar").exists()
    assert run(INSTALL_STATUS="42", pipe=True).returncode == 42
    assert (home / "args").exists()


def test_incomplete_script_and_unsafe_inputs_never_download(online):
    run, home, _, script = online
    assert run(TMPDIR=".").returncode
    assert run(HOME=".").returncode
    assert run('$(echo injected > "$HOME/injected")').returncode
    script.write_text(script.read_text().rstrip()[:-1])
    assert run(pipe=True).returncode
    assert not (home / "curl").exists()
    assert not (home / "injected").exists()


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/rve.tar.gz",
        "https://user@example.test/rve.tar.gz",
        "https://example.test/../rve.tar.gz",
        "https://example.test/'$(id)'/rve.tar.gz",
        "https://example.test/rve.tar.gz?token=secret",
        "https://example.test/install.sh",
        "https://example.test:99999/rve.tar.gz",
    ],
)
def test_reject_unsafe_url(tmp_path, bundle, url):
    output = tmp_path / "online"
    assert build(bundle, output, url).returncode
    assert not output.exists()


def test_prevent_output_pollution(tmp_path, bundle):
    assert build(bundle, bundle / "online").returncode
    assert not (bundle / "online").exists()
    output = tmp_path / "online"
    output.mkdir()
    existing = output / "install.sh"
    existing.write_text("original")
    assert build(bundle, output).returncode
    assert existing.read_text() == "original"
    assert list(output.iterdir()) == [existing]
    source = bundle / "packaging/install.py"
    source.unlink()
    source.symlink_to(existing)
    assert build(bundle, tmp_path / "other").returncode
    assert not (tmp_path / "other").exists()


def test_corrupt_release_never_published(tmp_path, bundle):
    (bundle / "packaging/runtime.tar.gz").write_bytes(b"invalid")
    output = tmp_path / "online"
    result = build(bundle, output)
    assert result.returncode and "SHA-256" in result.stderr
    assert not output.exists()


def test_help_is_forwarded(online):
    run, home, _, _ = online
    result = run("--help", pipe=True)
    assert result.returncode == 0, result.stderr
    assert (home / "args").read_text() == "--help\n"


def test_output_path_normalization_keeps_input_clean(bundle):
    output = bundle / "unexpected" / ".." / ".." / "publish"
    result = build(bundle, output)
    assert result.returncode == 0, result.stderr
    assert not (bundle / "unexpected").exists()
    assert (bundle.parent / "publish/install.sh").exists()

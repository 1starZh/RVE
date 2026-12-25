"""Run the release installer's Bash setup only in a disposable home."""

import os
import runpy
import shlex
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


configure = runpy.run_path(str(REPO / "packaging/bash_setup.py"))["configure_bash"]


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "user [1] $(touch injected)"
    entry = home / ".local/bin/rve"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        '#!/bin/sh\necho "$@" >> "$HOME/calls"\n'
        f'exec {shlex.quote(sys.executable)} -m env_management "$@"\n'
    )
    entry.chmod(0o700)
    return home


def bash(home, command, path="/usr/bin:/bin"):
    # Source only the test user's file. /etc/bash.bashrc may print distro messages.
    return subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-ic", 'source "$HOME/.bashrc"; ' + command],
        env={
            "HOME": str(home),
            "PATH": path,
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        cwd=home,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.splitlines()


def test_fresh_bash_discovers_rve_without_starting_it_or_shadowing_python(home):
    configure(home)
    local = home / ".local/bin"
    (local / "python3").symlink_to("/bin/false")
    assert bash(home, 'echo "$PATH"; command -v rve; command -v python3') == [
        f"/usr/bin:/bin:{local}",
        str(local / "rve"),
        "/usr/bin/python3",
    ]
    assert not (home / "calls").exists()
    assert not (home / "injected").exists()
    assert stat.S_IMODE((home / ".bashrc").stat().st_mode) == 0o600


def test_registered_completion_uses_real_cli_and_skips_program_arguments(home):
    (home / "rve.toml").write_text('[env.vision]\n[env."$(touch injected)"]\n')
    configure(home)
    assert bash(
        home,
        """
        complete -p rve
        COMP_WORDS=(rve activate '') COMP_CWORD=2
        _rve_complete
        echo "${COMPREPLY[@]}"
        COMP_WORDS=(rve run vision -- act) COMP_CWORD=4
        _rve_complete
        echo "${#COMPREPLY[@]}"
        """,
    ) == ["complete -F _rve_complete rve", "vision", "0"]
    assert (home / "calls").read_text().splitlines() == ["_complete activate "]
    assert not (home / "injected").exists()


def test_repeat_preserves_existing_bytes_permissions_and_path_order(home):
    rc = home / ".bashrc"
    original = b"# custom \xff\nexport MY_SETTING=kept"
    rc.write_bytes(original)
    rc.chmod(0o640)
    configure(home)
    installed = rc.read_bytes()
    assert installed.startswith(original + b"\n")
    assert stat.S_IMODE(rc.stat().st_mode) == 0o640
    configure(home)
    assert rc.read_bytes() == installed
    path = f"/usr/bin:{home}/.local/bin:/bin"
    assert bash(home, 'source ~/.bashrc; echo "$MY_SETTING"; echo "$PATH"', path) == ["kept", path]


def test_concurrent_setup_installs_one_block(home):
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(configure, [home] * 8))
    assert (home / ".bashrc").read_bytes().count(b"# >>> rve initialize >>>") == 1


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "edited"])
def test_refuses_unsafe_or_ambiguous_bashrc_without_writing(home, kind):
    rc = home / ".bashrc"
    other = home.parent / "other"
    other.write_text("user data")
    if kind == "symlink":
        rc.symlink_to(other)
    elif kind == "hardlink":
        rc.hardlink_to(other)
    elif kind == "fifo":
        os.mkfifo(rc)
    else:
        rc.write_text("# >>> rve initialize >>>\nuser data\n# <<< rve initialize <<<\n")
        before = rc.read_bytes()
    with pytest.raises((OSError, ValueError), match=r"\.bashrc"):
        configure(home)
    assert other.read_text() == "user data"
    if kind == "edited":
        assert rc.read_bytes() == before

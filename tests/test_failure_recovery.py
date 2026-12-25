"""Crash and disk-full recovery in real, isolated wheelhouse projects."""

import errno
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from test_runtime import invoke
from wheelhouse import make_wheel

from env_management import cli as commands
from env_management.backends import targets, uv
from env_management.errors import Issue
from env_management.storage import store

UPGRADE = ["pip", "install", "camera-sdk==2.0"]


@pytest.fixture
def published(project, wheels, cli):
    for version in ("1.0", "2.0"):
        make_wheel(wheels, "camera-sdk", version)
    manifest = project / "rve.toml"
    manifest.write_text(
        'schema=1\n[workspace]\nmain="vision"\n[env.vision]\n'
        f'python="{sys.version_info.major}.{sys.version_info.minor}"\n'
        'add=["camera-sdk==1.0"]\nimports=["camera_sdk"]\n'
    )
    invoke(cli, "sync", "--yes")
    state = store.state(project)
    active = store.prefix(project, state, state["active"]["vision"])
    assert (active / ".rve-prefix").read_text() == active.name
    files = [manifest, project / ".rve/state.json", project / ".rve/local.toml"]
    files.extend(p for p in (project / "rve-locks").rglob("*") if p.is_file())
    return active, {p: p.read_bytes() for p in files}


def _recover(project, cli, published):
    active, before = published
    assert {p: p.read_bytes() for p in before} == before
    assert not (project / ".rve/transaction.json").exists()
    check = ["python", "-c", "import camera_sdk; print(camera_sdk.__version__)"]
    assert invoke(cli, *check).stdout.strip() == "1.0"

    (partial,) = set(active.parent.iterdir()) - {active}
    preview = json.loads(invoke(cli, "clean", "--json").stdout)["data"]
    assert [(entry["kind"], entry["path"]) for entry in preview["prefixes"]] == [
        ("orphan", str(partial.relative_to(project)))
    ]
    assert partial.exists()
    invoke(cli, "clean", "--yes")
    assert not partial.exists() and active.is_dir()
    assert {p: p.read_bytes() for p in before} == before

    invoke(cli, *UPGRADE)
    assert invoke(cli, *check).stdout.strip() == "2.0"
    assert active.is_dir()


def test_killed_during_venv_is_reclaimable(project, cli, published, tmp_path):
    # Kill only this child after the real venv exists, before uv.install gets control
    # back. Keep even the abruptly abandoned installer scratch space inside tmp_path.
    script = """
import os, signal
from env_management.backends import uv
from env_management.cli import main

original = uv._run
def interrupt(args, **kwargs):
    result = original(args, **kwargs)
    if args[0] == "venv" and not result.returncode:
        os.kill(os.getpid(), signal.SIGKILL)
    return result

uv._run = interrupt
raise SystemExit(main())
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, *UPGRADE],
        cwd=project,
        check=False,
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == -signal.SIGKILL, result.stderr
    _recover(project, cli, published)


@pytest.mark.parametrize("blocks_rollback", [False, True])
def test_disk_full_during_activation_rolls_back_manifest(
    project, cli, published, monkeypatch, capsys, blocks_rollback
):
    original = os.replace
    attempts = []

    def full(src, dst, **kwargs):
        if dst == project / ".rve/state.json" or (blocks_rollback and attempts):
            assert "camera-sdk==2.0" in (project / "rve.toml").read_text()
            attempts.append(Path(src))
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return original(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.chdir(project)
        patch.setattr(os, "replace", full)
        assert commands.main([*UPGRADE, "--json"]) == 4
    issue = json.loads(capsys.readouterr().out)["issues"][0]
    assert "rve storage" in issue["hint"] and "rve clean" in issue["hint"]
    assert len(attempts) == (2 if blocks_rollback else 1)
    assert not any(path.exists() for path in attempts)
    if blocks_rollback:
        # The first command after freeing space must finish the interrupted rollback.
        assert (project / ".rve/transaction.json").is_file()
        invoke(cli, "check", "vision")
    _recover(project, cli, published)


def test_venv_error_leaves_only_marked_build_and_never_claims_existing(project, monkeypatch):
    prefix = project / ".rve/prefixes/vision" / ("a" * 32)
    source = targets.source(project)
    target = targets.identify(Path(sys.executable))

    def fail(*args):
        raise Issue(4, "venv failed")

    monkeypatch.setattr(uv, "_install_step", fail)
    with pytest.raises(Issue, match="venv failed"):
        uv.install({}, prefix, target, source)
    marker = prefix / ".rve-prefix"
    assert marker.read_text() == prefix.name
    marker.unlink()
    with pytest.raises(Issue, match="受管前缀"):
        uv.install({}, prefix, target, source)
    assert not marker.exists()


def test_disk_full_writing_prefix_marker_leaves_no_unmarked_build(project, monkeypatch):
    prefix = project / ".rve/prefixes/vision" / ("b" * 32)
    original = os.replace

    def full(src, dst, **kwargs):
        if dst == prefix / ".rve-prefix":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return original(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError) as error:
        uv._new_prefix(prefix, targets.source(project))
    assert error.value.errno == errno.ENOSPC
    assert not prefix.exists()

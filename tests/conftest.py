"""Offline fixtures shared by the CLI and backend integration tests."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def clean_environment(tmp_path, monkeypatch):
    home = tmp_path / "isolated-home"
    home.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key in list(os.environ):
        if key.startswith(("RVE_", "UV_", "CONDA_", "PIP_")) or key in {
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])


@pytest.fixture
def wheels(tmp_path):
    folder = tmp_path / "local wheels"
    folder.mkdir()
    return folder


@pytest.fixture
def project(tmp_path, wheels):
    root = tmp_path / "robot project"
    (root / ".rve").mkdir(parents=True)
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    (root / ".rve/local.toml").write_text(
        f'[python]\n"{version}" = "{sys.executable}"\n'
        f'[source]\nid = "local"\nkind = "wheelhouse"\nlocation = "{wheels}"\n'
    )
    return root


@pytest.fixture
def cli(project):
    def invoke(*args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        return subprocess.run(
            [sys.executable, "-m", "env_management", *args],
            cwd=project,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )

    return invoke

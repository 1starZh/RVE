"""A source release must remain installable without exposing a developer's workspace."""

import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_source_distribution_and_wheel_contents(tmp_path):
    # Build in a copy so setuptools never reuses an old egg-info or build tree.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for name in ("docs", "examples", "packaging", "scripts", "src", "tests"):
        shutil.copytree(
            ROOT / name,
            checkout / name,
            ignore=shutil.ignore_patterns(
                ".rve", "rve-locks", "*.egg-info", "__pycache__", "superpowers"
            ),
        )
    for path in ROOT.iterdir():
        if path.is_file() and (
            path.suffix in {".md", ".toml", ".sh", ".in"} or path.name == "LICENSE"
        ):
            shutil.copyfile(path, checkout / path.name)
    for name in (
        ".env",
        "examples/quickstart/.rve/local.toml",
        "examples/quickstart/.rve/prefixes/robot/camera.py",
        "examples/quickstart/rve-locks/workspace.json",
        "docs/private.md",
        "packaging/local.whl",
    ):
        path = checkout / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("private")
    subprocess.run(
        [sys.executable, "-I", "-m", "build", "--no-isolation"],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    with tarfile.open(next((checkout / "dist").glob("*.tar.gz"))) as archive:
        source = {member.name.split("/", 1)[-1] for member in archive if member.isfile()}
    required = {
        "LICENSE",
        "README.md",
        "README.zh-CN.md",
        "install.sh",
        "packaging/bootstrap.lock",
        "packaging/bash_setup.py",
        "packaging/install.py",
        "packaging/online.sh",
        "scripts/build_release.py",
        "scripts/build_online_installer.py",
        "docs/guide.md",
        "docs/guide.zh-CN.md",
        "tests/wheelhouse.py",
        "tests/conftest.py",
        "examples/quickstart/rve.toml",
        "examples/robot_lab/rve.toml.in",
        "examples/r1pro/rve.toml",
    }
    assert not required - source
    assert not any(
        ".rve/" in n or "rve-locks/" in n or n.endswith((".whl", ".env", "private.md"))
        for n in source
    )
    with zipfile.ZipFile(next((checkout / "dist").glob("*.whl"))) as wheel:
        installed = set(wheel.namelist())
    assert "env_management/_bridge/startup/sitecustomize.py" in installed
    assert "env_management/cli/__init__.py" in installed
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in installed)
    assert all(name.startswith(("env_management/", "rve_robotics-")) for name in installed)

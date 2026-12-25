"""Managed pip installs against an offline wheelhouse, including a live Bash session."""

import subprocess
import sys
import tomllib

import pytest
from test_shell import Bash
from wheelhouse import make_wheel


@pytest.fixture
def managed(project, wheels, cli, monkeypatch):
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    for version in ("1.0", "2.0"):
        make_wheel(wheels, "camera-sdk", version)
    make_wheel(wheels, "vision-extra", "1.0")
    (project / "rve.toml").write_text(
        f"""schema = 1
[workspace]
main = "main"
[env.main]
python = "{sys.version_info.major}.{sys.version_info.minor}"
add = ["camera-sdk==1.0"]
[env.vision]
extends = "main"
[env.sibling]
extends = "main"
[bindings.directories]
perception = "vision"
simulation = "sibling"
"""
    )
    for folder in (project, project / "perception", project / "simulation"):
        folder.mkdir(exist_ok=True)
        (folder / "check.py").write_text(
            "from importlib.util import find_spec\n"
            "import camera_sdk\n"
            "print(camera_sdk.__version__, find_spec('vision_extra') is not None)\n"
        )
    result = cli("sync", "--yes")
    assert result.returncode == 0, result.stderr
    return project / "rve.toml"


@pytest.fixture
def shell(managed):
    terminal = Bash(managed.parent)
    try:
        terminal.wait("parent$")
        terminal.command("rve activate main")
        yield terminal
    finally:
        terminal.close()


def test_pip_install_updates_only_selected_branch_in_live_session(managed, shell):
    assert "\n1.0 False\n" in shell.command("python perception/check.py")
    shell.activate("vision")
    output = shell.command("pip install camera-sdk==2.0; echo status=$?")
    assert "\nstatus=0\n" in output
    assert "\n2.0 False\n" in shell.command("python perception/check.py")

    shell.command("cd simulation")
    assert "\nstatus=0\n" in shell.command("pip3 install vision-extra; echo status=$?")
    assert "\n2.0 True\n" in shell.command("python ../perception/check.py")
    assert "\n1.0 False\n" in shell.command("python check.py")
    shell.command("cd ..")
    shell.activate("main")
    for script in ("check.py", "simulation/check.py"):
        assert "\n1.0 False\n" in shell.command(f"python {script}")

    env = tomllib.loads(managed.read_text())["env"]
    assert env["vision"]["override"] == ["camera-sdk==2.0"]
    assert env["vision"]["add"] == ["vision-extra"]
    assert env["main"]["add"] == ["camera-sdk==1.0"]
    assert env["sibling"] == {"extends": "main"}


def test_rve_pip_without_activation(managed, cli):
    result = cli("pip", "install", "--env", "vision", "camera-sdk==2.0")
    assert result.returncode == 0, result.stderr
    assert cli("python", "perception/check.py").stdout.strip() == "2.0 False"
    show = subprocess.run(
        [sys.executable, "-I", "-m", "env_management", "pip", "show", "camera-sdk"],
        cwd=managed.parent / "perception",
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    assert "Version: 1.0" in show.stdout


def test_failed_pip_solve_preserves_declarations_and_active_branch(managed, shell, cli):
    files = (
        managed,
        managed.parent / "rve-locks/workspace.json",
        managed.parent / ".rve/state.json",
    )
    before = [path.read_bytes() for path in files]
    shell.activate("vision")
    shell.command("cd perception")
    output = shell.command("pip3 install camera-sdk==99.0; echo status=$?")
    assert "\nstatus=3\n" in output
    assert [path.read_bytes() for path in files] == before
    assert "\n1.0 False\n" in shell.command("python check.py")
    assert cli("python", "perception/check.py").stdout.strip() == "1.0 False"


def test_python_pip_requirements_and_publishing(managed, shell, cli):
    (managed.parent / "vision.txt").write_text("camera-sdk==2.0\nvision-extra\n")
    output = shell.command("python -m pip install --env vision -r vision.txt; echo status=$?")
    assert "\nstatus=0\n" in output
    assert "\n2.0 True\n" in shell.command("python perception/check.py")
    result = cli("sync", "--yes")
    assert result.returncode == 0, result.stderr
    assert cli("sync", "--locked").returncode == 0
    assert cli("python", "perception/check.py").stdout.strip() == "2.0 True"


def test_pip_cannot_publish_when_install_fails(managed, cli):
    files = (
        managed,
        managed.parent / ".rve/state.json",
        managed.parent / "rve-locks/workspace.json",
    )
    before = [p.read_bytes() for p in files]
    result = cli("pip", "install", "--env", "vision", "camera-sdk==2.0", "--target", "/tmp")
    assert result.returncode == 2 and "target" in result.stderr
    assert before == [p.read_bytes() for p in files]


def test_pip_commands_use_the_same_target(managed, shell):
    assert "Version: 1.0" in shell.command("pip show camera-sdk")
    shell.command("cd perception")
    assert "/prefixes/main/" in shell.command("pip show camera-sdk")
    shell.activate("vision")
    shell.command("cd ..")
    assert "\nstatus=0\n" in shell.command("pip install camera-sdk==2.0; echo status=$?")
    assert "Version: 2.0" in shell.command("python -m pip show camera-sdk")
    assert "status=2" in shell.command("rve activate missing; echo status=$?")
    assert "Version: 2.0" in shell.command("rve pip show camera-sdk")
    assert "camera-sdk==2.0" in shell.command("pip freeze")
    assert "camera-sdk" in shell.command("pip list")
    assert "\nstatus=0\n" in shell.command("pip check; echo status=$?")
    assert "Version: 1.0" in shell.command("pip show --env main camera-sdk")
    shell.activate("main")
    shell.command("cd perception")
    assert "Version: 1.0" in shell.command("pip show camera-sdk")


def test_install_from_bound_directory_keeps_active_parent(managed, shell):
    shell.command("cd perception")
    assert "\nstatus=0\n" in shell.command("pip install vision-extra; echo status=$?")
    shell.command("cd ..")
    assert "vision-extra" in tomllib.loads(managed.read_text())["env"]["main"]["add"]
    for script in ("check.py", "perception/check.py", "simulation/check.py"):
        assert "\n1.0 True\n" in shell.command(f"python {script}")


def test_new_package_requiring_different_inherited_version(managed, cli, wheels):
    make_wheel(wheels, "detector-v2", "1.0", requires=["camera-sdk>=2"])
    result = cli("pip", "install", "--env", "vision", "detector-v2")
    assert result.returncode == 0, result.stderr
    env = tomllib.loads(managed.read_text())["env"]
    assert env["vision"]["override"] == ["camera-sdk==2.0"]
    assert env["vision"]["add"] == ["detector-v2"]
    assert cli("python", "perception/check.py").stdout.strip() == "2.0 False"
    assert cli("python", "check.py").stdout.strip() == "1.0 False"
    assert cli("python", "simulation/check.py").stdout.strip() == "1.0 False"


def test_user_pins_are_never_silently_replaced(managed, cli, wheels):
    make_wheel(wheels, "detector-v2", "1.0", requires=["camera-sdk>=2"])
    before = managed.read_bytes()
    result = cli("pip", "install", "--env", "vision", "detector-v2", "camera-sdk==1.0")
    assert result.returncode == 3
    assert managed.read_bytes() == before


def test_later_install_in_parent_preserves_existing_child_constraint(managed, cli, wheels):
    make_wheel(wheels, "vision-extra", "2.0")
    assert cli("pip", "install", "--env", "vision", "vision-extra==1.0").returncode == 0
    result = cli("pip", "install", "vision-extra==2.0")
    assert result.returncode == 0, result.stderr
    env = tomllib.loads(managed.read_text())["env"]
    assert env["vision"]["override"] == ["vision-extra==1.0"]
    assert not env["vision"].get("add")
    assert "Version: 1.0" in cli("pip", "show", "--env", "vision", "vision-extra").stdout
    assert "Version: 2.0" in cli("pip", "show", "vision-extra").stdout

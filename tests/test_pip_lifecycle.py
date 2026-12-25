"""Offline CLI and live Bash coverage for managed upgrades and removals."""

import tomllib

from test_pip_workflow import managed as managed  # noqa: PLC0414 - pytest fixture discovery
from test_pip_workflow import shell as shell  # noqa: PLC0414 - pytest fixture discovery
from wheelhouse import make_wheel


def _snapshot(managed):
    return tuple(
        path.read_bytes()
        for path in (
            managed,
            managed.parent / ".rve/state.json",
            managed.parent / "rve-locks/workspace.json",
        )
    )


def test_upgrade_child_and_remove_override_from_another_bound_directory(managed, shell):
    shell.activate("vision")
    shell.command("cd simulation")
    output = shell.command("pip install -U camera-sdk; echo status=$?")
    assert "\nstatus=0\n" in output
    assert "Version: 2.0" in shell.command("pip show camera-sdk")
    assert "\n2.0 False\n" in shell.command("python ../perception/check.py")
    assert "\n1.0 False\n" in shell.command("python check.py")
    env = tomllib.loads(managed.read_text())["env"]
    assert env["vision"]["override"]
    assert env["main"]["add"] == ["camera-sdk==1.0"]
    assert env["sibling"] == {"extends": "main"}

    output = shell.command("python -m pip uninstall -y camera-sdk; echo status=$?")
    assert "\nstatus=0\n" in output
    assert "camera-sdk" not in shell.command("pip freeze")
    assert "\n1.0 False\n" in shell.command("python check.py")
    assert "Version: 1.0" in shell.command("pip show --env main camera-sdk")
    child = tomllib.loads(managed.read_text())["env"]["vision"]
    assert child["exclude"] == ["camera-sdk"]
    assert not child.get("override")


def test_root_upgrade_refreshes_floating_children_and_respects_unrelated_locks(
    managed, cli, wheels
):
    assert cli("pip", "install", "vision-extra").returncode == 0
    make_wheel(wheels, "vision-extra", "2.0")
    result = cli("pip", "install", "--upgrade", "camera-sdk")
    assert result.returncode == 0, result.stderr
    for script in ("check.py", "perception/check.py", "simulation/check.py"):
        assert cli("python", script).stdout.strip() == "2.0 True"
    assert "Version: 1.0" in cli("pip", "show", "vision-extra").stdout


def test_uninstall_inherited_then_unset_restores_inheritance(managed, cli):
    result = cli("pip", "uninstall", "--env", "vision", "--yes", "camera-sdk")
    assert result.returncode == 0, result.stderr
    env = tomllib.loads(managed.read_text())["env"]
    assert env["vision"]["exclude"] == ["camera-sdk"]
    assert env["main"]["add"] == ["camera-sdk==1.0"]
    assert env["sibling"] == {"extends": "main"}
    frozen = cli("pip", "freeze", "--env", "vision")
    assert frozen.returncode == 0 and "camera-sdk" not in frozen.stdout
    assert cli("unset", "vision", "camera-sdk").returncode == 0
    result = cli("sync", "--yes")
    assert result.returncode == 0, result.stderr
    assert cli("python", "perception/check.py").stdout.strip() == "1.0 False"


def test_uninstall_requires_confirmation_and_honors_reply(managed, cli, shell):
    assert "\nstatus=0\n" in shell.command("pip install vision-extra; echo status=$?")
    before = _snapshot(managed)
    result = cli("pip", "uninstall", "vision-extra")
    assert result.returncode != 0 and ("-y" in result.stderr or "--yes" in result.stderr)
    assert _snapshot(managed) == before

    shell.command("pip3 uninstall vision-extra", prompt="[y/N]")
    shell.command("n")
    assert _snapshot(managed) == before
    assert "\n1.0 True\n" in shell.command("python check.py")
    shell.command("pip3 uninstall vision-extra; echo status=$?", prompt="[y/N]")
    assert "\nstatus=0\n" in shell.command("y")
    assert tomllib.loads(managed.read_text())["env"]["main"]["add"] == ["camera-sdk==1.0"]
    assert "\n1.0 False\n" in shell.command("python check.py")


def test_required_transitive_dependency_cannot_be_uninstalled(managed, wheels, cli):
    make_wheel(wheels, "detector", "1.0", requires=["vision-extra"])
    result = cli("pip", "install", "--env", "vision", "detector")
    assert result.returncode == 0, result.stderr
    before = _snapshot(managed)
    result = cli("pip", "uninstall", "--env", "vision", "-y", "vision-extra")
    assert result.returncode != 0 and "vision-extra" in result.stderr
    assert _snapshot(managed) == before
    assert cli("python", "perception/check.py").stdout.strip() == "1.0 True"


def test_multi_upgrade_respects_a_separate_child_override_and_mixed_flags(managed, cli, wheels):
    assert cli("pip", "install", "vision-extra").returncode == 0
    assert cli("pip", "install", "--env", "vision", "vision-extra<3").returncode == 0
    make_wheel(wheels, "vision-extra", "2.0")
    result = cli("pip", "install", "camera-sdk", "-U", "vision-extra")
    assert result.returncode == 0, result.stderr
    assert "Version: 2.0" in cli("pip", "show", "camera-sdk").stdout
    assert "Version: 2.0" in cli("pip", "show", "vision-extra").stdout
    assert "Version: 1.0" in cli("pip", "show", "--env", "vision", "vision-extra").stdout
    assert "Version: 2.0" in cli("pip", "show", "--env", "sibling", "vision-extra").stdout


def test_upgrade_of_an_unpinned_inherited_requirement_records_child_difference(
    managed, cli, wheels
):
    assert cli("pip", "install", "vision-extra").returncode == 0
    make_wheel(wheels, "vision-extra", "2.0")
    result = cli("pip", "install", "--env", "vision", "-U", "vision-extra")
    assert result.returncode == 0, result.stderr
    env = tomllib.loads(managed.read_text())["env"]
    assert env["vision"]["override"] == ["vision-extra==2.0"]
    assert "Version: 1.0" in cli("pip", "show", "vision-extra").stdout
    assert "Version: 2.0" in cli("pip", "show", "--env", "vision", "vision-extra").stdout
    assert cli("sync", "--yes").returncode == 0
    assert cli("unset", "vision", "vision-extra").returncode == 0
    synced = cli("sync", "--yes")
    assert synced.returncode == 0, synced.stderr
    assert "Version: 1.0" in cli("pip", "show", "--env", "vision", "vision-extra").stdout

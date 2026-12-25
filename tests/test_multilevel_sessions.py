"""Exercise a three-level managed tree with two independent live terminals."""

import sys
from contextlib import closing

from test_shell import Bash
from wheelhouse import make_wheel


def test_parent_upgrade_and_leaf_install_refresh_only_the_writing_session(
    project, wheels, cli, monkeypatch
):
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    for name in ("robot-core", "camera-sdk"):
        for version in ("1.0", "2.0"):
            make_wheel(wheels, name, version)
    make_wheel(wheels, "leaf-extra", "1.0")
    (project / "rve.toml").write_text(
        f"""schema = 1
[workspace]
main = "main"
[env.main]
python = "{sys.version_info.major}.{sys.version_info.minor}"
add = ["robot-core==1.0", "camera-sdk==1.0"]
[env.vision]
extends = "main"
override = ["camera-sdk==2.0"]
[env.detector]
extends = "vision"
[bindings.directories]
perception = "vision"
"perception/model" = "detector"
"""
    )
    for folder in (project, project / "perception", project / "perception/model"):
        folder.mkdir(exist_ok=True)
        (folder / "check.py").write_text(
            "from importlib.util import find_spec\n"
            "import robot_core, camera_sdk\n"
            "print(robot_core.__version__, camera_sdk.__version__, "
            "find_spec('leaf_extra') is not None)\n"
        )
    result = cli("sync", "--yes")
    assert result.returncode == 0, result.stderr

    with closing(Bash(project)) as parent, closing(Bash(project)) as leaf:
        parent.wait("parent$")
        leaf.wait("parent$")
        parent.activate("main")
        leaf.activate("detector")
        assert "\n1.0 2.0 False\n" in leaf.command("python check.py")

        # Keep the leaf interpreter running across publication in the other terminal.
        leaf.send(
            """python -c 'input("ready" + "!\\n"); import robot_core; print(robot_core.__version__)'"""
        )
        leaf.wait("ready!")
        output = parent.command("pip install -U robot-core; echo status=$?")
        assert "\nstatus=0\n" in output
        assert "\n1.0\n" in leaf.command("")
        assert "\n2.0 1.0 False\n" in parent.command("python check.py")
        assert "\n2.0 2.0 False\n" in parent.command("python perception/model/check.py")
        assert "\n1.0 2.0 False\n" in leaf.command("python check.py")
        assert "\nstatus=0\n" in leaf.command("rve reload; echo status=$?")
        assert "\n2.0 2.0 False\n" in leaf.command("python check.py")

        output = leaf.command("pip install leaf-extra; echo status=$?")
        assert "\nstatus=0\n" in output
        assert "\n2.0 2.0 True\n" in leaf.command("python check.py")
        # The parent's own revision is unchanged, but its detector worker is pinned.
        assert "rve reload" in parent.command("rve status detector")
        assert "\n2.0 2.0 False\n" in parent.command("python perception/model/check.py")
        assert "\nstatus=0\n" in parent.command("rve reload; echo status=$?")
        assert "rve reload" not in parent.command("rve status detector")
        assert "\n2.0 2.0 True\n" in parent.command("python perception/model/check.py")
        assert "\n2.0 2.0 False\n" in parent.command("python perception/check.py")
        assert "\n2.0 1.0 False\n" in parent.command("python check.py")

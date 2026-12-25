"""Errors should identify the affected branch and give a useful recovery step."""

import json
import sys

from wheelhouse import make_wheel


def test_conflict_guidance_across_plan_pip_and_sync(project, wheels, cli):
    for version in ("1.0", "2.0"):
        make_wheel(wheels, "camera-sdk", version)
    make_wheel(wheels, "tracker", "1.0", ["camera-sdk<2"])
    text = f'''schema=1
[workspace]
main="robot"
[env.robot]
python="{sys.version_info.major}.{sys.version_info.minor}"
add=["camera-sdk==1.0"]
[env.legacy]
extends="robot"
add=["tracker"]
'''
    path = project / "rve.toml"
    path.write_text(text)
    assert cli("sync", "--yes").returncode == 0
    args = ("pip", "install", "camera-sdk==2.0")
    for command in [args, (*args, "--dry-run"), ("plan", "robot", "--tree"), ("sync", "--yes")]:
        if command[0] == "plan":
            path.write_text(text.replace("camera-sdk==1.0", "camera-sdk==2.0"))
        result = cli(*command, "--json")
        assert result.returncode == 3, result.stdout
        (issue,) = json.loads(result.stdout)["issues"]
        assert issue["node"] == "legacy"
        assert "camera-sdk" in issue["message"] and "tracker" in issue["message"]
        assert "rve why legacy camera-sdk" in issue["hint"]


def test_unknown_environment_suggests_existing_name(cli, project):
    (project / "rve.toml").write_text('schema=1\n[env.vision]\npython="3.12"\n')
    result = cli("show", "vison")
    assert result.returncode == 2
    assert "vision" in result.stderr and "rve list" in result.stderr

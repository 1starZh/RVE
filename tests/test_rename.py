"""A rename edits live references, without rewriting immutable snapshots."""

import json
import sys
import tomllib

import pytest
from wheelhouse import make_wheel

from env_management.errors import Issue
from env_management.storage import store
from env_management.workspace import manifest

PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


def test_rename_root_updates_only_live_references_and_sync_preserves_pins(cli, project, wheels):
    make_wheel(wheels, "robot", "1.0")
    path = project / "rve.toml"
    path.write_text(f'''schema=1
[workspace]
main="robot"
[env.robot] # keep the name robot here
python="{PYTHON}"
add=["robot==1.0"]
[env.vision]
extends="robot"
[env.robot_extra]
extends="vision"
[target.robot]
script="robot.py"
env="robot"
[bindings.directories]
robot="robot"
[bindings.modules]
"robot.camera"="robot"
''')
    assert cli("sync", "--yes").returncode == 0
    assert cli("snapshot", "robot", "paper").returncode == 0
    rid = store.state(project)["active"]["robot"]
    with path.open("a") as file:
        file.write(f"""[env.frozen]
extends="robot@paper"
[target.frozen]
module="robot.archive"
env="robot@{rid}"
""")
    state = store.state(project)
    result = cli("rename", "robot", "arm", "--json")
    assert result.returncode == 0, result.stderr or result.stdout
    assert set(json.loads(result.stdout)["data"]["pinned"]) == {"robot@paper", f"robot@{rid}"}
    assert store.state(project) == state
    config = tomllib.loads(path.read_text())
    assert "# keep the name robot here" in path.read_text()
    assert config["workspace"]["main"] == "arm"
    assert set(config["env"]) == {"arm", "vision", "robot_extra", "frozen"}
    assert config["env"]["arm"]["add"] == ["robot==1.0"]
    assert config["env"]["vision"]["extends"] == "arm"
    assert config["env"]["frozen"]["extends"] == "robot@paper"
    assert config["target"]["robot"] == {"script": "robot.py", "env": "arm"}
    assert config["target"]["frozen"]["env"] == f"robot@{rid}"
    assert config["bindings"] == {
        "directories": {"robot": "arm"},
        "modules": {"robot.camera": "arm"},
    }
    result = cli("sync", "--yes")
    assert result.returncode == 0, result.stderr
    assert cli("sync", "--locked", "--offline").returncode == 0
    assert "robot" not in store.state(project)["active"]
    for name in ("arm", "vision", "robot_extra", "frozen", "robot@paper"):
        assert cli("check", name).returncode == 0


@pytest.mark.parametrize(
    "decl",
    [
        'env={base={python="3.12"}, a={extends="base"}, child={extends="a"}}',
        'env.base.python="3.12"\nenv.a.extends="base"\nenv.child.extends="a"',
        '[env.base]\npython="3.12"\n[env.a]\nextends="base"\n[env.child]\nextends="a"',
    ],
)
def test_rename_nested_declaration_keeps_graph(project, cli, decl):
    (project / "rve.toml").write_text(f"schema=1\n{decl}\n")
    result = cli("rename", "a", "new-name")
    assert result.returncode == 0, result.stderr
    assert "rve sync" in result.stdout
    ws = manifest.load(project)
    assert ws.nodes["new-name"].extends == "base"
    assert ws.nodes["child"].extends == "new-name"


@pytest.mark.parametrize(
    "old,new",
    [
        ("missing", "x"),
        ("base", "child"),
        ("base", "base"),
        ("base", "../invalid"),
        ("external", "safe"),
        ("base@paper", "safe"),
    ],
)
def test_rename_refuses_invalid_or_conflicting_names_without_writing(project, cli, old, new):
    path = project / "rve.toml"
    path.write_text(
        'schema=1\n[env.base]\npython="3.12"\n[env.child]\nextends="base"\n'
        '[env.external]\nexternal="conda"\n'
    )
    before = path.read_bytes()
    result = cli("rename", old, new)
    assert result.returncode == 2, result.stderr
    assert path.read_bytes() == before


def test_concurrent_manual_edit_wins(project, monkeypatch):
    path = project / "rve.toml"
    manifest.init(project, "robot", "3.12")
    original = manifest._read_text
    calls = []

    def edit_on_second_read(*args, **kwargs):
        if calls:
            path.write_text("# concurrent change\n")
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(manifest, "_read_text", edit_on_second_read)
    with pytest.raises(Issue, match="已被修改"):
        manifest.rename(project, "robot", "arm")
    assert path.read_text() == "# concurrent change\n"

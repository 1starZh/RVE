import json
import subprocess
import sys

import pytest

from env_management.cli import status
from env_management.errors import Issue
from env_management.execution import session
from env_management.resolution import project_lock
from env_management.storage import store
from env_management.workspace import manifest, revisions


def test_unsynced_tree_and_direct_changes_are_read_only(tmp_path, monkeypatch):
    (tmp_path / "rve.toml").write_text("""
schema = 1
[workspace]
main = "base"
[env.base]
python = "3.11"
add = ["numpy==1", "old", "common", "removed"]
[env.middle]
extends = "base"
exclude = ["removed"]
[env.vision]
extends = "middle"
add = ["Demo_Pkg"]
override = ["numpy==2"]
exclude = ["old"]
""")
    monkeypatch.setenv("RVE_ACTIVE", "vision")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    default = status.status(tmp_path)
    assert default["active"] is None
    assert default["target"] == "base"
    assert default["team_lock"] == "missing"
    data = status.status(tmp_path, "vision")
    assert data["counts"] == {"inherited": 1, "added": 1, "overridden": 1, "excluded": 1}
    assert data["dependencies"] == {
        "inherited": {"common": "common"},
        "added": {"demo-pkg": "demo-pkg"},
        "overridden": {"numpy": ["numpy==1", "numpy==2"]},
        "excluded": {"old": "old"},
    }
    assert not data["environments"]["vision"]["ready"]
    text = status.display(data)
    for part in ("未激活", "Python 3.11", "└── vision", "numpy==1 → numpy==2", "rve sync"):
        assert part in text
    assert not (tmp_path / ".rve").exists()
    assert not (tmp_path / "rve-locks").exists()


def test_snapshot_drift_and_stale_lock(project, monkeypatch):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    ws = manifest.init(project, "base", version)
    record = {
        "name": "base",
        "parent": None,
        "effective": {"python": version, "requirements": {}, "excluded": [], "origins": {}},
        "target": {"version": sys.version.split()[0]},
        "wheels": {},
        "declaration": revisions.declaration(ws.nodes["base"]),
    }
    rid = revisions.save(project, record)
    state = store.state(project)
    prefix = project / ".rve/prefixes/base/build"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/python").symlink_to(sys.executable)
    state["active"]["base"] = rid
    state["prefixes"][rid] = str(prefix.relative_to(project))
    store.commit_state(project, state)
    store.write_json(project / "rve-locks/workspace.json", project_lock.build(ws, state, {}))
    monkeypatch.setenv("RVE_ROOT", str(project))
    monkeypatch.setenv("RVE_SESSION_ID", "a" * 32)
    monkeypatch.setenv("RVE_ACTIVE", "base")
    _, directory = session._session_directory()
    bound = {"revision": rid, "prefix": str(prefix), "external": False, "name": "base"}
    generation = session.Generation("b" * 32, session._routes(ws, None), {"base": bound}, {})
    session._switch(directory, generation)
    current = status.status(project)
    assert current["active"] == "base"
    assert current["shell_revision"] == rid
    assert not current["reload_required"]
    assert current["team_lock"] == "current"
    assert current["environments"]["base"]["ready"]
    with (project / "rve.toml").open("a") as file:
        file.write('\n[bindings.modules]\n"tasks.camera"="base"\n')
    assert status.status(project)["reload_required"]

    state["active"].clear()
    store.commit_state(project, state)
    manifest.edit(project, "add", "base", values=["demo"])
    changed = status.status(project)
    assert changed["reload_required"]
    assert changed["team_lock"] == "stale"
    assert "rve reload" in status.display(changed)
    (project / "rve.toml").write_text("schema = 1\n")
    assert status.status(project)["target"] is None


def test_empty_and_unknown(project, cli):
    manifest.init(project)
    result = cli("status", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["data"]["target"] is None
    with pytest.raises(Issue, match="未知环境"):
        status.status(project, "missing")

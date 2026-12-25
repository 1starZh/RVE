import os
import shlex
import sys
import venv
from pathlib import Path

import pytest

from env_management.errors import Issue
from env_management.execution.session import execute
from env_management.storage import store
from env_management.workspace import revisions

SRC = Path(__file__).resolve().parents[1] / "src"


def write_config(root, vision="vision", main="main"):
    (root / "rve.toml").write_text(
        f"""
schema = 1
[workspace]
main = "{main}"
[env.main]
python = "{sys.version_info.major}.{sys.version_info.minor}"
[env.vision]
extends = "main"
[bindings.directories]
perception = "{vision}"
[target.start]
script = "main.py"
env = "main"
[target.inspection]
script = "perception/check.py"
env = "{vision}"
"""
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "project with spaces"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    Path(os.environ["HOME"]).mkdir()
    write_config(root)
    (root / "perception").mkdir()
    (root / "perception/check.py").write_text("import sample; print(sample.VERSION)\n")
    (root / "main.py").write_text("import sample; print(sample.VERSION)\n")

    for name in ("main", "vision"):
        prefix = root / ".rve/prefixes" / name / "build"
        venv.EnvBuilder(symlinks=True).create(prefix)
        library = next(prefix.glob("lib/python*/site-packages"))
        (library / "sample.py").write_text(f"VERSION = {name + '-v1'!r}\n")
        record = {
            "name": name,
            "parent": None,
            "effective": {
                "python": f"{sys.version_info.major}.{sys.version_info.minor}",
                "requirements": {},
                "excluded": [],
                "origins": {},
            },
            "target": {},
            "source": "test",
            "uv": "test",
            "imports": [],
            "wheels": {},
            "edges": {},
            "declaration": "test",
        }
        revision = revisions.save(root, record)
        state = store.state(root)
        state["active"][name] = revision
        state["prefixes"][revision] = str(prefix.relative_to(root))
        store.commit_state(root, state)

    launcher = tmp_path / "rve"
    code = f"import sys; sys.path.insert(0, {str(SRC)!r}); from env_management.cli import main; sys.exit(main())"
    launcher.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(code)} "$@"\n'
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{launcher.parent}{os.pathsep}{os.environ['PATH']}")
    return root


def test_which_describes_the_real_entry_without_running_it(workspace):
    marker = workspace / "ran"
    script = workspace / "perception/check.py"
    script.write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()\n")
    chosen = execute(workspace, ["python", str(script)], which=True)
    assert chosen["ready"]
    assert chosen["ref"] == "vision"
    assert chosen["path"] == str(script)
    assert chosen["key"] == "target.inspection"
    assert not marker.exists()


def test_named_target_works_without_an_interactive_shell(workspace, capfd, monkeypatch):
    monkeypatch.chdir(workspace / "perception")
    assert execute(workspace, ["rve", "target", "inspection", "--", "unused"]) == 0
    assert capfd.readouterr().out.strip() == "vision-v1"


def test_unbuilt_target_does_not_fall_back(workspace):
    state = store.state(workspace)
    del state["active"]["vision"]
    store.commit_state(workspace, state)
    route = execute(workspace, ["python", "perception/check.py"], which=True)
    assert route["ref"] == "vision"
    assert not route["ready"]
    with pytest.raises(Issue) as error:
        execute(workspace, ["python", "perception/check.py"])
    assert error.value.node == "vision"


def test_snapshot_checks_siblings_concurrently_and_reports_broken_prefix(project, cli, monkeypatch):
    from threading import Barrier

    from env_management.execution import runtime, session

    children = [f"child{i}" for i in range(6)]
    (project / "rve.toml").write_text(
        'schema = 1\n[workspace]\nmain="robot"\n[env.robot]\n'
        f'python="{sys.version_info.major}.{sys.version_info.minor}"\n'
        + "".join(f'[env.{name}]\nextends="robot"\n' for name in children)
    )
    assert cli("sync", "--yes").returncode == 0
    state = store.state(project)
    broken = store.prefix(project, state, state["active"]["child4"])
    (broken / "pyvenv.cfg").write_text("include-system-site-packages = true\n")

    # Make the first two sibling checks overlap without relying on a timing threshold.
    gate = Barrier(2, timeout=3)
    validate = runtime.validate_binding

    def check(root, bound):
        if bound["name"] in {"child0", "child1"}:
            gate.wait()
        validate(root, bound)

    monkeypatch.setattr(runtime, "validate_binding", check)
    snapshot = session._snapshot(project, "robot")
    assert set(snapshot.bindings) == {"robot", "child0", "child1", "child2", "child3", "child5"}
    assert set(snapshot.unavailable) == {"child4"}
    with pytest.raises(Issue, match="前缀核验失败"):
        session._snapshot(project, "robot", previous_main="robot")

import json
import sys

import pytest
from wheelhouse import make_wheel

VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"


def test_no_implicit_parent_build_and_no_unrelated_branches(project, cli, wheels):
    make_wheel(wheels, "test-lib", "1.0")
    (project / "rve.toml").write_text(f'''schema=1
[env.a]
python="{VERSION}"
add=["test-lib"]
[env.b]
extends="a"
[env.c]
extends="b"
[env.d]
python="{VERSION}"
''')
    single = cli("plan", "b", "--json")
    assert single.returncode == 3, single.stderr
    assert json.loads(single.stdout)["data"]["status"] == {"b": "BLOCKED"}
    tree = cli("plan", "a", "--tree", "--json")
    assert tree.returncode == 0, tree.stderr
    assert json.loads(tree.stdout)["data"]["status"] == dict.fromkeys("abc", "BUILD")
    assert not (project / ".rve/prefixes").exists()
    assert not (project / "rve-locks").exists()
    assert cli("plan", "a", "--upgrade", "missing").returncode == 3


def test_failed_parent_does_not_hide_sibling(project, cli, wheels):
    make_wheel(wheels, "test-lib", "1.0")
    (project / "rve.toml").write_text(f'''schema=1
[env.a]
python="{VERSION}"
add=["test-lib"]
[env.b]
extends="a"
override=["nonexistent"]
[env.c]
extends="b"
[env.d]
extends="a"
''')
    p = cli("plan", "a", "--tree", "--json")
    assert p.returncode == 3
    assert json.loads(p.stdout)["data"]["status"] == {
        "a": "BUILD",
        "b": "BLOCKED",
        "c": "BLOCKED_PARENT",
        "d": "BUILD",
    }


def test_revision_integrity_and_reference_paths(project):
    from env_management.errors import Issue
    from env_management.storage import store
    from env_management.workspace import revisions

    rec = {"name": "demo", "wheels": {}}
    rid = revisions.save(project, rec)
    assert revisions.resolve(project, "demo@" + rid) == rid
    assert revisions.load(project, "demo", rid) == rec
    for bad in ("../x", "a@../../evil", "../x@" + rid):
        with pytest.raises(Issue):
            revisions.resolve(project, bad)
    store.write_json(project / f"rve-locks/demo/{rid}/revision.json", {"name": "x"})
    with pytest.raises(Issue):
        revisions.load(project, "demo", rid)


def test_new_abi_reselects_artifact_even_when_uv_lists_old_hash(project, monkeypatch):
    from env_management.backends import targets
    from env_management.resolution import planner
    from env_management.workspace import inheritance, manifest

    old = {"filename": "cam-1.0-cp311-cp311-linux_x86_64.whl", "version": "1.0", "sha256": "a" * 64}
    lock = {"cam": {"hashes": [old["sha256"], "b" * 64], "version": "1.0"}}
    monkeypatch.setattr(planner.uv, "resolve", lambda *args: lock)
    node = manifest.Node("bot", python="3.12", add=("cam",))
    previous = {
        "wheels": {"cam": old},
        "effective": {"requirements": {"cam": "cam"}},
        "target": {"abi": "cp311"},
    }
    target = targets.Target(project / "python", {"abi": "cp312"}, ("cp312-cp312-linux_x86_64",))
    item, _, _ = planner._candidate(
        None,
        node,
        None,
        inheritance.expand(node, None),
        previous,
        {},
        target,
        targets.Source(project, "local", "wheelhouse", "wheels"),
        "uv",
        None,
    )
    assert "filename" not in item["lock"]["cam"]


def test_metadata_drift_marks_not_ready_and_requires_rebuild(project, cli, wheels):
    make_wheel(wheels, "cam", "1.0")
    (project / "rve.toml").write_text(f'schema=1\n[env.base]\npython="{VERSION}"\nadd=["cam"]\n')
    assert cli("sync", "--yes").returncode == 0
    next((project / ".rve/prefixes").rglob("cam-1.0.dist-info/METADATA")).unlink()
    assert not json.loads(cli("list", "--json").stdout)["data"]["base"]["ready"]
    plan = json.loads(cli("plan", "base", "--json").stdout)["data"]
    assert plan["status"]["base"] == "BUILD"

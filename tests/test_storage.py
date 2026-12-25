"""Storage lifecycle through the public CLI, with isolated workspaces and wheels."""

import json
import sys

import pytest
from test_runtime import invoke, prepare_vision, upgrade_vision
from wheelhouse import make_wheel

from env_management.storage import artifacts, store
from env_management.workspace import revisions


def data(cli, *args):
    return json.loads(invoke(cli, *args, "--json").stdout)["data"]


@pytest.fixture
def history(project, wheels, cli):
    prepare_vision(wheels, cli)
    before = store.state(project)
    first = before["active"]["vision"]
    old = store.prefix(project, before, first)
    upgrade_vision(wheels, cli)
    after = store.state(project)
    new = store.prefix(project, after, after["active"]["vision"])
    return first, old, new


def test_storage_preview_cleanup_and_restore(project, history, cli):
    first, old, new = history
    state_path = project / ".rve/state.json"
    before = state_path.read_bytes()
    expected = {p: p.read_bytes() for p in (project / "rve-locks").rglob("*") if p.is_file()}
    report = data(cli, "storage")
    assert report["environments"]["vision"]["active_bytes"] > 0
    assert report["environments"]["vision"]["history_bytes"] > 0
    assert report["cache_bytes"] > 0
    assert report["wheels"]["count"] == 1
    assert "vision" in invoke(cli, "storage").stdout
    preview = data(cli, "clean")
    assert preview["dry_run"] and preview["bytes"] > 0
    assert [entry["path"] for entry in preview["prefixes"]] == [str(old.relative_to(project))]
    assert state_path.read_bytes() == before and old.is_dir() and new.is_dir()
    assert not data(cli, "clean", "--keep", "1", "--yes")["prefixes"]
    assert old.exists() and state_path.read_bytes() == before
    assert cli("clean", "--keep", "-1", "--yes").returncode == 2
    assert cli("clean", "--yes", "--dry-run").returncode == 2
    actual = data(cli, "clean", "--yes")
    assert not actual["dry_run"] and actual["bytes"] == preview["bytes"]
    assert new.exists() and not old.exists()
    assert first not in store.state(project)["prefixes"]
    assert all(p.read_bytes() == content for p, content in expected.items())
    assert data(cli, "clean", "--yes")["bytes"] == 0
    invoke(cli, "check", "vision")
    invoke(cli, "rollback", "vision@" + first)
    assert (
        "1.0"
        in invoke(
            cli,
            "run",
            "vision",
            "--",
            "python",
            "-c",
            "import camera_sdk;print(camera_sdk.__version__)",
        ).stdout
    )


@pytest.mark.parametrize("protection", ["tag", "team", "extends", "binding", "child"])
def test_preserves_references_and_parent_closure(project, wheels, cli, protection):
    prepare_vision(wheels, cli)
    state = store.state(project)
    rid = state["active"]["vision"]
    old = store.prefix(project, state, rid)
    if protection == "tag":
        invoke(cli, "snapshot", "vision", "baseline")
    if protection == "team":
        invoke(cli, "sync", "--yes")
    if protection == "child":
        invoke(cli, "create", "legacy", "--extends", "vision")
        plan = data(cli, "plan", "legacy")
        invoke(cli, "apply", plan["id"])
    upgrade_vision(wheels, cli)
    if protection == "extends":
        invoke(cli, "create", "new", "--extends", f"vision@{rid}")
    if protection == "binding":
        with (project / "rve.toml").open("a") as f:
            f.write(f'\n[bindings.modules]\n"detector" = "vision@{rid}"\n')
    result = data(cli, "clean", "--cache", "--yes")
    assert not result["prefixes"] and not result["wheels"]["count"]
    assert old.is_dir()
    invoke(cli, "check", "vision@" + rid)


def test_cache_prune_preserves_other_projects_and_active_rollback(project, history, cli):
    first, old, new = history
    previous = revisions.load(project, "vision", first)["wheels"]["camera-sdk"]
    wheel = artifacts.path_for(previous)
    active = revisions.read(project, "vision")["wheels"]["camera-sdk"]
    cached = artifacts.path_for(active)
    assert data(cli, "clean", "--cache", "--dry-run")["wheels"]["count"] == 1
    assert cached.exists() and wheel.exists() and old.exists()
    result = data(cli, "clean", "--cache", "--yes")
    assert result["wheels"]["count"] == 1
    assert not (project / ".rve/cache/uv").exists()
    assert not wheel.exists() and cached.exists() and new.exists()
    invoke(cli, "check", "vision")
    invoke(cli, "sync", "--yes")
    invoke(cli, "sync", "--locked", "--offline")


def test_never_follows_links_or_deletes_unrecognized_directories(project, history, tmp_path, cli):
    _, old, new = history
    sentinel = tmp_path / "keep-me"
    sentinel.mkdir()
    (sentinel / "data").write_text("important")
    (old / "shortcut").symlink_to(sentinel)
    unknown = old.parent / ("a" * 32)
    unknown.mkdir()
    (unknown / "data").write_text("keep")
    result = data(cli, "clean", "--yes")
    assert len(result["prefixes"]) == 1 and not old.exists()
    assert (sentinel / "data").read_text() == "important"
    assert new.exists() and (unknown / "data").read_text() == "keep"


def test_refuses_replaced_prefix_and_bad_locks_before_any_deletion(project, history, tmp_path, cli):
    _, old, new = history
    outside = tmp_path / "outside"
    old.rename(outside)
    old.symlink_to(outside)
    before = store.state(project)
    assert cli("clean", "--yes").returncode != 0
    assert outside.is_dir() and new.is_dir() and store.state(project) == before
    old.unlink()
    outside.rename(old)
    (project / "rve-locks/tags.json").write_text("not json")
    assert cli("clean", "--cache", "--yes").returncode != 0
    assert old.is_dir() and new.is_dir() and store.state(project) == before


def test_failed_import_build_is_collectable_but_no_user_directory_is_removed(project, cli):
    (project / "rve.toml").write_text(f"""schema=1
[env.robot]
python="3.{sys.version_info.minor}"
imports=["definitely_missing_rve_import"]
""")
    assert cli("sync").returncode != 0
    area = project / ".rve/prefixes/robot"
    (path,) = area.iterdir()
    assert path.exists()
    result = data(cli, "clean", "--yes")
    assert result["prefixes"][0]["kind"] == "orphan" and not path.exists()
    assert not (project / ".rve/state.json").exists()


def test_removed_dependency_disappears_but_its_original_wheel_can_be_restored(project, cli, wheels):
    invoke(cli, "init", "--main", "vision", "--python", f"3.{sys.version_info.minor}")
    make_wheel(wheels, "driver-dependency", "1.0")
    path = make_wheel(project, "custom-driver", "1.0", requires=["driver-dependency"])
    invoke(cli, "pip", "install", str(path))
    rid = store.state(project)["active"]["vision"]
    wheel = artifacts.path_for(revisions.read(project, "vision")["wheels"]["custom-driver"])
    path.unlink()
    invoke(cli, "pip", "uninstall", "-y", "custom-driver")
    assert not revisions.read(project, "vision")["wheels"]
    result = data(cli, "clean", "--cache", "--yes")
    assert len(result["prefixes"]) == 1
    assert wheel.is_file()
    invoke(cli, "rollback", "vision@" + rid)
    invoke(cli, "check", "vision")


def test_active_old_shell_holds_old_prefix_until_exit(project, wheels, cli):
    from test_shell import Bash

    prepare_vision(wheels, cli)
    initial = store.state(project)
    old = store.prefix(project, initial, initial["active"]["vision"])
    terminal = Bash(project)
    try:
        terminal.wait("parent$")
        terminal.activate("vision")
        upgrade_vision(wheels, cli)
        assert not data(cli, "clean", "--yes")["prefixes"]
        assert "1.0" in terminal.command(
            "python -c 'import camera_sdk;print(camera_sdk.__version__)'"
        )
        terminal.command("rve reload")
        assert "2.0" in terminal.command(
            "python -c 'import camera_sdk;print(camera_sdk.__version__)'"
        )
        assert not data(cli, "clean", "--yes")["prefixes"]
        assert old.exists()
        terminal.command("rve deactivate", "parent$")
    finally:
        terminal.close()
    assert data(cli, "clean", "--yes")["prefixes"]
    assert not old.exists()


def test_prefix_aliased_by_more_than_one_revision_is_counted_once(project, history, cli):
    first, old, new = history
    state = store.state(project)
    active = state["active"]["vision"]
    record = revisions.load(project, "vision", active)
    alias = revisions.save(project, {**record, "imports": ["camera_sdk"]})
    state["prefixes"][alias] = state["prefixes"][active]
    store.commit_state(project, state)
    assert data(cli, "storage")["environments"]["vision"]["prefixes"] == 2
    result = data(cli, "clean", "--yes")
    assert result["prefixes"][0]["revisions"] == [first]
    assert not old.exists() and new.exists()
    assert set(store.state(project)["prefixes"]) == {alias, active}


def test_source_using_old_venv_executable_is_not_deleted(project, cli, history):
    _, old, _ = history
    config = project / ".rve/local.toml"
    config.write_text(config.read_text().replace(sys.executable, str(old / "bin/python")))
    assert not data(cli, "clean", "--yes")["prefixes"]
    assert old.exists()


def test_pip_defers_unused_bytecode_and_keeps_environment_independent(project, cli, wheels):
    invoke(cli, "init", "--main", "base", "--python", f"3.{sys.version_info.minor}")
    invoke(cli, "create", "sim", "--extends", "base")
    make_wheel(wheels, "large-driver", "1", modules={"large_driver.py": "index = 7\n" * 2500})
    report = data(cli, "pip", "install", "large-driver")
    assert report["cache"]["hits"] == 1
    assert report["reuse"]["status"] in {"available", "partial", "unsupported", "error"}
    state = store.state(project)
    paths = [store.prefix(project, state, state["active"][n]) for n in ("base", "sim")]
    for path in paths:
        assert not list(path.rglob("large_driver.*pyc"))
    base, child = [next(path.rglob("large_driver.py")) for path in paths]
    assert not base.samefile(child)
    child.write_text("index = 8\n")
    assert "index = 7" in base.read_text()
    assert (
        "7"
        in invoke(
            cli,
            "run",
            "base",
            "--",
            "python",
            "-c",
            "import large_driver;print(large_driver.index)",
        ).stdout
    )

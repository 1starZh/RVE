import json
import shutil
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from test_runtime import invoke, prepare_vision, publish_vision, upgrade_vision
from wheelhouse import make_wheel


def copy_workspace(project, tmp_path, wheel):
    target = tmp_path / "other workspace"
    target.mkdir()
    shutil.copy2(project / "rve.toml", target / "rve.toml")
    shutil.copytree(project / "rve-locks", target / "rve-locks")
    (target / ".rve").mkdir()
    source = target / "offline files"
    source.mkdir()
    shutil.copy2(wheel, source)
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    (target / ".rve/local.toml").write_text(
        f"[python]\n{json.dumps(version)} = {json.dumps(sys.executable)}\n"
        f"[source]\nid = 'local'\nkind = 'wheelhouse'\nlocation = {json.dumps(str(source))}\n"
    )
    return target, source


def alternate_wheel(directory, filename, original):
    alternate = filename.replace("-py3-", "-1-py3-")
    assert alternate != filename
    path = directory / alternate
    path.write_bytes(original)
    with ZipFile(path, "a") as archive:
        archive.comment = b"independent build"


@pytest.fixture
def independent_home(tmp_path, monkeypatch):
    home = tmp_path / "replay home"
    home.mkdir(mode=0o700)

    def switch_home():
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    return switch_home


def test_restore_offline_without_active_pointer(
    project, wheels, cli, tmp_path, monkeypatch, capfd, independent_home
):
    from env_management.backends import uv
    from env_management.execution import runtime
    from env_management.resolution import history, planner
    from env_management.storage import store

    original = prepare_vision(wheels, cli)
    assert history.snapshot(project, "vision", "baseline") == "vision@baseline"
    revision = store.state(project)["active"]["vision"]
    replay, _ = copy_workspace(project, tmp_path, original)
    independent_home()

    def reject_solve(*args, **kwargs):
        pytest.fail("restoring a locked revision must not plan or resolve")

    monkeypatch.setattr(planner, "plan", reject_solve)
    monkeypatch.setattr(uv, "resolve", reject_solve)
    prefix = history.restore(replay, "vision@baseline")
    assert prefix.is_dir()
    assert store.state(replay)["active"] == {}
    details = runtime.inspect(replay, f"vision@{revision}")
    assert details["installed"] == {"camera-sdk": "1.0"}
    assert (
        runtime.run(
            replay,
            "vision@baseline",
            [
                "python",
                "-c",
                "from importlib.metadata import version; print(version('camera-sdk'))",
            ],
        )
        == 0
    )
    assert capfd.readouterr().out.strip() == "1.0"


def test_rollback_switches_only_local_pointer_and_tag_is_immutable(project, wheels, cli):
    from env_management.errors import Issue
    from env_management.execution import runtime
    from env_management.resolution import history
    from env_management.storage import store

    prepare_vision(wheels, cli)
    invoke(cli, "sync", "--yes")
    revision = store.state(project)["active"]["vision"]
    history.snapshot(project, "vision", "baseline")
    upgrade_vision(wheels, cli)
    declaration = (project / "rve.toml").read_bytes()
    team_lock = (project / "rve-locks/workspace.json").read_bytes()

    with pytest.raises(Issue):
        history.snapshot(project, "vision", "baseline")
    publication = history.rollback(project, "vision@baseline")

    assert store.state(project)["active"] == {"vision": revision}
    assert runtime.inspect(project, "vision")["installed"] == {"camera-sdk": "1.0"}
    assert history.history(project, "vision")[-1]["action"] == "rollback"
    assert publication["switched"] == ["vision"]
    assert "vision" not in store.state(project)["pending"]
    assert (project / "rve.toml").read_bytes() == declaration
    assert (project / "rve-locks/workspace.json").read_bytes() == team_lock


@pytest.mark.parametrize("alteration", ["missing", "tampered", "interpreter", "fingerprint"])
def test_restore_exact_revision_fails_on_changed_input(
    project, wheels, cli, tmp_path, independent_home, alteration
):
    from env_management.errors import Issue
    from env_management.resolution import history
    from env_management.storage import store
    from env_management.workspace import revisions

    original = prepare_vision(wheels, cli)
    history.snapshot(project, "vision", "baseline")
    replay, source = copy_workspace(project, tmp_path, original)
    independent_home()
    if alteration == "missing":
        alternate_wheel(source, original.name, original.read_bytes())
        (source / original.name).unlink()
    elif alteration == "tampered":
        with (source / original.name).open("ab") as stream:
            stream.write(b"modified wheel")
    elif alteration == "interpreter":
        local = replay / ".rve/local.toml"
        local.write_text(local.read_text().replace(sys.executable, str(replay / "absent python")))
    else:
        record = revisions.read(replay, "vision@baseline")
        record["target"]["fingerprint"] = "0" * 64
        revision = revisions.save(replay, record)
        store.write_json(replay / "rve-locks/tags.json", {"vision": {"baseline": revision}})

    with pytest.raises(Issue):
        history.restore(replay, "vision@baseline")

    assert store.state(replay)["active"] == {}
    assert store.state(replay)["prefixes"] == {}


@pytest.mark.parametrize(("alteration", "error_code"), [("edges", 5), ("imports", 4)])
def test_restore_recreates_prefix_with_invalid_dependencies_or_imports(
    project, wheels, cli, alteration, error_code
):
    from env_management.errors import Issue
    from env_management.execution import runtime
    from env_management.resolution import history

    prepare_vision(wheels, cli)
    make_wheel(wheels, "tiny-support", "1.0")
    invoke(cli, "add", "vision", "tiny-support==1.0")
    with (project / "rve.toml").open("a") as stream:
        stream.write('imports = ["camera_sdk"]\n')
    publish_vision(cli)
    old = Path(runtime.binding(project, "vision")["prefix"])
    (site,) = list(old.glob("lib/python*/site-packages"))
    if alteration == "edges":
        metadata = site / "camera_sdk-1.0.dist-info/METADATA"
        metadata.write_text(metadata.read_text().rstrip() + "\nRequires-Dist: tiny-support\n\n")
    else:
        (site / "camera_sdk.py").write_text("raise ImportError('incomplete package')\n")

    with pytest.raises(Issue) as error:
        runtime.check(project, "vision")
    assert error.value.code == error_code
    restored = history.restore(project, "vision")
    assert restored != old
    assert old.is_dir()
    assert runtime.check(project, "vision")["ready"] is True


def test_old_revision_restores_from_artifacts_after_cache_and_view_removal(project, wheels, cli):
    from env_management.errors import Issue
    from env_management.execution import runtime
    from env_management.resolution import history
    from env_management.storage import store

    original = prepare_vision(wheels, cli)
    original_bytes = original.read_bytes()
    history.snapshot(project, "vision", "baseline")
    old = Path(runtime.binding(project, "vision")["prefix"])
    upgrade_vision(wheels, cli)
    before = store.state(project)["active"]
    shutil.rmtree(old)
    shutil.rmtree(project / ".rve/cache", ignore_errors=True)
    shutil.rmtree(project / ".rve/views", ignore_errors=True)
    original.unlink()

    restored = history.restore(project, "vision@baseline")
    assert restored != old
    assert store.state(project)["active"] == before
    assert runtime.inspect(project, "vision@baseline")["installed"] == {"camera-sdk": "1.0"}

    shutil.rmtree(restored)
    library = Path.home() / ".local/share/rve/artifacts/sha256"
    candidates = list(library.rglob(original.name))
    assert candidates
    for candidate in candidates:
        candidate.unlink()
    alternate_wheel(wheels, original.name, original_bytes)
    before_state = (project / ".rve/state.json").read_bytes()
    with pytest.raises(Issue):
        history.rollback(project, "vision@baseline")
    assert (project / ".rve/state.json").read_bytes() == before_state

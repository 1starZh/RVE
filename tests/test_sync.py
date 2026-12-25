import json
import sys

from wheelhouse import make_wheel


def test_team_lock_is_not_changed_by_temporary_rollback(project, wheels, cli):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    make_wheel(wheels, "cam", "1.0")
    assert cli("init", "--main", "bot", "--python", version).returncode == 0
    assert cli("add", "bot", "cam").returncode == 0
    assert cli("sync", "--yes").returncode == 0
    assert cli("snapshot", "bot", "v1").returncode == 0
    path = project / "rve-locks/workspace.json"
    first = path.read_bytes()
    make_wheel(wheels, "cam", "2.0")
    p = cli("plan", "bot", "--upgrade", "cam", "--json")
    pid = json.loads(p.stdout)["data"]["id"]
    assert cli("apply", pid).returncode == 0
    assert path.read_bytes() == first
    assert cli("sync", "--yes").returncode == 0
    second = path.read_bytes()
    assert first != second
    assert cli("rollback", "bot@v1").returncode == 0
    assert path.read_bytes() == second
    assert cli("sync").returncode != 0
    assert cli("sync", "--yes").returncode == 0
    assert path.read_bytes() == second
    assert (
        cli("run", "bot", "--", "python", "-c", "import cam;print(cam.__version__)").stdout.strip()
        == "2.0"
    )


def test_stale_team_lock_and_binding_only_change(project, cli, wheels):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    make_wheel(wheels, "cam", "1.0")
    assert cli("sync", "--locked").returncode != 0
    (project / "rve.toml").write_text(
        f'schema=1\n[workspace]\nmain="bot"\n[env.bot]\npython="{version}"\nadd=["cam"]\n'
    )
    assert cli("sync", "--locked").returncode != 0
    assert cli("sync", "--yes").returncode == 0
    lock = project / "rve-locks/workspace.json"
    saved = lock.read_bytes()
    with (project / "rve.toml").open("a") as f:
        f.write('[bindings.directories]\n"sim"="bot"\n')
    result = cli("sync", "--locked", "--json")
    assert result.returncode == 0, result
    assert json.loads(result.stdout)["data"]["built"] == []
    assert lock.read_bytes() == saved
    assert cli("add", "bot", "other").returncode == 0
    assert cli("sync", "--locked").returncode != 0
    assert lock.read_bytes() == saved


def test_pending_upgrade_confirmation_and_changed_parent(project, wheels, cli):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    make_wheel(wheels, "camera", "1.0")
    make_wheel(wheels, "vision", "1.0")
    config = project / "rve.toml"
    config.write_text(
        f'schema=1\n[env.base]\npython="{version}"\nadd=["camera"]\n[env.child]\nextends="base"\nadd=["vision"]\n'
    )
    assert cli("sync", "--yes").returncode == 0
    lock = project / "rve-locks/workspace.json"
    old = lock.read_bytes()

    def upgrade(name, pkg):
        make_wheel(wheels, pkg, "2.0")
        plan = json.loads(cli("plan", name, "--upgrade", pkg, "--json").stdout)["data"]
        assert cli("apply", plan["id"]).returncode == 0

    upgrade("child", "vision")
    assert cli("sync").returncode == 5
    assert old == lock.read_bytes()
    upgrade("base", "camera")
    assert cli("sync", "--yes").returncode != 0
    assert old == lock.read_bytes()
    plan = json.loads(cli("plan", "child", "--json").stdout)["data"]
    assert cli("apply", plan["id"]).returncode == 0
    assert cli("sync", "--yes").returncode == 0


def test_import_rehashes_wheels_even_on_local_cache_hit(project, wheels, cli, tmp_path):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    wheel = make_wheel(wheels, "camera", "1.0")
    (project / "rve.toml").write_text(f'schema=1\n[env.base]\npython="{version}"\nadd=["camera"]\n')
    assert cli("sync", "--yes").returncode == 0
    directory = tmp_path / "export"
    assert cli("cache", "export", "--locked", str(directory)).returncode == 0
    state = project / ".rve/state.json"
    before = state.read_bytes()
    (directory / wheel.name).write_bytes(b"tamper")
    assert cli("sync", "--locked", "--offline", "--wheelhouse", str(directory)).returncode == 3
    assert state.read_bytes() == before


def test_entry_tag_cannot_retarget_to_other_locked_revision(project, wheels, cli):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    make_wheel(wheels, "camera", "1.0")
    make_wheel(wheels, "camera", "2.0")
    config = project / "rve.toml"
    config.write_text(
        f'schema=1\n[workspace]\nmain="base"\n[env.base]\npython="{version}"\nadd=["camera==1.0"]\n'
    )
    assert cli("sync", "--yes").returncode == 0
    assert cli("snapshot", "base", "frozen").returncode == 0
    config.write_text(
        config.read_text().replace("==1.0", "==2.0")
        + '[target.demo]\nscript="demo.py"\nenv="base@frozen"\n'
    )
    assert cli("sync", "--yes").returncode == 0
    active = json.loads((project / ".rve/state.json").read_bytes())["active"]["base"]
    (project / "rve-locks/tags.json").write_text(json.dumps({"base": {"frozen": active}}))
    assert cli("sync", "--locked").returncode == 5

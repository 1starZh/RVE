import json


def test_create_and_explain(cli, project):
    for args in [
        ["init", "--main", "base", "--python", "3.12"],
        ["add", "base", "NumPy==1.26.4"],
        ["create", "child", "--extends", "base"],
        ["override", "child", "numpy==2.2.6"],
    ]:
        p = cli(*args)
        assert p.returncode == 0, p.stderr
    p = cli("tree")
    assert "child" in p.stdout and "base" in p.stdout
    data = json.loads(cli("why", "child", "numpy", "--json").stdout)
    assert [e["op"] for e in data["data"]["origins"]] == ["add", "override"]
    assert "2.2.6" in cli("diff", "base", "child").stdout
    before = (project / "rve.toml").read_bytes()
    p = cli("add", "child", "numpy", "--json")
    assert p.returncode == 2 and not json.loads(p.stdout)["ok"]
    assert before == (project / "rve.toml").read_bytes()


def test_no_overwrite_init_and_help(cli):
    assert cli("--help").returncode == 0
    assert "0.1" in cli("--version").stdout
    assert cli("init", "--empty").returncode == 0
    assert cli("init", "--empty").returncode == 2


def test_project_cache_usage_and_default_output(cli, project, wheels):
    import sys

    from wheelhouse import make_wheel

    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    w = make_wheel(wheels, "shared", "1.0")
    (project / "rve.toml").write_text(
        f'schema=1\n[workspace]\nmain="bot"\n[env.bot]\npython="{version}"\nadd=["shared"]\n[env.sim]\nextends="bot"\n'
    )
    first = cli("sync")
    assert first.returncode == 0, first.stderr
    assert json.loads(cli("cache", "info", "--json").stdout)["data"]["project"] == {
        "count": 1,
        "bytes": w.stat().st_size,
        "missing": [],
    }
    assert "bot" in first.stdout and "sim" in first.stdout and not first.stdout.startswith("{")
    assert "bot" in cli("list").stdout
    assert "sim" in cli("tree", "--links").stdout


def test_malformed_team_lock_does_not_trigger_a_new_resolution(cli, project):
    assert cli("init", "--main", "main", "--python", "3.12").returncode == 0
    (project / "rve-locks").mkdir()
    lock = project / "rve-locks/workspace.json"
    lock.write_text('{"schema":1,"digest":"wrong"}')
    assert cli("sync", "--yes").returncode == 5
    assert not (project / ".rve/state.json").exists()

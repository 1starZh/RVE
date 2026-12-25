import json
import sys
from concurrent.futures import ThreadPoolExecutor

from wheelhouse import make_wheel


def setup_plan(project, cli, wheels):
    make_wheel(wheels, "first", "1.0")
    (project / "rve.toml").write_text(f'''schema=1
[env.a]
python="{sys.version_info.major}.{sys.version_info.minor}"
add=["first"]
imports=["first"]
''')
    planned = cli("plan", "a", "--json")
    assert planned.returncode == 0, planned.stderr
    return json.loads(planned.stdout)["data"]["id"]


def test_plan_content_and_preconditions(project, cli, wheels):
    pid = setup_plan(project, cli, wheels)
    path = project / ".rve/plans" / f"{pid}.json"
    raw = path.read_bytes()
    candidate = json.loads(raw)
    candidate["items"]["a"]["lock"] = {}
    path.write_text(json.dumps(candidate))
    assert cli("apply", pid).returncode == 5
    path.write_bytes(raw)
    with (project / "rve.toml").open("a") as f:
        f.write("exclude=[]\n")
    assert cli("apply", pid).returncode == 5
    assert not (project / ".rve/state.json").exists()


def test_one_winner_and_probe_failure_keeps_active(project, cli, wheels):
    pid = setup_plan(project, cli, wheels)
    with ThreadPoolExecutor(2) as ex:
        results = list(ex.map(lambda _: cli("apply", pid), range(2)))
    assert sorted(r.returncode for r in results) == [0, 5], results
    state = project / ".rve/state.json"
    before = state.read_bytes()
    with (project / "rve.toml").open("a") as f:
        f.write('[env.b]\nextends="a"\nimports=["does_not_exist"]\n')
    p = cli("sync", "--yes")
    assert p.returncode == 4, p
    assert state.read_bytes() == before
    assert cli("run", "a", "--", "python", "-c", "import first").returncode == 0


def test_child_plan_requires_intact_parent_revision(project, cli, wheels):
    pid = setup_plan(project, cli, wheels)
    assert cli("apply", pid).returncode == 0
    assert cli("create", "b", "--extends", "a").returncode == 0
    plan = json.loads(cli("plan", "b", "--json").stdout)["data"]
    state = project / ".rve/state.json"
    before = state.read_bytes()
    next((project / "rve-locks/a").glob("*/requirements.txt")).write_text("")
    assert cli("apply", plan["id"]).returncode == 5
    assert state.read_bytes() == before

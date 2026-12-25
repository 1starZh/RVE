"""Check cleanup safety across real CLI processes, Bash sessions and lazy workers."""

import json
import select
import shutil
import subprocess

import pytest
from test_session import workspace as workspace  # noqa: PLC0414
from test_shell import terminals as terminals  # noqa: PLC0414

from env_management.errors import Issue
from env_management.storage import leases, store


def test_runtime_lock_does_not_create_workspace_metadata(tmp_path):
    original = set(tmp_path.iterdir())

    with leases.usage(tmp_path), leases.usage(tmp_path):
        with pytest.raises(Issue) as failure, leases.cleanup_guard(tmp_path):
            pytest.fail("concurrent cleanup")
        assert failure.value.code == 5
    with leases.cleanup_guard(tmp_path), pytest.raises(Issue), leases.usage(tmp_path):
        pytest.fail("concurrent launch")
    assert set(tmp_path.iterdir()) == original


def test_idle_shell_pins_all_generations_until_exit(workspace, terminals):
    terminal = terminals()
    terminal.activate("main")
    old = workspace / ".rve/prefixes/vision/build"
    new = old.with_name("restored")
    shutil.copytree(old, new, symlinks=True)
    state = store.state(workspace)
    state["prefixes"][state["active"]["vision"]] = str(new.relative_to(workspace))
    store.commit_state(workspace, state)
    terminal.command("rve reload")
    with leases.cleanup_guard(workspace):
        assert leases.session_prefixes(workspace) == {
            workspace / ".rve/prefixes/main/build",
            old,
            new,
        }
    terminal.command("rve deactivate", "parent$")
    with leases.cleanup_guard(workspace):
        assert not leases.session_prefixes(workspace)


def test_legacy_session_pins_local_prefix_and_rejects_unsafe_paths(project):
    path = project / ".rve/sessions" / ("1" * 32) / "generations" / ("2" * 32 + ".json")
    old = project / ".rve/prefixes/main/archive"
    data = {
        "bindings": {
            "main": {"prefix": str(old), "external": False, "name": "main"},
            "conda": {"prefix": "/opt/external", "external": True, "name": "conda"},
        }
    }
    store.write_json(path, data)
    with leases.cleanup_guard(project):
        assert leases.session_prefixes(project) == {old}
    old.parent.mkdir(parents=True)
    old.symlink_to(project.parent)
    with pytest.raises(Issue):
        leases.session_prefixes(project)
    store.write_json(path, {"bindings": None})
    with pytest.raises(Issue):
        leases.session_prefixes(project)


@pytest.mark.parametrize(
    "args",
    [["run", "main", "--", "python", "main.py"], ["python", "main.py"], ["target", "start"]],
)
def test_program_protects_lazy_bindings_without_blocking_writes(workspace, args):
    (workspace / "perception/detector.py").write_text("import sample\nVERSION = sample.VERSION\n")
    (workspace / "main.py").write_text(
        "import sys\nprint('ready', flush=True)\ninput()\n"
        "if 'bridge' in sys.argv:\n"
        "    from perception.detector import VERSION\n"
        "    assert VERSION == 'vision-v1'\n"
    )
    if args[0] != "run":
        args = [*args, "--", "bridge"]
    with subprocess.Popen(
        ["rve", *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as child:
        try:
            assert select.select([child.stdout], [], [], 10)[0]
            assert child.stdout.readline().strip() == "ready"
            with store.writer(workspace):
                state = store.state(workspace)
                state["active"].clear()
                state["prefixes"].clear()
                store.commit_state(workspace, state)
                with pytest.raises(Issue), leases.cleanup_guard(workspace):
                    pytest.fail("unprotected program")
        finally:
            child.communicate("\n", timeout=10)
        assert child.returncode == 0
    with leases.cleanup_guard(workspace):
        assert leases.session_prefixes(workspace) == set()


def test_cleanup_prevents_unprotected_activation_and_refresh(workspace, terminals):
    terminal = terminals()
    with leases.cleanup_guard(workspace):
        error = terminal.command("rve activate main; echo status=$?", "parent$")
        assert "status=5" in error
        assert not (workspace / ".rve/sessions").exists()
    terminal.activate("main")
    with leases.cleanup_guard(workspace):
        assert "status=5" in terminal.command("rve reload; echo status=$?")
        assert "status=5" in terminal.command("python main.py; echo status=$?")
    assert "main-v1" in terminal.command("python main.py")
    terminal.command("rve deactivate", "parent$")


def test_worker_keeps_its_own_lease_after_exec(workspace, monkeypatch):
    from env_management import bridge
    from env_management._bridge.client import _Finder
    from env_management.execution import routing, session
    from env_management.workspace import manifest

    # Start the worker independently so the original command's lease cannot mask a gap.
    routes = session._routes(manifest.load(workspace), None)
    selection = routing.select_entry(routes, ["python", "main.py"], workspace)
    env = {}
    bridge.prepare_imports(routes, selection, None, env, store.state(workspace))
    monkeypatch.syspath_prepend(str(workspace))
    worker = _Finder(json.loads(env["RVE_IMPORTS"])).peer("vision")
    try:
        worker.request("import", name="main", origin=str(workspace / "main.py"))
        with pytest.raises(Issue), leases.cleanup_guard(workspace):
            pytest.fail("worker lease lost across exec")
    finally:
        worker.close()
    with leases.cleanup_guard(workspace):
        assert not leases.session_prefixes(workspace)

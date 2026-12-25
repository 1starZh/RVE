import json
import os
import shutil
import signal
import subprocess
import sys
import time
import venv
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


def invoke(cli, *args):
    result = cli(*args)
    assert result.returncode == 0, result.stderr or result.stdout
    return result


def publish_vision(cli):
    plan = invoke(cli, "plan", "vision", "--json")
    invoke(cli, "apply", json.loads(plan.stdout)["data"]["id"])


def prepare_vision(wheels, cli):
    from wheelhouse import make_wheel

    wheel = make_wheel(wheels, "camera-sdk", "1.0")
    invoke(
        cli,
        "init",
        "--main",
        "vision",
        "--python",
        f"{sys.version_info.major}.{sys.version_info.minor}",
    )
    invoke(cli, "add", "vision", "camera-sdk==1.0")
    publish_vision(cli)
    return wheel


def upgrade_vision(wheels, cli):
    from wheelhouse import make_wheel

    make_wheel(wheels, "camera-sdk", "2.0")
    invoke(cli, "unset", "vision", "camera-sdk")
    invoke(cli, "add", "vision", "camera-sdk==2.0")
    publish_vision(cli)


@pytest.fixture
def empty_build(project, cli):
    from env_management.storage import store
    from env_management.workspace import manifest, revisions

    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    invoke(cli, "init", "--main", "vision", "--python", version)
    prefix = project / ".rve/prefixes/vision/build"
    venv.EnvBuilder(symlinks=True).create(prefix)
    record = {
        "name": "vision",
        "parent": None,
        "target": {},
        "source": "local",
        "uv": "test",
        "effective": {"python": version, "requirements": {}, "excluded": [], "origins": {}},
        "imports": [],
        "wheels": {},
        "edges": {},
        "declaration": revisions.declaration(manifest.load(project).nodes["vision"]),
    }
    revision = revisions.save(project, record)
    state = store.state(project)
    state["active"]["vision"] = revision
    state["prefixes"][revision] = str(prefix.relative_to(project))
    store.commit_state(project, state)
    return prefix


def test_run_preserves_argv_interpreter_and_exit_code(project, empty_build, monkeypatch, capfd):
    from env_management.execution import runtime

    monkeypatch.setenv("RVE_SHIMS", str(project / "shims"))
    monkeypatch.setenv("RVE_SESSION_ID", "previous-session")
    monkeypatch.setenv("PYTHONPATH", str(project / "unrelated-modules"))
    monkeypatch.setenv("CONDA_PREFIX", str(project / "old-prefix"))
    monkeypatch.setenv("PATH", f"{project}/shims:{project}/old-prefix/bin:{Path('/usr/bin')}")
    monkeypatch.setenv("PROJECT_SETTING", "kept")
    bound = runtime.binding(project, "vision")
    code = (
        "import json, os, sys; print(json.dumps([sys.executable, sys.argv[1:], "
        "os.environ['PATH'].split(os.pathsep), os.environ.get('RVE_SESSION_ID'), "
        "os.environ.get('PYTHONPATH'), os.environ.get('CONDA_PREFIX'), os.environ['PROJECT_SETTING']])); "
        "sys.exit(17)"
    )

    assert runtime.run(project, "vision", ["python3", "-c", code, "spaces & $", ""]) == 17
    executable, argv, path, session, pythonpath, conda_prefix, setting = json.loads(
        capfd.readouterr().out
    )
    assert executable == str(Path(bound["prefix"]) / "bin/python")
    assert argv == ["spaces & $", ""]
    assert path == [str(Path(bound["prefix"]) / "bin"), "/usr/bin"]
    assert (session, pythonpath, conda_prefix, setting) == (None, None, None, "kept")


def test_run_propagates_interrupt_status(project, empty_build):
    from env_management.execution import runtime

    code = "import os, signal; os.kill(os.getpid(), signal.SIGINT)"

    assert runtime.run(project, "vision", ["python", "-c", code]) == 130


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_signal_to_run_pid_stops_child(project, empty_build, signum):
    script = project / "wait.py"
    script.write_text(
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "def stop(signum, frame):\n"
        "    Path('received').write_text(str(signum))\n"
        "    raise SystemExit(23)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "signal.signal(signal.SIGHUP, stop)\n"
        "Path('ready').write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    wrapper = subprocess.Popen(
        [sys.executable, "-m", "env_management", "run", "vision", "--", "python", script.name],
        cwd=project,
        env=env,
        start_new_session=True,
    )
    try:
        ready = project / "ready"
        deadline = time.monotonic() + 10
        while not ready.exists() and wrapper.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        wrapper.send_signal(signum)
        assert wrapper.wait(timeout=5) == 23
        assert (project / "received").read_text() == str(int(signum))
        with pytest.raises(ProcessLookupError):
            os.kill(int(ready.read_text()), 0)
    finally:
        try:
            os.killpg(wrapper.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        wrapper.wait(timeout=5)


def test_explicit_external_run_warns_while_session_launch_rejects_drift(
    project, cli, tmp_path, monkeypatch, capsys
):
    from env_management.errors import Issue
    from env_management.execution import runtime

    external = tmp_path / "synthetic conda prefix"
    (external / "conda-meta").mkdir(parents=True)
    (external / "bin").mkdir()
    executable = external / "bin/python"
    executable.write_text("#!/bin/sh\nexit 17\n")
    executable.chmod(0o755)
    record = external / "conda-meta/python.json"
    record.write_text('{"name":"python","version":"3.12.0","build":"0"}')
    invoke(cli, "init", "--empty")
    invoke(cli, "attach", "field", "--conda", str(external), "--main")
    bound = runtime.binding(project, "field")
    monkeypatch.setenv("PATH", str(tmp_path))
    record.write_text('{"name":"python","version":"3.12.0","build":"1"}')

    with pytest.raises(Issue) as error:
        runtime.launch(project, bound, ["python"], project, env={"PATH": str(tmp_path)})
    assert error.value.code == 5
    assert runtime.run(project, "field", ["python"]) == 17
    assert "field" in capsys.readouterr().err

    invoke(cli, "refresh", "field")
    assert runtime.inspect(project, "field")["ready"] is True
    executable.unlink()
    assert runtime.inspect(project, "field")["ready"] is False
    with pytest.raises(Issue) as missing:
        runtime.run(project, "field", ["python"])
    assert missing.value.code == 4


@pytest.mark.parametrize("alteration", ["removed", "added"])
def test_run_rejects_manually_changed_package_inventory(project, wheels, cli, alteration):
    from env_management.errors import Issue
    from env_management.execution import runtime
    from env_management.resolution import history

    prepare_vision(wheels, cli)
    old = Path(runtime.binding(project, "vision")["prefix"])
    (dist_info,) = list(old.glob("lib/python*/site-packages/camera_sdk-*.dist-info"))
    if alteration == "removed":
        shutil.rmtree(dist_info)
    else:
        extra = dist_info.with_name("extra-1.0.dist-info")
        extra.mkdir()
        (extra / "METADATA").write_text("Metadata-Version: 2.1\nName: extra\nVersion: 1.0\n")

    result = runtime.inspect(project, "vision")
    assert result["drift"] is True
    assert result["installed"] == (
        {} if alteration == "removed" else {"camera-sdk": "1.0", "extra": "1.0"}
    )
    with pytest.raises(Issue) as error:
        runtime.run(project, "vision", ["python", "-c", "raise SystemExit(17)"])
    assert error.value.code == 5
    assert "restore" in error.value.hint

    repaired = history.restore(project, "vision")
    assert repaired != old
    assert old.is_dir()
    assert runtime.check(project, "vision")["ready"] is True


def test_running_process_stays_on_old_prefix_after_upgrade(project, wheels, cli):
    from env_management.execution import runtime

    prepare_vision(wheels, cli)
    ready = project / "ready"
    release = project / "release"
    output = project / "result"
    code = (
        "from pathlib import Path; from importlib.metadata import version; import sys, time\n"
        "ready, release, output = map(Path, sys.argv[1:]); ready.touch()\n"
        "deadline = time.monotonic() + 20\n"
        "while not release.is_file() and time.monotonic() < deadline: time.sleep(0.03)\n"
        "output.write_text(version('camera-sdk'))\n"
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            runtime.run,
            project,
            "vision",
            ["python", "-c", code, str(ready), str(release), str(output)],
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.is_file() and not future.done() and time.monotonic() < deadline:
                time.sleep(0.03)
            assert ready.exists()
            upgrade_vision(wheels, cli)
            assert runtime.inspect(project, "vision")["installed"] == {"camera-sdk": "2.0"}
        finally:
            release.touch()
        assert future.result(timeout=10) == 0
    assert output.read_text() == "1.0"

"""Offline acceptance through installed RVE entry points."""

import errno
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from wheelhouse import make_wheel

ROOT = Path(__file__).resolve().parents[1]
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


def _call(root, *args, env=None):
    return subprocess.run(
        [shutil.which("rve"), *args],
        check=False,
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=60,
    )


def _output(result, code=0):
    assert result.returncode == code, (result.args, result.stdout, result.stderr)
    return result.stdout.strip()


def _data(result, code=0):
    envelope = json.loads(_output(result, code))
    assert envelope["schema"] == 1
    assert envelope["ok"] is (code == 0), envelope
    return envelope


def _publish(root, name):
    plan = _data(_call(root, "plan", name, "--json"))["data"]
    return _data(_call(root, "apply", plan["id"], "--json"))["data"]


def _version(root, ref):
    return _output(
        _call(
            root,
            "run",
            ref,
            "--",
            "python",
            "-c",
            "import camera_sdk; print(camera_sdk.__version__)",
        )
    )


def test_grasp_upgrade(project, wheels, tmp_path):
    make_wheel(wheels, "camera-sdk", "1.0")
    make_wheel(wheels, "camera-sdk", "2.0")
    make_wheel(wheels, "old-grasp", "1.0", ("camera-sdk<2",))

    _output(_call(project, "init", "--main", "vision", "--python", PYTHON))
    manifest = project / "rve.toml"
    sample = (ROOT / "examples/grasp/rve.toml").read_text()
    manifest.write_text(sample.replace('python = "3.12"', f'python = "{PYTHON}"'))
    nodes = {"vision", "legacy", "modern", "stable", "paper", "other"}
    first = _data(_call(project, "sync", "--yes", "--json"))["data"]
    assert set(first["built"]) == nodes
    baseline = {name: _version(project, name) for name in sorted(nodes)}
    assert baseline == dict.fromkeys(nodes, "1.0")

    _output(_call(project, "snapshot", "vision", "baseline"))
    _output(_call(project, "snapshot", "modern", "before-upgrade"))
    declaration = manifest.read_text().replace(
        '[env.paper]\nextends = "vision"',
        '[env.paper]\nextends = "vision@baseline"',
    )
    manifest.write_text(declaration)
    paper = _publish(project, "paper")
    assert paper["built"] == [] and paper["switched"] == ["paper"]
    _output(_call(project, "snapshot", "paper", "frozen"))

    old_pin = 'add = ["camera-sdk==1.0"]'
    new_pin = 'add = ["camera-sdk==2.0"]'
    upgraded = declaration.replace(old_pin, new_pin, 1)
    assert upgraded.count(new_pin) == 1
    manifest.write_text(upgraded)

    previous_state = (project / ".rve/state.json").read_bytes()
    previous_lock = (project / "rve-locks/workspace.json").read_bytes()
    blocked = _data(_call(project, "plan", "vision", "--tree", "--json"), 3)
    matrix = blocked["data"]
    assert matrix["applicable"] is False
    assert matrix["status"] == {
        "vision": "BUILD",
        "modern": "BUILD",
        "legacy": "BLOCKED",
        "stable": "RELINK",
        "paper": "PINNED",
    }
    assert {item["node"] for item in blocked["issues"]} == {"legacy"}
    diagnostics = json.dumps(blocked["issues"])
    assert "old-grasp" in diagnostics and "camera-sdk" in diagnostics
    assert _call(project, "apply", matrix["id"]).returncode in (3, 5)
    assert (project / ".rve/state.json").read_bytes() == previous_state
    assert (project / "rve-locks/workspace.json").read_bytes() == previous_lock

    assert _publish(project, "vision")["built"] == ["vision"]
    assert _publish(project, "modern")["built"] == ["modern"]
    stable = _publish(project, "stable")
    assert stable["built"] == [] and stable["switched"] == ["stable"]
    version_changes = {name for name in nodes if _version(project, name) != baseline[name]}
    assert version_changes == {"vision", "modern"}
    legacy = _data(_call(project, "list", "--json"))["data"]["legacy"]
    assert legacy["ready"] and legacy["changed"]
    for name in ("vision", "modern", "stable", "paper", "other"):
        plan = _data(_call(project, "plan", name, "--json"))["data"]
        assert plan["resolved"] == []
        applied = _data(_call(project, "apply", plan["id"], "--json"))["data"]
        assert applied["built"] == [] and applied["switched"] == []
    still_blocked = _data(_call(project, "plan", "vision", "--tree", "--json"), 3)
    assert {item["node"] for item in still_blocked["issues"]} == {"legacy"}
    assert _call(project, "apply", matrix["id"]).returncode in (3, 5)

    assert _version(project, "vision@baseline") == baseline["vision"]
    assert _version(project, "paper@frozen") == baseline["paper"]
    _output(_call(project, "rollback", "modern@before-upgrade"))
    assert _version(project, "modern") == baseline["modern"]
    assert _version(project, "vision") == "2.0"

    # Compare the same two upgraded environments with independent declarations.
    standalone = tmp_path / "independent declarations"
    (standalone / ".rve").mkdir(parents=True)
    shutil.copy(project / ".rve/local.toml", standalone / ".rve")
    standalone_manifest = standalone / "rve.toml"
    independent = (
        f'schema = 1\n[env.vision]\npython = "{PYTHON}"\n{old_pin}\n'
        f'[env.modern]\npython = "{PYTHON}"\n{old_pin}\n'
    )
    standalone_manifest.write_text(independent)
    initial = _data(_call(standalone, "sync", "--yes", "--json"))["data"]
    assert initial["cache"]["fetched"] == 0
    independent_upgrade = independent.replace(old_pin, new_pin)
    assert independent_upgrade.count(new_pin) == 2
    standalone_manifest.write_text(independent_upgrade)
    update = _data(_call(standalone, "sync", "--yes", "--json"))["data"]
    assert set(update["built"]) == version_changes
    assert update["cache"]["fetched"] == 0
    assert _version(standalone, "vision") == _version(standalone, "modern") == "2.0"
    print(
        json.dumps(
            {
                "failure_nodes": sorted({issue["node"] for issue in blocked["issues"]}),
                "matrix": matrix["status"],
                "inherited_pin_edits": upgraded.count(new_pin),
                "independent_pin_edits": independent_upgrade.count(new_pin),
                "version_changes": sorted(version_changes),
                "no_op_builds": 0,
                "no_op_solves": 0,
            },
            sort_keys=True,
        )
    )


ENTRY_SOURCE = """\
import importlib.metadata
import json
import sys
import numpy

print(json.dumps({
    "argv": sys.argv[1:], "executable": sys.executable, "prefix": sys.prefix,
    "numpy": numpy.__version__, "packaging": importlib.metadata.version("packaging"),
}))
"""


def _session(root, commands):
    executable = shutil.which("rve")
    pid, terminal = pty.fork()
    if pid == 0:
        os.chdir(root)
        os.execve(executable, [executable, "activate", "r1pro"], {**os.environ, "TERM": "dumb"})
    payload = "\n".join(["set -e", *commands, "rve deactivate", ""])
    captured = bytearray()
    deadline = time.monotonic() + 60
    try:
        os.write(terminal, payload.encode())
        while select.select([terminal], [], [], max(0, deadline - time.monotonic()))[0]:
            try:
                chunk = os.read(terminal, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:  # Linux PTYs report EIO when the slave closes.
                    raise
                break
            if not chunk:
                break
            captured.extend(chunk)
        else:
            os.killpg(pid, signal.SIGKILL)
            raise AssertionError(captured.decode(errors="replace"))
    finally:
        os.close(terminal)
        _, status = os.waitpid(pid, 0)
    transcript = captured.decode(errors="replace")
    assert os.waitstatus_to_exitcode(status) == 0, transcript

    results = []
    decoder = json.JSONDecoder()
    offset = transcript.find("{")
    while offset != -1:
        result, offset = decoder.raw_decode(transcript, offset)
        results.append(result)
        offset = transcript.find("{", offset)
    return results


def _checkout(project, destination, *, local_source=False):
    destination.mkdir()
    shutil.copy(project / "rve.toml", destination)
    shutil.copytree(project / "rve-locks", destination / "rve-locks")
    if local_source:
        (destination / ".rve").mkdir()
        shutil.copy(project / ".rve/local.toml", destination / ".rve")


def test_r1pro_routing_and_locked_share(project, wheels, tmp_path):
    common = make_wheel(wheels, "packaging", "24.2")
    for package, version in [("numpy", "1.26.4"), ("numpy", "2.2.6"), ("mujoco", "3.3.7")]:
        make_wheel(wheels, package, version)
    sample = (ROOT / "examples/r1pro/rve.toml").read_text()
    for version in ("3.12", "3.11"):
        sample = sample.replace(f'python = "{version}"', f'python = "{PYTHON}"')
    manifest = project / "rve.toml"
    manifest.write_text(sample)
    scripts = [
        "main.py",
        "simulation/run.py",
        "perception/segment.py",
        "perception/detect.py",
        "perception/calibration/check.py",
        "perception/export.py",
    ]
    for script in scripts:
        path = project / script
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ENTRY_SOURCE)
    (project / "subprocess_probe.py").write_text(
        'import subprocess\nsubprocess.run(["python", "perception/segment.py"], check=True)\n'
    )

    synced = _data(_call(project, "sync", "--yes", "--json"))["data"]
    assert set(synced["built"]) == {"r1pro", "sim", "vision"}
    assert synced["cache"]["fetched"] == len(list(wheels.glob("*.whl")))
    assert synced["cache"]["fetched_bytes"] == sum(p.stat().st_size for p in wheels.glob("*.whl"))

    entry_points = [
        ("python main.py", "r1pro"),
        ("python simulation/run.py", "sim"),
        ("python perception/segment.py", "vision"),
        ("python -m perception.detect", "vision"),
        ("python perception/calibration/check.py", "r1pro"),
        ("python perception/export.py", "r1pro"),
        ("python subprocess_probe.py", "vision"),
        ("rve target simulate -- --seed 17", "sim"),
        ("python main.py", "r1pro"),
    ]
    which = "rve which --json -- python perception/segment.py"
    results = _session(project, [which, *(cmd for cmd, _ in entry_points)])
    picked, *outputs = results
    assert picked["ok"]
    assert picked["data"]["env"] == "vision"
    assert len(outputs) == len(entry_points)
    assert picked["data"]["python"] == outputs[2]["executable"]
    assert outputs[-2]["argv"] == ["--seed", "17"]
    prefixes = {}
    for actual, (_, expected_env) in zip(outputs, entry_points, strict=True):
        prefix = Path(actual["prefix"])
        assert prefix.is_relative_to(project / ".rve")
        assert Path(actual["executable"]) == prefix / "bin/python"
        assert prefixes.setdefault(expected_env, prefix) == prefix
        assert actual["packaging"] == "24.2"
        assert actual["numpy"] == ("2.2.6" if expected_env == "vision" else "1.26.4")
    assert len(set(prefixes.values())) == 3
    inventory = _data(_call(project, "cache", "info", "--json"))["data"]
    assert inventory["count"] == 4 and inventory["bytes"] == synced["cache"]["fetched_bytes"]
    installed_bytes = {
        name: sum(
            item.stat().st_size
            for item in prefix.glob("lib/python*/site-packages/**/*")
            if item.is_file()
        )
        for name, prefix in prefixes.items()
    }
    assert all(installed_bytes.values())
    print(
        json.dumps(
            {
                "artifact_bytes": inventory["bytes"],
                "fetched_bytes": synced["cache"]["fetched_bytes"],
                "installed_site_packages_bytes": installed_bytes,
                "remote_bytes": 0,
            },
            sort_keys=True,
        )
    )

    view = Path(_data(_call(project, "tree", "--links", "--json"))["data"]["links"])
    links = list(view.rglob(common.name))
    assert len(links) == 3
    assert all(link.is_symlink() and not os.path.isabs(os.readlink(link)) for link in links)
    assert len({link.resolve(strict=True) for link in links}) == 1
    shutil.rmtree(view)
    shutil.rmtree(project / ".rve/cache", ignore_errors=True)
    assert _session(project, ["python perception/segment.py"]) == [outputs[2]]

    same_user = tmp_path / "same user checkout"
    _checkout(project, same_user, local_source=True)
    replay = _data(_call(same_user, "sync", "--locked", "--json"))["data"]
    assert replay["cache"]["fetched"] == 0 and replay["resolved"] == []
    assert set(replay["built"]) == set(prefixes)

    exported = tmp_path / "exported wheels"
    _output(_call(project, "cache", "export", "--locked", str(exported)))
    airgap = tmp_path / "offline checkout"
    _checkout(project, airgap)
    fresh_home = tmp_path / "offline home"
    fresh_home.mkdir(mode=0o700)
    offline_env = {**os.environ, "HOME": str(fresh_home)}
    for script in scripts:
        dest = airgap / script
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(project / script, dest)
    locked_before = (airgap / "rve-locks/workspace.json").read_bytes()
    import_args = ("sync", "--locked", "--offline", "--wheelhouse", str(exported), "--json")
    missing_wheel = exported / common.name
    saved_wheel = tmp_path / common.name
    missing_wheel.rename(saved_wheel)
    try:
        failed = _data(_call(airgap, *import_args, env=offline_env), 3)
        assert common.name in failed["issues"][0]["message"]
        assert not (airgap / ".rve/state.json").exists()
    finally:
        saved_wheel.rename(missing_wheel)
    offline = _data(_call(airgap, *import_args, env=offline_env))["data"]
    assert offline["resolved"] == []
    assert set(offline["built"]) == set(prefixes)
    assert (airgap / "rve-locks/workspace.json").read_bytes() == locked_before
    restored = _data(
        _call(airgap, "which", "--json", "--", "python", "-m", "perception.detect", env=offline_env)
    )["data"]
    assert restored["revision"] == picked["data"]["revision"]
    run = json.loads(_output(_call(airgap, "python", "-m", "perception.detect", env=offline_env)))
    assert run["numpy"] == outputs[3]["numpy"] and run["packaging"] == outputs[3]["packaging"]

    # A new session sees binding-only edits without requiring any new build.
    manifest.write_text(sample.replace('"perception" = "vision"', '"perception" = "r1pro"'))
    second = _data(_call(project, "sync", "--yes", "--json"))["data"]
    assert second["resolved"] == second["built"] == second["switched"] == []
    assert _session(project, ["python perception/segment.py"]) == [outputs[0]]


def test_quickstart_from_a_clean_checkout(project):
    """The short README walkthrough must not need a simulator, network or any packages."""
    shutil.copytree(
        ROOT / "examples/quickstart",
        project,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".rve", "rve-locks"),
    )
    manifest = project / "rve.toml"
    manifest.write_text(manifest.read_text().replace('python = "3.12"', f'python = "{PYTHON}"'))
    _output(_call(project, "sync"))
    for path, env in [
        ("main.py", "robot"),
        ("simulation/run.py", "sim"),
        ("perception/detect.py", "vision"),
    ]:
        result = _output(_call(project, "python", path))
        assert f"/prefixes/{env}/" in result
    assert not _data(_call(project, "sync", "--locked", "--offline", "--json"))["data"]["built"]

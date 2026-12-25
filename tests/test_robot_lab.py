"""Run the lightweight benchmark example the same way as a developer."""

import json
import os
import subprocess
import venv
from pathlib import Path


def test_robot_lab_runs_incompatible_simulators_and_rebuilds_offline(tmp_path):
    demo = Path(__file__).resolve().parents[1] / "examples/robot_lab/demo.py"
    scratch = tmp_path / "demo scratch"
    scratch.mkdir()
    # Even when called from an activated project the demo must manage only its own files.
    env = dict(os.environ, TMPDIR=str(scratch), RVE_ROOT=str(tmp_path), RVE_SESSION_ID="other")
    # The standalone installer exposes rve on PATH, not in the project's Python.
    caller = tmp_path / "caller"
    venv.EnvBuilder(symlinks=True).create(caller)
    result = subprocess.run(
        [caller / "bin/python", "-I", str(demo), "--json"],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["override"] == ["tabletop-sim==2.0"]
    assert report["removed"] == ["modern"]
    assert sorted(report["rebuilt"]) == ["legacy", "modern", "robot"]
    for stage in ("original", "after_cleanup", "offline"):
        runs = report[stage]
        assert len({item["pid"] for item in runs.values()}) == 3
        assert runs["controller"]["version"] == runs["legacy"]["version"] == "1.0"
        assert runs["modern"]["version"] == "2.0"
        assert runs["legacy"]["trace_mm"] == [0, 20, 40, 45]
        assert runs["modern"]["trace_mm"] == [0, -20, -35]
    assert list(scratch.iterdir()) == []
    assert not (tmp_path / ".rve").exists()
    assert not (Path.home() / ".local/share/rve").exists()

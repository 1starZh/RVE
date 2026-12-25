"""Measure end-to-end RVE startup in a temporary offline tree of empty environments."""

import json
import os
import pty
import statistics
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


def run(project, *args, stdin=subprocess.DEVNULL):
    home = project.parent
    start = time.perf_counter()
    process = subprocess.run(
        [sys.executable, "-I", "-m", "env_management", *args],
        cwd=project,
        env={
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "HOME": str(home),
            "TMPDIR": str(home),
        },
        stdin=stdin,
        capture_output=True,
        timeout=120,
        check=False,
        text=True,
    )
    elapsed_ms = (time.perf_counter() - start) * 1000
    if process.returncode:
        raise RuntimeError(f"rve {args} failed\n{process.stderr or process.stdout}")
    return elapsed_ms, process.stdout


def activate(project):
    # Measure a real interactive Bash round trip, including session setup and shutdown.
    master, slave = pty.openpty()
    try:
        os.write(master, b'test "$RVE_ACTIVE" = root || exit 42\necho active\nrve deactivate\n')
        elapsed, stdout = run(project, "activate", "root", stdin=slave)
        if stdout.strip() != "active":
            raise RuntimeError("Activation did not reach the RVE shell")
        return elapsed
    finally:
        os.close(master)
        os.close(slave)


def benchmark(count):
    with TemporaryDirectory(prefix="rve-startup-") as home:
        project = Path(home) / "workspace"
        (project / ".rve").mkdir(parents=True)
        (project / "wheels").mkdir()
        (project / ".rve/local.toml").write_text(
            f'[python]\n"{PYTHON}"={json.dumps(sys.executable)}\n'
            '[source]\nid="empty"\nkind="wheelhouse"\nlocation="wheels"\n'
        )
        nodes = ["root"] + [f"node_{i}" for i in range(1, count)]
        declarations = [f'schema=1\n[workspace]\nmain="root"\n[env.root]\npython="{PYTHON}"']
        for i, name in enumerate(nodes[1:], 1):
            declarations.append(f'[env.{name}]\nextends="{nodes[(i - 1) // 4]}"')
        (project / "rve.toml").write_text("\n".join(declarations) + "\n")
        _, result = run(project, "sync", "--yes", "--json")
        if set(json.loads(result)["data"]["built"]) != set(nodes):
            raise RuntimeError("Incomplete environment tree")

        timings = {"status": [], "python": [], "activate_exit": []}
        for _ in range(3):
            timings["status"].append(run(project, "status", "--json")[0])
            timings["python"].append(run(project, "python", "-c", "pass")[0])
            timings["activate_exit"].append(activate(project))
        return {key: round(statistics.median(values), 1) for key, values in timings.items()}


if __name__ == "__main__":
    for count in (1, 16, 64):
        print(json.dumps({"nodes": count, "median_ms": benchmark(count)}), flush=True)

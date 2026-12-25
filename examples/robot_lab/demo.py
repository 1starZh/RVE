"""Build tiny offline dependencies, run the project, then replay it from a clean home."""

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


def make_packages(folder):
    # Reuse the repository's pure-Python wheel writer. No build backend or index needed.
    make_wheel = runpy.run_path(str(HERE.parents[1] / "tests/wheelhouse.py"))["make_wheel"]

    for major in (1, 2):
        source = (HERE / f"fixtures/sim_v{major}.py").read_text()
        make_wheel(folder, "tabletop-sim", f"{major}.0", modules={"tabletop_sim.py": source})
    make_wheel(
        folder,
        "legacy-bench",
        "1.0",
        ["tabletop-sim<2"],
        modules={"legacy_bench.py": "GOAL_MM = 45\n"},
    )
    make_wheel(
        folder,
        "modern-bench",
        "1.0",
        ["tabletop-sim>=2,<3"],
        modules={"modern_bench.py": "GOAL_M = -0.035\n"},
    )


def prepare(base, wheels):
    project = Path(base) / "project"
    (project / ".rve").mkdir(parents=True)
    shutil.copy(HERE / "main.py", project)
    (project / "tasks").mkdir()
    for name in ("legacy.py", "modern.py"):
        shutil.copy(HERE / "tasks" / name, project / "tasks")
    (project / ".rve/local.toml").write_text(
        f'[python]\n"{PYTHON}" = {json.dumps(sys.executable)}\n'
        '[source]\nid = "robot-lab"\nkind = "wheelhouse"\n'
        f"location = {json.dumps(str(wheels))}\n"
    )
    return project


def rve(project, *args, expected=0):
    # Each temporary directory is a private HOME. Never inherit an active RVE session.
    # A standalone installation lives outside the project's Python environment.
    executable = shutil.which("rve")
    command = [executable] if executable else [sys.executable, "-I", "-m", "env_management"]
    command.extend(args)
    if args[0] != "python":
        command.append("--json")
    result = subprocess.run(
        command,
        check=False,
        cwd=project,
        env={
            "HOME": str(project.parent),
            "TMPDIR": str(project.parent),
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
    )
    if result.returncode != expected:
        raise RuntimeError(
            f"rve {' '.join(args)} 退出码 {result.returncode}\n{result.stdout}{result.stderr}"
        )
    payload = json.loads(result.stdout)
    if args[0] == "python":
        return payload
    return payload["issues"] if expected else payload["data"]


def exercise(project, bundle):
    manifest = project / "rve.toml"
    manifest.write_text((HERE / "rve.toml.in").read_text().replace("@PYTHON@", PYTHON))
    rve(project, "sync", "--yes")
    change = rve(project, "pip", "install", "--env", "modern", "modern-bench==1.0")
    rve(project, "sync", "--yes")
    original = rve(project, "python", "main.py")

    # Putting both benchmarks into the same interpreter must be rejected atomically.
    lock = project / "rve-locks/workspace.json"
    before = manifest.read_bytes(), lock.read_bytes()
    issues = rve(project, "pip", "install", "--env", "legacy", "modern-bench==1.0", expected=3)
    if not any("UNSAT" in item["message"] for item in issues) or before != (
        manifest.read_bytes(),
        lock.read_bytes(),
    ):
        raise RuntimeError(f"冲突检查未通过，诊断为 {issues}")

    preview = rve(project, "clean")
    if [item["name"] for item in preview["prefixes"]] != ["modern"]:
        raise RuntimeError(f"预期只有 modern 的旧安装可以清理，实际为 {preview}")
    cleaned = rve(project, "clean", "--yes")
    after_cleanup = rve(project, "python", "main.py")
    storage = rve(project, "storage")
    rve(project, "cache", "export", "--locked", str(bundle / "wheels"))
    shutil.copy(manifest, bundle)
    shutil.copytree(project / "rve-locks", bundle / "rve-locks")
    return {
        "override": change["overrides"],
        "original": original,
        "removed": [item["name"] for item in cleaned["prefixes"]],
        "after_cleanup": after_cleanup,
        "active_bytes": storage["active_bytes"],
        "wheel_bytes": storage["wheels"]["bytes"],
    }


def demo():
    with TemporaryDirectory(prefix="robot-lab-bundle-") as transfer:
        bundle = Path(transfer)
        with TemporaryDirectory(prefix="robot-lab-") as first:
            wheels = Path(first) / "wheelhouse"
            make_packages(wheels)
            report = exercise(prepare(first, wheels), bundle)

        # Only the manifest, project locks and exported wheels survive the first run.
        with TemporaryDirectory(prefix="robot-lab-offline-") as second:
            project = prepare(second, bundle / "wheels")
            shutil.copy(bundle / "rve.toml", project)
            shutil.copytree(bundle / "rve-locks", project / "rve-locks")
            restored = rve(
                project, "sync", "--locked", "--offline", "--wheelhouse", str(bundle / "wheels")
            )
            report["rebuilt"] = restored["built"]
            report["offline"] = rve(project, "python", "main.py")
    if report["override"] != ["tabletop-sim==2.0"] or set(report["rebuilt"]) != {
        "robot",
        "legacy",
        "modern",
    }:
        raise RuntimeError("子环境覆盖或离线重建结果与预期不符")
    for stage in ("original", "after_cleanup", "offline"):
        runs = report[stage]
        if len({item["pid"] for item in runs.values()}) != 3:
            raise RuntimeError(f"{stage} 未使用三个独立进程")
        for name, item in runs.items():
            baseline = report["original"][name]
            if item["version"] != baseline["version"] or item.get("trace_mm") != baseline.get(
                "trace_mm"
            ):
                raise RuntimeError(f"{stage} 的 {name} 版本或轨迹发生变化")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = demo()
    if args.json:
        print(json.dumps(report))
    else:
        print("给 modern 安装 modern-bench 后，自动覆盖", ", ".join(report["override"]))
        for name, info in report["original"].items():
            trace = " → ".join(map(str, info.get("trace_mm", [])))
            units = f"  {trace} mm" if trace else ""
            print(f"{name:10} PID {info['pid']}  tabletop-sim {info['version']}{units}")
        print("同环境安装冲突已拦截，配置和项目锁未变。")
        print(f"已清理 {', '.join(report['removed'])} 的旧安装，复跑轨迹一致。")
        print(
            f"当前安装合计 {report['active_bytes'] / 1024:.1f} KiB，wheel 共 {report['wheel_bytes']} 字节"
        )
        print(f"已按锁离线重建 {', '.join(report['rebuilt'])}，复跑轨迹一致。")
        print("临时项目和缓存已移除。")

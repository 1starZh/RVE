"""Check and launch one fixed environment without changing project state."""

import os
import signal
import subprocess
import sys
import threading
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path

from ..errors import Issue, unknown_environment
from ..storage import leases, store
from ..workspace import revisions


def binding(root: Path, ref: str, *, state: dict | None = None) -> dict:
    name, fixed, _ = ref.partition("@")
    if not revisions.NAME.fullmatch(name):
        raise Issue(2, f"环境名无效：{name}")
    state = store.state(root) if state is None else state
    if not fixed and name not in state["active"]:
        from ..workspace import manifest

        nodes = manifest.load(root).nodes
        node = nodes.get(name)
        if node is None:
            raise unknown_environment(name, nodes)
        if node.external:
            from ..backends import conda

            live = conda.inspect(root, name)
            return {
                "name": name,
                "prefix": live["prefix"],
                "revision": live["fingerprint"],
                "external": True,
            }

    revision = revisions.resolve(root, ref, state)
    revisions.load(root, name, revision)
    prefix = store.prefix(root, state, revision)
    return {"name": name, "prefix": str(prefix), "revision": revision, "external": False}


def _managed_prefix(root: Path, bound: dict) -> Path:
    prefix = store.safe(root, Path(bound["prefix"]))
    directory = root / ".rve/prefixes" / bound["name"]
    if prefix.parent != directory:
        raise Issue(5, f"环境路径与修订不符：{prefix}", node=bound["name"])
    store.safe(root, prefix / "bin")
    return prefix


def _check_managed(
    root: Path, prefix: Path, record: dict, revision: str, *, imports: bool = False
) -> dict:
    from ..resolution import probe

    name = record["name"]
    expected_edges = record["edges"]
    revisions.validate_editables(root, record["effective"]["origins"])
    try:
        edges = probe.check_prefix(prefix, record)
        if edges != expected_edges:
            raise Issue(5, "实装依赖关系与修订不符")
    except Issue as error:
        raise Issue(
            5,
            f"前缀核验失败：{error.message}",
            node=name,
            source=record["source"],
            hint=error.hint or f"运行 rve restore {name}@{revision} 恢复此修订",
        ) from error
    if imports and record["imports"]:
        probe.check_prefix(prefix, record, imports=True)
    return edges


def _check_external(bound: dict, live: dict, *, allow_drift: bool = False) -> None:
    name = bound["name"]
    if live["prefix"] != bound["prefix"] or live["fingerprint"] != bound["revision"]:
        raise Issue(5, f"外部环境登记已变化：{name}", node=name, hint="运行 rve reload")
    if live["current"] != bound["revision"]:
        if allow_drift:
            print(
                f"警告：外部环境 {name} 的清单已变化，正在使用现场前缀 {bound['prefix']}",
                file=sys.stderr,
            )
        else:
            raise Issue(
                5,
                f"外部环境清单已变化：{name}",
                node=name,
                hint=f"运行 rve refresh {name}，再运行 rve reload",
            )
    python = Path(bound["prefix"]) / "bin/python"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise Issue(4, f"外部环境的 Python 不可执行：{python}", node=name)


def validate_binding(root: Path, bound: dict) -> None:
    """Verify the pinned build or external registration without rereading active pointers."""
    if bound["external"]:
        from ..backends import conda

        _check_external(bound, conda.inspect(root, bound["name"], require_declared=False))
    else:
        record = revisions.load(root, bound["name"], bound["revision"])
        _check_managed(root, _managed_prefix(root, bound), record, bound["revision"])


def _declaration_changed(root: Path, record: dict) -> bool:
    from ..workspace import manifest

    try:
        node = manifest.load(root).nodes.get(record["name"])
    except Issue:
        return True
    return node is None or revisions.declaration(node) != record["declaration"]


def _details(root: Path, ref: str, *, verify_imports: bool) -> dict:
    bound = binding(root, ref)
    name, revision = bound["name"], bound["revision"]
    if bound["external"]:
        from ..backends import conda

        live = conda.inspect(root, name)
        drift = (
            live["fingerprint"] != revision
            or live["current"] != revision
            or live["prefix"] != bound["prefix"]
        )
        details = {**bound, **live, "ready": True, "drift": drift}
        try:
            _check_external(bound, live)
        except Issue as error:
            if verify_imports:
                raise
            details.update(ready=False, issue=vars(error))
        return details

    from ..resolution import probe

    record = revisions.load(root, name, revision)
    prefix = _managed_prefix(root, bound)
    details = {
        **bound,
        "ready": True,
        "drift": False,
        "python": str(prefix / "bin/python"),
        "expected": {package: wheel["version"] for package, wheel in record["wheels"].items()},
        "declaration_changed": _declaration_changed(root, record),
    }
    try:
        details["edges"] = _check_managed(root, prefix, record, revision, imports=verify_imports)
    except Issue as error:
        if verify_imports:
            raise
        details.update(ready=False, drift=True, issue=vars(error))
        try:
            details["installed"] = probe.inventory(prefix)
        except Issue:
            details["installed"] = None
    else:
        details["installed"] = details["expected"]
    return details


def inspect(root: Path, ref: str) -> dict:
    with leases.usage(root):
        return _details(root, ref, verify_imports=False)


def check(root: Path, ref: str) -> dict:
    with leases.usage(root):
        return _details(root, ref, verify_imports=True)


def clean_path(base: Mapping[str, str]) -> list[str]:
    """Remove the caller's active-environment bin directories and dispatch shim."""
    prefixes = [
        value
        for key, value in base.items()
        if key in {"VIRTUAL_ENV", "CONDA_PREFIX"} or key.startswith("CONDA_PREFIX_")
    ]
    removed_paths = {os.path.realpath(Path(item) / "bin") for item in prefixes if item}
    shims = base.get("RVE_SHIMS")
    if shims:
        removed_paths.add(os.path.realpath(shims))
    return [
        entry
        for entry in base.get("PATH", os.defpath).split(os.pathsep)
        if os.path.realpath(entry) not in removed_paths
    ]


def _child_env(prefix: Path, env: dict[str, str] | None, *, external: bool) -> dict[str, str]:
    base = os.environ if env is None else env
    bin_path = os.path.realpath(prefix / "bin")
    path = [entry for entry in clean_path(base) if os.path.realpath(entry) != bin_path]

    clean = {
        key: value
        for key, value in base.items()
        if not key.startswith(
            ("PYTHON", "CONDA_", "_CONDA_", "VIRTUAL_ENV", "_OLD_VIRTUAL_", "LD_", "DYLD_")
        )
        and key not in {"_CE_CONDA", "_CE_M", "LIBRARY_PATH", "__PYVENV_LAUNCHER__"}
        and (env is not None or not key.startswith("RVE_"))
    }
    path.insert(0, str(prefix / "bin"))
    shims = base.get("RVE_SHIMS")
    if shims and env is not None:
        path.insert(0, shims)
    clean["PATH"] = os.pathsep.join(path)
    if not external:
        clean["VIRTUAL_ENV"] = str(prefix)
    return clean


def _wait_for_command(command: list[str], cwd: Path, env: dict[str, str], fd: int) -> int:
    child = None
    pending = []

    def forward(signum, frame):
        if child is None:
            pending.append(signum)
        else:
            child.send_signal(signum)

    with ExitStack() as stack:
        # Cover the spawn window without overriding an embedding application's handlers.
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(signum) == signal.SIG_DFL:
                    previous = signal.signal(signum, forward)
                    stack.callback(signal.signal, signum, previous)
        child = stack.enter_context(subprocess.Popen(command, cwd=cwd, env=env, pass_fds=(fd,)))
        for signum in pending:
            child.send_signal(signum)
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                child.send_signal(signal.SIGINT)


def launch(
    root: Path, bound: dict, argv: list[str], cwd: Path, env: dict[str, str] | None = None
) -> int:
    with leases.usage(root) as fd:
        return _launch(root, bound, argv, cwd, env, fd)


def _launch(root, bound, argv, cwd, env, fd) -> int:
    if not argv or not argv[0]:
        raise Issue(2, "请在 -- 后指定要运行的程序", node=bound["name"])
    prefix = Path(bound["prefix"])
    child_env = _child_env(prefix, env, external=bound["external"])
    startup = (
        str(Path(__file__).resolve().parents[1] / "_bridge" / "startup")
        if "RVE_IMPORTS" in child_env
        else None
    )
    if bound["external"]:
        from ..backends import conda

        live = conda.inspect(root, bound["name"], require_declared=False)
        _check_external(bound, live, allow_drift=env is None)
        command = conda.command(prefix, argv, shims=child_env.get("RVE_SHIMS"), startup=startup)
    else:
        validate_binding(root, bound)
        if startup:
            child_env["PYTHONPATH"] = startup
        command = (
            [str(prefix / "bin/python"), *argv[1:]] if argv[0] in {"python", "python3"} else argv
        )
    try:
        code = _wait_for_command(command, cwd, child_env, fd)
    except OSError as error:
        raise Issue(4, f"无法启动程序 {argv[0]}：{error.strerror}", node=bound["name"]) from error
    return code if code >= 0 else 128 - code


def run(root: Path, ref: str, argv: list[str]) -> int:
    with leases.usage(root) as fd:
        bound = binding(root, ref)
        if not bound["external"]:
            record = revisions.load(root, bound["name"], bound["revision"])
            if _declaration_changed(root, record):
                print(
                    f"声明已改变，使用指定修订 {bound['name']}@{bound['revision']}", file=sys.stderr
                )
        return _launch(root, bound, argv, Path.cwd(), None, fd)

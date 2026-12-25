"""Pin an interpreter combination per terminal and per running process."""

import os
import re
import shutil
import sys
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from .. import shell
from ..errors import Issue, unknown_environment
from ..storage import leases, store
from ..workspace import revisions
from .routing import Route, Routes, Selection, compile_routes, select_entry

_TOKEN = re.compile("[0-9a-f]{32}")


@dataclass(frozen=True)
class Generation:
    id: str
    routes: Routes
    bindings: dict[str, dict]
    unavailable: dict[str, dict]


def _issue_data(error: Issue) -> dict:
    return {
        "code": error.code,
        "message": error.message,
        "node": error.node,
        "source": error.source,
        "hint": error.hint,
    }


def _raise_issue(data: dict) -> None:
    raise Issue(
        data["code"], data["message"], node=data["node"], source=data["source"], hint=data["hint"]
    )


def _routes(workspace, main: str | None) -> Routes:
    if main is not None and workspace.main is not None and main != workspace.main:
        raise Issue(2, f"会话主环境必须是 {workspace.main}，收到 {main}")
    main = workspace.main or main
    if main is not None and main not in workspace.nodes:
        raise Issue(2, f"未知主环境：{main}", node=main)
    return compile_routes(
        {
            "main": main,
            "targets": workspace.targets,
            "directories": workspace.directories,
            "modules": workspace.modules,
        },
        workspace.root,
    )


def _snapshot(root: Path, active: str, *, previous_main: str | None = None) -> Generation:
    from ..workspace import manifest
    from . import runtime

    workspace = manifest.load(root)
    if active not in workspace.nodes:
        raise unknown_environment(active, workspace.nodes)
    routes = _routes(workspace, previous_main or workspace.main or active)
    for_state = store.state(root)
    refs = sorted(set(workspace.nodes) | set(workspace.binding_refs()))

    def verify(ref):
        if "@" in ref:
            # Check the fixed reference independently of installation on this machine.
            revisions.read(root, ref, for_state)
        try:
            bound = runtime.binding(root, ref, state=for_state)
            runtime.validate_binding(root, bound)
        except Issue as error:
            if ref == active or (previous_main and error.code != 4):
                raise
            return None, _issue_data(error)
        return bound, None

    # Each prefix is checked by a separate interpreter. Bound resource use and
    # consume results in order so the first error remains deterministic.
    bindings, unavailable = {}, {}
    with ExitStack() as stack:
        if len(refs) > 3:
            from concurrent.futures import ThreadPoolExecutor

            pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
            results = pool.map(verify, refs)
        else:
            results = map(verify, refs)
        for ref, (bound, issue) in zip(refs, results, strict=True):
            if issue is not None:
                unavailable[ref] = issue
            else:
                bindings[ref] = bound
    return Generation(uuid4().hex, routes, bindings, unavailable)


def _session_directory() -> tuple[Path, Path]:
    identifier = os.environ.get("RVE_SESSION_ID", "")
    root = Path(os.environ.get("RVE_ROOT", ""))
    if not _TOKEN.fullmatch(identifier) or not root.is_absolute():
        raise Issue(2, "需要在 rve activate 启动的终端会话中执行此命令")
    return root, store.safe(root, root / ".rve/sessions" / identifier)


def _generation_file(root: Path, directory: Path, identifier: str) -> Path:
    if not _TOKEN.fullmatch(identifier):
        raise Issue(5, "会话代际 ID 无效")
    return store.safe(root, directory / "generations" / f"{identifier}.json")


def _switch(directory: Path, generation: Generation) -> None:
    routes = generation.routes
    path = _generation_file(routes.root, directory, generation.id)
    store.write_json(
        path,
        {
            "main": routes.main,
            "targets": {name: asdict(route) for name, route in routes.targets.items()},
            "directories": [asdict(route) for route in routes.directories],
            "modules": routes.modules,
            "bindings": generation.bindings,
            "unavailable": generation.unavailable,
        },
    )
    store.write_json(
        store.safe(routes.root, directory / "current.json"), {"generation": generation.id}
    )


def _read_generation(root: Path, directory: Path, *, current: bool = False) -> Generation:
    try:
        identifier = None if current else os.environ.get("RVE_GENERATION")
        if not identifier:
            identifier = store.read_json(store.safe(root, directory / "current.json"))["generation"]
        data = store.read_json(_generation_file(root, directory, identifier))
        routes = Routes(
            root,
            data["main"],
            {name: Route(**route) for name, route in data["targets"].items()},
            tuple(Route(**route) for route in data["directories"]),
            data.get("modules", {}),
        )
        return Generation(identifier, routes, data["bindings"], data["unavailable"])
    except (AttributeError, KeyError, TypeError) as error:
        raise Issue(5, "会话快照无效，请重新激活") from error


def active_name(generation: Generation) -> str:
    # The terminal's explicit selection stays independent of subprocess routing.
    name = os.environ.get("RVE_ACTIVE", generation.routes.main)
    if name not in generation.bindings:
        raise Issue(5, "会话的激活环境无效，请重新激活")
    return name


def activate(root: Path, name: str) -> int:
    from . import runtime

    if os.environ.get("RVE_SESSION_ID"):
        if os.environ.get("RVE_SHELL_SWITCH") != "1":
            raise Issue(
                2, "切换环境需要在 RVE 终端执行 rve activate NAME", hint="旧版会话请先退出再激活。"
            )
        root, directory = _session_directory()
        with leases.usage(root):
            generation = _read_generation(root, directory, current=True)
            if name in generation.unavailable:
                _raise_issue(generation.unavailable[name])
            if not revisions.NAME.fullmatch(name) or name not in generation.bindings:
                error = unknown_environment(name, generation.bindings)
                error.hint += " 若项目有更新，请运行 rve reload。"
                raise error
            # The calling Bash function changes its own exported selection only on success.
            runtime.validate_binding(root, generation.bindings[name])
            return 0
    if not os.isatty(0):
        raise Issue(
            2, "rve activate 需要交互终端", hint="可直接使用 rve python、rve target 或 rve run。"
        )

    root = root.resolve()
    with ExitStack() as stack:
        with leases.usage(root):
            generation = _snapshot(root, name)
            directory = store.safe(root, root / ".rve/sessions" / uuid4().hex)
            directory.mkdir(mode=0o700, parents=True)
            fd = stack.enter_context(leases.live_session(root, directory))
            _switch(directory, generation)
        return _enter(root, name, directory, generation, fd)


def _enter(root, name, directory, generation, fd):
    from . import runtime

    shims = shell.prepare(directory)
    env = os.environ.copy()
    for key in ("RVE_GENERATION", "RVE_CALLER", "RVE_SHELL_SWITCH", "BASH_ENV", "ENV"):
        env.pop(key, None)
    path = env.get("PATH", os.defpath)
    conda = env.get("CONDA_EXE", "")
    if not Path(conda).is_absolute() or not os.access(conda, os.X_OK) or not Path(conda).is_file():
        conda = shutil.which("conda", path=path)
    if conda:
        env["RVE_CONDA_EXE"] = str(Path(conda).absolute())
    env.update(
        RVE_ROOT=str(root),
        RVE_ACTIVE=name,
        RVE_SESSION_ID=directory.name,
        RVE_SHIMS=str(shims),
        RVE_BASE_PATH=os.pathsep.join(runtime.clean_path(env)),
        PATH=os.pathsep.join((str(shims), path)),
    )
    if generation.unavailable:
        print(f"尚未就绪：{', '.join(generation.unavailable)}", file=sys.stderr)
    return shell.enter(directory, env, fd)


def refresh_installed(root, names, state):
    """Only adopt this local install in its terminal. Leave other bindings pinned."""
    from . import runtime

    _, directory = _session_directory()
    with leases.usage(root):
        current = _read_generation(root, directory, current=True)
        bindings = dict(current.bindings)
        unavailable = dict(current.unavailable)
        for name in names:
            bindings[name] = runtime.binding(root, name, state=state)
            unavailable.pop(name, None)
        _switch(directory, Generation(uuid4().hex, current.routes, bindings, unavailable))


def reload_session() -> dict:
    root, directory = _session_directory()
    with leases.usage(root):
        old = _read_generation(root, directory, current=True)
        generation = _snapshot(root, active_name(old), previous_main=old.routes.main)
        _switch(directory, generation)
    return {
        "session": directory.name,
        "generation": generation.id,
        "main": generation.routes.main,
        "active": active_name(generation),
        "unavailable": generation.unavailable,
    }


def _target_env(generation: Generation, selection: Selection) -> dict[str, str]:
    env = os.environ.copy()
    # The shell stays on its original search path. An activated target may
    # rewrite PATH, so descendants start from the shell's baseline again.
    env.update(
        PATH=env.get("RVE_BASE_PATH", env.get("PATH", os.defpath)),
        RVE_GENERATION=generation.id,
        RVE_CALLER=selection.ref,
    )
    return env


def _description(selection: Selection, bound: dict | None, issue: dict | None) -> dict:
    prefix = bound["prefix"] if bound is not None else None
    result = {
        "env": selection.ref.partition("@")[0],
        "ref": selection.ref,
        "key": selection.key,
        "path": str(selection.path) if selection.path is not None else None,
        "entry": selection.entry,
        "argv": selection.argv,
        "cwd": str(selection.cwd),
        "prefix": prefix,
        "python": str(Path(prefix) / "bin/python") if prefix else None,
        "revision": bound["revision"] if bound is not None else None,
        "external": bound["external"] if bound is not None else None,
        "ready": issue is None,
    }
    if issue is not None:
        result["issue"] = issue
    return result


def _run(
    routes: Routes,
    selection: Selection,
    bound: dict | None,
    issue: dict | None,
    *,
    which: bool,
    env,
    generation=None,
    state=None,
):
    from . import runtime

    root = routes.root
    if which:
        if issue is None:
            try:
                runtime.validate_binding(root, bound)
            except Issue as error:
                issue = _issue_data(error)
        return _description(selection, bound, issue)
    if issue is not None:
        _raise_issue(issue)
    if routes.directories or routes.modules:
        from ..bridge import prepare_imports

        prepare_imports(routes, selection, generation, env, state)
    return runtime.launch(root, bound, selection.argv, selection.cwd, env=env)


def dispatch(
    generation: Generation, argv: list[str], cwd: Path, *, which: bool = False
) -> int | dict:
    selection = select_entry(
        generation.routes, argv, cwd, os.environ.get("RVE_CALLER"), active=active_name(generation)
    )
    bound = generation.bindings.get(selection.ref)
    issue = generation.unavailable.get(selection.ref)
    if bound is None and issue is None:
        raise Issue(5, f"会话快照缺少绑定：{selection.ref}", node=selection.ref)
    return _run(
        generation.routes,
        selection,
        bound,
        issue,
        which=which,
        env=_target_env(generation, selection),
        generation=generation,
    )


def execute(root: Path, argv: list[str], *, which: bool = False) -> int | dict:
    from ..workspace import manifest
    from . import runtime

    cwd = Path.cwd()
    if os.environ.get("RVE_SESSION_ID"):
        pinned_root, directory = _session_directory()
        with leases.usage(pinned_root):
            return dispatch(_read_generation(pinned_root, directory), argv, cwd, which=which)

    with leases.usage(root):
        routes = _routes(manifest.load(root), None)
        selection = select_entry(routes, argv, cwd)
        bound, issue = None, None
        state = store.state(root)
        try:
            bound = runtime.binding(root, selection.ref, state=state)
        except Issue as error:
            issue = _issue_data(error)
        env = {key: value for key, value in os.environ.items() if not key.startswith("RVE_")}
        return _run(routes, selection, bound, issue, which=which, env=env, state=state)

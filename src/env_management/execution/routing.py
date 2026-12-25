"""Select a project interpreter without running or importing user code."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import Issue
from ..workspace import revisions


@dataclass(frozen=True)
class Route:
    key: str
    ref: str
    kind: str
    entry: str
    path: str | None


@dataclass(frozen=True)
class Routes:
    root: Path
    main: str | None
    targets: dict[str, Route]
    directories: tuple[Route, ...]
    modules: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Selection:
    ref: str
    argv: list[str]
    cwd: Path
    key: str
    entry: str | None
    path: Path | None


def _real(path: Path, key: str) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise Issue(2, f"无法解析路径 {path}：{error}", source=key) from error


def _configured_path(root: Path, value: str, key: str) -> Path:
    path = Path(value)
    joined = root / path
    if path.is_absolute() or not Path(os.path.abspath(joined)).is_relative_to(root):
        raise Issue(2, f"配置路径越出项目根目录：{value}", source=key)
    real = _real(joined, key)
    if not real.is_relative_to(root):
        raise Issue(2, f"配置路径指向项目根目录之外：{value}", source=key)
    return real


def _ref(value: str, key: str) -> str:
    if not isinstance(value, str):
        raise Issue(2, f"无效的环境引用：{value!r}", source=key)
    name, fixed, version = value.partition("@")
    if not revisions.NAME.fullmatch(name) or (
        fixed and not (revisions.TAG.fullmatch(version) or revisions.ID.fullmatch(version))
    ):
        raise Issue(2, f"无效的环境引用：{value}", source=key)
    return value


def _remember_unique(seen: dict[str, str], value: str, key: str) -> None:
    if value in seen:
        raise Issue(2, f"入口在 {seen[value]} 和 {key} 中重复绑定", source=key)
    seen[value] = key


def compile_routes(config: dict, root: Path) -> Routes:
    root = root.resolve()
    main = config.get("main")
    target_config = config.get("targets", {})
    directory_config = config.get("directories", {})
    module_config = config.get("modules", {})
    if not isinstance(module_config, dict):
        raise Issue(2, "模块绑定需要 TOML 表", source="bindings.modules")
    if main is None and (target_config or directory_config or module_config):
        raise Issue(2, "配置目标或绑定时必须设置 workspace.main")
    if main is not None and "@" in _ref(main, "workspace.main"):
        raise Issue(2, "workspace.main 必须为环境名称")
    targets = {}
    scripts: dict[str, str] = {}
    target_modules: dict[str, str] = {}
    for name, target in target_config.items():
        key = f"target.{name}"
        fields = set(target)
        if fields not in ({"script", "env"}, {"module", "env"}):
            raise Issue(2, f"{key} 需要 env，且 script 与 module 必须二选一", source=key)
        ref = _ref(target["env"], key)
        kind = "script" if "script" in target else "module"
        entry = target[kind]
        if not isinstance(entry, str) or not entry:
            raise Issue(2, f"无效的 {kind} 入口：{entry!r}", source=key)
        if kind == "script":
            path = str(_configured_path(root, entry, key))
            _remember_unique(scripts, path, key)
        else:
            if not all(part.isidentifier() for part in entry.split(".")):
                raise Issue(2, f"无效的模块入口：{entry!r}", source=key)
            path = None
            _remember_unique(target_modules, entry, key)
        targets[name] = Route(key, ref, kind, entry, path)

    directories = []
    seen_directories: dict[str, str] = {}
    for entry, ref in directory_config.items():
        key = f"bindings.directories.{entry}"
        path = str(_configured_path(root, entry, key))
        _remember_unique(seen_directories, path, key)
        directories.append(Route(key, _ref(ref, key), "directory", entry, path))
    directories.sort(key=lambda route: len(Path(route.path).parts), reverse=True)

    modules = {}
    for entry, ref in module_config.items():
        key = f"bindings.modules.{entry}"
        if not isinstance(entry, str) or not all(part.isidentifier() for part in entry.split(".")):
            raise Issue(2, f"无效的模块名：{entry!r}", source=key)
        modules[entry] = _ref(ref, key)
    return Routes(root, main, targets, tuple(directories), modules)


def _option_issue(option: str) -> Issue:
    return Issue(
        2, f"无法根据参数 {option!r} 确定 Python 入口", hint="请使用 rve run REF -- python ..."
    )


def _python_entry(arguments: list[str], *, require_site: bool = False) -> tuple[str, str | None]:
    options_without_values = "bBdEhiIOPqRsSuvVx?"
    help_options = {"--help", "--help-env", "--help-xoptions", "--help-all", "--version"}
    index = 0
    while index < len(arguments):
        option = arguments[index]
        index += 1
        if option == "--":
            script = arguments[index] if index < len(arguments) else "-"
            return ("stdin", None) if script == "-" else ("script", script)
        if option == "-":
            return "stdin", None
        if not option.startswith("-"):
            return "script", option
        if option in help_options:
            return "interactive", None
        if option == "--check-hash-based-pycs":
            if index >= len(arguments) or arguments[index] not in {"always", "default", "never"}:
                raise _option_issue(option)
            index += 1
            continue
        if option.startswith("--"):
            raise _option_issue(option)
        for position, flag in enumerate(option[1:], 2):
            if require_site and flag in "ESI":
                raise Issue(
                    2,
                    f"Python 选项 -{flag} 会禁用跨环境导入",
                    hint="请移除此选项，或用 rve run REF -- python ... 运行单个环境。",
                )
            if flag in "cmWX":
                value = option[position:]
                if not value:
                    if index >= len(arguments):
                        raise _option_issue(option)
                    value = arguments[index]
                    index += 1
                if flag == "c":
                    return "command", None
                if flag == "m":
                    return "module", value
                break
            if flag not in options_without_values:
                raise _option_issue(option)
            if flag in "hV?":
                return "interactive", None
    return "interactive", None


def _check_paths(routes: Routes) -> None:
    for route in (*routes.targets.values(), *routes.directories):
        if route.path is None:
            continue
        try:
            actual = _configured_path(routes.root, route.entry, route.key)
        except Issue as error:
            raise Issue(
                5, str(error), source=route.key, hint="请更正绑定后运行 rve reload。"
            ) from error
        if str(actual) != route.path:
            raise Issue(
                5, f"绑定路径已改变：{route.entry}", source=route.key, hint="请运行 rve reload。"
            )


def select_entry(
    routes: Routes,
    argv: list[str],
    cwd: Path,
    caller: str | None = None,
    *,
    active: str | None = None,
) -> Selection:
    _check_paths(routes)
    if argv[:2] == ["rve", "target"] and len(argv) >= 3:
        target = routes.targets.get(argv[2])
        if target is None:
            raise Issue(2, f"未知目标：{argv[2]}", source=f"target.{argv[2]}")
        arguments = argv[3:]
        if arguments[:1] == ["--"]:
            arguments = arguments[1:]
        flag = "--" if target.kind == "script" else "-m"
        path = Path(target.path) if target.path is not None else None
        entry_argument = "./-" if target.kind == "script" and target.entry == "-" else target.entry
        command = ["python", flag, entry_argument, *arguments]
        return Selection(target.ref, command, routes.root, target.key, target.entry, path)

    if not argv or argv[0] not in {"python", "python3"}:
        raise Issue(
            2, "入口必须是 python、python3 或 rve target", hint="请使用 rve run REF -- PROGRAM。"
        )
    kind, entry = _python_entry(argv[1:])
    path = None
    directory = _real(cwd, "cwd")
    if kind == "script":
        requested = cwd / entry
        path = _real(requested, "script")
        if Path(os.path.abspath(requested)).is_relative_to(routes.root) and not path.is_relative_to(
            routes.root
        ):
            raise Issue(2, f"脚本指向项目根目录之外：{entry}", source="script")
        directory = path.parent

    for target in routes.targets.values():
        if (kind == "script" and target.path == str(path)) or (
            kind == target.kind == "module" and target.entry == entry
        ):
            return Selection(target.ref, argv, cwd, target.key, entry, path)
    # In an activated shell a directory binding describes a script's location,
    # never the interpreter used by a REPL or a command typed after cd.
    if kind == "script" or active is None:
        for binding in routes.directories:
            if directory.is_relative_to(Path(binding.path)):
                return Selection(binding.ref, argv, cwd, binding.key, entry, path)

    ref = caller or active or routes.main
    if ref is None:
        raise Issue(2, "尚未设置 workspace.main", hint="请使用 rve run REF -- PROGRAM。")
    key = "caller" if caller else ("active" if active else "workspace.main")
    return Selection(ref, argv, cwd, key, entry, path)

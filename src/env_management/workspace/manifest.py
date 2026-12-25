"""Parse RVE workspaces and atomically edit their declarations."""

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path

import tomlkit
from packaging.requirements import Requirement
from packaging.utils import InvalidWheelFilename, parse_wheel_filename
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import InlineTable

from ..errors import Issue, unknown_environment
from ..storage.store import atomic_write
from .inheritance import expand, local_operations, package_name, parse_requirement
from .revisions import ID, NAME, TAG

_PYTHON = re.compile(r"[1-9][0-9]*\.(?:0|[1-9][0-9]*)")
_OPERATIONS = ("add", "override", "exclude")
_LIST_FIELDS = ("select", *_OPERATIONS, "imports")


@dataclass(frozen=True)
class Node:
    name: str
    extends: str | None = None
    python: str | None = None
    external: str | None = None
    select: tuple[str, ...] = ()
    add: tuple[str, ...] = ()
    override: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    imports: tuple[str, ...] = ()
    source: str = ""
    direct: dict[str, dict] = dataclass_field(default_factory=dict)

    def __post_init__(self):
        if not self.source:
            object.__setattr__(self, "source", f"rve.toml [env.{self.name}]")


@dataclass(frozen=True)
class RoutingConfig:
    main: str | None
    targets: dict[str, dict[str, str]]
    directories: dict[str, str]
    modules: dict[str, str] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class Workspace:
    root: Path
    nodes: dict[str, Node]
    main: str | None
    targets: dict[str, dict[str, str]]
    directories: dict[str, str]
    order: list[str]
    modules: dict[str, str] = dataclass_field(default_factory=dict)

    def binding_refs(self) -> Iterable[str]:
        for target in self.targets.values():
            yield target["env"]
        yield from self.directories.values()
        yield from self.modules.values()

    @property
    def routing(self) -> RoutingConfig:
        return RoutingConfig(self.main, self.targets, self.directories, self.modules)


def _read_text(path: Path, *, encoding: str = "utf-8") -> str:
    try:
        return path.read_bytes().decode(encoding)
    except (OSError, UnicodeError):
        raise Issue(2, f"无法读取 {path.name}", source=path.name) from None


def _check_name(value: str, source: str) -> None:
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        raise Issue(2, f"名称必须匹配 {NAME.pattern}", source=source)


def _table(value, source: str, allowed: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        raise Issue(2, "需要 TOML 表", source=source)
    if allowed is not None:
        unknown = next((key for key in value if key not in allowed), None)
        if unknown is not None:
            raise Issue(2, f"未知配置项 {unknown}", source=f"{source}.{unknown}")
    return value


def _string(value, source: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Issue(2, "需要非空字符串", source=source)
    return value


def _reference(value, source: str) -> str:
    ref = _string(value, source)
    name, at, fixed = ref.partition("@")
    _check_name(name, source)
    if at and not (TAG.fullmatch(fixed) or ID.fullmatch(fixed)):
        raise Issue(2, "需要有效的名称@标签或名称@修订", source=source)
    return ref


def _module_name(value: str) -> bool:
    return all(part.isidentifier() for part in value.split("."))


def _direct(node: Node) -> None:
    """Only locally pinned requirements may point at specific cached artifacts."""
    local = local_operations(node)
    for package, entry in node.direct.items():
        source = f"{node.source}.direct.{package}"
        _table(entry, source, {"filename", "sha256", "kind", "workspace"})
        try:
            filename = _string(entry.get("filename"), source)
            wheel_name, version, _, _ = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            raise Issue(2, "直接安装的 wheel 文件名无效", source=source) from None
        kind = entry.get("kind")
        req = local.get(package, (None, None))[1]
        if (
            kind not in ("wheel", "editable", "git")
            or not ID.fullmatch(_string(entry.get("sha256"), source))
            or ("workspace" in entry) != (kind == "editable")
            or (kind == "editable" and not ID.fullmatch(_string(entry["workspace"], source)))
            or package != wheel_name
            or not req
            or str(Requirement(req).specifier) != f"=={version}"
        ):
            raise Issue(2, "直接安装的 wheel 需要有效摘要及本层对应版本声明", source=source)


def _node(name: str, data) -> Node:
    source = f"rve.toml [env.{name}]"
    _check_name(name, source)
    table = _table(data, source, {"extends", "python", "external", "direct", *_LIST_FIELDS})
    fields = {}
    for field in ("extends", "python", "external"):
        if field in table:
            fields[field] = _string(table[field], f"{source}.{field}")
    for field in _LIST_FIELDS:
        values = table.get(field, [])
        field_source = f"{source}.{field}"
        if not isinstance(values, list):
            raise Issue(2, f"{field} 需要字符串数组", node=name, source=field_source)
        fields[field] = tuple(_string(value, field_source) for value in values)

    node = Node(name, direct=_table(table.get("direct", {}), f"{source}.direct"), **fields)
    if node.extends is not None:
        _reference(node.extends, f"{source}.extends")
    if node.python is not None and _PYTHON.fullmatch(node.python) is None:
        raise Issue(2, "python 需要 X.Y 主次版本", node=name, source=f"{source}.python")
    if any(not _module_name(module) for module in node.imports):
        raise Issue(2, "imports 需要合法的模块名", node=name, source=f"{source}.imports")
    if node.external is not None:
        if node.external != "conda":
            raise Issue(2, 'external 仅支持 "conda"', node=name, source=f"{source}.external")
        if set(table) != {"external"}:
            raise Issue(2, "外部根节点只声明 external", node=name, source=source)
    elif node.extends is None:
        if node.python is None:
            raise Issue(2, "受管根节点需要指定 python", node=name, source=source)
        if node.override or node.exclude:
            raise Issue(2, "根节点不能使用 override 或 exclude", node=name, source=source)

    _direct(node)
    selected = set()
    for value in node.select:
        package = package_name(value, node=name, source=f"{source}.select")
        if package in selected:
            raise Issue(2, f"select 重复选择 {package}", node=name, source=f"{source}.select")
        selected.add(package)
    return node


def _parents(nodes: dict[str, Node]) -> dict[str, str]:
    floating = {}
    for node in nodes.values():
        parent = None
        if node.extends and "@" not in node.extends:
            parent = nodes.get(node.extends)
            if parent is None:
                raise Issue(
                    2,
                    f"找不到父环境 {node.extends}",
                    node=node.name,
                    source=f"{node.source}.extends",
                )
            floating[node.name] = parent.name
        if parent and parent.external and not node.select:
            raise Issue(
                2,
                "从外部 Conda 根派生时需要非空 select",
                node=node.name,
                source=f"{node.source}.select",
            )
        if node.select and (parent is None or not parent.external):
            raise Issue(
                2,
                "只有外部 Conda 根的直接子环境可以使用 select",
                node=node.name,
                source=f"{node.source}.select",
            )
    return floating


def _order(nodes: dict[str, Node], parents: dict[str, str]) -> list[str]:
    order = []
    ordered = set()
    for name in nodes:
        chain = []
        path = {}
        current = name
        while current is not None and current not in ordered:
            if current in path:
                cycle = chain[path[current] :] + [current]
                raise Issue(
                    2,
                    "父环境存在循环：" + " -> ".join(cycle),
                    node=current,
                    source=f"{nodes[current].source}.extends",
                )
            path[current] = len(chain)
            chain.append(current)
            current = parents.get(current)
        order.extend(reversed(chain))
        ordered.update(chain)
    return order


def _routing(data: dict, nodes: dict[str, Node]) -> RoutingConfig:
    def route_ref(value, source: str) -> str:
        ref = _reference(value, source)
        name, at, _ = ref.partition("@")
        node = nodes.get(name)
        if node is None and not at:
            raise Issue(2, f"绑定指向未知环境 {name}", source=source)
        if node is not None and node.external and at:
            raise Issue(2, "外部环境绑定仅支持名称", node=name, source=source)
        return ref

    main = None
    if "workspace" in data:
        source = "rve.toml [workspace]"
        workspace = _table(data["workspace"], source, {"main"})
        main = _string(workspace.get("main"), f"{source}.main")
        _check_name(main, f"{source}.main")
        if main not in nodes:
            raise Issue(2, f"主环境 {main} 未声明", node=main, source=f"{source}.main")

    targets = {}
    for name, value in _table(data.get("target", {}), "rve.toml [target]").items():
        source = f"rve.toml [target.{name}]"
        _check_name(name, source)
        table = _table(value, source, {"script", "module", "env"})
        entry_fields = table.keys() & {"script", "module"}
        if len(entry_fields) != 1:
            raise Issue(2, "目标需要 script 或 module 其中一项", source=source)
        field = next(iter(entry_fields))
        entry = _string(table[field], f"{source}.{field}")
        if field == "module" and not _module_name(entry):
            raise Issue(2, "目标需要合法的模块名", source=f"{source}.module")
        targets[name] = {field: entry, "env": route_ref(table.get("env"), f"{source}.env")}

    bindings = _table(data.get("bindings", {}), "rve.toml [bindings]", {"directories", "modules"})
    directories = {}
    source = "rve.toml [bindings.directories]"
    for path, env in _table(bindings.get("directories", {}), source).items():
        _string(path, source)
        directories[path] = route_ref(env, f"{source}.{path}")
    modules = {}
    source = "rve.toml [bindings.modules]"
    for module, env in _table(bindings.get("modules", {}), source).items():
        key = f"{source}.{module}"
        if not _module_name(module):
            raise Issue(2, "绑定需要合法的模块名", source=key)
        modules[module] = route_ref(env, key)
    if (targets or directories or modules) and main is None:
        raise Issue(2, "目标或绑定需要 workspace.main", source="rve.toml [workspace]")
    return RoutingConfig(main, targets, directories, modules)


def _parse(root: Path, content: str) -> Workspace:
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError as error:
        raise Issue(2, f"TOML 无效：{error}", source="rve.toml") from None
    _table(data, "rve.toml", {"schema", "workspace", "env", "target", "bindings"})
    if type(data.get("schema")) is not int or data["schema"] != 1:
        raise Issue(2, "rve.toml 需要 schema = 1", source="rve.toml schema")
    table = _table(data.get("env", {}), "rve.toml [env]")
    nodes = {name: _node(name, value) for name, value in table.items()}
    order = _order(nodes, _parents(nodes))
    routes = _routing(data, nodes)
    return Workspace(
        root, nodes, routes.main, routes.targets, routes.directories, order, routes.modules
    )


def load(root: Path) -> Workspace:
    root = root.resolve()
    return _parse(root, _read_text(root / "rve.toml"))


def init(
    root: Path, main: str | None = None, python: str | None = None, *, provision: bool = False
) -> Workspace:
    root = root.resolve()
    path = root / "rve.toml"
    if path.exists() or path.is_symlink():
        raise Issue(2, "rve.toml 已存在", source="rve.toml")
    if (main is None) != (python is None):
        raise Issue(2, "请同时指定主环境和 Python 版本，或初始化空工作区")
    content = "schema = 1\n"
    if main is not None:
        _check_name(main, "rve.toml [workspace].main")
        content = tomlkit.dumps(
            {
                "schema": 1,
                "workspace": {"main": main},
                "env": {main: {"python": python}},
            }
        )
    workspace = _parse(root, content)
    if provision and python:
        from ..backends import targets

        targets.resolve(root, python, download=True)
    ignore = root / ".gitignore"
    original = _read_text(ignore) if ignore.exists() or ignore.is_symlink() else ""
    if not {".rve/", "/.rve/"}.intersection(original.splitlines()):
        separator = "\n" if original and not original.endswith("\n") else ""
        atomic_write(ignore, original + separator + "/.rve/\n")
    atomic_write(path, content)
    return workspace


def _validate_edit(workspace: Workspace, name: str) -> None:
    """Check the node's floating ancestry without requiring installation state."""
    chain = []
    node = workspace.nodes[name]
    while True:
        if node.external or (node.extends and "@" in node.extends):
            return
        chain.append(node)
        if node.extends is None:
            break
        node = workspace.nodes[node.extends]
    effective = None
    for node in reversed(chain):
        effective = expand(node, effective)


def _check_remove(workspace: Workspace, node: Node) -> None:
    name = node.name
    if name == workspace.main or node.external:
        raise Issue(2, "无法移除主环境或外部根", node=name, source=node.source)
    if any(other.extends == name for other in workspace.nodes.values()):
        raise Issue(2, "无法移除仍有浮动子环境的节点", node=name, source=node.source)
    if any(ref.partition("@")[0] == name for ref in workspace.binding_refs()):
        raise Issue(2, "无法移除仍有绑定的环境", node=name, source=node.source)


def rename(root: Path, old: str, new: str) -> dict:
    """Rename a declaration and floating references, keeping immutable revision names."""
    _check_name(old, "rename")
    _check_name(new, "rename")
    path = root / "rve.toml"
    original = _read_text(path)
    ws = _parse(root, original)
    if old not in ws.nodes:
        raise unknown_environment(old, ws.nodes)
    if ws.nodes[old].external:
        raise Issue(2, "只能重命名受管环境", node=old)
    if new in ws.nodes:
        raise Issue(2, f"环境 {new} 已存在", hint="请使用未被占用的名称")

    pinned = set()

    def update(table, key):
        ref = table.get(key)
        if ref == old:
            table[key] = new
        elif ref and ref.startswith(old + "@"):
            pinned.add(str(ref))

    try:
        document = tomlkit.parse(original)
        update(document.get("workspace", {}), "main")
        nodes = document["env"]
        for node in nodes.values():
            update(node, "extends")
        for target in document.get("target", {}).values():
            update(target, "env")
        for bindings in document.get("bindings", {}).values():
            for key in list(bindings):
                update(bindings, key)
        expected = document.unwrap()
        expected["env"][new] = expected["env"].pop(old)
        definition = nodes.pop(old)
        if isinstance(nodes, InlineTable) or isinstance(definition, InlineTable):
            nodes[new] = definition
            content = tomlkit.dumps(document)
        else:
            # Keep dotted keys in their original scope, ahead of the new table header.
            content = tomlkit.dumps(document)
            content += "\n" if content.endswith("\n") else "\n\n"
            content += tomlkit.dumps({"env": {new: definition}})
        updated = _parse(root, content)
    except TOMLKitError:
        raise Issue(2, "无法编辑 rve.toml 的格式", source="rve.toml") from None
    # Rendering dotted / inline tables must never silently discard unrelated entries.
    if tomllib.loads(content) != expected:
        raise Issue(2, "无法完整保留配置，请检查 rve.toml 的表结构")
    _validate_edit(updated, new)
    if _read_text(path) != original:
        raise Issue(5, "rve.toml 已被修改，请重试", source="rve.toml")
    atomic_write(path, content)
    return {"old": old, "new": new, "pinned": sorted(pinned)}


def _unset(definition, node: Node, values: tuple[str, ...]) -> None:
    local = local_operations(node)
    for value in values:
        name = package_name(value, node=node.name, source=node.source)
        record = local.pop(name, None)
        if record is None:
            raise Issue(2, f"本层未声明 {name}", node=node.name, source=node.source)
        operation, _ = record
        if name in node.direct:
            del definition["direct"][name]
            if not definition["direct"]:
                del definition["direct"]
        entries = definition[operation]
        for index, entry in enumerate(entries):
            key = package_name(entry) if operation == "exclude" else parse_requirement(entry)[0]
            if key == name:
                del entries[index]
                break


def edit(
    root: Path,
    action: str,
    name: str,
    *,
    values: Iterable[str] = (),
    extends: str | None = None,
    python: str | None = None,
    select: Iterable[str] = (),
    main: bool = False,
    provision: bool = False,
) -> Workspace:
    root = root.resolve()
    path = root / "rve.toml"
    source = f"rve.toml [env.{name}]"
    _check_name(name, source)
    previous = _read_text(path)
    workspace = _parse(root, previous)
    try:
        document = tomlkit.parse(previous)
    except TOMLKitError:
        raise Issue(2, "无法编辑 rve.toml 的格式", source="rve.toml") from None
    node = workspace.nodes.get(name)
    values = tuple(values)
    selection = tuple(select)
    new_table = ""

    if action in {"create", "attach"}:
        if node is not None and (action == "create" or node.external != "conda"):
            raise Issue(2, f"环境 {name} 已存在", node=name, source=source)
        if node is None:
            definition = {}
            if action == "attach":
                definition["external"] = "conda"
            else:
                if extends is not None:
                    definition["extends"] = extends
                if python is not None:
                    definition["python"] = python
                if selection:
                    definition["select"] = list(selection)
            environments = document.get("env")
            if isinstance(environments, InlineTable):
                environments[name] = definition
            else:
                # Append after all existing dotted keys, which must stay in their original scope.
                new_table = tomlkit.dumps({"env": {name: definition}})
        if main:
            document.setdefault("workspace", {})
            document["workspace"]["main"] = name
    elif node is None:
        raise unknown_environment(name, workspace.nodes)
    elif action == "remove":
        _check_remove(workspace, node)
        del document["env"][name]
    elif action in (*_OPERATIONS, "unset"):
        if node.external:
            raise Issue(2, "外部根不接受依赖编辑", node=name, source=source)
        if not values:
            raise Issue(2, f"{action} 需要至少一个包", node=name, source=source)
        definition = document["env"][name]
        if action == "unset":
            _unset(definition, node, values)
        else:
            definition.setdefault(action, [])
            definition[action].extend(values)
    else:
        raise Issue(2, f"未知编辑操作 {action}", node=name, source=source)

    content = tomlkit.dumps(document)
    if new_table:
        separator = "\n" if content.endswith("\n") else "\n\n"
        content += separator + new_table
    updated = _parse(root, content)
    if action != "remove":
        _validate_edit(updated, name)
    if provision and action == "create" and python:
        from ..backends import targets

        targets.resolve(root, python, download=True)
    if content != previous:
        if _read_text(path) != previous:
            raise Issue(5, "rve.toml 已被修改，请重试", source="rve.toml")
        atomic_write(path, content)
    return updated


def read_requirements(path: Path) -> list[str]:
    """Read supported requirements as one batch, retaining line locations in errors."""
    values = []
    seen = set()
    for number, line in enumerate(_read_text(path, encoding="utf-8-sig").splitlines(), 1):
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        source = f"{path.name}:{number}"
        name, _ = parse_requirement(value, source=source)
        if name in seen:
            raise Issue(2, f"重复声明包 {name}", source=source)
        seen.add(name)
        values.append(value)
    return values

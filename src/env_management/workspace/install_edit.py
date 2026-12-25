"""Render pip installs and removals as edits to managed environment declarations."""

import tomlkit
from packaging.requirements import Requirement
from tomlkit.exceptions import TOMLKitError

from ..errors import Issue
from . import inheritance, manifest, queries, revisions


def _parent(ws: manifest.Workspace, node: manifest.Node) -> inheritance.Effective | None:
    ref = node.extends
    if not ref:
        return None
    if "@" in ref:
        return inheritance.Effective(**revisions.read(ws.root, ref)["effective"])
    if ws.nodes[ref].external:
        return queries.external_parent(ws.root, ref, node.select)
    return queries.effective(ws, ref)


def _merge(requested: str, current: str | None, upgrade: bool) -> str:
    """Keep extras and retain constraints unless explicitly replaced or upgraded."""
    if not current:
        return requested
    target = Requirement(requested)
    previous = Requirement(current)
    target.extras.update(previous.extras)
    if not target.specifier and not upgrade:
        target.specifier = previous.specifier
    return str(target)


def _editable_node(ws: manifest.Workspace, name: str) -> manifest.Node:
    node = queries.require_node(ws, name)
    if node.external:
        raise Issue(2, "外部根不接受依赖编辑", node=name, source=node.source)
    return node


def _document(content: str):
    try:
        return tomlkit.parse(content)
    except TOMLKitError:
        raise Issue(2, "无法编辑 rve.toml 的格式", source="rve.toml") from None


def render(
    ws: manifest.Workspace,
    original: str,
    name: str,
    requirements: list[str],
    *,
    upgrade: bool = False,
    direct: dict[str, dict] | None = None,
) -> str:
    node = _editable_node(ws, name)
    if not requirements:
        raise Issue(2, "pip install 需要至少一个包", node=name)
    requested = {}
    for value in requirements:
        key, req = inheritance.parse_requirement(value, node=name, source="pip install")
        if key in requested:
            raise Issue(2, f"重复声明包 {key}", node=name, source="pip install")
        requested[key] = req

    parent = _parent(ws, node)
    local = inheritance.local_operations(node)
    document = _document(original)
    definition = document["env"][name]
    for key, req in requested.items():
        inherited = parent.requirements.get(key) if parent else None
        operation, previous = local.get(key, (None, None))
        target = _merge(req, previous or inherited, upgrade)
        wheel = (direct or {}).get(key)
        if (
            wheel is None
            and key in node.direct
            and not upgrade
            and str(Requirement(target).specifier) == str(Requirement(previous).specifier)
        ):
            wheel = node.direct[key]
        desired = "override" if inherited else "add"
        if target == inherited and wheel is None:
            desired = None
        if operation and operation != desired:
            manifest._unset(definition, node, (key,))
        if not desired:
            continue
        if operation != desired:
            definition.setdefault(desired, []).append(target)
        elif target != previous:
            entries = definition[desired]
            for index, entry in enumerate(entries):
                if inheritance.parse_requirement(entry)[0] == key:
                    entries[index] = target
                    break
        if wheel is not None and wheel != node.direct.get(key):
            definition.setdefault("direct", {})[key] = wheel
        elif wheel is None and key in node.direct:
            del definition["direct"][key]
            if not definition["direct"]:
                del definition["direct"]

    content = tomlkit.dumps(document)
    updated = manifest._parse(ws.root, content)
    inheritance.expand(updated.nodes[name], parent)
    return content


def uninstall(ws: manifest.Workspace, original: str, name: str, packages: list[str]) -> str:
    """Remove direct requirements, excluding any that would otherwise be inherited."""
    node = _editable_node(ws, name)
    if not packages:
        raise Issue(2, "pip uninstall 需要至少一个包", node=name)
    requested = dict.fromkeys(
        inheritance.package_name(value, node=name, source="pip uninstall") for value in packages
    )
    parent = _parent(ws, node)
    current = inheritance.expand(node, parent)
    local = inheritance.local_operations(node)
    document = _document(original)
    definition = document["env"][name]
    for key in requested:
        if key not in current.requirements:
            continue
        if key in local:
            manifest._unset(definition, node, (key,))
        if parent and key in parent.requirements:
            definition.setdefault("exclude", []).append(key)

    content = tomlkit.dumps(document)
    updated = manifest._parse(ws.root, content)
    inheritance.expand(updated.nodes[name], parent)
    return content


def reconcile_children(ws, content, name, before):
    """Propagate added or removed requirements until a floating child redeclares them."""
    updated = manifest._parse(ws.root, content)
    after = queries.effective(updated, name).requirements
    changed = after.keys() ^ before.requirements.keys()
    if not changed:
        return updated, content
    changes = {name: {key: after.get(key) for key in changed}}
    document = _document(content)
    for child in updated.order:
        node = updated.nodes[child]
        incoming = changes.get(node.extends)
        if not incoming:
            continue
        local = inheritance.local_operations(node)
        definition = document["env"][child]
        for key, (operation, req) in local.items():
            if key not in incoming:
                continue
            inherited = incoming[key]
            if inherited is None and operation == "add":
                continue
            if inherited is not None and operation != "add":
                continue
            manifest._unset(definition, node, (key,))
            if req is not None and (req != inherited or key in node.direct):
                desired = "override" if inherited else "add"
                definition.setdefault(desired, []).append(req)
                if key in node.direct:
                    definition.setdefault("direct", {})[key] = node.direct[key]
        changes[child] = {key: req for key, req in incoming.items() if key not in local}
    content = tomlkit.dumps(document)
    return manifest._parse(ws.root, content), content

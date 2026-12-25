"""Preview a workspace update without installing or changing active versions."""

import hashlib
import re
from dataclasses import asdict, replace

from packaging.version import Version

from ..backends import targets, uv
from ..errors import Issue
from ..storage import store
from ..workspace import inheritance, queries, revisions
from . import probe


def fingerprint(root):
    files = [
        "rve.toml",
        ".rve/local.toml",
        ".rve/state.json",
        "rve-locks/tags.json",
        "rve-locks/workspace.json",
    ]
    inputs = {}
    for filename in files:
        path = store.safe(root, root / filename)
        inputs[filename] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    return store.digest(inputs)


def identify(root, version, *, download=False):
    return targets.resolve(root, version, download=download)


def _scope(ws, name, tree):
    if name is None:
        return {n: False for n in ws.order if not ws.nodes[n].external}
    if queries.require_node(ws, name).external:
        raise Issue(2, "外部根不参与发布，请对受管子节点生成计划")
    scope = {name: False}
    if tree:
        for n in ws.order:
            parent = ws.nodes[n].extends
            if parent and scope.get(parent) is False:
                scope[n] = False
        for n in ws.order:
            parent = ws.nodes[n].extends or ""
            if "@" in parent and parent.partition("@")[0] in scope and n not in scope:
                scope[n] = True
    return scope


def _upstream(ws, name, state, external):
    """Outside the batch only a fully published floating chain may be read."""
    first = revisions.resolve(ws.root, name, state)
    cursor = name
    while cursor:
        node = ws.nodes[cursor]
        rec = revisions.read(ws.root, cursor, state)
        if rec["declaration"] != revisions.declaration(node):
            raise Issue(3, f"请先处理上游环境 {cursor} 的变更")
        parent = node.extends
        if not parent or "@" in parent:
            break
        if ws.nodes[parent].external:
            from ..backends.conda import inspect

            actual = inspect(ws.root, parent)["current"]
            external[parent] = actual
            if rec["parent"].get("external") != actual:
                raise Issue(3, f"外部父环境 {parent} 已变化，请先刷新并更新 {cursor}")
            break
        if rec["parent"].get("revision") != state["active"].get(parent):
            raise Issue(3, f"请先更新父环境 {cursor}")
        cursor = parent
    return first


def _parent(ws, node, state, items, external):
    ref = node.extends
    if not ref:
        return None, None, {}
    name = ref.partition("@")[0]
    if "@" in ref:
        rid = revisions.resolve(ws.root, ref, state)
    elif name in items:
        parent = items[name]
        return (
            {"name": name, "candidate": True},
            inheritance.Effective(**parent["effective"]),
            parent["lock"],
        )
    elif ws.nodes[name].external:
        spec = queries.external_parent(ws.root, name, node.select)
        return {"name": name, "external": external[name]}, spec, {}
    else:
        rid = _upstream(ws, name, state, external)
    record = revisions.load(ws.root, name, rid)
    return (
        {"name": name, "revision": rid},
        inheritance.Effective(**record["effective"]),
        record["wheels"],
    )


def _versions(lock):
    return {pkg: wheel["version"] for pkg, wheel in lock.items()}


def _resolution_hint(message, name, spec):
    reason = message.partition(":")[0]
    if reason in {"UNSAT", "EXCLUDED_REQUIRED"}:
        # Offer a concrete declaration to inspect. Prefer an inherited constraint.
        tokens = set(re.findall(r"[a-z0-9][a-z0-9_-]*", message.lower()))
        matches = [pkg for pkg in spec.origins if pkg in tokens] if spec else []
        inherited = [pkg for pkg in matches if spec.origins[pkg][-1]["node"] != name]
        if inherited or matches:
            command = f"rve why {name} {(inherited or matches)[0]}"
        else:
            command = f"rve show {name}"
        return f"依赖约束冲突。用 {command} 查看声明来源，再调整冲突包的版本或排除规则。"
    if reason in {"MISSING_WHEEL", "SOLVE_ERROR"}:
        return "检查包名和版本，并确认当前源提供与目标 Python 和平台兼容的 wheel。"
    if reason == "SOURCE_UNAVAILABLE":
        return "请检查索引地址、网络和访问权限。"
    return ""


def _strict_external(spec):
    requirements = dict(spec.requirements)
    for pkg, req in requirements.items():
        if spec.origins[pkg][-1]["op"] == "select":
            # PEP 440 ==1.0 also matches 1.0+local. Only project the recorded build.
            requirements[pkg] = req.replace("==", "===", 1)
    return replace(spec, requirements=requirements)


def _candidate(ws, node, parent, spec, previous, inherited, target, source, backend, upgrade):
    revisions.validate_editables(source.root, spec.origins)
    before = previous["wheels"] if previous else {}
    old = previous["effective"] if previous else {}
    # Removing an override should release its lock preference as well. The parent
    # may have only a bare package name in TOML, with the version in its lock.
    restored = {
        pkg
        for pkg in spec.requirements.keys() & inherited.keys()
        if spec.origins[pkg][-1]["node"] != node.name
        and old.get("origins", {}).get(pkg)
        and old["origins"][pkg][-1]["node"] == node.name
    }
    same = (
        not restored
        and old.get("requirements") == spec.requirements
        and inheritance.direct_artifacts(old.get("origins", {})) == spec.direct
        and set(old.get("excluded", ())) == set(spec.excluded)
        and previous["target"] == target.identity
        and previous["source"] == source.id
        and previous["uv"] == backend
    )
    updating = bool(upgrade and upgrade.intersection(spec.requirements.keys() | before.keys()))
    if same and not updating:
        lock = before
    else:
        preferences = {**_versions(inherited), **_versions(before)}
        for package in restored:
            preferences[package] = inherited[package]["version"]
        if updating:
            for package in upgrade:
                preferences.pop(package, None)
        lock = uv.resolve(_strict_external(spec), target, source, preferences)
        # Retain the previously selected artifact if it is still permitted.
        for pkg, wheel in before.items():
            if (
                previous["target"] == target.identity
                and pkg in lock
                and wheel["version"] == lock[pkg]["version"]
                and wheel["sha256"] in lock[pkg].get("hashes", ())
            ):
                lock[pkg] = wheel
    item = {
        "name": node.name,
        "parent": parent,
        "effective": asdict(spec),
        "target": target.identity,
        "source": source.id,
        "uv": backend,
        "imports": list(node.imports),
        "lock": lock,
        "executable": store.digest(str(target.path)),
        "declaration": revisions.declaration(node),
    }
    return item, updating, not same or updating


def _baseline(ws, state, name, team, team_digest, parent, status):
    rid = state["active"].get(name)
    if team is not None:
        pending = state["pending"].get(name)
        if (
            pending
            and pending["revision"] == rid
            and pending["declaration"] == revisions.declaration(ws.nodes[name])
        ):
            expected_parent = parent
            if parent and parent.get("candidate"):
                p = parent["name"]
                if status[p] == "REUSE":
                    expected_parent = {"name": p, "revision": state["active"][p]}
            if pending["parent"] != expected_parent:
                raise Issue(5, f"{name} 的父修订已改变，请先用 rve plan {name} 重新核对")
            if pending["team"] != team_digest:
                raise Issue(5, f"{name} 的团队锁已改变，请重新生成计划")
        else:
            rid = team.get("active", {}).get(name, rid)
    return revisions.load(ws.root, name, rid) if rid else None


def prepare(
    ws,
    name=None,
    *,
    tree=False,
    upgrade=None,
    source=None,
    download=False,
    follow_inheritance=False,
):
    root = ws.root
    start = fingerprint(root)
    state = store.state(root)
    scope = _scope(ws, name, tree)
    if isinstance(upgrade, str):
        upgrade = {inheritance.package_name(upgrade)}
    team = None
    if name is None:
        from . import project_lock

        team = (
            project_lock.load_locked(root) if (root / "rve-locks/workspace.json").exists() else {}
        )
    team_digest = store.digest(team)
    if scope and source is None:
        source = targets.source(root)
    backend = uv.version() if scope else None
    items, status, changes, resolved, errors = {}, {}, {}, [], []
    interpreters, external, selections = {}, {}, {}
    found = False
    for n, node in ws.nodes.items():
        if node.external and (name is None or any(ws.nodes[k].extends == n for k in scope)):
            from ..backends import conda

            inv = conda.inspect(root, n)
            if inv["fingerprint"] != inv["current"]:
                raise Issue(5, f"外部环境 {n} 已改变，请先运行 rve refresh {n}")
            external[n] = inv["current"]
    for n, pinned in scope.items():
        node = ws.nodes[n]
        if pinned:
            status[n] = "PINNED"
            continue
        if status.get(node.extends, "").startswith("BLOCKED"):
            status[n] = "BLOCKED_PARENT"
            continue
        spec = None
        try:
            if node.extends in external:
                selections[n] = asdict(conda.preview(root, node.extends, node.select))
            parent, base, inherited = _parent(ws, node, state, items, external)
            spec = inheritance.expand(node, base)
            if spec.python not in interpreters:
                interpreters[spec.python] = identify(root, spec.python, download=download)
            target = interpreters[spec.python]
            previous = _baseline(ws, state, n, team, team_digest, parent, status)
            requested = upgrade
            if follow_inheritance and upgrade and n != name:
                # A child's own override is independent of a pip upgrade in its parent.
                selected = items[name]["effective"]["origins"]
                requested = {pkg for pkg in upgrade if spec.origins.get(pkg) == selected.get(pkg)}
            item, updating, solved = _candidate(
                ws, node, parent, spec, previous, inherited, target, source, backend, requested
            )
            if n in selections:
                selected = base.requirements
                # A projection is only meaningful if the original versions can be obtained.
                check = item["lock"]
                if any(spec.requirements.get(pkg) != req for pkg, req in selected.items()):
                    check = uv.resolve(_strict_external(base), target, source, {}, direct_only=True)
                for pkg, req in selected.items():
                    if pkg not in check or Version(check[pkg]["version"]) != Version(
                        req.split("==")[1]
                    ):
                        raise Issue(3, f"所选依赖 {req} 无兼容安装包")
            found |= updating
            if solved:
                resolved.append(n)
            old_id = state["active"].get(n)
            old = revisions.load(root, n, old_id) if old_id else None
            before = old["wheels"] if old else {}
            changes[n] = queries.differences(_versions(before), _versions(item["lock"]))
            reusable = (
                old
                and old["target"] == target.identity
                and before == item["lock"]
                and old_id in state["prefixes"]
                and store.prefix(root, state, old_id).is_dir()
            )
            if reusable:
                prefix = store.prefix(root, state, old_id)
                try:
                    reusable = (
                        prefix / "bin/python"
                    ).resolve() == target.path.resolve() and probe.check_prefix(prefix, old) == old[
                        "edges"
                    ]
                except Issue:
                    reusable = False
            if reusable:
                expected = parent
                if parent and parent.get("candidate"):
                    p = parent["name"]
                    if status[p] == "REUSE":
                        expected = {"name": p, "revision": state["active"][p]}
                unchanged = (
                    old["parent"] == expected
                    and old["declaration"] == item["declaration"]
                    and old["uv"] == backend
                    and old["source"] == source.id
                )
                status[n] = "REUSE" if unchanged else "RELINK"
            else:
                status[n] = "BUILD"
            items[n] = item
        except Issue as error:
            status[n] = "BLOCKED"
            hint = error.hint or _resolution_hint(error.message, n, spec)
            errors.append({**vars(error), "node": n, "hint": hint})
    if upgrade and not found and not errors:
        errors.append(vars(Issue(3, f"UNKNOWN_PACKAGE: {', '.join(sorted(upgrade))}")))
    if start != fingerprint(root):
        raise Issue(5, "计划期间工作区发生变动，请重试")
    team_changes = {}
    if team is not None:
        for n in set(team.get("active", {})) | set(items):
            current = state["active"].get(n)
            tracked = team.get("active", {}).get(n)
            if n not in items or current != tracked or status[n] != "REUSE":
                team_changes[n] = [tracked, current if status.get(n) == "REUSE" else status.get(n)]
    summary = {
        "team_changes": team_changes,
        "status": status,
        "applicable": not errors,
        "issues": errors,
        "resolved": resolved,
        "changes": changes,
        "visited": list(scope),
        "selections": selections,
    }
    return dict(
        **summary,
        order=list(items),
        items=items,
        precondition=start,
        external=external,
        whole=name is None,
    )


def plan(ws, name=None, *, tree=False, upgrade=None, download=False):
    root = ws.root
    payload = prepare(ws, name, tree=tree, upgrade=upgrade, download=download)
    internal = {"order", "items", "precondition", "external", "whole"}
    summary = {k: v for k, v in payload.items() if k not in internal}
    plan_id = store.digest(payload)
    store.write_json(store.safe(root, root / ".rve/plans" / f"{plan_id}.json"), payload)
    return {"id": plan_id, **summary}

"""Read the terminal selection, local installs and declared dependency changes."""

import os
from pathlib import Path

from ..backends import conda
from ..errors import Issue
from ..execution import session
from ..resolution import project_lock
from ..storage import store
from ..workspace import manifest, queries, revisions
from ..workspace.inheritance import local_operations

_GROUPS = {"inherited": "继承", "added": "新增", "overridden": "覆盖", "excluded": "排除"}


def _dependencies(node, spec):
    groups = {key: {} for key in _GROUPS}
    local = local_operations(node)
    groups["inherited"] = {
        key: req for key, req in sorted(spec.requirements.items()) if key not in local
    }
    for pkg in sorted(local):
        last = spec.origins[pkg][-1]
        if last["op"] == "add":
            groups["added"][pkg] = last["requirement"]
        elif last["op"] == "override":
            groups["overridden"][pkg] = [last["previous"], last["requirement"]]
        elif last["op"] == "exclude":
            groups["excluded"][pkg] = last["previous"]
    return groups


def _local(root, node, state, rows):
    """Check local records and the executable without starting any project interpreter."""
    name = node.name
    rid = state["active"].get(name)
    row = {
        "revision": rid,
        "python": node.python,
        "ready": False,
        "pending": name in state["pending"],
    }
    try:
        if node.external:
            info = conda.inspect(root, name)
            row.update(revision=info["fingerprint"], python=info["python"])
            if info["fingerprint"] != info["current"]:
                raise Issue(5, f"外部环境已变化，请运行 rve refresh {name}")
            prefix = Path(info["prefix"])
        elif rid:
            record = revisions.load(root, name, rid)
            row["python"] = record["target"].get("version") or record["effective"]["python"]
            row["changed"] = record["declaration"] != revisions.declaration(node)
            if node.extends:
                parent, fixed, _ = node.extends.partition("@")
                if fixed:
                    expected = {"name": parent, "revision": revisions.resolve(root, node.extends)}
                else:
                    parent_row = rows[parent]
                    kind = "external" if "external" in (record["parent"] or {}) else "revision"
                    expected = {"name": parent, kind: parent_row["revision"]}
                    row["changed"] |= bool(parent_row.get("changed"))
                row["changed"] |= record["parent"] != expected
            prefix = store.prefix(root, state, rid)
            if prefix.parent.name != name:
                raise Issue(5, "安装目录与环境名不符")
            store.safe(root, prefix / "bin")
        else:
            return row
        row["prefix"] = str(prefix)
        python = prefix / "bin/python"
        if not python.is_file() or not os.access(python, os.X_OK):
            raise Issue(4, f"本机 Python 不可执行：{python}")
        row["ready"] = True
    except Issue as error:
        row["issue"] = str(error)
    return row


def _stale_bindings(ws, state, rows, generation):
    """A parent can keep its own version while a routed child has changed."""
    refs = set(ws.nodes) | set(ws.binding_refs())
    stale = refs.symmetric_difference(generation.bindings.keys() | generation.unavailable.keys())
    for ref in refs - stale:
        if ref in rows:
            current = rows[ref]
        else:
            try:
                rid = revisions.resolve(ws.root, ref, state)
                current = {"revision": rid, "prefix": str(store.prefix(ws.root, state, rid))}
            except Issue:
                current = {}
        bound = generation.bindings.get(ref)
        if bound is None:
            if current.get("ready", "prefix" in current):
                stale.add(ref)
        elif any(current.get(key) != bound[key] for key in ("revision", "prefix")):
            stale.add(ref)
    return sorted(stale)


def status(root, name=None):
    ws = manifest.load(root)
    root = ws.root
    state = store.state(root)
    if name is not None:
        queries.require_node(ws, name)
    rows = {}
    declared_python = {}
    for key in ws.order:
        node = ws.nodes[key]
        row = rows[key] = _local(root, node, state, rows)
        declared_python[key] = node.python or declared_python.get(node.extends)
        if not row["python"]:
            row["python"] = declared_python[key]

    data = {
        "project": str(root),
        "main": ws.main,
        "active": None,
        "shell_revision": None,
        "reload_required": False,
        "stale_bindings": [],
        "team_lock": "missing",
        "tree": queries.tree(ws, state),
        "environments": rows,
        "dependencies": None,
        "counts": None,
    }
    if store.safe(root, root / "rve-locks/workspace.json").exists():
        try:
            lock = project_lock.verify(ws)
            data["team_lock"] = "current"
            for key, rid in lock["active"].items():
                rows[key]["team"] = rid
        except Issue as error:
            data.update(team_lock="stale", lock_issue=str(error))

    if os.environ.get("RVE_SESSION_ID"):
        try:
            session_root, directory = session._session_directory()
            if session_root != root:
                raise Issue(2, "当前终端属于另一个项目")
            generation = session._read_generation(root, directory)
            active = session.active_name(generation)
            bound = generation.bindings[active]
            data.update(active=active, shell_revision=bound["revision"])
            data["stale_bindings"] = _stale_bindings(ws, state, rows, generation)
            data["reload_required"] = bool(data["stale_bindings"]) or (
                session._routes(ws, ws.main or generation.routes.main) != generation.routes
            )
        except Issue as error:
            data["session_issue"] = str(error)

    target = name or (data["active"] if data["active"] in rows else ws.main)
    data["target"] = target
    if target and not ws.nodes[target].external:
        try:
            spec = queries.effective(ws, target)
            data["python"] = spec.python
            if not rows[target]["python"]:
                rows[target]["python"] = spec.python
            deps = _dependencies(ws.nodes[target], spec)
            data.update(dependencies=deps, counts={key: len(group) for key, group in deps.items()})
        except Issue as error:
            data["dependency_issue"] = str(error)
    return data


def display(data):
    active = data["active"] or "未激活"
    if data["shell_revision"]:
        active += "@" + data["shell_revision"][:10]
    target = data["target"]
    lock = {"missing": "未生成", "current": "与声明一致", "stale": "已过期或无效"}
    lines = [
        f"项目  {data['project']}",
        f"终端  {active}    主环境  {data['main'] or '未设置'}    查看  {target or '未指定'}",
        f"团队锁  {lock[data['team_lock']]}",
    ]
    for key in ("session_issue", "lock_issue", "dependency_issue"):
        if key in data:
            lines.append(data[key])
    if data["reload_required"]:
        changed = "、".join(data["stale_bindings"]) or "运行绑定"
        lines.append(f"终端仍使用旧配置（{changed}），请运行 rve reload 或重新激活。")
    if not data["tree"]:
        return "\n".join([*lines, "尚无环境，请用 rve create 创建"])
    lines.extend(
        ["", "环境树", *data["tree"], "", "本机安装（快速检查，完整核验用 rve check 环境名）"]
    )
    for name, row in data["environments"].items():
        flags = ["就绪" if row["ready"] else "未就绪"]
        if row.get("changed"):
            flags.append("声明或父版本已改")
        if row["pending"]:
            flags.append("本地待汇总")
        if row.get("team") and row["team"] != row["revision"]:
            flags.append("与团队锁不同")
        if row.get("issue"):
            flags.append(row["issue"])
        lines.append(f"  {name}  Python {row['python'] or '-'}  " + " · ".join(flags))
    if data["team_lock"] != "current" or any(
        not row["ready"] or row.get("changed") or row["pending"]
        for row in data["environments"].values()
    ):
        lines.append("检查 rve plan 后可运行 rve sync")
    if data["dependencies"] is not None:
        lines.extend(["", f"{target} 的直接依赖（声明 · Python {data['python']}）"])
        for key, label in _GROUPS.items():
            values = data["dependencies"][key].values()
            items = [" → ".join(v) if key == "overridden" else v for v in values]
            lines.append((f"  {label} {len(items)}  " + "、".join(items)).rstrip())
    elif not target:
        lines.append("用 rve status 环境名 查看直接依赖")
    return "\n".join(lines)

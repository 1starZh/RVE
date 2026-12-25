"""Read-only views of declarations and the local selection."""

from collections import deque
from dataclasses import asdict

from ..errors import Issue, unknown_environment
from ..storage import store
from . import inheritance, revisions


def require_node(ws, name):
    if name not in ws.nodes:
        raise unknown_environment(name, ws.nodes)
    return ws.nodes[name]


def external_parent(root, parent, selected):
    from ..backends import conda

    version, requirements = conda.projection(root, parent, selected)
    origins = {
        name: [
            {
                "node": parent,
                "op": "select",
                "requirement": req,
                "source": "conda",
                "previous": None,
            }
        ]
        for name, req in requirements.items()
    }
    return inheritance.Effective(version, requirements, (), origins)


def effective(ws, name):
    chain = []
    spec = None
    node = require_node(ws, name)
    while True:
        if node.external:
            if not chain:
                raise Issue(2, f"请用 rve inspect {node.name} 查看外部环境")
            spec = external_parent(ws.root, node.name, chain[-1].select)
            break
        chain.append(node)
        if not node.extends:
            break
        if "@" in node.extends:
            spec = inheritance.Effective(**revisions.read(ws.root, node.extends)["effective"])
            break
        node = ws.nodes[node.extends]
    for ancestor in reversed(chain):
        spec = inheritance.expand(ancestor, spec)
    return spec


def tree(ws, state):
    children = {}
    for node in ws.nodes.values():
        parent = node.extends if node.extends in ws.nodes else None
        children.setdefault(parent, []).append(node.name)
    stack = [(name, "", "") for name in reversed(children.get(None, []))]
    lines = []
    while stack:
        name, pad, arm = stack.pop()
        node = ws.nodes[name]
        info = []
        if name == ws.main:
            info.append("main")
        if node.external:
            info.append(node.external)
        elif node.extends and "@" in node.extends:
            info.append("extends " + node.extends)
        if node.python:
            info.append("Python " + node.python)
        for symbol, values in [("+", node.add), ("~", node.override), ("-", node.exclude)]:
            info.extend(symbol + s for s in values)
        if name in state["active"]:
            info.append(state["active"][name][:10])
        lines.append(pad + arm + name + ("  " + "  ".join(info) if info else ""))
        kids = children.get(name, [])
        indent = pad + (("    " if arm.startswith("└") else "│   ") if arm else "")
        for child in reversed(kids):
            stack.append((child, indent, "└── " if child == kids[-1] else "├── "))
    return lines


def listing(ws, state):
    root = ws.root
    lock = store.read_json(store.safe(root, root / "rve-locks/workspace.json"), {})
    result = {}
    for name, node in ws.nodes.items():
        rid = state["active"].get(name)
        if node.external:
            from ..backends import conda

            try:
                inv = conda.inspect(root, name)
                result[name] = {
                    "python": inv["python"],
                    "external": True,
                    "ready": inv["fingerprint"] == inv["current"],
                }
            except Issue as error:
                result[name] = {"external": True, "ready": False, "issue": str(error)}
            continue
        row = {
            "revision": rid,
            "ready": False,
            "python": node.python,
            "team": lock.get("active", {}).get(name),
            "pending": name in state["pending"],
        }
        if rid:
            try:
                record = revisions.load(root, name, rid)
                row["python"] = record["effective"]["python"]
                row["changed"] = record["declaration"] != revisions.declaration(node)
                parent = record.get("parent")
                if node.extends and "@" not in node.extends and parent and "revision" in parent:
                    row["changed"] |= state["active"].get(node.extends) != parent["revision"]
                from ..execution import runtime

                runtime.validate_binding(root, runtime.binding(root, name, state=state))
                row["ready"] = True
            except Issue as error:
                row["issue"] = str(error)
        result[name] = row
    return result


def differences(a, b):
    return {
        key: [a.get(key), b.get(key)]
        for key in sorted(a.keys() | b.keys())
        if a.get(key) != b.get(key)
    }


def query(ws, args):
    state = store.state(ws.root)
    if args.command == "list":
        return listing(ws, state)
    if args.command == "tree":
        if args.links:
            from ..storage.views import render_links

            view = render_links(ws.root, state)
            return {
                "links": str(view),
                "environments": {
                    name: {
                        "prefix": str(store.prefix(ws.root, state, rid)),
                        "wheels": [
                            v["filename"]
                            for v in revisions.load(ws.root, name, rid)["wheels"].values()
                        ],
                    }
                    for name, rid in state["active"].items()
                },
            }
        return {"tree": tree(ws, state)}
    if args.command == "diff" and args.locked:
        a, b = [revisions.read(ws.root, name, state) for name in (args.name, args.other)]
        return {
            "packages": differences(a["wheels"], b["wheels"]),
            "python": [a["target"], b["target"]],
        }
    spec = effective(ws, args.name)
    if args.command == "show":
        return {
            "name": args.name,
            "extends": ws.nodes[args.name].extends,
            **asdict(spec),
            "active": state["active"].get(args.name),
        }
    if args.command == "diff":
        other = effective(ws, args.other)
        return {
            "packages": differences(spec.requirements, other.requirements),
            "python": [spec.python, other.python],
            "excluded": [spec.excluded, other.excluded],
        }
    key = inheritance.package_name(args.package)
    data = {"origins": inheritance.explain(spec, key), "active": None, "path": None}
    if args.name in state["active"]:
        record = revisions.read(ws.root, args.name, state)
        data["active"] = record["wheels"].get(key)
        queue = deque([[n] for n in record["effective"]["requirements"]])
        seen = set()
        while queue:
            path = queue.popleft()
            if path[-1] == key:
                data["path"] = path
                break
            if path[-1] not in seen:
                seen.add(path[-1])
                queue.extend(path + [n] for n in record["edges"].get(path[-1], []))
    return data

"""Versioned, portable workspace selection and crash-safe local activation."""

import hashlib
import json
from pathlib import Path

from ..errors import Issue
from ..storage import artifacts, store
from ..workspace import revisions


def declarations(ws):
    return store.digest({k: revisions.declaration(v) for k, v in ws.nodes.items()})


def references(ws):
    return sorted({ref for ref in ws.binding_refs() if "@" in ref})


def records(root, lock):
    """Validate, then walk the exact parent closure, including historical roots."""
    todo = list(lock["active"].items()) + [
        (ref.split("@")[0], rid) for ref, rid in lock["bindings"].items()
    ]
    seen = set()
    while todo:
        name, rid = todo.pop()
        if (name, rid) in seen:
            continue
        record = revisions.load(root, name, rid)
        seen.add((name, rid))
        parent = record["parent"]
        if parent and "revision" in parent:
            todo.append((parent["name"], parent["revision"]))
        yield rid, record


def build(ws, state, external):
    lock = {
        "schema": 1,
        "active": dict(state["active"]),
        "declarations": declarations(ws),
        "external": external,
        "bindings": {ref: revisions.resolve(ws.root, ref, state) for ref in references(ws)},
    }
    lock["closure"] = sorted(rid for rid, _ in records(ws.root, lock))
    lock["digest"] = store.digest(lock)
    return lock


def load_locked(root):
    path = store.safe(root, root / "rve-locks/workspace.json")
    data = store.read_json(path)
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise Issue(5, "项目锁格式无效")
    digest = data.get("digest")
    if digest != store.digest({k: v for k, v in data.items() if k != "digest"}):
        raise Issue(5, "项目锁摘要不符")
    try:
        if sorted(rid for rid, _ in records(root, data)) != data["closure"]:
            raise Issue(5, "锁定修订不完整")
    except (TypeError, KeyError, AttributeError) as error:
        raise Issue(5, "项目锁字段无效") from error
    return data


def verify(ws):
    root = ws.root
    lock = load_locked(root)
    managed = {n for n, node in ws.nodes.items() if not node.external}
    if (
        lock["declarations"] != declarations(ws)
        or set(lock["active"]) != managed
        or set(lock["external"]) != set(ws.nodes) - managed
    ):
        raise Issue(5, "项目声明与锁不符，请维护者重新同步")
    for ref in references(ws):
        rid = revisions.resolve(root, ref)
        if rid not in lock["closure"] or lock["bindings"].get(ref, rid) != rid:
            raise Issue(5, f"{ref} 尚未包含在项目锁中")
    for name, node in ws.nodes.items():
        if node.external:
            from ..backends.conda import inspect

            info = inspect(root, name)
            if not info["current"] == info["fingerprint"] == lock["external"][name]:
                raise Issue(5, f"外部环境 {name} 与团队盘点不符")
            continue
        record = revisions.load(root, name, lock["active"][name])
        if record["declaration"] != revisions.declaration(node):
            raise Issue(5, f"{name} 的声明摘要不符")
        if node.extends:
            parent = record["parent"]
            p = node.extends.split("@")[0]
            if p in lock["external"] and "@" not in node.extends:
                expected = {"name": p, "external": lock["external"][p]}
            else:
                rid = (
                    revisions.resolve(root, node.extends)
                    if "@" in node.extends
                    else lock["active"][p]
                )
                expected = {"name": p, "revision": rid}
            if parent != expected:
                raise Issue(5, f"{name} 的父修订不符")
    return lock


def wheels(root, lock):
    seen = {}
    for _, record in records(root, lock):
        for wheel in record["wheels"].values():
            key = (wheel["filename"], wheel["sha256"], record["source"])
            seen[key] = {**wheel, "source": record["source"]}
    return [seen[key] for key in sorted(seen)]


def export(root, dest):
    lock = load_locked(root)
    for _, record in records(root, lock):
        revisions.validate_editables(root, record["effective"]["origins"], exporting=True)
    return artifacts.export_wheels(wheels(root, lock), dest, lock["digest"])


def validate_export(root, lock, directory: Path):
    expected = {"schema": 1, "lock_digest": lock["digest"], "wheels": wheels(root, lock)}
    if store.read_json(directory / "manifest.json") != expected:
        raise Issue(5, "离线制品清单与项目锁不符")
    for wheel in expected["wheels"]:
        path = store.safe(directory, directory / wheel["filename"])
        if not path.is_file():
            raise Issue(3, f"离线安装包缺失：{path.name}")
        with path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != wheel["sha256"]:
                raise Issue(3, f"离线安装包 SHA-256 不符：{path.name}")


def _content(path):
    return path.read_bytes().decode("utf-8") if path.exists() else None


def recover(root):
    journal = store.safe(root, root / ".rve/transaction.json")
    txn = store.read_json(journal)
    name = "rve.toml" if txn.get("manifest") else "rve-locks/workspace.json"
    path = store.safe(root, root / name)
    current = _content(path)
    if store.digest(current) not in (txn["new"], store.digest(txn["old"])):
        raise Issue(5, f"同步中断后 {name} 已被手动更改，请先检查 .rve/transaction.json")
    activated = store.digest(store.state(root)) == txn["state"]
    if not activated:
        if txn["old"] is None:
            path.unlink(missing_ok=True)
        else:
            store.atomic_write(path, txn["old"])
    elif store.digest(current) != txn["new"]:
        raise Issue(5, f"同步提交后 {name} 已改变，请检查事务记录")
    journal.unlink()


def commit(root, state, lock):
    new = json.dumps(lock, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    _commit_file(root, state, new, manifest=False)


def commit_manifest(root, state, content):
    _commit_file(root, state, content, manifest=True)


def _commit_file(root, state, new, *, manifest):
    name = "rve.toml" if manifest else "rve-locks/workspace.json"
    path = store.safe(root, root / name)
    journal = store.safe(root, root / ".rve/transaction.json")
    expected = {**state, "generation": state["generation"] + 1}
    store.write_json(
        journal,
        {
            "manifest": manifest,
            "old": _content(path),
            "new": store.digest(new),
            "state": store.digest(expected),
        },
    )
    try:
        store.atomic_write(path, new)
        store.commit_state(root, state)
    except Exception:
        recover(root)
        raise
    journal.unlink()

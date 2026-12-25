"""Materialize candidates in new prefixes and only then switch a whole batch."""

import uuid

from ..backends import targets, uv
from ..errors import Blocked, Issue
from ..storage import artifacts, reuse, store
from ..workspace import revisions
from . import planner, probe


def report():
    return {
        "built": [],
        "reuse": reuse.report(),
        "reused": [],
        "switched": [],
        "cache": {
            "hits": 0,
            "fetched": 0,
            "fetched_bytes": 0,
            "reused_bytes": 0,
        },
    }


def _target(root, record, known):
    version = record["effective"]["python"]
    if version not in known:
        known[version] = planner.identify(root, version)
    target = known[version]
    if record["target"] != target.identity:
        raise Issue(5, "目标解释器与修订不匹配", node=record["name"])
    return target


def _build(root, state, record, target, source, stats, *, use_pip=False):
    name = record["name"]
    prefix = store.safe(root, root / ".rve/prefixes" / name / uuid.uuid4().hex)
    uv.install(record["wheels"], prefix, target, source, use_pip=use_pip)
    reuse.installed(root, state, record, prefix, stats["reuse"] if stats else reuse.report())
    return prefix


def _reuse(root, state, rid, record, target, *, imports=False):
    if rid not in state["prefixes"]:
        return None
    prefix = store.prefix(root, state, rid)
    if not prefix.is_dir() or (prefix / "bin/python").resolve() != target.path.resolve():
        return None
    try:
        if probe.check_prefix(prefix, record, imports=imports) != record["edges"]:
            return None
    except Issue:
        return None
    return prefix


def ensure(root, state, record, *, source=None, known=None, stats=None):
    """Restore only the exact files in a verified historical revision, never resolve."""
    name = record["name"]
    revisions.validate_editables(root, record["effective"]["origins"])
    rid = store.digest(record)
    target = _target(root, record, known if known is not None else {})
    if uv.version() != record["uv"]:
        raise Issue(5, f"需要 {record['uv']} 才能恢复 {name}")
    prefix = _reuse(root, state, rid, record, target, imports=True)
    if prefix is None:
        source = source or targets.source(root)
        if source.id != record["source"]:
            raise Issue(3, f"请绑定原始来源 {record['source']}", node=name)
        wheels = artifacts.fetch(
            record["wheels"], target, source, stats=stats["cache"] if stats else None
        )
        if wheels != record["wheels"]:
            raise Issue(5, "恢复时安装包与锁不符", node=name)
        prefix = _build(root, state, record, target, source, stats)
        if probe.check_prefix(prefix, record, imports=True) != record["edges"]:
            raise Issue(4, "恢复后的依赖关系与修订不符", node=name)
        state["prefixes"][rid] = str(prefix.relative_to(root))
        if stats is not None:
            stats["built"].append(name)
    elif stats is not None:
        stats["reused"].append(name)
    return prefix


def _validate(root, payload):
    if planner.fingerprint(root) != payload["precondition"]:
        raise Issue(5, "工作区或本机绑定已变更，请重新生成计划")
    if payload["external"]:
        from ..backends.conda import inspect

        for name, digest in payload["external"].items():
            if inspect(root, name)["current"] != digest:
                raise Issue(5, f"外部环境 {name} 已变化，请刷新后重试")
    known = {}
    if payload["items"]:
        backend = uv.version()
        checked = set()
        for name, item in payload["items"].items():
            parent = item["parent"]
            while parent and "revision" in parent:
                key = (parent["name"], parent["revision"])
                if key in checked:
                    break
                checked.add(key)
                parent = revisions.load(root, *key)["parent"]
            target = _target(root, item, known)
            if item["uv"] != backend or store.digest(str(target.path)) != item["executable"]:
                raise Issue(5, "本机解释器或 uv 已变化", node=name)
    return known


def load_plan(root, plan_id):
    if not revisions.ID.fullmatch(plan_id):
        raise Issue(5, "计划 ID 无效")
    path = store.safe(root, root / ".rve/plans" / f"{plan_id}.json")
    payload = store.read_json(path)
    if store.digest(payload) != plan_id:
        raise Issue(5, "计划摘要不符，请重新生成")
    if not payload["applicable"]:
        raise Issue(3, "计划存在阻断项，无法应用")
    return payload


def switch(state, name, rid, action, result):
    previous = state["active"].get(name)
    if previous != rid:
        state["active"][name] = rid
        state["history"].append(
            {"name": name, "revision": rid, "previous": previous, "action": action}
        )
        result["switched"].append(name)


def _materialize(root, state, item, target, source, result, *, use_pip):
    record = {k: v for k, v in item.items() if k not in {"lock", "executable"}}
    name = record["name"]
    parent = record["parent"]
    if parent and parent.get("candidate"):
        p = parent["name"]
        record["parent"] = {"name": p, "revision": state["active"][p]}
    rid = state["active"].get(name)
    old = revisions.load(root, name, rid) if rid else None
    prefix = None
    if old and old["target"] == target.identity and old["wheels"] == item["lock"]:
        prefix = _reuse(root, state, rid, old, target)
    if prefix is None:
        record["wheels"] = artifacts.fetch(
            item["lock"], target, source, stats=result["cache"], use_pip=use_pip
        )
        prefix = _build(root, state, record, target, source, result, use_pip=use_pip)
        result["built"].append(name)
    else:
        record["wheels"] = old["wheels"]
        result["reused"].append(name)
    record["edges"] = probe.check_prefix(prefix, record, imports=True)
    rid = revisions.save(root, record)
    state["prefixes"][rid] = str(prefix.relative_to(root))
    return rid


def materialize(root, plan_id, *, whole):
    payload = load_plan(root, plan_id)
    if payload["whole"] != whole:
        raise Issue(5, "全项目计划只能通过 rve sync 应用")
    return build_batch(root, payload)


def build_batch(root, payload, *, use_pip=False, source=None):
    if not payload["applicable"]:
        raise Blocked("安装被阻断", payload["issues"])
    whole = payload["whole"]
    known = _validate(root, payload)
    state = store.state(root)
    result = report()
    result["resolved"] = payload["resolved"]
    if payload["order"] and source is None:
        source = targets.source(root)
    team = store.read_json(root / "rve-locks/workspace.json", {})
    for name in payload["order"]:
        item = payload["items"][name]
        try:
            rid = _materialize(
                root,
                state,
                item,
                known[item["effective"]["python"]],
                source,
                result,
                use_pip=use_pip,
            )
        except Issue as error:
            error.node = error.node or name
            raise
        switch(state, name, rid, "sync" if whole else "apply", result)
        if not whole:
            state["pending"][name] = {
                "revision": rid,
                "declaration": item["declaration"],
                "team": store.digest(team),
                "parent": revisions.load(root, name, rid)["parent"],
            }
    _validate(root, payload)
    state["cache"] = result["cache"]
    if result["reuse"]["status"] != "idle":
        state["reuse"] = result["reuse"]
    return state, result, payload


def apply(root, plan_id):
    with store.writer(root):
        state, result, _ = materialize(root, plan_id, whole=False)
        store.commit_state(root, state)
        return result

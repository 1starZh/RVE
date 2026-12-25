"""Whole-workspace synchronization. Locked recovery never invokes the solver."""

import sys

from ..backends import targets
from ..errors import Blocked, Issue
from ..storage import store
from ..workspace import manifest
from . import planner, project_lock, publish


def _locked(ws, options):
    root = ws.root
    before = planner.fingerprint(root)
    lock = project_lock.verify(ws)
    directory = options.wheelhouse
    if directory:
        directory = directory.resolve()
        project_lock.validate_export(root, lock, directory)
    state = store.state(root)
    result = publish.report()
    result["resolved"] = []
    known = {}
    for rid, record in project_lock.records(root, lock):
        name = record["name"]
        if options.offline:
            source = targets.Source(
                root,
                record["source"],
                "wheelhouse",
                str(directory or (root / ".rve/cache/offline")),
            )
        else:
            source = targets.source(root)
            if source.id != record["source"]:
                raise Issue(3, f"需要本机绑定来源 {record['source']}", node=name)
        publish.ensure(root, state, record, source=source, known=known, stats=result)
        if lock["active"].get(name) == rid:
            publish.switch(state, name, rid, "locked", result)
    state["active"] = dict(lock["active"])
    state["pending"] = {}
    state["cache"] = result["cache"]
    if result["reuse"]["status"] != "idle":
        state["reuse"] = result["reuse"]
    if before != planner.fingerprint(root):
        raise Issue(5, "恢复期间输入已改变")
    project_lock.verify(ws)
    store.commit_state(root, state)
    return result


def sync(root, options):
    with store.writer(root):
        ws = manifest.load(root)
        if options.wheelhouse and not options.offline:
            raise Issue(2, "--wheelhouse 需要 --locked --offline")
        if options.locked:
            return _locked(ws, options)
        if options.offline:
            raise Issue(
                2, "--offline 需要 --locked。首次构建可在 .rve/local.toml 中配置本地 wheelhouse"
            )
        current = store.state(root)
        plan = planner.plan(ws, download=True)
        if not plan["applicable"]:
            raise Blocked("同步被阻断", plan["issues"])
        removed = current["active"].keys() - plan["status"].keys()
        changes = [
            f"{n} {v} {plan['changes'][n]}" for n, v in plan["status"].items() if v != "REUSE"
        ]
        changes.extend(f"{n} REMOVE" for n in sorted(removed))
        for name, (old, new) in sorted(plan["team_changes"].items()):
            if name in current["active"] and plan["status"].get(name) == "REUSE":
                changes.append(f"{name} 更新团队锁 {(old or '-')[:12]} → {new[:12]}")
        if (
            (current["active"] or (root / "rve-locks/workspace.json").exists())
            and changes
            and not options.yes
        ):
            summary = "\n".join(changes)
            if not sys.stdin.isatty():
                raise Issue(5, summary, hint="核对后执行 rve sync --yes")
            print(summary, file=sys.stderr)
            if input("确认切换以上环境？[y/N] ").lower() not in ("y", "yes"):
                raise Issue(5, "已取消同步")
        state, result, payload = publish.materialize(root, plan["id"], whole=True)
        for name in removed:
            del state["active"][name]
        state["pending"] = {}
        lock = project_lock.build(ws, state, payload["external"])
        project_lock.commit(root, state, lock)
        return result

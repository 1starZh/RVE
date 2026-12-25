"""Select a workspace and dispatch commands without formatting their output."""

import os
import re
import sys
from pathlib import Path

from ..errors import Issue
from ..storage import store


def find_root():
    if os.environ.get("RVE_SESSION_ID") and os.environ.get("RVE_ROOT"):
        return Path(os.environ["RVE_ROOT"]).resolve()
    here = Path.cwd()
    return next((p for p in (here, *here.parents) if (p / "rve.toml").is_file()), None)


def initialize(root, args):
    from ..workspace import manifest

    if args.empty and (args.main or args.python):
        raise Issue(2, "--empty 与 --main、--python 不能同时使用")
    if not args.empty and not (args.main and args.python):
        if not sys.stdin.isatty():
            raise Issue(2, "请指定 --main NAME --python X.Y 或 --empty")
        default = re.sub("[^a-z0-9_-]", "-", root.name.lower())[:63]
        if not re.match("[a-z]", default):
            default = "robot"
        args.main = args.main or input(f"主环境 [{default}] ").strip() or default
        args.python = args.python or input("Python [3.12] ").strip() or "3.12"
    with store.writer(root):
        manifest.init(root, args.main, args.python, provision=True)
    return {"project": str(root / "rve.toml"), "main": args.main}


def execute(args):
    c = args.command
    root = find_root()
    if c == "completion":
        from . import completion

        return {"script": completion.script()}
    if c == "init":
        return initialize(Path.cwd(), args)
    if c == "doctor":
        from .doctor import diagnose

        return diagnose(root)
    if c == "cache" and args.operation != "export":
        from ..storage.artifacts import info

        report = info(verify=args.operation == "verify")
        if root:
            from ..storage import artifacts
            from ..workspace import revisions

            state = store.state(root)
            report["last"] = state.get("cache", {})
            report["project"] = artifacts.project_usage(
                wheel
                for name, rid in state["active"].items()
                for wheel in revisions.load(root, name, rid)["wheels"].values()
            )
        return report
    if root is None:
        raise Issue(2, "找不到 rve.toml", hint="进入项目目录或运行 rve init")
    preview = c == "pip" and getattr(args, "dry_run", False)
    if not preview and store.safe(root, root / ".rve/transaction.json").exists():
        with store.writer(root):
            pass  # writer recovers any interrupted publication
    if c == "pip":
        from . import pip_command

        return pip_command.execute(root, args)
    if c == "status":
        from ..storage import leases
        from . import status

        with leases.usage(root):
            return status.status(root, args.name)
    if c in ("storage", "clean"):
        from ..storage import maintenance

        if c == "storage":
            return maintenance.usage(root)
        return maintenance.clean(root, apply=args.yes, cache=args.cache, keep=args.keep)
    if c == "run":
        from ..execution import runtime

        if not args.argv:
            raise Issue(2, "用法：rve run NAME -- PROGRAM [ARGS ...]")
        return runtime.run(root, args.name, args.argv)
    if c in {"activate", "reload", "deactivate", "python", "which", "target"}:
        from ..execution import session

        if c == "activate":
            return session.activate(root, args.name)
        if c == "reload":
            return session.reload_session()
        if c == "deactivate":
            raise Issue(2, "请在 rve activate 创建的 Bash 会话内执行 rve deactivate")
        argv = args.argv
        if c == "python":
            argv = ["python", *argv]
        elif c == "target":
            argv = ["rve", "target", args.name, "--", *argv]
        return session.execute(root, argv, which=c == "which")
    from ..workspace import manifest

    if c in ("tree", "show", "why", "diff", "list"):
        from ..storage import leases
        from ..workspace.queries import query

        if c == "tree" and args.links:
            with store.writer(root):
                return query(manifest.load(root), args)
        with leases.usage(root):
            return query(manifest.load(root), args)
    if c == "plan":
        from ..resolution.planner import plan

        with store.writer(root):
            return plan(manifest.load(root), args.name, tree=args.tree, upgrade=args.upgrade)
    if c == "apply":
        from ..resolution.publish import apply

        return apply(root, args.id)
    if c == "sync":
        from ..resolution.sync import sync

        return sync(root, args)
    if c == "cache":
        from ..resolution.project_lock import export
        from ..storage import leases

        if not args.dest or not args.locked:
            raise Issue(2, "用法：rve cache export --locked DIR")
        with leases.usage(root):
            return export(root, args.dest)
    if c in ("check", "inspect"):
        from ..execution import runtime

        return getattr(runtime, c)(root, args.name)
    if c == "history":
        from ..resolution.history import history

        return {"history": history(root, args.name)}
    with store.writer(root):
        if c == "rename":
            return manifest.rename(root, args.name, args.new_name)
        if c in ("snapshot", "rollback", "restore"):
            from ..resolution import history

            result = (
                history.snapshot(root, args.name, args.tag)
                if c == "snapshot"
                else getattr(history, c)(root, args.name)
            )
            return result if c == "rollback" else {c: result}
        if c in ("attach", "refresh"):
            from ..backends import conda

            if c == "attach":
                conda.attach(root, args.name, args.conda, main=args.main)
            else:
                conda.refresh(root, args.name)
            return {"external": args.name}
        if c == "create":
            manifest.edit(
                root,
                c,
                args.name,
                extends=args.extends,
                python=args.python,
                select=args.select,
                provision=True,
            )
        elif c == "remove":
            manifest.edit(root, c, args.name)
        else:
            values = args.values
            if c == "add" and args.r:
                values += manifest.read_requirements(args.r)
            if not values:
                raise Issue(2, "请提供至少一个依赖")
            manifest.edit(root, c, args.name, values=values)
        return {"updated": args.name, "file": "rve.toml"}

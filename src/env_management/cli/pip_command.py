"""Route familiar pip commands without ever modifying a published prefix in place."""

import os
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from ..backends import targets
from ..errors import Issue
from ..execution import runtime, session
from ..resolution import planner
from ..storage import artifacts, leases, store
from ..workspace import inheritance, install_edit, manifest, queries, revisions


def _target(root, ws, explicit):
    generation = None
    if os.environ.get("RVE_SESSION_ID"):
        _, directory = session._session_directory()
        generation = session._read_generation(root, directory)
    name = explicit or (session.active_name(generation) if generation else ws.main)
    if not name:
        raise Issue(2, "请先激活环境，或使用 --env 指定安装目标")
    return name, generation


def _query(root, name, generation, args, fd):
    from ..backends.targets import clean_environment

    if generation:
        if name in generation.unavailable:
            session._raise_issue(generation.unavailable[name])
        if name not in generation.bindings:
            raise Issue(2, f"当前会话中没有 {name}，请检查环境名或运行 rve reload")
        bound = generation.bindings[name]
    else:
        bound = runtime.binding(root, name)
    runtime.validate_binding(root, bound)
    env = clean_environment()
    env.update(PIP_CONFIG_FILE=os.devnull, PYTHONNOUSERSITE="1")
    env.pop("_PIP_RUNNING_IN_SUBPROCESS", None)
    command = [
        sys.executable,
        "-I",
        "-m",
        "pip",
        "--python",
        str(Path(bound["prefix"]) / "bin/python"),
        "--isolated",
        "--disable-pip-version-check",
        "--no-input",
        args.operation,
    ]
    if args.operation == "show":
        command.extend(args.packages)
    if args.operation == "list" and args.format:
        command.extend(["--format", args.format])
    return subprocess.run(command, env=env, check=False, pass_fds=(fd,)).returncode


def _resolve_conflict(ws, name, requested, source, upgrade):
    """Find a compatible child pin without relaxing local or third-party constraints."""
    node = ws.nodes[name]
    fixed = set(inheritance.local_operations(node))
    fixed.update(inheritance.parse_requirement(req)[0] for req in requested)
    candidates = {}
    effective = queries.effective(ws, name)
    fixed.update(effective.direct)
    for pkg, req in effective.requirements.items():
        parsed = Requirement(req)
        if pkg not in fixed and parsed.specifier:
            candidates[pkg] = (parsed, parsed.specifier)
    if not candidates:
        return []
    # Keep every package and its extras. Only for this trial remove inherited
    # version constraints. The resolver still prefers previously locked wheels.
    relaxed = []
    for req, _ in candidates.values():
        req.specifier = SpecifierSet()
        relaxed.append(str(req))
    trial = replace(node, override=(*node.override, *relaxed))
    proposal = planner.prepare(
        replace(ws, nodes={**ws.nodes, name: trial}), name, source=source, upgrade=upgrade
    )
    if not proposal["applicable"]:
        return []
    lock = proposal["items"][name]["lock"]
    return [
        f"{pkg}=={lock[pkg]['version']}"
        for pkg, (_, spec) in candidates.items()
        if not spec.contains(lock[pkg]["version"], prereleases=True)
    ]


def _install_inputs(ws, name, args, source):
    """Turn explicit builds into immutable artifacts before changing any declarations."""
    from ..backends import direct

    requirements, wheels = [], {}
    builds = [("editable", path) for path in args.editable]
    for value in args.requirements:
        if value.startswith("git+"):
            builds.append(("git", value))
        elif value.endswith(".whl"):
            builds.append(("wheel", Path(value)))
        else:
            requirements.append(value)
    for path in args.requirement:
        requirements.extend(manifest.read_requirements(path))
    if builds:
        if args.dry_run and any(kind != "wheel" for kind, _ in builds):
            raise Issue(
                2,
                "--dry-run 不执行 Git 或可编辑项目的源码构建",
                node=name,
                hint="请使用已构建的本地 wheel 文件预览依赖",
            )
        target = planner.identify(
            ws.root, queries.effective(ws, name).python, download=not args.dry_run
        )
        for kind, value in builds:
            extras = ""
            with TemporaryDirectory(prefix="rve-direct-") as scratch:
                if kind == "git":
                    path = direct.build_git(value, target, source, Path(scratch))
                elif kind == "editable":
                    match = re.fullmatch(r"(.+)(\[[^\[\]]+\])", str(value))
                    if match and not value.is_dir():
                        value, extras = Path(match[1]), match[2]
                        inheritance.parse_requirement("project" + extras, source="pip install -e")
                    path = direct.build_editable(value, target, source, Path(scratch))
                else:
                    path = value
                package, version, entry = artifacts.import_wheel(path, target, source)
                if kind == "editable":
                    entry["workspace"] = store.digest(str(ws.root))
                wheels[package] = {**entry, "kind": kind}
                requirements.append(f"{package}{extras}=={version}")
    return requirements, wheels


def _prepare_install(ws, original, name, args, source):
    requirements, wheels = _install_inputs(ws, name, args, source)
    content = install_edit.render(
        ws, original, name, requirements, upgrade=args.upgrade, direct=wheels
    )
    before = queries.effective(ws, name)
    updated, content = install_edit.reconcile_children(ws, content, name, before)
    requested_overrides = updated.nodes[name].override
    upgrade = (
        {inheritance.parse_requirement(req)[0] for req in requirements} if args.upgrade else None
    )

    def solve(workspace):
        return planner.prepare(
            workspace,
            name,
            tree=True,
            source=source,
            upgrade=upgrade,
            download=not args.dry_run,
            follow_inheritance=True,
        )

    batch = solve(updated)
    if any(
        issue["node"] == name
        and issue["message"].startswith(("UNSAT:", "MISSING_WHEEL:", "SOLVE_ERROR:"))
        for issue in batch["issues"]
    ):
        overrides = _resolve_conflict(updated, name, requirements, source, upgrade)
        if overrides:
            content = install_edit.render(updated, content, name, overrides)
            updated = manifest._parse(ws.root, content)
            batch = solve(updated)
    if upgrade and batch["applicable"]:
        # An unpinned declaration can remain textually identical while a child moves
        # to another wheel. Record that difference so 'rve unset' can undo it.
        item = batch["items"][name]
        parent = item["parent"]
        if parent and "revision" in parent:
            inherited = revisions.load(ws.root, parent["name"], parent["revision"])["wheels"]
            overrides = [
                f"{pkg}=={item['lock'][pkg]['version']}"
                for pkg in sorted(
                    upgrade - inheritance.local_operations(updated.nodes[name]).keys()
                )
                if pkg in inherited and item["lock"][pkg]["version"] != inherited[pkg]["version"]
            ]
            if overrides:
                content = install_edit.render(updated, content, name, overrides)
                updated = manifest._parse(ws.root, content)
                batch = solve(updated)
    if args.dry_run:
        batch["automatic_overrides"] = [
            req for req in updated.nodes[name].override if req not in requested_overrides
        ]
    return updated, content, batch, requirements


def _prepare_uninstall(ws, original, name, args, source):
    before = queries.effective(ws, name)
    requested = list(dict.fromkeys(inheritance.package_name(pkg) for pkg in args.packages))
    active = store.state(ws.root)["active"].get(name)
    installed = revisions.load(ws.root, name, active)["wheels"] if active else {}
    packages = [pkg for pkg in requested if pkg in before.requirements or pkg in installed]
    if not packages:
        return ws, original, None, []
    content = install_edit.uninstall(ws, original, name, packages)
    updated, content = install_edit.reconcile_children(ws, content, name, before)
    batch = planner.prepare(updated, name, tree=True, source=source)
    if batch["applicable"]:
        retained = set(packages).intersection(batch["items"][name]["lock"])
        if retained:
            raise Issue(3, "其他包仍依赖 " + ", ".join(sorted(retained)), node=name)
        if not args.yes:
            if not sys.stdin.isatty():
                raise Issue(2, "非交互卸载需要 -y 或 --yes", node=name)
            print(
                f"从 {name} 卸载 {', '.join(packages)}？[y/N] ", end="", file=sys.stderr, flush=True
            )
            if input().strip().lower() not in {"y", "yes"}:
                raise Issue(5, "已取消卸载")
    return updated, content, batch, packages


@contextmanager
def _preview_guard(root):
    # A writer can recover and commit a pending transaction. A preview must
    # leave recovery to a future write, while still protecting prefixes from GC.
    with leases.usage(root), artifacts.preview_wheels():
        transaction = store.safe(root, root / ".rve/transaction.json")
        if transaction.exists():
            raise Issue(5, "工作区有未完成的事务，请先运行 rve sync 恢复")
        start = planner.fingerprint(root)
        yield
        if transaction.exists() or planner.fingerprint(root) != start:
            raise Issue(5, "预览期间工作区发生变动，请重试")


def _preview(ws, updated, batch, details):
    report = {
        key: batch[key]
        for key in ("applicable", "status", "changes", "issues", "automatic_overrides")
    }
    # A declaration or a direct wheel can change even when package versions do not.
    edits = {}
    for name in report["status"]:
        old, new = ws.nodes[name], updated.nodes[name]
        delta = queries.differences(
            inheritance.local_operations(old), inheritance.local_operations(new)
        )
        direct = queries.differences(old.direct, new.direct)
        if delta or direct:
            edits[name] = {"operations": delta, "direct": direct}
    return {"dry_run": True, **details, **report, "edits": edits}


def display_preview(data):
    lines = [f"安装预览（未修改环境）  目标环境 {data['env']}  " + "  ".join(data["requirements"])]
    if data["automatic_overrides"]:
        lines.append("自动覆盖  " + ", ".join(data["automatic_overrides"]))
    labels = {
        "BUILD": "需要构建",
        "RELINK": "仅更新修订",
        "REUSE": "无需更改",
        "PINNED": "固定修订，不跟随",
        "BLOCKED": "无法安装",
        "BLOCKED_PARENT": "父环境受阻",
    }
    for name, status in data["status"].items():
        lines.append(f"  {name}  {status}  {labels.get(status, '')}")
        for package, (old, new) in data["changes"].get(name, {}).items():
            lines.append(f"    {package} {old or '-'} → {new or '-'}")
        if edit := data["edits"].get(name):
            for package, (_, operation) in edit["operations"].items():
                action = (
                    f"{operation[0]} {operation[1]}" if operation else f"移除本层声明 {package}"
                )
                lines.append(f"    rve.toml  {action}")
            for package, (_, wheel) in edit["direct"].items():
                target = (
                    f"{wheel['filename']} ({wheel['sha256'][:12]})" if wheel else "移除指定文件"
                )
                lines.append(f"    {package}  {target}")
    return "\n".join(lines)


def execute(root, args):
    from ..resolution import project_lock, publish

    if args.operation not in ("install", "uninstall"):
        with leases.usage(root) as fd:
            name, generation = _target(root, manifest.load(root), args.env)
            return _query(root, name, generation, args, fd)

    dry_run = args.operation == "install" and args.dry_run
    with _preview_guard(root) if dry_run else store.writer(root):
        path = store.safe(root, root / "rve.toml")
        original = manifest._read_text(path)
        ws = manifest._parse(root, original)
        name, generation = _target(root, ws, args.env)
        if "@" in name:
            raise Issue(2, f"不能修改固定修订 {name}，请用 --env 指定可修改的受管环境")
        if queries.require_node(ws, name).external:
            raise Issue(2, "外部根不接受依赖编辑", node=name)
        source = targets.source(root, index_url=getattr(args, "index_url", None))
        # Resolve and build in isolation. Nothing switches until every affected node passes.
        prepare = _prepare_install if args.operation == "install" else _prepare_uninstall
        updated, content, batch, requirements = prepare(ws, original, name, args, source)
        details = {
            "env": name,
            "operation": args.operation,
            "requirements": requirements,
            "overrides": list(updated.nodes[name].override),
        }
        if dry_run:
            return _preview(ws, updated, batch, details)
        if batch is None:
            return {**publish.report(), **details}
        state, result, _ = publish.build_batch(root, batch, use_pip=True, source=source)
        if manifest._read_text(path) != original:
            raise Issue(5, "修改依赖期间 rve.toml 已被修改，请重试")
        if content != original:
            project_lock.commit_manifest(root, state, content)
        elif result["switched"]:
            store.commit_state(root, state)
        result.update(details)
        if generation:
            try:
                session.refresh_installed(root, batch["order"], state)
            except (Issue, OSError) as error:
                result["warning"] = f"依赖已更新，当前会话刷新失败，请运行 rve reload（{error}）"
        return result

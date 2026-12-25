"""Account for local installations and retire only unreferenced RVE builds."""

import os
import re
import shutil
from collections import defaultdict
from pathlib import Path

from ..backends import targets
from ..errors import Issue
from ..resolution import planner, project_lock
from ..workspace import inheritance, manifest, revisions
from . import artifacts, disk, leases, store

_BUILD = re.compile("[a-f0-9]{32}")
_CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"


def _registered(root, state):
    """Group aliases before classifying or deleting a physical installation."""
    paths = defaultdict(set)
    for rid in state["prefixes"]:
        path = store.prefix(root, state, rid)
        if not revisions.ID.fullmatch(rid) or not revisions.NAME.fullmatch(path.parent.name):
            raise Issue(5, "受管环境的本机修订记录无效")
        paths[path].add(rid)
    return paths


def _installations(root, state):
    paths = _registered(root, state)
    area = store.safe(root, root / ".rve/prefixes")
    if area.is_dir():
        for owner in area.iterdir():
            if not revisions.NAME.fullmatch(owner.name) or not store.safe(root, owner).is_dir():
                continue
            for path in owner.iterdir():
                if not _BUILD.fullmatch(path.name) or path in paths:
                    continue
                marker = store.safe(root, path / ".rve-prefix")
                if marker.is_file() and marker.read_text() == path.name:
                    paths[path] = set()
    return paths


def _cache(root):
    path = store.safe(root, root / ".rve/cache/uv")
    if path.is_dir():
        tag = store.safe(root, path / "CACHEDIR.TAG")
        if tag.is_file() and tag.read_bytes().startswith(_CACHE_TAG):
            return path
    return None


def usage(root):
    """Report installations and project uv cache separately from shared wheels."""
    with leases.usage(root):
        state = store.state(root)
        active = set(state["active"].values())
        paths = _installations(root, state)
        names = {}
        seen = set()
        missing = []
        # Attribute shared inodes to a live prefix first.
        for path in sorted(paths, key=lambda p: (not paths[p].intersection(active), str(p))):
            if not path.is_dir():
                missing.append(str(path.relative_to(root)))
                continue
            row = names.setdefault(
                path.parent.name,
                {
                    "active_bytes": 0,
                    "history_bytes": 0,
                    "orphan_bytes": 0,
                    "logical_bytes": 0,
                    "files": 0,
                    "prefixes": 0,
                },
            )
            kind = "active" if paths[path] & active else ("history" if paths[path] else "orphan")
            size = disk.measure(path, seen=seen)
            row[kind + "_bytes"] += size["bytes"]
            row["logical_bytes"] += size["logical_bytes"]
            row["files"] += size["files"]
            row["prefixes"] += 1
        cache = _cache(root)
        totals = {
            key: sum(row[key] for row in names.values())
            for key in ("active_bytes", "history_bytes", "orphan_bytes", "logical_bytes")
        }
        wheels = artifacts.project_usage(
            wheel
            for name, rid in state["active"].items()
            for wheel in revisions.load(root, name, rid)["wheels"].values()
        )
        return {
            "environments": names,
            **totals,
            "missing": missing,
            "wheels": wheels,
            "cache_bytes": disk.measure(cache, seen=seen)["bytes"] if cache else 0,
            "reuse": state.get("reuse"),
        }


def _roots(ws, state, keep):
    root = ws.root
    yield from state["active"].items()
    for name, entry in state["pending"].items():
        yield name, entry["revision"]
    tags = store.read_json(store.safe(root, root / "rve-locks/tags.json"), {})
    for name, values in tags.items():
        for rid in values.values():
            yield name, rid
    if store.safe(root, root / "rve-locks/workspace.json").exists():
        lock = project_lock.load_locked(root)
        for rid, record in project_lock.records(root, lock):
            yield record["name"], rid
    for ref in [*ws.binding_refs(), *(node.extends for node in ws.nodes.values())]:
        if ref and "@" in ref:
            yield ref.split("@", 1)[0], revisions.resolve(root, ref, state)
    if keep:
        recent = defaultdict(set)
        for event in reversed(state["history"]):
            name, rid = event["name"], event["revision"]
            if len(recent[name]) >= keep or rid not in state["prefixes"]:
                continue
            path = state["prefixes"][rid]
            if path != state["prefixes"].get(state["active"].get(name)):
                recent[name].add(path)
                yield name, rid


def _protected(ws, state, paths, keep):
    """Walk the reference graph, including old parents of independently updated nodes."""
    pinned = leases.session_prefixes(ws.root)
    todo = list(_roots(ws, state, keep))
    for path in pinned:
        todo.extend((path.parent.name, rid) for rid in paths.get(path, ()))
    visited, hashes = set(), set()
    while todo:
        name, rid = todo.pop()
        if (name, rid) in visited:
            continue
        visited.add((name, rid))
        record = revisions.load(ws.root, name, rid)
        if rid in state["prefixes"]:
            path = store.prefix(ws.root, state, rid)
            if path.parent.name != name:
                raise Issue(5, "本机前缀与修订归属不符")
            pinned.add(path)
        hashes.update(wheel["sha256"] for wheel in record["wheels"].values())
        parent = record["parent"]
        if parent and "revision" in parent:
            todo.append((parent["name"], parent["revision"]))
    return pinned, hashes


def _direct_hashes(ws):
    # Direct builds may have no other source. Keep their only copy even after
    # the local prefix has gone and only a historical lock remains.
    for node in ws.nodes.values():
        for entry in node.direct.values():
            yield entry["sha256"]
    locks = store.safe(ws.root, ws.root / "rve-locks")
    if locks.exists():
        for owner in locks.iterdir():
            if not revisions.NAME.fullmatch(owner.name) or not store.safe(ws.root, owner).is_dir():
                continue
            for directory in owner.iterdir():
                if not revisions.ID.fullmatch(directory.name):
                    continue
                record = revisions.load(ws.root, owner.name, directory.name)
                for entry in inheritance.direct_artifacts(record["effective"]["origins"]).values():
                    yield entry["sha256"]


def _local_inputs(root):
    """Never delete a directory explicitly configured as a package or Python source."""
    yield Path.cwd()
    local = targets._local(root)
    for value in local.get("python", {}).values():
        path = root / Path(value).expanduser()
        # A venv's bin/python normally resolves outside that venv. The configured
        # name and its link target both have to remain usable.
        yield path.parent.resolve() / path.name
        yield path.resolve()
    source = local.get("source", {})
    if source.get("kind") == "wheelhouse":
        path = root / Path(source["location"]).expanduser()
        yield Path(os.path.abspath(path))
        yield path.resolve()


def _collect(ws, state, keep, cache):
    root = ws.root
    paths = _installations(root, state)
    pinned, hashes = _protected(ws, state, paths, keep)
    inputs = list(_local_inputs(root))
    selected = {}
    for path, ids in sorted(paths.items()):
        if path in pinned or not path.is_dir() or not _BUILD.fullmatch(path.name):
            continue
        if any(p.is_relative_to(path) for p in inputs):
            continue
        for rid in ids:
            revisions.load(root, path.parent.name, rid)
        marker = store.safe(root, path / ".rve-prefix")
        if marker.exists():
            if not marker.is_file() or marker.read_text() != path.name:
                raise Issue(5, f"环境目录标记不符，拒绝删除 {path.name}")
        elif not ids or not store.safe(root, path / "pyvenv.cfg").is_file():
            continue
        selected[path] = ids
    uv = _cache(root) if cache else None
    if uv and any(p.is_relative_to(uv) for p in inputs):
        raise Issue(5, "缓存目录包含当前目录或已配置的本机来源，拒绝清理")
    if cache:
        hashes.update(_direct_hashes(ws))
    return selected, uv, hashes


def _remove(root, path, expected):
    """Pin each parent and use the fd-based symlink-safe rmtree implementation."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.relative_to(root).parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        actual = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if not os.path.samestat(expected, actual):
            raise Issue(5, "清理时目录发生变化，已停止")
        shutil.rmtree(path.name, dir_fd=fd)
    finally:
        os.close(fd)


def clean(root, *, apply=False, cache=False, keep=0):
    if keep < 0:
        raise Issue(2, "--keep 需要非负整数")
    with store.writer(root), leases.cleanup_guard(root):
        start = planner.fingerprint(root)
        state = store.state(root)
        try:
            selected, uv, hashes = _collect(manifest.load(root), state, keep, cache)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise Issue(5, "本机记录或修订无效，未清理") from exc
        targets_to_remove = list(selected) + ([uv] if uv else [])
        disk.check_mounts(
            {
                p
                for path in targets_to_remove
                for p in (path, *path.parents)
                if p != root and p.is_relative_to(root)
            }
        )
        identities = {path: path.lstat() for path in targets_to_remove}
        estimate = disk.reclaimable(targets_to_remove)
        prefixes = [
            {
                "name": path.parent.name,
                "path": str(path.relative_to(root)),
                "kind": "history" if ids else "orphan",
                "revisions": sorted(ids),
            }
            for path, ids in selected.items()
        ]
        if start != planner.fingerprint(root):
            raise Issue(5, "工作区在清理预览期间发生变化，请重试")
        if apply:
            # Detach aliases first. An interrupted deletion leaves only unreferenced
            # builds, never live pointers to a partially removed environment.
            if any(selected.values()):
                for path, ids in selected.items():
                    if ids and not (path / ".rve-prefix").exists():
                        store.atomic_write(path / ".rve-prefix", path.name)
                    for rid in ids:
                        del state["prefixes"][rid]
                store.commit_state(root, state)
            for path in targets_to_remove:
                _remove(root, path, identities[path])
        wheels = artifacts.clean_cache(root, hashes, apply=apply) if cache else None
        return {
            "dry_run": not apply,
            "prefixes": prefixes,
            "cache": bool(uv),
            "keep": keep,
            "wheels": wheels,
            "bytes": estimate + (wheels["bytes"] if wheels else 0),
        }


def reuse_summary(stats):
    if stats["status"] == "unsupported":
        return "此文件系统不支持数据块共享，已保留独立文件。"
    if stats["status"] == "error":
        return "无法检测数据块共享能力，已保留独立文件。"
    suffix = "（部分文件跳过）" if stats["status"] == "partial" else ""
    return f"内核确认共享 {stats['files']} 个文件中的 {disk.human(stats['bytes'])} 数据块{suffix}"


def display(data, command):
    human = disk.human
    if command == "storage":
        lines = ["环境                  当前安装      历史安装      未登记构建"]
        for name, row in sorted(data["environments"].items()):
            lines.append(
                f"{name:<20}  {human(row['active_bytes']):<12}  "
                f"{human(row['history_bytes']):<12}  {human(row['orphan_bytes'])}"
            )
        total = data["active_bytes"] + data["history_bytes"] + data["orphan_bytes"]
        lines.extend(
            [
                f"安装目录合计 {human(total)}，逻辑大小 {human(data['logical_bytes'])}",
                f"项目 uv 缓存 {human(data['cache_bytes'])}",
                f"当前环境引用的共享 wheel 共 {data['wheels']['count']} 个，文件大小 {human(data['wheels']['bytes'])}",
            ]
        )
        if data["missing"]:
            lines.append(f"有 {len(data['missing'])} 个安装目录缺失")
        if data["wheels"]["missing"]:
            lines.append(f"有 {len(data['wheels']['missing'])} 个 wheel 不在缓存中")
        if data["reuse"]:
            lines.append("上次复用检测  " + reuse_summary(data["reuse"]))
        lines.append(
            "安装目录按已分配数据块统计，写时复制共享块可能重复计入。运行 rve clean 预览清理。"
        )
        return "\n".join(lines)

    preview = data["dry_run"]
    lines = ["清理预览（未删除）" if preview else "清理完成"]
    for item in data["prefixes"]:
        kind = "历史安装" if item["kind"] == "history" else "未登记构建"
        lines.append(f"  {kind}  {item['path']}")
    if data["cache"]:
        lines.append("  项目缓存  .rve/cache/uv")
    if data["wheels"]:
        wheels = data["wheels"]
        lines.append(f"  独占 wheel {wheels['count']} 个，其他项目仍在使用 {wheels['shared']} 个")
        lines.extend(f"    {name}" for name in wheels["files"])
        lines.append("清理缓存后，恢复历史版本可能需要重新下载依赖。")
    lines.append(f"共 {len(data['prefixes'])} 个安装目录，估计释放 {human(data['bytes'])}。")
    if preview and (
        data["prefixes"]
        or data["cache"]
        or (data["wheels"] and (data["wheels"]["shared"] or data["wheels"]["count"]))
    ):
        flags = " --cache" if data["wheels"] else ""
        if data["keep"]:
            flags += f" --keep {data['keep']}"
        lines.append(f"确认后执行 rve clean{flags} --yes")
    return "\n".join(lines)

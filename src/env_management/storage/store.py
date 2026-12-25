"""Single-writer workspace storage. Only a state switch activates a build."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..errors import Issue


def digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def safe(root: Path, path: Path) -> Path:
    if not path.is_relative_to(root) or ".." in path.parts:
        raise Issue(5, f"路径越出工作区：{path}")
    part = root
    for name in path.relative_to(root).parts:
        part /= name
        if part.is_symlink():
            raise Issue(5, f"拒绝通过符号链接访问工作区状态：{part}")
    return path


def atomic_write(path: Path, data: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise Issue(5, f"拒绝覆盖符号链接：{path}")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def write_json(path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


_MISSING = object()


def read_json(path, default=_MISSING):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        if default is not _MISSING:
            return default
        raise Issue(5, f"缺少文件：{path}") from error
    except (ValueError, OSError) as error:
        raise Issue(5, f"无法读取 {path.name}：{error}") from error


def state(root):
    result = read_json(
        safe(root, root / ".rve/state.json"),
        {"generation": 0, "active": {}, "prefixes": {}, "history": [], "pending": {}},
    )
    if not isinstance(result, dict) or not all(
        isinstance(result.get(k), t)
        for k, t in [
            ("generation", int),
            ("active", dict),
            ("prefixes", dict),
            ("history", list),
            ("pending", dict),
        ]
    ):
        raise Issue(5, "本机状态格式无效")
    return result


def prefix(root, state, rev_id):
    rel = state["prefixes"].get(rev_id)
    if not isinstance(rel, str):
        raise Issue(4, f"当前机器缺少修订 {rev_id}，请先运行 rve restore 或 rve sync")
    path = safe(root, root / rel)
    if (
        not path.is_relative_to(root / ".rve/prefixes")
        or len(path.relative_to(root / ".rve/prefixes").parts) != 2
    ):
        raise Issue(5, "无效的环境路径")
    return path


def commit_state(root, state):
    state["generation"] += 1
    write_json(safe(root, root / ".rve/state.json"), state)


@contextmanager
def writer(root):
    lock = safe(root, root / ".rve/locks/workspace.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Issue(5, "另一个进程正在更新工作区，请稍后重试") from error
        if safe(root, root / ".rve/transaction.json").exists():
            from ..resolution.project_lock import recover

            recover(root)
        yield

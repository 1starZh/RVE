"""Coordinate prefix cleanup with launches and pinned terminal snapshots on Linux."""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..errors import Issue
from . import store


@contextmanager
def _guard(root: Path, mode: int, message: str) -> Iterator[int]:
    # Lock the existing directory inode so read-only commands need no writable
    # metadata, even in a new checkout. This lock is independent of store.writer.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Issue(5, message) from error
        yield fd
    finally:
        # A launched child may still own this open file description after exec.
        # Explicit LOCK_UN would also unlock its copy.
        os.close(fd)


def usage(root: Path):
    """Hold from before selecting prefixes until the last user exits."""
    return _guard(root, fcntl.LOCK_SH, "正在清理工作区，请稍后重试")


def cleanup_guard(root: Path):
    """Hold inside store.writer, from before scanning through all removals."""
    return _guard(root, fcntl.LOCK_EX, "有程序正在使用环境或更新会话，请稍后再清理")


@contextmanager
def live_session(root: Path, directory: Path) -> Iterator[int]:
    """Create the marker under usage(), then keep only this lock across Bash."""
    with store.safe(root, directory / "live.lock").open("x") as marker:
        fcntl.flock(marker, fcntl.LOCK_SH)
        yield marker.fileno()


def _live(root: Path, directory: Path) -> bool:
    marker = store.safe(root, directory / "live.lock")
    if not marker.exists():
        return True  # Legacy shells have no reliable end-of-life signal.
    if not marker.is_file():
        raise Issue(5, f"无效的会话锁：{marker}")
    with marker.open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def _prefixes(root: Path, path: Path) -> Iterator[Path]:
    if not path.is_file():
        raise Issue(5, f"会话快照无效：{path}")
    data = store.read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("bindings"), dict):
        raise Issue(5, f"会话快照无效：{path}")
    for bound in data["bindings"].values():
        if not isinstance(bound, dict) or not isinstance(bound.get("prefix"), str):
            raise Issue(5, f"会话绑定无效：{path}")
        if bound.get("external") is True:
            continue
        prefix = store.safe(root, Path(bound["prefix"]))
        if prefix.parent.parent != root / ".rve/prefixes":
            raise Issue(5, f"会话前缀无效：{prefix}")
        yield prefix


def session_prefixes(root: Path) -> set[Path]:
    """Pin all generations, including builds superseded by restore or reload."""
    root = root.resolve()
    sessions = store.safe(root, root / ".rve/sessions")
    result = set()
    if sessions.exists():
        for directory in sessions.iterdir():
            if not store.safe(root, directory).is_dir() or not _live(root, directory):
                continue
            snapshots = store.safe(root, directory / "generations")
            if not snapshots.is_dir():
                raise Issue(5, f"缺少会话快照目录：{snapshots}")
            for path in snapshots.iterdir():
                if path.suffix == ".json":
                    result.update(_prefixes(root, store.safe(root, path)))
    return result

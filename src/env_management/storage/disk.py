"""Linux disk usage and reclaim estimates for managed environment trees."""

import errno
import os
import re
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path

_MOUNTINFO = Path("/proc/self/mountinfo")
_Inode = tuple[int, int]


def human(n: int) -> str:
    if abs(n) < 1024:
        return f"{n} B"
    size = float(n)
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        size /= 1024
        if abs(size) < 1024:
            break
    return f"{size:.1f} {unit}"


def _mounts() -> set[str]:
    # Bind mounts can have the same st_dev as their parent.
    mounts = set()
    for line in _MOUNTINFO.read_bytes().splitlines():
        field = line.split(b" ", 5)[4]
        raw = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), field)
        mounts.add(os.fsdecode(raw))
    return mounts


def check_mounts(paths: Iterable[Path]) -> None:
    """Reject exact mount points, including same-device Linux bind mounts."""
    mounts = _mounts()
    for path in paths:
        root = str(path.resolve())
        if root in mounts:
            raise OSError(errno.EXDEV, "Cannot reclaim a mount point", root)


def _root(path: Path) -> Path:
    absolute = path.absolute()
    if absolute.name == "..":
        return absolute.resolve(strict=True)
    return absolute.parent.resolve(strict=True) / absolute.name


def _entries(path: Path, mounts: set[str]) -> Iterator[os.stat_result]:
    root = str(path)
    info = os.lstat(root)
    yield info
    if not stat.S_ISDIR(info.st_mode):
        return
    # Pin the directory and open children relative to it, even during a rename.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def descend(parent, name, directory, expected):
        fd = os.open(name, flags, dir_fd=parent)
        try:
            if not os.path.samestat(os.fstat(fd), expected):
                raise OSError(errno.ESTALE, "Directory changed during scan", directory)
            with os.scandir(fd) as entries:
                for entry in entries:
                    child = os.path.join(directory, entry.name)
                    child_info = entry.stat(follow_symlinks=False)
                    if child_info.st_dev != info.st_dev or child in mounts:
                        raise OSError(errno.EXDEV, "Nested mount point", child)
                    yield child_info
                    if stat.S_ISDIR(child_info.st_mode):
                        yield from descend(fd, entry.name, child, child_info)
        finally:
            os.close(fd)

    yield from descend(None, root, root, info)


def measure(path: Path, *, seen: set[_Inode] | None = None) -> dict[str, int]:
    """Count each inode once, optionally across successive prefix measurements."""
    found = set()
    allocated = logical = files = 0
    for info in _entries(_root(path), _mounts()):
        key = info.st_dev, info.st_ino
        if key in found or (seen is not None and key in seen):
            continue
        if seen is not None or info.st_nlink > 1:
            found.add(key)
        allocated += info.st_blocks * 512
        logical += info.st_size
        files += not stat.S_ISDIR(info.st_mode)
    if seen is not None:
        seen.update(found)
    return {"bytes": allocated, "logical_bytes": logical, "files": files}


def reclaimable(paths: Iterable[Path]) -> int:
    """Estimate allocated bytes released when all names of an inode disappear."""
    mounts = _mounts()
    # Disjoint trees let us count hard links without retaining every file path.
    roots = {_root(path) for path in paths}
    links: dict[_Inode, int] = {}
    total = 0
    for root in roots:
        if str(root) in mounts:
            raise OSError(errno.EXDEV, "Cannot reclaim a mount point", str(root))
        if any(parent in roots for parent in root.parents):
            continue
        for info in _entries(root, mounts):
            if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
                key = info.st_dev, info.st_ino
                links[key] = links.get(key, 0) + 1
                if links[key] < info.st_nlink:
                    continue
                del links[key]
            total += info.st_blocks * 512
    return total

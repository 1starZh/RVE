"""Best-effort CoW extent sharing between independently installed prefixes.

Only the kernel compares and remaps data. An old prefix can be dirty, even
while the ioctl runs. Never copy from it or replace an installed inode.
"""

import csv
import errno
import fcntl
import os
import stat
import struct
import sys
from contextlib import contextmanager
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryFile

from ..errors import Issue
from ..workspace import revisions
from . import store

# linux/fs.h: _IOWR(0x94, 54, struct file_dedupe_range), one destination.
_FIDEDUPERANGE = 0xC0189436
_RANGE = struct.Struct("=QQHHIqQQiI")
_UNSUPPORTED = {errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}
_CHUNK = 16 << 20
_MAX_BYTES = 8 << 30
_MAX_ROWS = 250_000


def report():
    return {"supported": None, "status": "idle", "files": 0, "bytes": 0}


def _dedupe(src, dst, offset, length):
    buf = bytearray(_RANGE.pack(offset, length, 1, 0, 0, dst, offset, 0, 0, 0))
    fcntl.ioctl(src, _FIDEDUPERANGE, buf)
    *_, accepted, status, _ = _RANGE.unpack(buf)
    if status == 1:  # FILE_DEDUPE_RANGE_DIFFERS
        return 0
    if status < 0:
        raise OSError(-status, os.strerror(-status))
    if status or not 0 < accepted <= length:
        raise OSError(errno.EIO, "Invalid dedupe result")
    return accepted


def _probe(prefix, stats):
    if sys.platform != "linux":
        stats.update(supported=False, status="unsupported")
        return
    try:
        # Probe the actual destination filesystem once, before walking RECORDs.
        with TemporaryFile(dir=prefix) as src, TemporaryFile(dir=prefix) as dst:
            for stream in (src, dst):
                stream.write(b"x" * 65536)
                stream.flush()
            if _dedupe(src.fileno(), dst.fileno(), 0, 65536):
                stats.update(supported=True, status="available")
            else:
                stats["status"] = "error"
    except OSError as error:
        if error.errno in _UNSUPPORTED:
            stats.update(supported=False, status="unsupported")
        else:
            stats["status"] = "error"


def _donors(root, state, record):
    # Look at the previous build and the parent first. Use one donor per wheel
    # and cap history lookups independent of the lifetime of the workspace.
    active = state["active"]
    first = (active.get(record["name"]), (record.get("parent") or {}).get("revision"))
    candidates = chain(first, active.values(), reversed(state["prefixes"]))
    remaining = set(record["wheels"])
    seen = set()
    for rid in islice(candidates, 64):
        if not remaining:
            return
        if not isinstance(rid, str) or rid in seen:
            continue
        seen.add(rid)
        try:
            donor = store.prefix(root, state, rid)
            if not donor.is_dir():
                continue
            old = revisions.load(root, donor.parent.name, rid)
            if old["target"] != record["target"]:
                continue
            for name in sorted(remaining.intersection(old["wheels"])):
                wheel = record["wheels"][name]
                if old["wheels"][name]["sha256"] == wheel["sha256"]:
                    remaining.remove(name)
                    yield donor, wheel
        except (Issue, OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # A stale or corrupt historical entry is never required.


@contextmanager
def _regular(root, path, *, writable=False):
    # Pin each directory while opening the next component. O_NOFOLLOW on
    # the final file alone would still allow a redirected package directory.
    parts = path.relative_to(root).parts
    if not parts or ".." in parts or len(parts) > 64:
        raise ValueError("Unsafe path")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        # Pin the inode without opening a potential FIFO or device for I/O.
        handle = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected an independent regular file")
        fd = os.open(f"/proc/self/fd/{handle}", os.O_RDWR if writable else os.O_RDONLY)
    finally:
        os.close(handle)
    try:
        yield fd, info
    finally:
        os.close(fd)


def _rows(root, site, wheel):
    distribution, version, _ = wheel["filename"].split("-", 2)
    path = site / f"{distribution}-{version}.dist-info/RECORD"
    with _regular(root, path) as (fd, info):
        if info.st_size > 16 << 20:
            raise ValueError("Large RECORD")
        with open(fd, encoding="utf-8", newline="", closefd=False) as stream:
            yield from csv.reader(stream)


def _share(root, src, dst, size, stats):
    with _regular(root, src) as (old, a), _regular(root, dst, writable=True) as (new, b):
        if a.st_dev != b.st_dev or a.st_ino == b.st_ino or a.st_size != size or b.st_size != size:
            return
        offset = 0
        while offset < size:
            accepted = _dedupe(old, new, offset, min(_CHUNK, size - offset))
            if not accepted:
                break
            if offset == 0:
                stats["files"] += 1
            stats["bytes"] += accepted
            offset += accepted


def installed(root, state, record, prefix, stats):
    """Attempt bounded sharing for a fresh installation, before activation."""
    if stats["status"] in ("unsupported", "error"):
        return
    version = ".".join(record["target"]["version"].split(".")[:2])
    site = Path(f"lib/python{version}/site-packages")
    rows, budget = _MAX_ROWS, _MAX_BYTES
    seen = set()
    for donor, wheel in _donors(root, state, record):
        if stats["status"] == "idle":
            _probe(prefix, stats)
            if not stats["supported"]:
                return
        try:
            for name, digest, length in _rows(root, prefix / site, wheel):
                rows -= 1
                if rows < 0:
                    stats["status"] = "partial"
                    return
                size = int(length or "0")
                if not digest or size < 4096:
                    continue
                rel = Path(name)
                if rel.is_absolute() or ".." in rel.parts or rel in seen:
                    continue
                seen.add(rel)
                budget -= size
                if budget < 0:
                    stats["status"] = "partial"
                    return
                try:
                    _share(root, donor / site / rel, prefix / site / rel, size, stats)
                except (ValueError, OSError):
                    stats["status"] = "partial"
        except (ValueError, OSError, csv.Error):
            stats["status"] = "partial"

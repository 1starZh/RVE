import errno
import fcntl
import os
import shutil
import struct
import sys
from types import SimpleNamespace

import pytest
from wheelhouse import make_wheel

from env_management.resolution import planner, publish, sync
from env_management.storage import store
from env_management.workspace import manifest, revisions

VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"
SITE = f"lib/python{VERSION}/site-packages"
PAYLOAD = "#" + "x" * 8191
OPTIONS = SimpleNamespace(yes=True, locked=False, offline=False, wheelhouse=None)


@pytest.fixture
def workspace(project, wheels):
    make_wheel(wheels, "demo-lib", "1.0", modules={"demo/data.py": PAYLOAD})
    (project / "rve.toml").write_text(
        f'schema=1\n[env.base]\npython="{VERSION}"\nadd=["demo-lib"]\n[env.child]\nextends="base"\n'
    )
    return project


def _prefix(root, name):
    state = store.state(root)
    return store.prefix(root, state, state["active"][name])


def _compare(src, op, buf):
    # Linux file_dedupe_range with a single file_dedupe_range_info.
    assert op == 0xC0189436
    offset, length, count, reserved, dst, pos = struct.unpack_from("=QQIIqQ", buf)
    assert (count, reserved, pos) == (1, 0, offset)
    assert not os.path.sameopenfile(src, dst)
    same = os.pread(src, length, offset) == os.pread(dst, length, pos)
    struct.pack_into("=Qi", buf, 40, length if same else 0, 0 if same else 1)
    return 0


def test_sync_and_rebuild_copy_isolation_on_host_filesystem(workspace):
    result = sync.sync(workspace, OPTIONS)
    a = _prefix(workspace, "base") / SITE / "demo/data.py"
    b = _prefix(workspace, "child") / SITE / "demo/data.py"
    assert not a.samefile(b) and not a.is_symlink() and not b.is_symlink()
    b.write_text("changed")
    assert a.read_text() == PAYLOAD
    reuse = result["reuse"]
    if reuse["supported"]:
        assert (reuse["files"], reuse["bytes"]) == (1, 8192)
    else:
        assert reuse == {"supported": False, "status": "unsupported", "files": 0, "bytes": 0}
    assert sync.sync(workspace, OPTIONS)["reuse"]["status"] == "idle"


@pytest.mark.parametrize("per_destination", [True, False])
def test_unsupported_short_circuits_entire_batch(workspace, monkeypatch, per_destination):
    with (workspace / "rve.toml").open("a") as f:
        f.write('[env.sibling]\nextends="base"\n')
    calls = []

    def unsupported(src, op, buf):
        calls.append(os.fstat(src).st_nlink)
        if per_destination:
            struct.pack_into("=i", buf, 48, -errno.EOPNOTSUPP)
            return 0
        raise OSError(errno.ENOTTY, "no ioctl")

    monkeypatch.setattr(fcntl, "ioctl", unsupported)
    result = sync.sync(workspace, OPTIONS)
    assert result["reuse"]["status"] == "unsupported"
    assert calls == [0]  # Only anonymous probe files, once across all new builds.
    assert len(result["built"]) == 3


def test_sync_restore_and_pip_share_only_unchanged_ranges(workspace, monkeypatch, wheels):
    monkeypatch.setattr(fcntl, "ioctl", _compare)
    reuse = sync.sync(workspace, OPTIONS)["reuse"]
    assert reuse == {"supported": True, "status": "available", "files": 1, "bytes": 8192}

    child = _prefix(workspace, "child")
    base = _prefix(workspace, "base") / SITE / "demo/data.py"
    base.write_text("!" * 8192)
    base.chmod(0o444)
    shutil.rmtree(child)
    state = store.state(workspace)
    record = revisions.read(workspace, "child")
    report = publish.report()
    rebuilt = publish.ensure(workspace, state, record, stats=report)
    assert (rebuilt / SITE / "demo/data.py").read_text() == PAYLOAD
    assert report["reuse"]["supported"] and report["reuse"]["files"] == 0
    assert base.read_text() == "!" * 8192 and base.stat().st_mode & 0o777 == 0o444
    assert store.digest(record) == state["active"]["child"]
    store.commit_state(workspace, state)

    make_wheel(wheels, "extra", "1.0")
    with (workspace / "rve.toml").open("a") as f:
        f.write('add=["extra"]\n')
    batch = planner.prepare(manifest.load(workspace), "child")
    state, report, _ = publish.build_batch(workspace, batch, use_pip=True)
    new = store.prefix(workspace, state, state["active"]["child"]) / SITE / "demo/data.py"
    assert report["reuse"] == reuse
    assert not new.samefile(rebuilt / SITE / "demo/data.py")
    new.write_text("independent")
    assert (rebuilt / SITE / "demo/data.py").read_text() == PAYLOAD


@pytest.fixture
def pair(project):
    record = {
        "name": "base",
        "target": {"version": VERSION},
        "wheels": {
            "demo": {"filename": "demo-1-py3-none-any.whl", "sha256": "a" * 64, "version": "1"}
        },
    }
    rid = revisions.save(project, record)
    state = store.state(project)
    state["prefixes"][rid] = ".rve/prefixes/base/old"
    state["active"]["base"] = rid
    src = store.prefix(project, state, rid) / SITE
    prefix = project / ".rve/prefixes/base/new"
    dst = prefix / SITE
    for site in src, dst:
        (site / "demo-1.dist-info").mkdir(parents=True)
        (site / "demo-1.dist-info/RECORD").write_text("demo.py,sha256=ignored,8192\n")
        (site / "demo.py").write_text(PAYLOAD)
    return project, state, record, prefix, src, dst


@pytest.mark.parametrize("case", ["digest", "src_symlink", "dst_symlink", "traversal", "hardlink"])
def test_untrusted_candidates_skipped(pair, monkeypatch, case):
    from env_management.storage import reuse

    root, state, record, prefix, src, dst = pair
    monkeypatch.setattr(fcntl, "ioctl", _compare)
    if case == "digest":
        record["wheels"]["demo"]["sha256"] = "b" * 64
    elif case == "traversal":
        for site in src, dst:
            (site / "demo.py").rename(site.parent / "outside")
        (dst / "demo-1.dist-info/RECORD").write_text("../outside,sha256=ignored,8192\n")
    elif case == "hardlink":
        os.link(src / "demo.py", root / "outside")
    else:
        site = src if case == "src_symlink" else dst
        site.rename(root / "outside")
        site.symlink_to(root / "outside", target_is_directory=True)
    stats = publish.report()["reuse"]
    reuse.installed(root, state, record, prefix, stats)
    assert stats["files"] == stats["bytes"] == 0


def test_partial_kernel_acceptance_and_error_count_only_actual_bytes(pair, monkeypatch):
    from env_management.storage import reuse

    root, state, record, prefix, _, _ = pair

    def partial(src, op, buf):
        if not os.fstat(src).st_nlink:
            return _compare(src, op, buf)
        if struct.unpack_from("=Q", buf)[0] == 0:
            struct.pack_into("=Qi", buf, 40, 4096, 0)
        else:
            struct.pack_into("=Qi", buf, 40, 0, -errno.EIO)
        return 0

    monkeypatch.setattr(fcntl, "ioctl", partial)
    stats = publish.report()["reuse"]
    reuse.installed(root, state, record, prefix, stats)
    assert stats == {"supported": True, "status": "partial", "files": 1, "bytes": 4096}


def test_probe_error_is_nonfatal_and_distinct_from_unsupported(pair, monkeypatch):
    from env_management.storage import reuse

    def blocked(*args):
        raise OSError(errno.EPERM, "denied")

    monkeypatch.setattr(fcntl, "ioctl", blocked)
    stats = publish.report()["reuse"]
    reuse.installed(*pair[:4], stats)
    assert stats == {"supported": None, "status": "error", "files": 0, "bytes": 0}


def test_multichunk_and_repeated_rows_count_each_file_once(pair, monkeypatch):
    from env_management.storage import reuse

    root, state, record, prefix, _, dst = pair
    path = dst / "demo-1.dist-info/RECORD"
    path.write_text(path.read_text() * 2)
    monkeypatch.setattr(fcntl, "ioctl", _compare)
    monkeypatch.setattr(reuse, "_CHUNK", 4096)
    stats = publish.report()["reuse"]
    reuse.installed(root, state, record, prefix, stats)
    assert (stats["files"], stats["bytes"]) == (1, 8192)


def test_avoid_opening_nonregular_source(pair, monkeypatch):
    from env_management.storage import reuse

    root, state, record, prefix, src, _ = pair
    old = src / "demo.py"
    old.unlink()
    os.mkfifo(old)
    real_open = os.open

    def guard(name, flags, *args, **kwargs):
        if name == "demo.py" and not flags & os.O_PATH:
            pytest.fail("must not open a FIFO for reading")
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", guard)
    monkeypatch.setattr(fcntl, "ioctl", _compare)
    stats = publish.report()["reuse"]
    reuse.installed(root, state, record, prefix, stats)
    assert stats["files"] == 0

import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event

import pytest
from wheelhouse import make_wheel

from env_management.backends.targets import Source, Target
from env_management.storage import artifacts


@pytest.fixture
def cache(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    local = make_wheel(tmp_path / "wheels", "demo", "1.0")
    source = Source(tmp_path / "workspace-secret", "test", "wheelhouse", str(local.parent))
    source.root.mkdir()
    target = Target(tmp_path / "python", {"version": "3.11.9"}, ("py3-none-any",))
    wheel = {
        "version": "1.0",
        "filename": local.name,
        "sha256": hashlib.sha256(local.read_bytes()).hexdigest(),
    }
    return source, target, local, wheel


def test_clean_only_own_unprotected_wheels(cache, tmp_path):
    source, target, local, wheel = cache
    artifacts.import_wheel(local, target, source)
    path = artifacts.path_for(wheel)
    alias = tmp_path / "alias"
    alias.symlink_to(source.root)
    assert artifacts.clean_cache(tmp_path, set(), apply=True)["count"] == 0
    assert artifacts.clean_cache(alias, {wheel["sha256"]}, apply=True)["count"] == 0
    preview = artifacts.clean_cache(alias, set())
    assert preview == {
        "count": 1,
        "bytes": path.stat().st_blocks * 512,
        "files": [local.name],
        "shared": 0,
        "released": 0,
    }
    assert path.read_bytes() == local.read_bytes()
    (sidecar,) = set(path.parent.iterdir()) - {path}
    assert b"workspace-secret" not in sidecar.read_bytes()
    assert artifacts.clean_cache(source.root, set(), apply=True) == preview
    assert not path.exists() and not sidecar.exists()
    assert local.exists()
    assert artifacts.clean_cache(source.root, set(), apply=True)["count"] == 0


@pytest.mark.parametrize("hit", ["exact", "hash", "import"])
def test_shared_wheel_survives_until_last_workspace_releases(cache, hit):
    source, target, local, wheel = cache
    other = replace(source, root=source.root.with_name("other"))
    artifacts.fetch({"demo": wheel}, target, source)
    if hit == "import":
        artifacts.import_wheel(local, target, other)
    elif hit == "hash":
        lock = {"demo": {"version": "1.0", "hashes": [wheel["sha256"]]}}
        artifacts.fetch(lock, target, other)
    else:
        local.unlink()
        artifacts.fetch({"demo": wheel}, target, other)
    preview = artifacts.clean_cache(source.root, set())
    assert preview == {"count": 0, "bytes": 0, "files": [], "shared": 1, "released": 0}
    assert artifacts.clean_cache(other.root, set()) == preview
    assert artifacts.clean_cache(source.root, set(), apply=True) == {**preview, "released": 1}
    assert artifacts.clean_cache(source.root, set(), apply=True)["released"] == 0
    assert artifacts.path_for(wheel).exists()
    assert artifacts.clean_cache(other.root, set(), apply=True)["files"] == [wheel["filename"]]


@pytest.mark.parametrize(
    "damage",
    [
        "legacy",
        "malformed",
        "symlink",
        "hardlink",
        "writable",
        "wheel_symlink",
        "wheel_hardlink",
        "mismatch",
        "directory_symlink",
    ],
)
def test_clean_preserves_unknown_or_unsafe_files(cache, tmp_path, damage):
    source, target, _local, wheel = cache
    artifacts.fetch({"demo": wheel}, target, source)
    path = artifacts.path_for(wheel)
    (sidecar,) = set(path.parent.iterdir()) - {path}
    external = tmp_path / "external"
    if damage == "legacy":
        sidecar.unlink()
        artifacts.fetch({"demo": wheel}, target, source)
        assert not sidecar.exists()
    elif damage == "malformed":
        sidecar.write_text("{}")
    elif damage == "writable":
        sidecar.chmod(0o666)
    elif damage == "directory_symlink":
        path.parent.rename(external)
        path.parent.symlink_to(external)
    elif damage == "mismatch":
        path.write_bytes(b"unverified")
    else:
        entry = path if damage.startswith("wheel_") else sidecar
        if damage.endswith("symlink"):
            entry.rename(external)
            entry.symlink_to(external)
        else:
            external.hardlink_to(entry)
    before = {p: p.read_bytes() for p in path.parent.iterdir()}
    assert artifacts.clean_cache(source.root, set(), apply=True)["count"] == 0
    assert before == {p: p.read_bytes() for p in path.parent.iterdir()}


def test_fetch_can_claim_after_scan_before_gc_takes_digest_lock(cache, monkeypatch):
    source, target, local, wheel = cache
    other = replace(source, root=source.root.with_name("other"))
    artifacts.fetch({"demo": wheel}, target, source)
    local.unlink()
    scanned = Event()
    proceed = Event()
    original = artifacts._digest_lock

    @contextmanager
    def pause_first(*args, **kwargs):
        if not scanned.is_set():
            scanned.set()
            assert proceed.wait(timeout=5)
        with original(*args, **kwargs):
            yield

    monkeypatch.setattr(artifacts, "_digest_lock", pause_first)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(artifacts.clean_cache, source.root, set(), apply=True)
        try:
            assert scanned.wait(timeout=5)
            artifacts.fetch({"demo": wheel}, target, other)
        finally:
            proceed.set()
        assert pending.result(timeout=5)["released"] == 1
    assert artifacts.path_for(wheel).exists()


def test_hashing_can_refresh_wheel_access_time(cache):
    import os

    source, target, local, wheel = cache
    artifacts.fetch({"demo": wheel}, target, source)
    path = artifacts.path_for(wheel)
    os.utime(path, (1, 2))
    assert artifacts.clean_cache(source.root, set(), apply=True)["files"] == [local.name]
    assert not path.exists()


def test_changed_record_during_verification_cannot_authorize_deletion(cache, monkeypatch):
    source, target, _local, wheel = cache
    artifacts.fetch({"demo": wheel}, target, source)
    path = artifacts.path_for(wheel)
    (sidecar,) = set(path.parent.iterdir()) - {path}
    check = artifacts._check_file

    def invalidate(*args, **kwargs):
        size = check(*args, **kwargs)
        sidecar.write_text("invalid")
        return size

    monkeypatch.setattr(artifacts, "_check_file", invalidate)
    assert artifacts.clean_cache(source.root, set(), apply=True)["count"] == 0
    assert path.exists()
    assert sidecar.read_text() == "invalid"

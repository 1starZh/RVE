import errno

import pytest

from env_management.storage import disk


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    return root


def allocated(*paths):
    return sum(path.lstat().st_blocks * 512 for path in paths)


def test_sparse_file_and_hardlinks_count_once_including_directories(tree):
    sub = tree / "sub"
    sub.mkdir()
    data = sub / "data"
    with data.open("wb") as stream:
        stream.truncate(8 * 1024**2)
    (tree / "alias").hardlink_to(data)

    assert disk.measure(tree) == {
        "bytes": allocated(tree, sub, data),
        "logical_bytes": tree.stat().st_size + sub.stat().st_size + 8 * 1024**2,
        "files": 1,
    }


def test_symlinks_count_the_link_without_entering_target(tree):
    root = tree / "root"
    root.mkdir()
    (tree / "outside").write_bytes(b"x" * 8192)
    link = root / "loop"
    link.symlink_to(tree)
    broken = root / "broken"
    broken.symlink_to("missing")

    assert disk.measure(root)["bytes"] == allocated(root, link, broken)
    assert disk.measure(root)["files"] == 2
    assert disk.measure(link)["logical_bytes"] == link.lstat().st_size


def test_shared_seen_deduplicates_across_prefixes(tree):
    one = tree / "one"
    two = tree / "two"
    one.mkdir()
    two.mkdir()
    data = one / "data"
    data.write_bytes(b"abc")
    (two / "data").hardlink_to(data)
    seen = set()

    assert disk.measure(one, seen=seen)["bytes"] == allocated(one, data)
    assert disk.measure(two, seen=seen)["bytes"] == allocated(two)
    assert disk.measure(one, seen=seen)["bytes"] == 0


def test_reclaimable_requires_all_hardlinks_even_for_repeated_or_nested_paths(tree):
    root = tree / "root"
    root.mkdir()
    data = root / "data"
    data.write_bytes(b"x" * 8192)
    alias = tree / "alias"
    alias.hardlink_to(data)

    assert disk.reclaimable([root, root, data]) == allocated(root)
    assert disk.reclaimable([root, alias]) == allocated(root, data)
    assert disk.reclaimable([data, tree]) == allocated(tree, root, data)


def test_nested_same_device_mount_is_refused(tree, monkeypatch):
    mount = tree / "other mount"
    mount.mkdir()
    info = tree / "mountinfo"
    escaped = str(mount).replace(" ", r"\040")
    info.write_text(f"22 21 8:1 /other {escaped} rw - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(disk, "_MOUNTINFO", info)

    for call in (lambda: disk.measure(tree), lambda: disk.reclaimable([tree])):
        with pytest.raises(OSError) as exc:
            call()
        assert exc.value.errno == errno.EXDEV


def test_missing_root_is_not_silently_empty(tree):
    with pytest.raises(FileNotFoundError):
        disk.measure(tree / "missing")


@pytest.mark.parametrize("size, label", [(0, "0 B"), (1536, "1.5 KiB"), (1024**3, "1.0 GiB")])
def test_human_uses_iec_units(size, label):
    assert disk.human(size) == label


def test_failed_measure_leaves_shared_seen_usable_for_retry(tree, monkeypatch):
    mount = tree / "mount"
    mount.mkdir()
    info = tree / "mountinfo"
    info.write_text(f"22 21 8:1 /other {mount} rw - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(disk, "_MOUNTINFO", info)
    seen = set()
    with pytest.raises(OSError):
        disk.measure(tree, seen=seen)
    info.write_text("")
    assert disk.measure(tree, seen=seen)["bytes"] == allocated(tree, mount, info)


def test_reclaimable_rejects_mount_at_cleanup_root(tree, monkeypatch):
    info = tree / "mountinfo"
    info.write_text(f"22 21 8:1 /other {tree} rw - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(disk, "_MOUNTINFO", info)
    with pytest.raises(OSError) as exc:
        disk.reclaimable([tree])
    assert exc.value.errno == errno.EXDEV


def test_check_mounts_rejects_exact_mounts_including_escaped_paths(tree, monkeypatch):
    mount = tree / "mounted dir"
    mount.mkdir()
    info = tree / "mountinfo"
    escaped = str(mount).replace(" ", r"\040")
    info.write_text(f"22 21 8:1 /other {escaped} rw - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(disk, "_MOUNTINFO", info)
    disk.check_mounts([tree, tree / "missing"])
    with pytest.raises(OSError) as exc:
        disk.check_mounts([tree, mount])
    assert exc.value.errno == errno.EXDEV
    assert exc.value.filename == str(mount)


def test_reclaimable_normalizes_parent_references_before_deduplication(tree):
    child = tree / "child"
    child.mkdir()
    data = tree / "data"
    data.write_bytes(b"x" * 8192)
    (tree.parent / "outside").hardlink_to(data)
    assert disk.reclaimable([data, child / ".."]) == allocated(tree, child)

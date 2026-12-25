import hashlib
import json
from pathlib import Path

import pytest

from env_management.errors import Issue
from env_management.storage import store
from env_management.workspace import revisions


@pytest.fixture
def published(tmp_path, monkeypatch):
    root = tmp_path / "project with spaces"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    state = store.state(root)
    state["generation"] = 3
    data = b"cached wheel"
    sha256 = hashlib.sha256(data).hexdigest()
    wheel = home / ".local/share/rve/artifacts/sha256" / sha256 / "camera-1-py3-none-any.whl"
    wheel.parent.mkdir(parents=True)
    wheel.write_bytes(data)
    wheel.chmod(0o600)
    for directory in wheel.parents:
        directory.chmod(0o700)
        if directory == home:
            break

    def record(name, *, parent=None, build="first", active=True):
        data = {
            "name": name,
            "parent": parent,
            "source": "local",
            "uv": "uv 1.0.0",
            "effective": {"python": "3.12", "requirements": {}, "excluded": [], "origins": {}},
            "target": {"version": "3.12.15"},
            "imports": [],
            "edges": {"camera": []},
            "declaration": hashlib.sha256(build.encode()).hexdigest(),
            "wheels": {"camera": {"filename": wheel.name, "sha256": sha256, "version": "1"}},
        }
        rev_id = revisions.save(root, data)
        prefix = Path(".rve/prefixes") / name / build
        (root / prefix).mkdir(parents=True)
        state["prefixes"][rev_id] = str(prefix)
        if active:
            state["active"][name] = rev_id
        return rev_id, root / prefix

    return root, state, wheel, record


def test_restores_missing_views_with_relative_links_to_shared_wheel(published):
    from env_management.storage.views import render_links

    root, state, wheel, record = published
    parent, first_prefix = record("parent")
    _, child_prefix = record("child", parent={"name": "parent", "revision": parent})
    view = render_links(root, state)
    assert view == root / ".rve/views/3"
    paths = [(view / "parent", first_prefix), (view / "parent/child", child_prefix)]
    for directory, expected in paths:
        assert not directory.is_symlink()
        assert (directory / "@env").resolve(strict=True) == expected
        link = directory / "@wheels" / wheel.name
        assert not link.readlink().is_absolute()
        assert link.resolve(strict=True) == wheel

    (view / "parent/child/@env").unlink()
    assert render_links(root, state) == view
    assert (view / "parent/child/@env").resolve(strict=True) == child_prefix


def test_places_children_under_saved_historical_parent(published):
    from env_management.storage.views import render_links

    root, state, _, record = published
    old_parent, old_prefix = record("parent")
    _, new_prefix = record("parent", build="second")
    _, child_prefix = record("child", parent={"name": "parent", "revision": old_parent})
    view = render_links(root, state)

    historic = view / f"parent@{old_parent}"
    assert (historic / "@env").resolve(strict=True) == old_prefix
    assert (historic / "child/@env").resolve(strict=True) == child_prefix
    assert (view / "parent/@env").resolve(strict=True) == new_prefix


def test_displays_historical_parent_without_a_local_build(published):
    from env_management.storage.views import render_links

    root, state, _, record = published
    old_parent, old_prefix = record("parent", active=False)
    del state["prefixes"][old_parent]
    old_prefix.rmdir()
    _, child_prefix = record("child", parent={"name": "parent", "revision": old_parent})

    view = render_links(root, state)
    historic = view / f"parent@{old_parent}"
    assert json.loads((historic / "@revision.json").read_text())["revision"] == old_parent
    assert not (historic / "@env").is_symlink()
    assert (historic / "child/@env").resolve(strict=True) == child_prefix


def test_external_parent_has_record_without_prefix_link(published):
    from env_management.storage.views import render_links

    root, state, _, record = published
    fingerprint = "e" * 64
    _, child_prefix = record("child", parent={"name": "external", "external": fingerprint})
    view = render_links(root, state)

    external = view / "external"
    assert fingerprint in json.dumps(json.loads((external / "@external.json").read_text()))
    assert not (external / "@env").is_symlink()
    assert (external / "child/@env").resolve(strict=True) == child_prefix


def test_registered_external_root_is_visible_before_a_child_is_published(published, tmp_path):
    from env_management.storage.views import render_links

    root, state, _, _ = published
    inventory = {"python": "3.12.15", "distributions": []}
    fingerprint = store.digest(inventory)
    store.write_json(
        root / ".rve/external/registered.json",
        {
            "prefix": str(tmp_path / "unavailable Conda prefix"),
            "inventory": inventory,
            "fingerprint": fingerprint,
        },
    )

    external = render_links(root, state) / "registered"
    marker = json.loads((external / "@external.json").read_text())
    assert marker["registered"] == fingerprint
    assert not (external / "@env").is_symlink()


@pytest.mark.parametrize("destination", ["external", "cycle"])
def test_replaces_tampered_view_link_without_following_it(published, tmp_path, destination):
    from env_management.storage.views import render_links

    root, state, _, record = published
    _, prefix = record("parent")
    view = render_links(root, state)
    link = view / "parent/@env"
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "preserve"
    marker.touch()
    link.unlink()
    link.symlink_to(outside if destination == "external" else "@env")

    assert render_links(root, state) == view
    assert link.resolve(strict=True) == prefix
    assert marker.is_file()


def test_rejects_symlinked_view_directory_without_writing_outside(published, tmp_path):
    from env_management.storage.views import render_links

    root, state, _, record = published
    record("parent")
    views = root / ".rve/views"
    outside = tmp_path / "outside"
    outside.mkdir()
    views.symlink_to(outside, target_is_directory=True)
    with pytest.raises(Issue):
        render_links(root, state)
    assert list(outside.iterdir()) == []


def test_rejects_symlinked_prefix_destination(published, tmp_path):
    from env_management.storage.views import render_links

    root, state, _, record = published
    _, prefix = record("parent")
    prefix.rmdir()
    prefix.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(Issue):
        render_links(root, state)


def test_rejects_symlinked_cache_artifact(published, tmp_path):
    from env_management.storage.views import render_links

    root, state, wheel, record = published
    record("parent")
    outside = tmp_path / wheel.name
    outside.write_bytes(wheel.read_bytes())
    wheel.unlink()
    wheel.symlink_to(outside)
    with pytest.raises(Issue):
        render_links(root, state)
    assert outside.is_file()


def test_rejects_cycle_in_resolved_revision_ancestry(published, monkeypatch):
    from env_management.storage.views import render_links

    root, state, _, record = published
    rev_id, _ = record("loop")
    # A verified content-addressed record cannot practically be made to name itself.
    saved = revisions.load(root, "loop", rev_id)
    saved["parent"] = {"name": "loop", "revision": rev_id}
    monkeypatch.setattr(revisions, "load", lambda *_: saved)
    with pytest.raises(Issue, match="环"):
        render_links(root, state)

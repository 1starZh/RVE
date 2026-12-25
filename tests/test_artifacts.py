import errno
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.message import Message
from pathlib import Path
from threading import Event, Lock
from urllib.error import URLError

import pytest
from wheelhouse import make_wheel

from env_management.backends.targets import Source, Target
from env_management.errors import Issue
from env_management.storage import artifacts


@pytest.fixture
def local(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    repository = tmp_path / "repository"
    repository.mkdir()
    target = Target(
        path=tmp_path / "python",
        tags=("cp311-cp311-manylinux_2_17_x86_64", "py3-none-any"),
        identity={"version": "3.11.9"},
    )
    source = Source(
        root=tmp_path / "project", id="test", kind="wheelhouse", location=str(repository)
    )
    return home, repository, target, source


def private_tree(path, home):
    for parent in reversed([path, *path.parents]):
        if parent.is_relative_to(home) and not parent.exists():
            parent.mkdir(mode=0o700)


def locked(path):
    return {
        "version": "1.0",
        "filename": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def allowed(*wheels):
    return {"demo": {"version": "1.0", "hashes": [wheel["sha256"] for wheel in wheels]}}


def cache_entry(home, wheel):
    return home / ".local/share/rve/artifacts/sha256" / wheel["sha256"] / wheel["filename"]


def test_two_projects_publish_one_verified_file(local, monkeypatch):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    wheel = locked(path)
    length = path.stat().st_size
    other = replace(source, root=home.parent / "other")
    started = Event()
    released = Event()
    reads = []
    mutex = Lock()
    open_file = Path.open

    def count_open(self, *args, **kwargs):
        if self == path:
            with mutex:
                reads.append(self)
            started.set()
            assert released.wait(timeout=5)
        return open_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_open)
    counts = [{}, {}]
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(artifacts.fetch, allowed(wheel), target, source, stats=counts[0])
        try:
            assert started.wait(timeout=5)
            second = executor.submit(
                artifacts.fetch, allowed(wheel), target, other, stats=counts[1]
            )
            assert not cache_entry(home, wheel).exists()
            assert artifacts.info(verify=True)["count"] == 0
        finally:
            released.set()
        assert first.result(timeout=5) == second.result(timeout=5) == {"demo": wheel}
    assert reads == [path]
    assert counts == [
        {"hits": 0, "fetched": 1, "fetched_bytes": length, "reused_bytes": 0},
        {"hits": 1, "fetched": 0, "fetched_bytes": 0, "reused_bytes": length},
    ]
    assert artifacts.info(verify=True) == {"count": 1, "bytes": length, "issues": []}


def test_users_and_distinct_hashes_are_isolated(local, monkeypatch):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    first = locked(path)
    assert artifacts.fetch(allowed(first), target, source) == {"demo": first}

    with path.open("ab") as file:
        file.write(b"different distribution bytes")
    second = locked(path)
    assert artifacts.fetch(allowed(second), target, source) == {"demo": second}
    assert artifacts.info(verify=True)["count"] == 2
    assert cache_entry(home, first).read_bytes() != cache_entry(home, second).read_bytes()

    another = home.parent / "another-home"
    another.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(another))
    assert artifacts.info()["count"] == 0
    stats = {}
    assert artifacts.fetch(allowed(second), target, source, stats=stats) == {"demo": second}
    assert stats["fetched"] == 1
    assert cache_entry(another, second).read_bytes() == cache_entry(home, second).read_bytes()


def test_tag_priority_and_exact_restore(local):
    _, repository, target, source = local
    native = locked(make_wheel(repository, "demo", "1.0", tag=target.tags[0]))
    portable = locked(make_wheel(repository, "demo", "1.0"))
    incompatible = locked(make_wheel(repository, "demo", "1.0", tag="cp312-cp312-win_amd64"))
    assert artifacts.fetch(allowed(portable, native, incompatible), target, source) == {
        "demo": native
    }
    assert artifacts.fetch(allowed(portable), target, source) == {"demo": portable}
    assert artifacts.fetch({"demo": portable}, target, source) == {"demo": portable}
    with pytest.raises(Issue, match="compatible"):
        artifacts.fetch({"demo": incompatible}, target, source)
    with pytest.raises(Issue):
        artifacts.fetch(allowed(incompatible), target, source)


def test_bad_source_file_does_not_publish(local):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    path.write_bytes(b"corrupt")
    with pytest.raises(Issue, match="SHA-256"):
        artifacts.fetch({"demo": record}, target, source)
    assert not cache_entry(home, record).exists()
    assert artifacts.info()["count"] == 0


def test_corrupt_cached_wheel_is_reported_and_preserved(local):
    home, repository, target, source = local
    record = locked(make_wheel(repository, "demo", "1.0"))
    artifacts.fetch(allowed(record), target, source)
    cached = cache_entry(home, record)
    cached.write_bytes(b"changed")
    assert artifacts.info(verify=True)["issues"][0]["sha256"] == record["sha256"]
    with pytest.raises(Issue, match="SHA-256"):
        artifacts.fetch(allowed(record), target, source)
    assert cached.read_bytes() == b"changed"


@pytest.mark.parametrize("dangling", [False, True])
def test_cache_rejects_forged_links(local, dangling):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    cached = cache_entry(home, record)
    private_tree(cached.parent, home)
    cached.symlink_to(path.with_suffix(".missing") if dangling else path)
    with pytest.raises(Issue, match="regular|symlink"):
        artifacts.fetch(allowed(record), target, source)
    with pytest.raises(Issue, match="regular|symlink"):
        artifacts.stage({"demo": record}, home.parent / "stage")
    assert artifacts.info(verify=True)["issues"][0]["sha256"] == record["sha256"]


def test_cache_rejects_symlink_directory_and_traversal(local):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    cached = cache_entry(home, record)
    private_tree(cached.parent.parent, home)
    cached.parent.symlink_to(repository, target_is_directory=True)
    with pytest.raises(Issue, match="directory"):
        artifacts.fetch(allowed(record), target, source)
    with pytest.raises(Issue, match="filename"):
        artifacts.path_for({**record, "filename": "../" + path.name})


def test_stage_links_and_verified_copy_fallback(local, monkeypatch):
    _, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    fetched = artifacts.fetch(allowed(record), target, source)
    directory = artifacts.stage(fetched, repository.parent / "stage")
    link = directory / path.name
    assert link.is_symlink()
    assert not os.path.isabs(link.readlink())
    assert link.resolve() == artifacts.path_for(record)

    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "unsupported")

    monkeypatch.setattr(Path, "symlink_to", unsupported)
    with pytest.warns(RuntimeWarning, match="Copied"):
        directory = artifacts.stage(fetched, repository.parent / "copied")
    copy = directory / path.name
    assert not copy.is_symlink()
    assert copy.read_bytes() == path.read_bytes()


@pytest.mark.parametrize("media_type", ["application/vnd.pypi.simple.v1+json", "text/html"])
def test_index_uses_advertised_wheel_hash(local, monkeypatch, media_type):
    _, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    index = "https://index.example.test/simple"
    file_url = f"{index}/files/{path.name}"
    source = replace(source, kind="index", location=index)
    if media_type.endswith("+json"):
        listing = json.dumps(
            {
                "files": [
                    {
                        "filename": path.name,
                        "url": file_url,
                        "hashes": {"sha256": record["sha256"]},
                    }
                ]
            }
        ).encode()
    else:
        listing = f'<a href="../files/{path.name}#sha256={record["sha256"]}">demo</a>'.encode()

    requests = []

    def open_url(request, **kwargs):
        requests.append(request.full_url)
        if request.full_url == index + "/demo/":
            response = io.BytesIO(listing)
            response.headers = Message()
            response.headers["Content-Type"] = media_type
            response.geturl = lambda: request.full_url
            return response
        if request.full_url == file_url:
            return path.open("rb")
        pytest.fail(f"unexpected request to {request.full_url}")

    monkeypatch.setattr(artifacts, "urlopen", open_url)
    assert artifacts.fetch(allowed(record), target, source) == {"demo": record}
    assert artifacts.fetch(allowed(record), target, source) == {"demo": record}
    assert requests == [index + "/demo/", file_url, index + "/demo/"]


def test_index_failure_redacts_credentials(local, monkeypatch):
    _, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    source = replace(
        source, kind="index", location="https://author:secret@index.example.test/simple"
    )

    def open_url(request, **kwargs):
        assert request.full_url == "https://index.example.test/simple/demo/"
        assert request.get_header("Authorization")
        raise URLError(source.location)

    monkeypatch.setattr(artifacts, "urlopen", open_url)
    with pytest.raises(Issue, match="read the wheel index") as error:
        artifacts.fetch(allowed(record), target, source)
    assert "secret" not in str(error.value)
    assert error.value.source == source.id


def test_export_and_offline_restore_in_a_second_home(local, monkeypatch):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    artifacts.fetch(allowed(record), target, source)
    destination = home.parent / "export"
    lock_digest = "f" * 64
    entries = [{**record, "source": source.id}, {**record, "source": "mirror"}]
    exported = artifacts.export_wheels(entries, destination, lock_digest)
    assert exported == json.loads((destination / "manifest.json").read_text())
    assert exported["lock_digest"] == lock_digest
    assert exported["wheels"] == sorted(entries, key=lambda wheel: wheel["source"])
    assert (destination / path.name).read_bytes() == path.read_bytes()
    assert not (destination / path.name).is_symlink()

    another = home.parent / "another-home"
    another.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(another))
    assert artifacts.fetch(
        {"demo": record}, target, replace(source, location=str(destination))
    ) == {"demo": record}


def test_export_rejects_missing_and_same_filename_conflict(local):
    home, repository, target, source = local
    path = make_wheel(repository, "demo", "1.0")
    record = locked(path)
    missing = {**record, "sha256": "b" * 64}
    artifacts.fetch(allowed(record), target, source)
    destination = home.parent / "export"
    with pytest.raises(Issue, match="Missing"):
        artifacts.export_wheels([{**missing, "source": "mirror"}], destination, "f" * 64)
    assert not destination.exists()
    with pytest.raises(Issue, match="conflict"):
        artifacts.export_wheels(
            [{**record, "source": source.id}, {**missing, "source": "mirror"}],
            destination,
            "f" * 64,
        )
    assert not destination.exists()


def test_export_copy_failure_leaves_destination_absent(local, monkeypatch):
    home, repository, target, source = local
    record = locked(make_wheel(repository, "demo", "1.0"))
    artifacts.fetch(allowed(record), target, source)
    destination = home.parent / "export"

    def denied(_source, output):
        output.write_bytes(b"incomplete")
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(artifacts.shutil, "copyfile", denied)
    with pytest.raises(Issue, match="export"):
        artifacts.export_wheels([{**record, "source": source.id}], destination, "f" * 64)
    assert not destination.exists()
    assert not list(destination.parent.glob(".export.*"))

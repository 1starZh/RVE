import hashlib
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from wheelhouse import make_wheel

from env_management.backends import uv
from env_management.backends.targets import Source, identify, interpreter, source
from env_management.errors import Issue
from env_management.storage import artifacts


def effective(*requirements, excluded=()):
    return SimpleNamespace(
        requirements={entry.split("==")[0].split("[")[0]: entry for entry in requirements},
        excluded=excluded,
    )


@pytest.fixture
def offgrid(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    index = tmp_path / "wheels"
    camera_1 = make_wheel(index, "camera-sdk", "1.0")
    camera_2 = make_wheel(index, "camera-sdk", "2.0")
    make_wheel(index, "old-grasp", "1.0", ("camera-sdk<2",))
    make_wheel(index, "vision", "1.0", ("old-grasp==1.0",))
    root = tmp_path / "project"
    root.mkdir()
    return SimpleNamespace(
        source=Source(root, "test-wheels", "wheelhouse", str(index)),
        target=identify(Path(sys.executable)),
        camera_1=camera_1,
        camera_2=camera_2,
    )


def test_uv_version_is_observed():
    assert uv.version().startswith("uv ")


def test_solve_with_transitive_dependencies_and_hashes(offgrid):
    lock = uv.resolve(effective("old-grasp==1.0"), offgrid.target, offgrid.source, {})
    assert lock.keys() == {"old-grasp", "camera-sdk"}
    assert lock["camera-sdk"] == {
        "version": "1.0",
        "hashes": [hashlib.sha256(offgrid.camera_1.read_bytes()).hexdigest()],
    }
    assert not (offgrid.source.root / ".rve/prefixes").exists()


def test_keeps_preferences_where_compatible(offgrid):
    target, source = offgrid.target, offgrid.source
    assert (
        uv.resolve(effective("camera-sdk"), target, source, {"camera-sdk": "1.0"})["camera-sdk"][
            "version"
        ]
        == "1.0"
    )
    assert uv.resolve(effective("camera-sdk"), target, source, {})["camera-sdk"]["version"] == "2.0"
    assert (
        uv.resolve(effective("camera-sdk==2.0"), target, source, {"camera-sdk": "1.0"})[
            "camera-sdk"
        ]["version"]
        == "2.0"
    )


def test_no_forced_override(offgrid):
    with pytest.raises(Issue, match=r"(?s)UNSAT.*old-grasp") as failure:
        uv.resolve(
            effective("camera-sdk==2.0", "old-grasp==1.0"),
            offgrid.target,
            offgrid.source,
            {},
        )
    assert failure.value.code == 3
    assert not (offgrid.source.root / ".rve/prefixes").exists()


def test_excluded_transitive_package_reports_dependency_chain(offgrid):
    with pytest.raises(Issue, match=r"EXCLUDED_REQUIRED.*vision.*old-grasp.*camera-sdk"):
        uv.resolve(
            effective("vision", excluded=("camera-sdk",)), offgrid.target, offgrid.source, {}
        )


def test_missing_wheel_reports_source_issue(offgrid):
    with pytest.raises(Issue, match=r"(?s)MISSING_WHEEL.*camera-sdk"):
        uv.resolve(effective("camera-sdk==3.0"), offgrid.target, offgrid.source, {})


def test_bad_environment_and_config_do_not_affect_solver(offgrid, monkeypatch):
    root = offgrid.source.root
    (root / "uv.toml").write_text("invalid uv config")
    (root / ".python-version").write_text("9.0")
    monkeypatch.setenv("UV_CONSTRAINT", str(root / "missing-constraints"))
    monkeypatch.setenv("UV_NO_BINARY", ":all:")
    monkeypatch.setenv("UV_EXCLUDE", str(root / "missing-excludes"))
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://bad-index.invalid")
    monkeypatch.setenv("PYTHONPATH", str(root / "unrelated-path"))
    monkeypatch.setenv("PYTHONHOME", str(root / "unrelated-home"))
    monkeypatch.setenv("_PYTHON_HOST_PLATFORM", "linux-invalid")
    monkeypatch.setenv("_PYTHON_SYSCONFIGDATA_NAME", "missing_sysconfig")
    monkeypatch.setenv("VIRTUAL_ENV", str(root / "unrelated-venv"))
    monkeypatch.setenv("CONDA_PREFIX", str(root / "unrelated-conda"))
    assert identify(offgrid.target.path).identity == offgrid.target.identity
    assert (
        uv.resolve(effective("camera-sdk"), offgrid.target, offgrid.source, {})["camera-sdk"][
            "version"
        ]
        == "2.0"
    )


def test_broken_configured_interpreter_does_not_fall_back(offgrid):
    root = offgrid.source.root
    version = ".".join(map(str, sys.version_info[:2]))
    assert interpreter(root, version) == offgrid.target.path
    local = root / ".rve/local.toml"
    local.parent.mkdir()
    local.write_text(f'[python]\n"{version}" = "missing-python"\n')
    with pytest.raises(Issue, match="missing-python|interpreter"):
        interpreter(root, version)


def test_replaced_executable_changes_fingerprint(offgrid):
    base = offgrid.source.root
    (base / "lib").symlink_to(Path(sys.base_prefix) / "lib", target_is_directory=True)
    directory = base / "bin"
    directory.mkdir()
    copy = directory / offgrid.target.path.name
    shutil.copy2(offgrid.target.path, copy)
    first = identify(copy)
    with copy.open("ab") as binary:
        binary.write(b"synthetic interpreter build change")
    replacement = identify(copy)
    assert first.identity["fingerprint"] != replacement.identity["fingerprint"]
    assert first.identity["version"] == replacement.identity["version"]
    assert str(first.path) not in repr(first.identity)


def test_source_keeps_stable_id_and_resolves_local_location(offgrid):
    root = offgrid.source.root
    local = root / ".rve/local.toml"
    local.parent.mkdir()
    local.write_text('[source]\nid = "offline"\nkind = "wheelhouse"\nlocation = "../wheels"\n')
    assert source(root) == Source(root, "offline", "wheelhouse", offgrid.source.location)


def test_index_outage_is_redacted_and_not_unsat(offgrid, monkeypatch):
    index = "https://user:secret@pypi.example/simple?token=private-token"
    configured = Source(offgrid.source.root, "private", "index", index)

    def fail(command, **kwargs):
        assert "--default-index" in command
        assert index in command
        return subprocess.CompletedProcess(
            command, 2, "", f"error: Failed to fetch: `{index}/camera-sdk`\nConnection refused"
        )

    monkeypatch.setattr(uv.subprocess, "run", fail)
    with pytest.raises(Issue) as failure:
        uv.resolve(effective("camera-sdk"), offgrid.target, configured, {})
    message = str(failure.value)
    assert failure.value.code == 3
    assert "UNSAT" not in message
    assert "secret" not in message
    assert "private-token" not in message


def test_missing_uv_is_explicit(offgrid, monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(uv.sys, "executable", str(offgrid.source.root / "missing-python"))
    with pytest.raises(Issue, match="UV_MISSING"):
        uv.resolve(effective("camera-sdk"), offgrid.target, offgrid.source, {})


def test_install_uses_independent_copies(offgrid, monkeypatch):
    source, target = offgrid.source, offgrid.target
    lock = uv.resolve(effective("camera-sdk==1.0"), target, source, {})
    selected = artifacts.fetch(lock, target, source)
    wheel = artifacts.path_for(selected["camera-sdk"])
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    parent = source.root / ".rve/prefixes/parent/build"
    child = source.root / ".rve/prefixes/child/build"
    monkeypatch.setenv("UV_LINK_MODE", "symlink")
    uv.install(selected, parent, target, source)
    uv.install(selected, child, target, source)
    shutil.rmtree(source.root / ".rve/cache/uv")

    def module_file(prefix):
        output = subprocess.check_output(
            [prefix / "bin/python", "-I", "-c", "import camera_sdk; print(camera_sdk.__file__)"],
            text=True,
        )
        return Path(output.strip())

    child_module = module_file(child)
    parent_module = module_file(parent)
    assert child_module.is_relative_to(child) and parent_module.is_relative_to(parent)
    original = parent_module.read_bytes()
    child_module.write_text("changed = True\n")
    assert parent_module.read_bytes() == original
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == digest
    with pytest.raises(Issue, match="受管前缀"):
        uv.install(selected, parent, target, source)


def test_install_rejects_corrupt_wheel_before_creating_prefix(offgrid):
    source, target = offgrid.source, offgrid.target
    lock = uv.resolve(effective("camera-sdk==1.0"), target, source, {})
    selected = artifacts.fetch(lock, target, source)
    wheel = artifacts.path_for(selected["camera-sdk"])
    wheel.chmod(0o600)
    with wheel.open("ab") as stream:
        stream.write(b"corrupt")
    prefix = source.root / ".rve/prefixes/parent/build"
    with pytest.raises(Issue):
        uv.install(selected, prefix, target, source)
    assert not prefix.exists()


def test_empty_lock_creates_a_clean_environment(offgrid):
    source, target = offgrid.source, offgrid.target
    prefix = source.root / ".rve/prefixes/empty/build"
    assert uv.resolve(effective(), target, source, {}) == {}
    uv.install({}, prefix, target, source)
    assert (prefix / "bin/python").is_file()

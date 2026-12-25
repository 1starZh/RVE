"""Exercise interpreter provisioning without contacting a Python distribution server."""

import platform
import shutil
import sys
from pathlib import Path

import pytest

from env_management.backends import targets, uv
from env_management.errors import Issue

MINOR = f"3.{sys.version_info.minor}"
PATCH = platform.python_version()
PYTHON = Path(sys.executable).resolve()


@pytest.fixture
def managed(tmp_path, monkeypatch):
    """Only simulate the external uv operation. The interpreter probe runs for real."""
    monkeypatch.setenv("PATH", str(tmp_path))
    executable = tmp_path / "managed python"
    log = tmp_path / "requests"
    binary = tmp_path / "uv"
    binary.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path

here = Path(__file__).parent
executable = here / "managed python"
args = sys.argv[1:]
with (here / "requests").open("a") as stream:
    print(*args, file=stream)
if "find" in args and executable.exists():
    print(executable)
elif "install" in args and not executable.exists():
    executable.symlink_to({str(PYTHON)!r})
else:
    sys.exit(2)
"""
    )
    binary.chmod(0o755)
    monkeypatch.setattr(uv, "_binary", lambda: str(binary))
    return executable, log


@pytest.mark.parametrize("version", [MINOR, PATCH])
def test_missing_python_downloaded_once_and_reused(tmp_path, managed, version):
    executable, log = managed
    with pytest.raises(Issue, match=MINOR):
        targets.interpreter(tmp_path, version)
    assert not executable.exists()
    target = targets.resolve(tmp_path, version, download=True)
    assert target.path == PYTHON
    assert target.identity["version"] == PATCH
    assert targets.interpreter(tmp_path, version) == PYTHON
    assert targets.resolve(tmp_path, version, download=True) == target
    requests = log.read_text().splitlines()
    installs = [line for line in requests if "python install" in line]
    assert len(installs) == 1
    assert "--no-bin" in installs[0] and version in installs[0]
    for line in requests:
        if "python find" in line:
            assert "--managed-python" in line and "--offline" in line
            assert "--no-python-downloads" in line and version in line


def test_path_python_takes_priority(tmp_path, managed):
    _, log = managed
    (tmp_path / f"python{MINOR}").symlink_to(PYTHON)
    assert targets.resolve(tmp_path, PATCH, download=True).path == PYTHON
    assert not log.exists()


@pytest.mark.parametrize("path", ["missing", "", str(PYTHON)])
def test_invalid_explicit_python_never_falls_back(tmp_path, managed, path):
    _, log = managed
    (tmp_path / ".rve").mkdir()
    (tmp_path / ".rve/local.toml").write_text(f'[python]\n"3.99" = "{path}"\n')
    with pytest.raises(Issue):
        targets.resolve(tmp_path, "3.99", download=True)
    assert not log.exists()


def test_wrong_patch_on_path_and_in_managed_store_is_rejected(tmp_path, managed):
    _, log = managed
    (tmp_path / f"python{MINOR}").symlink_to(PYTHON)
    version = f"{MINOR}.999"
    with pytest.raises(Issue, match=version):
        targets.resolve(tmp_path, version, download=True)
    assert "python install" in log.read_text()


def test_download_error_is_actionable_and_redacted(tmp_path, managed):
    (tmp_path / "uv").write_text("#!/bin/sh\necho 'https://token:secret@server' >&2\nexit 2\n")
    with pytest.raises(Issue, match=MINOR) as failure:
        targets.resolve(tmp_path, MINOR, download=True)
    assert failure.value.code == 4
    assert ".rve/local.toml" in str(failure.value)
    assert "secret" not in str(failure.value)


def test_probe_on_python_310():
    python = shutil.which("python3.10")
    if not python:
        pytest.skip("CPython 3.10 unavailable")
    assert targets.identify(Path(python)).identity["version"].startswith("3.10.")


def test_one_off_index_preserves_source_id_without_saving_url(project):
    config = project / ".rve/local.toml"
    before = config.read_bytes()
    url = "https://user:secret@example.invalid/simple"
    assert targets.source(project, index_url=url) == targets.Source(project, "local", "index", url)
    assert targets.source(project).kind == "wheelhouse"
    assert config.read_bytes() == before


def test_index_credentials_do_not_appear_in_diagnostics(tmp_path):
    url = "https://user:secret@example.invalid/simple"
    selected = targets.source(tmp_path, index_url=url)
    assert selected.id == "pypi" and selected.location == url
    assert "secret" not in repr(selected)


@pytest.mark.parametrize(
    "url",
    ["", "file:///secret", "https://secret@host:bad/simple", "https://host/secret\x00"],
)
def test_invalid_one_off_index_does_not_leak_credentials(tmp_path, url):
    with pytest.raises(Issue) as error:
        targets.source(tmp_path, index_url=url)
    assert error.value.code == 2
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("command", ["init", "create"])
def test_cli_provisions_before_saving_a_new_environment(command, monkeypatch, tmp_path, managed):
    from env_management.cli import main

    monkeypatch.chdir(tmp_path)
    executable, _ = managed
    args = ["init", "--main", "robot"] if command == "init" else ["create", "robot"]
    if command == "create":
        assert main(["init", "--empty"]) == 0
    assert main([*args, "--python", MINOR]) == 0
    assert executable.is_symlink()
    assert "robot" in (tmp_path / "rve.toml").read_text()


def test_failed_cli_download_does_not_publish_environment(monkeypatch, tmp_path, managed):
    from env_management.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "uv").write_text("#!/bin/sh\nexit 2\n")
    assert main(["init", "--main", "robot", "--python", MINOR]) != 0
    assert not (tmp_path / "rve.toml").exists()
    assert main(["init", "--empty"]) == 0
    assert main(["create", "vision", "--python", MINOR]) != 0
    assert "vision" not in (tmp_path / "rve.toml").read_text()


def test_python_download_does_not_create_untrusted_cache_parents(managed, tmp_path):
    import os

    from env_management.storage import artifacts

    marker = "    executable.symlink_to"
    binary = tmp_path / "uv"
    binary.write_text(
        binary.read_text().replace(
            marker, '    (Path.home() / ".local/share/uv").mkdir(parents=True)\n' + marker
        )
    )
    previous = os.umask(0o002)
    try:
        targets.resolve(tmp_path, MINOR, download=True)
    finally:
        os.umask(previous)
    assert artifacts.info()["count"] == 0

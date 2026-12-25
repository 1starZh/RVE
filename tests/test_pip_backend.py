"""The managed pip path must download and install with pip, even offline."""

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest
from wheelhouse import make_wheel

from env_management.backends import uv
from env_management.backends.targets import Source, identify, source
from env_management.errors import Issue
from env_management.storage import artifacts


@pytest.fixture
def target():
    return identify(Path(sys.executable))


def locked(path):
    return {
        "rve-pip-demo": {
            "version": "1.0",
            "filename": path.name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    }


def test_pip_download_only_on_cache_miss(project, wheels, target, monkeypatch):
    path = make_wheel(wheels, "rve-pip-demo", "1.0")
    expected = locked(path)
    digest = expected["rve-pip-demo"]["sha256"]
    lock = {"rve-pip-demo": {"version": "1.0", "hashes": [digest]}}
    calls = []
    run = subprocess.run

    def observe(args, **kwargs):
        if "-m" in args and "pip" in args:
            calls.append(args)
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", observe)
    stats = {}
    for selection in (lock, lock, expected):
        result = artifacts.fetch(selection, target, source(project), stats=stats, use_pip=True)
        assert result == expected
    assert artifacts.path_for(result["rve-pip-demo"]).read_bytes() == path.read_bytes()
    assert stats["fetched"] == 1 and stats["hits"] == 2
    (command,) = calls
    assert command[:6] == [sys.executable, "-I", "-m", "pip", "--python", str(target.path)]
    assert {"download", "--isolated", "--no-index", "--only-binary=:all:", "--no-deps"} <= set(
        command
    )


def test_pip_installs_only_into_new_prefix(project, wheels, target, monkeypatch):
    path = make_wheel(wheels, "rve-pip-demo", "1.0")
    configured = source(project)
    selected = artifacts.fetch(locked(path), target, configured)
    prefix = project / ".rve/prefixes/demo/build"
    monkeypatch.setenv("PIP_TARGET", str(project / "wrong"))
    monkeypatch.setenv("PIP_CONSTRAINT", str(project / "missing.txt"))
    uv.install(selected, prefix, target, configured, use_pip=True)
    assert not (project / "wrong").exists()
    output = subprocess.check_output(
        [
            prefix / "bin/python",
            "-I",
            "-c",
            (
                "import rve_pip_demo, importlib.metadata as m; "
                "print(rve_pip_demo.__version__, m.distribution('rve-pip-demo').read_text('INSTALLER'))"
            ),
        ],
        text=True,
    )
    assert output.strip() == "1.0 pip"
    with pytest.raises(Issue, match="受管前缀"):
        uv.install(selected, prefix, target, configured, use_pip=True)


def test_pip_rejects_modified_wheel_and_symlink(project, wheels, target):
    path = make_wheel(wheels, "rve-pip-demo", "1.0")
    lock = locked(path)
    make_wheel(wheels, "rve-pip-demo", "1.0", modules={"changed.py": ""})
    with pytest.raises(Issue, match="SHA-256"):
        artifacts.fetch(lock, target, source(project), use_pip=True)
    path.symlink_to(path.rename(project / "renamed.whl"))
    with pytest.raises(Issue, match="regular"):
        artifacts.fetch(lock, target, source(project), use_pip=True)
    assert artifacts.info()["count"] == 0


def test_pip_rejects_index_link_to_local_file(project, wheels, target, monkeypatch):
    path = make_wheel(wheels, "rve-pip-demo", "1.0")
    index = Source(project, "test", "index", "https://user:secret@index.invalid/simple")
    candidate = artifacts._Candidate(path.name, path.as_uri())
    monkeypatch.setattr(artifacts, "_index_candidates", lambda *_: [candidate])
    with pytest.raises(Issue) as exc:
        artifacts.fetch(locked(path), target, index, use_pip=True)
    assert exc.value.code == 3 and exc.value.source == "test"
    assert "secret" not in str(exc.value) and str(wheels) not in str(exc.value)
    assert artifacts.info()["count"] == 0


@pytest.mark.parametrize("host", ["index.invalid", "cdn.invalid"])
def test_private_index_download_redacts_secrets(project, wheels, target, monkeypatch, host):
    path = make_wheel(wheels, "rve-pip-demo", "1.0")
    index = Source(project, "test", "index", "https://user:secret@index.invalid/simple")
    link = f"https://untrusted:password@{host}/{path.name}?token=signed"
    candidate = artifacts._Candidate(path.name, link)
    monkeypatch.setattr(artifacts, "_index_candidates", lambda *_: [candidate])
    requests = []

    def unavailable(command, *, cwd, **kwargs):
        request = cwd / command[command.index("-r") + 1]
        requests.append(request)
        auth = "user:secret@" if host == "index.invalid" else ""
        assert request.read_text().strip() == f"https://{auth}{host}/{path.name}?token=signed"
        for value in ("secret", "password", "signed"):
            assert value not in repr(command)
        raise subprocess.CalledProcessError(1, command, stderr=f"{link} {cwd}")

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(Issue, match="pip download") as exc:
        artifacts.fetch(locked(path), target, index, use_pip=True)
    assert exc.value.code == 3 and exc.value.source == "test"
    assert not requests[0].exists()
    for value in ("secret", "password", "signed", str(requests[0].parent)):
        assert value not in str(exc.value)
    assert artifacts.info()["count"] == 0


def test_pip_install_keeps_dependency_check(project, wheels, target):
    path = make_wheel(wheels, "rve-pip-demo", "1.0", requires=["missing-pkg>=2"])
    configured = source(project)
    selected = artifacts.fetch(locked(path), target, configured, use_pip=True)
    prefix = project / ".rve/prefixes/demo/incomplete"
    with pytest.raises(Issue, match="INSTALL_FAILED.*") as exc:
        uv.install(selected, prefix, target, configured, use_pip=True)
    assert exc.value.code == 4 and "missing-pkg" in str(exc.value)

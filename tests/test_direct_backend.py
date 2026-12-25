"""Exercise native build hooks without network access or host build packages."""

import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
import wheelhouse

from env_management.backends import direct
from env_management.backends.targets import Source, identify, source
from env_management.errors import Issue

_BACKEND = """
from pathlib import Path
from builder import make_wheel


def get_requires_for_build_editable(config_settings=None):
    return ["rve-build-extra==1"]


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    import rve_build_extra
    assert rve_build_extra.__version__ == "1"
    return make_wheel(
        Path(wheel_directory), "rve-direct-demo", "1.0",
        modules={"rve_demo.pth": str(Path.cwd()) + "\\n"},
    ).name


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return make_wheel(
        Path(wheel_directory), "rve-direct-demo", "1.0",
        modules={"rve_direct_demo.py": Path("rve_direct_demo.py").read_text()},
    ).name
"""


def make_project(directory, wheels):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["rve-build-helper==1"]\n'
        'build-backend = "backend"\nbackend-path = ["."]\n'
    )
    (directory / "backend.py").write_text(_BACKEND)
    (directory / "rve_direct_demo.py").write_text("value = 1\n")
    wheelhouse.make_wheel(
        wheels,
        "rve-build-helper",
        "1",
        modules={"builder.py": Path(wheelhouse.__file__).read_text()},
    )
    wheelhouse.make_wheel(wheels, "rve-build-extra", "1")


@pytest.fixture
def target():
    return identify(Path(sys.executable))


def test_editable_installs_live_source_and_metadata(project, wheels, target, monkeypatch):
    directory = project / "package with spaces"
    make_project(directory, wheels)
    with (directory / "backend.py").open("a") as stream:
        stream.write(
            "import shutil, sys\n"
            "assert sys.prefix != sys.base_prefix\n"
            "assert Path(shutil.which('python')).parent == Path(sys.executable).parent\n"
        )
    monkeypatch.setenv("PIP_TARGET", str(project / "wrong"))
    monkeypatch.setenv("PIP_CONSTRAINT", str(project / "missing.txt"))
    out = project / "output"
    built = direct.build_editable(directory, target, source(project), out)
    assert list(out.iterdir()) == [built]
    assert not (project / "wrong").exists()
    with ZipFile(built) as archive:
        info = "rve_direct_demo-1.0.dist-info/"
        assert json.loads(archive.read(info + "direct_url.json")) == {
            "url": directory.as_uri(),
            "dir_info": {"editable": True},
        }
        assert b"direct_url.json,sha256=" in archive.read(info + "RECORD")
        assert "rve_direct_demo.py" not in archive.namelist()
        installed = project / "installed"
        archive.extractall(installed)
    for value in (1, 42):
        result = subprocess.check_output(
            [
                target.path,
                "-I",
                "-c",
                (
                    "import site, sys; site.addsitedir(sys.argv[1]); "
                    "import rve_direct_demo; print(rve_direct_demo.value)"
                ),
                installed,
            ],
            text=True,
        )
        assert result.strip() == str(value)
        (directory / "rve_direct_demo.py").write_text("value = 42\n")


def test_git_wheel_uses_requested_commit_and_isolated_build(project, wheels, target):
    repo = project / "git repository"
    make_project(repo, wheels)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.email=test@example.org", "-c", "user.name=Test", *args],
            cwd=repo,
            text=True,
        ).strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "first")
    ref = git("rev-parse", "HEAD")
    (repo / "rve_direct_demo.py").write_text("value = 2\n")
    git("commit", "-qam", "second")
    out = project / "output"
    built = direct.build_git(f"git+{repo.as_uri()}@{ref}", target, source(project), out)
    assert list(out.iterdir()) == [built]
    with ZipFile(built) as archive:
        assert archive.read("rve_direct_demo.py") == b"value = 1\n"


@pytest.mark.parametrize(
    "url",
    [
        "git+ssh://host/repo",
        "git+file:/repo",
        "git+file://other-host/repo",
        "git+https://host/repo\n--no-index",
    ],
)
def test_rejects_unsafe_git_urls(project, target, url):
    with pytest.raises(Issue) as exc:
        direct.build_git(url, target, source(project), project / "out")
    assert exc.value.code == 2
    assert url not in str(exc.value)


@pytest.mark.parametrize("path", ["..", "/outside"])
def test_rejects_escaping_backend(project, target, path):
    (project / "pyproject.toml").write_text(
        f'[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["{path}"]\n'
    )
    with pytest.raises(Issue, match="backend-path"):
        direct.build_editable(project, target, source(project), project / "out")


def test_failed_build_redacts_git_and_index_credentials(project, target, monkeypatch):
    def failed(command, **kwargs):
        assert "secret" not in repr(command)
        raise subprocess.CalledProcessError(1, command, stderr="credentials: secret")

    monkeypatch.setattr(subprocess, "run", failed)
    index = Source(project, "private", "index", "https://user:secret@index.invalid/simple")
    with pytest.raises(Issue) as exc:
        direct.build_git("git+https://user:secret@example.org/demo.git", target, index, project)
    assert "secret" not in str(exc.value)
    assert exc.value.source == "private"

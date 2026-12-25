import subprocess
import venv
from pathlib import Path

import pytest

from env_management.errors import Issue


@pytest.fixture
def installed(tmp_path):
    prefix = tmp_path / "prefix with spaces"
    venv.EnvBuilder(symlinks=True).create(prefix)
    executable = prefix / "bin/python"
    output = subprocess.check_output(
        [
            executable,
            "-I",
            "-c",
            "import sysconfig; print(sysconfig.get_path('purelib'))",
        ],
        text=True,
    )
    packages = Path(output.strip())

    def add(name, version="1", *, requires=(), python=None):
        metadata = packages / f"{name.replace('-', '_')}-{version}.dist-info"
        metadata.mkdir()
        headers = ["Metadata-Version: 2.2", f"Name: {name}", f"Version: {version}"]
        headers.extend(f"Requires-Dist: {requirement}" for requirement in requires)
        if python:
            headers.append(f"Requires-Python: {python}")
        (metadata / "METADATA").write_text("\n".join(headers) + "\n\n", encoding="utf-8")

    return prefix, packages, add


def revision(wheels, *, requirements=(), imports=()):
    return {
        "name": "fixture",
        "wheels": {name: {"version": version} for name, version in wheels.items()},
        "effective": {"requirements": dict(requirements)},
        "imports": list(imports),
    }


def test_edges_follow_requested_extras_and_target_markers(installed):
    from env_management.resolution.probe import check_prefix

    prefix, _, add = installed
    add(
        "App_Core",
        requires=(
            'helper[Fea_Ture]; extra == "full-kit"',
            'absent-os; sys_platform == "win32"',
            'absent-extra; extra == "other"',
            "ordinary",
        ),
    )
    add(
        "helper",
        requires=(
            'extension>=2; extra == "fea-ture" and python_version >= "3.11"',
            'absent-helper-extra; extra == "unused"',
        ),
    )
    add("extension", "2")
    add("ordinary", requires=("extension",))
    lock = revision(
        {"app-core": "1", "helper": "1", "extension": "2", "ordinary": "1"},
        requirements={"app-core": "app-core[Full_Kit]==1"},
    )
    assert check_prefix(prefix, lock) == {
        "app-core": ["helper", "ordinary"],
        "extension": [],
        "helper": ["extension"],
        "ordinary": ["extension"],
    }


@pytest.mark.parametrize(
    ("requirements", "dependency_version"),
    [
        (("dependency>=2",), "1"),
        (("uninstalled",), "1"),
        (('dependency[needed]; extra == "top"',), "1"),
    ],
)
def test_rejects_broken_dependencies(installed, requirements, dependency_version):
    from env_management.resolution.probe import check_prefix

    prefix, _, add = installed
    add("application", requires=requirements)
    add("dependency", dependency_version, requires=('uninstalled; extra == "needed"',))
    lock = revision(
        {"application": "1", "dependency": dependency_version},
        requirements={"application": "application[top]"},
    )
    with pytest.raises(Issue) as error:
        check_prefix(prefix, lock)
    assert error.value.code == 4


@pytest.mark.parametrize("wheels", [{}, {"camera": "2"}, {"camera": "1", "missing": "2"}])
def test_rejects_inexact_inventory(installed, wheels):
    from env_management.resolution.probe import check_prefix, inventory

    prefix, _, add = installed
    add("Camera")
    with pytest.raises(Issue) as error:
        check_prefix(prefix, revision(wheels))
    assert error.value.code == 4
    assert inventory(prefix) == {"camera": "1"}


def test_rejects_incompatible_python_metadata(installed):
    from env_management.resolution.probe import check_prefix

    prefix, _, add = installed
    add("camera", python=">=99")
    with pytest.raises(Issue) as error:
        check_prefix(prefix, revision({"camera": "1"}))
    assert error.value.code == 4


def test_inventory_executes_no_imports_or_pth_and_ignores_pythonpath(
    installed, tmp_path, monkeypatch
):
    from env_management.resolution.probe import check_prefix

    prefix, packages, add = installed
    add("camera")
    ambient = tmp_path / "ambient"
    metadata = ambient / "unrelated-1.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: unrelated\nVersion: 1\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(ambient))
    marker = tmp_path / "side effect"
    side_effect = f"from pathlib import Path; Path({str(marker)!r}).touch()\n"
    (packages / "startup.pth").write_text(f"import runpy; {side_effect}", encoding="utf-8")
    (packages / "camera.py").write_text(side_effect, encoding="utf-8")
    lock = revision({"camera": "1"}, imports=["camera"])

    assert check_prefix(prefix, lock) == {"camera": []}
    assert not marker.exists()


@pytest.mark.parametrize("contents", ["raise ImportError('broken')\n", "raise SystemExit(0)\n"])
def test_explicit_import_probe_rejects_incomplete_import(installed, contents):
    from env_management.resolution.probe import check_prefix

    prefix, packages, add = installed
    add("camera")
    (packages / "camera.py").write_text(contents, encoding="utf-8")
    lock = revision({"camera": "1"}, imports=["camera"])
    assert check_prefix(prefix, lock, imports=False) == {"camera": []}
    with pytest.raises(Issue) as error:
        check_prefix(prefix, lock, imports=True)
    assert error.value.code == 4
    assert "camera" in str(error.value)


def test_explicit_import_probe_uses_prefix_with_spaces(installed):
    from env_management.resolution.probe import check_prefix

    prefix, packages, add = installed
    add("camera")
    (packages / "camera.py").write_text(
        "import atexit\nprint('imported', end='')\natexit.register(lambda: print('finished'))\n",
        encoding="utf-8",
    )
    assert check_prefix(prefix, revision({"camera": "1"}, imports=["camera"]), imports=True) == {
        "camera": [],
    }

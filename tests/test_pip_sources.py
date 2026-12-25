"""Use explicitly supplied artifacts even when the index has the same name and version."""

import hashlib
import json
import subprocess
import sys
import tomllib

import pytest
from wheelhouse import make_wheel


@pytest.fixture
def workspace(project):
    (project / "rve.toml").write_text(
        f'''schema = 1
[workspace]
main = "robot"
[env.robot]
python = "{sys.version_info.major}.{sys.version_info.minor}"
[env.vision]
extends = "robot"
'''
    )
    return project


def run(cli, *args):
    result = cli(*args)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result.stdout.strip()


def test_direct_wheel_dependency_identity_and_reuse(workspace, wheels, cli):
    make_wheel(wheels, "camera-sdk", "1.0")
    make_wheel(wheels, "depth-algo", "1.0")
    make_wheel(wheels, "viewer", "1.0")
    wheel = make_wheel(
        workspace / "my drivers",
        "camera-sdk",
        "1.0",
        requires=["depth-algo==1.0"],
        modules={"camera_sdk.py": 'brand = "local"\n'},
    )
    run(cli, "pip", "install", str(wheel.relative_to(workspace)))
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    env = tomllib.loads((workspace / "rve.toml").read_text())["env"]
    assert env["robot"]["direct"]["camera-sdk"]["sha256"] == digest
    wheel.unlink()
    run(cli, "pip", "install", "--env", "vision", "viewer")
    run(cli, "sync", "--yes")
    run(cli, "sync", "--locked", "--offline")
    for name in ("robot", "vision"):
        assert (
            run(
                cli,
                "run",
                name,
                "--",
                "python",
                "-c",
                "import camera_sdk,depth_algo;print(camera_sdk.brand)",
            )
            == "local"
        )
    assert str(workspace) not in (workspace / "rve.toml").read_text()
    for path in (workspace / "rve-locks").rglob("revision.json"):
        assert str(workspace) not in path.read_text()
    run(cli, "pip", "uninstall", "-y", "camera-sdk")
    assert "camera-sdk" not in (workspace / "rve.toml").read_text()


def test_replace_same_version_in_child_and_failed_install(workspace, wheels, cli):
    make_wheel(wheels, "camera-sdk", "1.0")
    run(cli, "pip", "install", "camera-sdk==1.0")
    wheel = make_wheel(workspace, "camera-sdk", "1.0", modules={"camera_sdk.py": "custom = 1"})
    run(cli, "pip", "install", "--env", "vision", wheel.name)
    code = "import camera_sdk;print(hasattr(camera_sdk, 'custom'))"
    assert run(cli, "run", "vision", "--", "python", "-c", code) == "True"
    assert run(cli, "run", "robot", "--", "python", "-c", code) == "False"
    make_wheel(workspace, "camera-sdk", "1.0", modules={"camera_sdk.py": "custom = 2"})
    run(cli, "pip", "install", "--env", "vision", wheel.name)
    assert (
        run(
            cli, "run", "vision", "--", "python", "-c", "import camera_sdk;print(camera_sdk.custom)"
        )
        == "2"
    )
    paths = [workspace / "rve.toml", workspace / ".rve/state.json"]
    before = [p.read_bytes() for p in paths]
    wheel.write_bytes(b"broken")
    result = cli("pip", "install", "--env", "vision", wheel.name)
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert before == [p.read_bytes() for p in paths]
    run(cli, "unset", "vision", "camera-sdk")
    run(cli, "sync", "--yes")
    assert run(cli, "run", "vision", "--", "python", "-c", code) == "False"


def test_session_index_is_used_for_resolving_and_downloading(workspace, wheels, monkeypatch):
    from env_management import cli
    from env_management.backends import targets, uv
    from env_management.storage import artifacts

    monkeypatch.chdir(workspace)
    before = (workspace / ".rve/local.toml").read_bytes()
    index = "https://session-user:private-token@invalid.local/simple"
    seen = []
    local = targets.source(workspace)
    resolve = uv.resolve
    fetch = artifacts.fetch

    def check_resolve(spec, target, source, *args, **kwargs):
        seen.append(("solve", source.kind, source.location))
        return resolve(spec, target, local, *args, **kwargs)

    def check_fetch(lock, target, source, **kwargs):
        seen.append(("fetch", source.kind, source.location))
        return fetch(lock, target, local, **kwargs)

    monkeypatch.setattr(uv, "resolve", check_resolve)
    monkeypatch.setattr(artifacts, "fetch", check_fetch)
    make_wheel(wheels, "local-example", "1.0")
    assert cli.main(["pip", "install", "local-example", "-i", index]) == 0
    assert ("solve", "index", index) in seen and ("fetch", "index", index) in seen
    assert (workspace / ".rve/local.toml").read_bytes() == before
    assert targets.source(workspace) == local
    for path in [
        workspace / "rve.toml",
        workspace / ".rve/state.json",
        *(workspace / "rve-locks").rglob("*.json"),
    ]:
        assert "private-token" not in path.read_text()


def test_invalid_index_is_rejected_without_echoing_credentials(workspace, cli):
    result = cli("pip", "install", "--index-url", "file:///secret-token", "demo")
    assert result.returncode == 2
    assert "secret-token" not in result.stderr + result.stdout


def test_editable_survives_resolve_and_reloads_source(workspace, cli, wheels):
    from test_direct_backend import make_project

    path = workspace / "my module"
    make_project(path, wheels)
    make_wheel(wheels, "extra-lib", "1.0")
    run(cli, "pip", "install", "-e", str(path))
    code = "import rve_direct_demo;print(rve_direct_demo.value)"
    assert run(cli, "run", "robot", "--", "python", "-I", "-c", code) == "1"
    (path / "rve_direct_demo.py").write_text("value = 123\n")
    assert run(cli, "run", "robot", "--", "python", "-I", "-c", code) == "123"
    run(cli, "pip", "install", "extra-lib")
    run(cli, "sync", "--yes")
    assert run(cli, "run", "vision", "--", "python", "-I", "-c", code) == "123"
    listing = json.loads(run(cli, "pip", "list", "--format=json"))
    entry = next(pkg for pkg in listing if pkg["name"] == "rve-direct-demo")
    assert entry["editable_project_location"] == str(path)
    assert cli("cache", "export", "--locked", str(workspace / "offline")).returncode != 0
    path.rename(workspace / "moved source")
    check = cli("check", "robot")
    assert check.returncode and "可编辑" in check.stderr
    run(cli, "pip", "uninstall", "-y", "rve-direct-demo")
    assert cli("pip", "show", "rve-direct-demo").returncode != 0


def test_git_install_pins_built_artifact(workspace, cli, wheels):
    from test_direct_backend import make_project

    path = workspace / "upstream"
    make_project(path, wheels)
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-qm", "source"],
    ):
        subprocess.run(["git", *args], cwd=path, check=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    run(cli, "pip", "install", "git+" + path.as_uri() + "@" + commit)
    (path / "rve_direct_demo.py").write_text("value = 123\n")
    code = "import rve_direct_demo;print(rve_direct_demo.value)"
    assert run(cli, "run", "robot", "--", "python", "-I", "-c", code) == "1"
    config = (workspace / "rve.toml").read_text()
    assert str(workspace) not in config and "git+file" not in config


def test_editable_with_extra_checks_source_availability(workspace, cli, wheels):
    from test_direct_backend import make_project

    make_project(workspace, wheels)
    backend = workspace / "backend.py"
    backend.write_text(
        backend.read_text().replace(
            'modules={"rve_demo.pth"',
            '''requires=['debug-lib; extra == "dev"'], modules={"rve_demo.pth"''',
        )
    )
    make_wheel(wheels, "debug-lib", "1.0")
    run(cli, "pip", "install", "-e", ".[dev]")
    assert "Version: 1.0" in run(cli, "pip", "show", "debug-lib")
    run(cli, "sync", "--yes")
    previous = workspace / "rve.toml"
    moved = workspace.with_name("relocated")
    moved.mkdir()
    (moved / "rve.toml").write_bytes(previous.read_bytes())
    from env_management.resolution import planner
    from env_management.workspace import manifest

    result = planner.prepare(manifest.load(moved), "robot")
    assert not result["applicable"] and "可编辑" in result["issues"][0]["message"]

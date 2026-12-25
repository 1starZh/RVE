"""Tool and workspace diagnostics use local data only."""

import sys
from pathlib import Path

from env_management.cli.doctor import diagnose
from env_management.resolution import project_lock
from env_management.storage import store
from env_management.workspace import manifest


def test_outside_project_reports_tool_health():
    report = diagnose(None)
    assert report["schema"] == 1
    assert report["ok"]
    assert report["code"] == 0
    assert report["root"] is None
    assert {"platform", "bash", "uv", "tool-python", "symlink"}.issubset(
        check["name"] for check in report["checks"]
    )


def test_cpu_workspace_and_unsynced_lock_are_supported(project):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    (project / "rve.toml").write_text(
        f'schema = 1\n[workspace]\nmain = "cpu"\n[env.cpu]\npython = "{version}"\n'
        'imports = ["definitely_missing_robot_dependency"]\n'
    )
    report = diagnose(project)
    assert report["ok"]
    assert report["root"] == str(project)
    lock = next(check for check in report["checks"] if check["name"] == "workspace-lock")
    assert lock["status"] == "notice"
    assert "rve sync" in lock["hint"]
    assert not (project / "rve-locks").exists()


def test_missing_target_interpreter_has_local_configuration_hint(project):
    (project / "rve.toml").write_text(
        'schema = 1\n[workspace]\nmain = "cpu"\n[env.cpu]\npython = "3.11"\n'
    )
    missing = project / "missing interpreter"
    (project / ".rve/local.toml").write_text(f'[python]\n"3.11" = "{missing}"\n')

    report = diagnose(project)
    assert not report["ok"]
    assert report["code"] != 0
    check = next(check for check in report["checks"] if check["name"] == "python:3.11")
    assert check["status"] == "error"
    assert str(missing) in check["message"] or str(missing) == check["path"]
    assert ".rve/local.toml" in check["hint"]


def test_symlink_copy_fallback_and_optional_tools(tmp_path, monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError("symlink unavailable")

    monkeypatch.setattr(Path, "symlink_to", unsupported)
    optional = tmp_path / "nvidia-smi"
    marker = tmp_path / "executed"
    optional.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    optional.chmod(0o755)
    monkeypatch.setattr(
        "shutil.which",
        lambda name: (
            str(optional)
            if name == "nvidia-smi"
            else {
                "bash": "/bin/bash",
            }.get(name)
        ),
    )
    report = diagnose(None)
    assert report["ok"]
    symlink = next(check for check in report["checks"] if check["name"] == "symlink")
    assert symlink["status"] == "notice"
    assert "复制" in symlink["hint"]
    assert not marker.exists()


def test_unbound_external_requires_local_registration(project):
    (project / "rve.toml").write_text(
        'schema = 1\n[workspace]\nmain = "vendor"\n[env.vendor]\nexternal = "conda"\n'
    )
    report = diagnose(project)
    assert not report["ok"]
    external = next(check for check in report["checks"] if check["name"] == "external:vendor")
    assert external["status"] == "error"
    assert "rve attach vendor --conda" in external["hint"]


def test_existing_lock_is_checked_against_workspace(project):
    config = project / "rve.toml"
    config.write_text("schema = 1\n")
    lock = project_lock.build(manifest.load(project), {"active": {}}, {})
    store.write_json(project / "rve-locks/workspace.json", lock)
    assert diagnose(project)["ok"]

    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    config.write_text(f'schema = 1\n[env.cpu]\npython = "{version}"\n')
    report = diagnose(project)
    assert report["code"] == 5
    check = next(check for check in report["checks"] if check["name"] == "workspace-lock")
    assert check["status"] == "error"

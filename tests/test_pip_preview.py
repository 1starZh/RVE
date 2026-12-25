"""Exercise pip previews with the real CLI, resolver and tiny offline wheels."""

import json
from pathlib import Path

import pytest
from test_pip_workflow import managed as managed  # noqa: PLC0414 - pytest fixture discovery
from test_pip_workflow import shell as shell  # noqa: PLC0414 - pytest fixture discovery
from wheelhouse import make_wheel


def _snapshot(project):
    # uv can cache resolver metadata. Everything published, including session
    # snapshots, plans and shared wheel ownership records, must stay untouched.
    return {
        path: (path.stat().st_mtime_ns, path.stat().st_size)
        for root in (project, Path.home() / ".local/share/rve")
        for path in root.rglob("*")
        if not path.is_relative_to(project / ".rve/cache") and path.is_file()
    }


def test_dry_run_reports_automatic_override_and_matches_install(managed, wheels, cli):
    make_wheel(wheels, "detector", "1.0", requires=["camera-sdk>=2", "vision-extra"])
    args = ("pip", "install", "--env", "vision", "detector")
    before = _snapshot(managed.parent)
    preview = cli(*args, "--dry-run", "--json")
    assert preview.returncode == 0, preview.stderr
    data = json.loads(preview.stdout)["data"]
    assert data["dry_run"] and data["applicable"] and data["env"] == "vision"
    assert data["status"] == {"vision": "BUILD"}
    assert data["changes"] == {
        "vision": {
            "camera-sdk": ["1.0", "2.0"],
            "detector": [None, "1.0"],
            "vision-extra": [None, "1.0"],
        }
    }
    assert data["automatic_overrides"] == ["camera-sdk==2.0"]
    text = cli(*args, "--dry-run")
    assert text.returncode == 0 and "预览" in text.stdout and "vision" in text.stdout
    assert "自动覆盖" in text.stdout and "camera-sdk 1.0 → 2.0" in text.stdout
    assert before == _snapshot(managed.parent)
    result = cli(*args, "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["data"]["overrides"] == data["overrides"]
    assert "camera-sdk==2.0" in cli("pip", "freeze", "--env", "vision").stdout


def test_dry_run_upgrade_uses_active_branch_without_refresh(managed, shell):
    shell.activate("vision")
    before = _snapshot(managed.parent)
    output = shell.command("python -m pip install --dry-run -U camera-sdk; echo status=$?")
    assert "status=0" in output and "vision" in output and "camera-sdk 1.0 → 2.0" in output
    assert before == _snapshot(managed.parent)
    assert "Version: 1.0" in shell.command("pip show camera-sdk")


def test_dry_run_includes_other_branches_when_one_conflicts(managed, wheels, cli):
    make_wheel(wheels, "legacy", "1.0", requires=["camera-sdk<2"])
    assert cli("pip", "install", "--env", "vision", "legacy").returncode == 0
    (managed.parent / "new.txt").write_text("camera-sdk==2.0\n")
    before = _snapshot(managed.parent)
    result = cli("pip", "install", "--dry-run", "-r", "new.txt", "--json")
    assert result.returncode == 3, result.stderr
    report = json.loads(result.stdout)
    assert not report["ok"] and not report["data"]["applicable"]
    assert report["data"]["status"] == {"main": "BUILD", "vision": "BLOCKED", "sibling": "BUILD"}
    assert report["data"]["changes"]["sibling"]["camera-sdk"] == ["1.0", "2.0"]
    issue = report["issues"][0]
    assert issue["node"] == "vision" and "camera-sdk" in issue["message"] and issue["hint"]
    assert before == _snapshot(managed.parent)


def test_dry_run_local_wheel_uses_exact_file_without_cache_claim(managed, cli):
    wheel = make_wheel(managed.parent, "camera-sdk", "1.0", requires=["vision-extra"])
    before = _snapshot(managed.parent)
    result = cli("pip", "install", "--env", "vision", "--dry-run", wheel.name, "--json")
    assert result.returncode == 0, result.stdout
    data = json.loads(result.stdout)["data"]
    assert data["changes"]["vision"]["vision-extra"] == [None, "1.0"]
    assert data["status"] == {"vision": "BUILD"}
    assert before == _snapshot(managed.parent)


@pytest.mark.parametrize("args", [("-e", "."), ("git+https://example.invalid/project.git",)])
def test_dry_run_refuses_source_builds(project, cli, args):
    (project / "rve.toml").write_text('schema=1\n[env.main]\npython="3.99"\n')
    before = _snapshot(project)
    result = cli("pip", "install", "--env", "main", "--dry-run", *args)
    assert result.returncode == 2 and "--dry-run" in result.stderr and "wheel" in result.stderr
    assert before == _snapshot(project)


def test_dry_run_never_provisions_interpreters(project, monkeypatch, capsys):
    from env_management import cli
    from env_management.backends import targets
    from env_management.errors import Issue

    monkeypatch.chdir(project)
    (project / "rve.toml").write_text('schema=1\n[env.main]\npython="3.99"\n')

    def missing(version, download):
        assert not download
        raise Issue(4, "缺少 CPython")

    monkeypatch.setattr(targets, "_managed_python", missing)
    assert cli.main(["pip", "install", "--env", "main", "--dry-run", "detector"]) == 3
    assert "缺少 CPython" in capsys.readouterr().err
    assert not (project / ".rve/prefixes").exists()


def test_dry_run_no_change_leaves_existing_transaction_for_writer(managed, cli):
    args = ("pip", "install", "--dry-run", "camera-sdk")
    before = _snapshot(managed.parent)
    result = cli(*args, "--json")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)["data"]
    assert data["status"] == dict.fromkeys(("main", "vision", "sibling"), "REUSE")
    assert not data["edits"] and not any(data["changes"].values())
    assert before == _snapshot(managed.parent)

    pending = managed.parent / ".rve/transaction.json"
    pending.write_text("{}")
    before = _snapshot(managed.parent)
    result = cli(*args)
    assert result.returncode == 5 and "未完成的事务" in result.stderr
    assert before == _snapshot(managed.parent)

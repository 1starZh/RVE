import pytest
from test_session import workspace as workspace  # noqa: PLC0414
from test_session import write_config
from test_shell import terminals as terminals  # noqa: PLC0414

from env_management.cli import completion


@pytest.mark.parametrize(
    "line, expected",
    [
        ("--json act", ["activate"]),
        ("pip ins", ["install"]),
        ("pip install --dr", ["--dry-run"]),
        ("pip list --format j", ["json"]),
        ("cache ex", ["export"]),
        ("completion b", ["bash"]),
        ("sync --off", ["--offline"]),
        ("activate ", []),
    ],
)
def test_without_project(tmp_path, monkeypatch, line, expected):
    monkeypatch.chdir(tmp_path)
    assert completion.candidates(line.split(" ")) == expected


@pytest.mark.parametrize(
    "line, expected",
    [
        ("activate ", ["main", "vision"]),
        ("run vi", ["vision"]),
        ("create child --extends m", ["main"]),
        ("pip install pkg --env vi", ["vision"]),
        ("python -m pip show --env ma", ["main"]),
        ("pip list --env = vi", ["vision"]),
        ("pip list --env=vi", ["--env=vision"]),
        ("diff --locked main v", ["vision"]),
        ("status v", ["vision"]),
        ("rename ma", ["main"]),
        ("rename main ", []),
        ("target in", ["inspection"]),
        ("run main -- python --", []),
        ("run main --", []),
        ("target inspection --", []),
        ("python --", []),
        ("pip install -- --env v", []),
    ],
)
def test_project_words(tmp_path, monkeypatch, line, expected):
    write_config(tmp_path)
    nested = tmp_path / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert completion.candidates(line.split(" ")) == expected
    assert not (tmp_path / ".rve").exists()


def test_untrusted_or_incomplete_toml(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for text in ('[env."$(touch bad)"]', "[env.", 'env = "wrong"'):
        (tmp_path / "rve.toml").write_text(text)
        assert not completion.candidates(["activate", ""])


def test_real_tab_in_parent_and_active_bash(workspace, terminals):
    shell = terminals()
    shell.command('eval "$(rve completion bash)"', "parent$")
    shell.command("rve act\tma\t")
    assert "\nvision-v1\n" in shell.command("rve target insp\t")
    for name in ("pip", "pip3"):
        output = shell.command(f"{name} li\t--env vis\t--format=json; echo code=$?")
        assert "\n[]\ncode=0\n" in output
    shell.command("cd ~")
    shell.prompt = "(vision) "
    shell.command("rve activate vis\t")
    shell.command("rve deactivate", "parent$")

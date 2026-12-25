import tomllib
from pathlib import Path

import pytest

from env_management.errors import Issue
from env_management.execution.routing import compile_routes, select_entry

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/r1pro/rve.toml"


@pytest.fixture
def project(tmp_path):
    doc = tomllib.loads(EXAMPLE.read_text())
    config = {
        "main": doc["workspace"]["main"],
        "targets": doc["target"],
        "directories": doc["bindings"]["directories"],
    }
    for relative in (
        "main.py",
        "simulation/run.py",
        "perception/export.py",
        "perception/segment.py",
        "perception/calibration/check.py",
        "perception-old/check.py",
    ):
        script = tmp_path / relative
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("raise AssertionError('routing must never execute a script')\n")
    return tmp_path, config


@pytest.mark.parametrize(
    ("arguments", "ref", "key"),
    [
        (["python", "-u", "perception/export.py"], "r1pro", "target.export"),
        (["python3", "perception/segment.py", "a b"], "vision", "bindings.directories.perception"),
        (["python", "-m", "perception.detect"], "vision", "target.detect"),
        (["python", "-mperception.detect", "arg"], "vision", "target.detect"),
        (
            ["python", "perception/calibration/check.py"],
            "r1pro",
            "bindings.directories.perception/calibration",
        ),
        (["python", "perception-old/check.py"], "r1pro", "workspace.main"),
        (
            ["python", "--", "perception/segment.py", "-m", "other"],
            "vision",
            "bindings.directories.perception",
        ),
        (
            ["python", "-X", "dev", "-Wignore", "perception/segment.py"],
            "vision",
            "bindings.directories.perception",
        ),
        (
            ["python", "--check-hash-based-pycs", "always", "perception/segment.py"],
            "vision",
            "bindings.directories.perception",
        ),
    ],
)
def test_project_entry_precedence(project, arguments, ref, key):
    root, config = project
    chosen = select_entry(compile_routes(config, root), arguments, root)
    assert (chosen.ref, chosen.key, chosen.argv, chosen.cwd) == (ref, key, arguments, root)


@pytest.mark.parametrize(
    "args", [[], ["-c", "print('x')"], ["-"], ["-m", "perception.detect.extra"], ["--"]]
)
def test_no_script_routes_from_working_directory(project, args):
    root, config = project
    chosen = select_entry(compile_routes(config, root), ["python", *args], root / "perception")
    assert chosen.ref == "vision"
    assert chosen.path is None


def test_named_target_uses_project_root_and_untouched_arguments(project):
    root, config = project
    chosen = select_entry(
        compile_routes(config, root),
        ["rve", "target", "simulate", "--", "-X", "arg x"],
        root / "perception",
    )
    assert (chosen.ref, chosen.key, chosen.cwd, chosen.path) == (
        "sim",
        "target.simulate",
        root,
        root / "simulation/run.py",
    )
    assert chosen.argv == ["python", "--", "simulation/run.py", "-X", "arg x"]


def test_missing_target_does_not_fall_back(project):
    root, config = project
    with pytest.raises(Issue, match="未知目标"):
        select_entry(compile_routes(config, root), ["rve", "target", "missing"], root)


def test_outside_script_does_not_use_cwd_binding(project, tmp_path_factory):
    root, config = project
    other = tmp_path_factory.mktemp("other")
    (other / "rve.toml").write_text(EXAMPLE.read_text())
    script = other / "export.py"
    script.touch()
    chosen = select_entry(
        compile_routes(config, root), ["python", str(script)], root / "perception", "sim"
    )
    assert chosen.ref == "sim"
    assert chosen.path == script


def test_in_project_symlink_matches_real_path(project):
    root, config = project
    alias = root / "link.py"
    alias.symlink_to("perception/export.py")
    chosen = select_entry(compile_routes(config, root), ["python", "link.py"], root)
    assert (chosen.ref, chosen.path, chosen.argv[-1]) == (
        "r1pro",
        root / "perception/export.py",
        "link.py",
    )


def test_duplicate_targets_report_both_keys(project):
    root, config = project
    config["targets"]["copy"] = {"script": "perception/../perception/export.py", "env": "vision"}
    with pytest.raises(Issue, match=r"target\.export.*target\.copy"):
        compile_routes(config, root)


def test_configured_directory_symlink_cannot_escape(project):
    root, config = project
    (root / "escaped").symlink_to(root.parent)
    config["directories"]["escaped"] = "vision"
    with pytest.raises(Issue, match="之外"):
        compile_routes(config, root)


def test_script_symlink_cannot_escape(project):
    root, config = project
    (root / "escaped.py").symlink_to(root.parent / "remote.py")
    with pytest.raises(Issue, match="之外"):
        select_entry(compile_routes(config, root), ["python", "escaped.py"], root)


def test_retargeting_a_bound_symlink_requires_reload(project):
    root, config = project
    alias = root / "alias"
    alias.symlink_to("perception")
    config["directories"] = {"alias": "vision"}
    original = compile_routes(config, root)
    alias.unlink()
    alias.symlink_to("simulation")
    with pytest.raises(Issue) as error:
        select_entry(original, ["python", "alias/check.py"], root)
    assert error.value.code == 5
    assert (
        select_entry(compile_routes(config, root), ["python", "alias/check.py"], root).ref
        == "vision"
    )


@pytest.mark.parametrize(
    "arguments", [["python", "--bad", "perception/segment.py"], ["python", "-X"]]
)
def test_ambiguous_python_options_require_explicit_run(project, arguments):
    root, config = project
    with pytest.raises(Issue) as error:
        select_entry(compile_routes(config, root), arguments, root)
    assert "rve run" in error.value.hint


def test_import_bindings_are_independent_of_python_module_entrypoints(project):
    root, config = project
    assert compile_routes(config, root).modules == {}
    config["modules"] = {"perception.detect": "sim", "perception.other": "vision@v1"}
    routes = compile_routes(config, root)
    assert routes.modules == config["modules"]
    assert select_entry(routes, ["python", "-m", "perception.detect"], root).ref == "vision"
    assert select_entry(routes, ["python", "-m", "perception.other"], root).ref == "r1pro"


@pytest.mark.parametrize(
    "config",
    [
        {"modules": {"detector": "vision"}},
        {"main": "base", "modules": {"pkg.*": "vision"}},
        {"main": "base", "modules": {"pkg.mod": "vision@"}},
        {"main": "base", "modules": ["pkg.mod"]},
    ],
)
def test_compile_rejects_invalid_import_bindings(tmp_path, config):
    with pytest.raises(Issue) as error:
        compile_routes(config, tmp_path)
    assert error.value.code == 2

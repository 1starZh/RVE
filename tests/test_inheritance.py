import pytest

from env_management.errors import Issue
from env_management.workspace import manifest
from env_management.workspace.inheritance import expand, explain
from env_management.workspace.manifest import Node


@pytest.fixture
def base():
    return expand(Node("base", python="3.12", add=("numpy==1.26.4", "TermColor")), None)


def test_override_keeps_parent_value_and_records_source(base):
    trial = expand(Node("trial", extends="base", override=("NumPy==2.2.6",)), base)

    assert trial.requirements["numpy"] == "numpy==2.2.6"
    assert base.requirements["numpy"] == "numpy==1.26.4"
    assert explain(trial, "NumPy") == [
        {
            "node": "base",
            "source": "rve.toml [env.base]",
            "op": "add",
            "requirement": "numpy==1.26.4",
            "previous": None,
        },
        {
            "node": "trial",
            "source": "rve.toml [env.trial]",
            "op": "override",
            "requirement": "numpy==2.2.6",
            "previous": "numpy==1.26.4",
        },
    ]


def test_exclusion_is_inherited_until_explicit_readdition(base):
    excluded = expand(Node("a", extends="base", exclude=("TermColor",)), base)
    inherited = expand(Node("b", extends="a"), excluded)
    restored = expand(Node("c", extends="b", add=("termcolor==2",)), inherited)

    assert "termcolor" not in inherited.requirements
    assert inherited.excluded == ("termcolor",)
    assert restored.excluded == ()
    assert restored.requirements["termcolor"] == "termcolor==2"
    assert [op["op"] for op in explain(restored, "termcolor")] == ["add", "exclude", "add"]


def test_child_python_and_origin_mutation_do_not_affect_parent_or_sibling(base):
    child = expand(Node("child", extends="base", python="3.11"), base)
    child.origins["numpy"][0]["source"] = "modified"
    sibling = expand(Node("sibling", extends="base"), base)

    assert child.python == "3.11"
    assert base.python == sibling.python == "3.12"
    assert explain(sibling, "numpy")[0]["source"] == "rve.toml [env.base]"
    explain(sibling, "numpy")[0]["source"] = "modified"
    assert sibling.origins["numpy"][0]["source"] == "rve.toml [env.base]"


def test_package_identifiers_and_extras_are_normalized():
    effective = expand(Node("root", python="3.12", add=("My.Pkg[CLI_Core]>=1,<2",)), None)

    assert effective.requirements == {"my-pkg": "my-pkg[cli-core]<2,>=1"}
    assert [op["op"] for op in explain(effective, "my_pkg")] == ["add"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"add": ("NumPy==1.26.4",)}, "override"),
        ({"override": ("missing==2",)}, "missing"),
        ({"exclude": ("missing",)}, "missing"),
        ({"add": ("my.pkg",), "exclude": ("my_pkg",)}, "my-pkg"),
        ({"add": ("my.pkg", "MY_PKG")}, "my-pkg"),
    ],
)
def test_operations_are_only_valid_for_the_right_inherited_state(base, changes, message):
    with pytest.raises(Issue, match=message) as error:
        expand(Node("child", extends="base", **changes), base)

    assert error.value.code == 2
    assert error.value.node == "child"


def test_unset_restores_inheritance_without_rewriting_other_nodes(tmp_path):
    manifest.init(tmp_path, "base", "3.12")
    manifest.edit(tmp_path, "add", "base", values=["numpy==1.26.4"])
    manifest.edit(tmp_path, "create", "trial", extends="base", python="3.11")
    manifest.edit(tmp_path, "override", "trial", values=["NumPy==2"])

    workspace = manifest.edit(tmp_path, "unset", "trial", values=["numpy"])
    parent = expand(workspace.nodes["base"], None)
    trial = expand(workspace.nodes["trial"], parent)

    assert trial.requirements["numpy"] == "numpy==1.26.4"
    assert trial.python == "3.11" and parent.python == "3.12"
    assert [op["op"] for op in explain(trial, "numpy")] == ["add"]


def test_parent_edit_saves_valid_declaration_even_when_grandchild_loses_override_target(tmp_path):
    manifest.init(tmp_path, "base", "3.12")
    manifest.edit(tmp_path, "add", "base", values=["numpy==1"])
    manifest.edit(tmp_path, "create", "child", extends="base")
    manifest.edit(tmp_path, "create", "grandchild", extends="child")
    manifest.edit(tmp_path, "override", "grandchild", values=["numpy==2"])

    workspace = manifest.edit(tmp_path, "unset", "base", values=["NumPy"])
    parent = expand(workspace.nodes["base"], None)
    child = expand(workspace.nodes["child"], parent)

    with pytest.raises(Issue, match="numpy") as error:
        expand(workspace.nodes["grandchild"], child)

    assert error.value.node == "grandchild"
    assert manifest.load(tmp_path).nodes["base"].add == ()


def test_invalid_edit_does_not_write_any_part_of_the_batch(tmp_path):
    manifest.init(tmp_path, "base", "3.12")
    manifest.edit(tmp_path, "add", "base", values=["numpy==1"])
    manifest.edit(tmp_path, "create", "child", extends="base")
    path = tmp_path / "rve.toml"
    before = path.read_bytes()

    with pytest.raises(Issue, match="override"):
        manifest.edit(tmp_path, "add", "child", values=["requests==2", "NumPy==3"])

    assert path.read_bytes() == before


def test_requirements_file_accepts_comments_and_standard_requirements(tmp_path):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("  # source notes\n\n NumPy==2.2.6  \nrequests[socks]>=2\n")

    assert manifest.read_requirements(requirements) == ["NumPy==2.2.6", "requests[socks]>=2"]


def test_requirements_file_rejects_duplicate_normalized_names(tmp_path):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("my.pkg\n# collision\nMY_PKG\n")

    with pytest.raises(Issue, match="my-pkg") as error:
        manifest.read_requirements(requirements)

    assert error.value.source == "requirements.txt:3"


@pytest.mark.parametrize(
    "invalid",
    [
        "--index-url https://user:secret@example.invalid",
        "somepkg @ https://user:secret@example.invalid",
        "somepkg===https://user:secret@example.invalid",
        'somepkg; python_version >= "3.12"',
        "-e .",
        "-r extra.txt",
        "somepkg # inline comment",
    ],
)
def test_requirements_error_preserves_line_number_without_echoing_input(tmp_path, invalid):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(f"# public inputs\npackaging==24\n\n{invalid}\n")

    with pytest.raises(Issue) as error:
        manifest.read_requirements(requirements)

    assert error.value.source == "requirements.txt:4"
    assert "secret" not in error.value.message

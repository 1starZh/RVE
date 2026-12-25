import pytest

from env_management.errors import Issue
from env_management.workspace import manifest


def test_workspace_supports_independent_roots_and_a_deep_out_of_order_chain(tmp_path):
    nodes = [f'[env.layer{i}]\nextends = "layer{i - 1}"' for i in range(1200, 0, -1)]
    nodes += ['[env.layer0]\npython = "3.12"', '[env.another]\npython = "3.11"']
    (tmp_path / "rve.toml").write_text("schema = 1\n" + "\n".join(nodes))

    workspace = manifest.load(tmp_path)

    assert workspace.order == [f"layer{i}" for i in range(1201)] + ["another"]
    assert workspace.nodes["layer1200"].extends == "layer1199"
    assert workspace.nodes["another"].extends is None


@pytest.mark.parametrize(
    ("nodes", "message"),
    [
        (
            '[env.a]\nextends="b"\n[env.b]\nextends="c"\n[env.c]\nextends="a"',
            "a -> b -> c -> a",
        ),
        ('[env.a]\nextends="a"', "a -> a"),
        ('[env.a]\nextends="missing"', "missing"),
        ('[env.a]\nextends="base@../../elsewhere"', "名称@"),
        ('[env.a]\nextends="base@_tag"', "名称@"),
        ('[env."../outside"]\npython="3.12"', "a-z"),
        ('[env.a]\npython="3.12"\npython="3.11"', "overwrite"),
        ('[env.a]\npython="3.12"\npyton="3.11"', "pyton"),
        ('[env.a]\npython="3.12.1"', "X.Y"),
        ('[env.a]\nimports=["skip-bad"]', "imports"),
        ("[env.a]", "python"),
    ],
)
def test_load_rejects_invalid_graph_and_declarations(tmp_path, nodes, message):
    (tmp_path / "rve.toml").write_text("schema = 1\n" + nodes + "\n")

    with pytest.raises(Issue) as error:
        manifest.load(tmp_path)

    assert error.value.code == 2
    assert error.value.source.startswith("rve.toml")
    assert message.lower() in error.value.message.lower()


def test_fixed_parent_can_outlive_parent_declaration(tmp_path):
    (tmp_path / "rve.toml").write_text('schema=1\n[env.paper]\nextends="legacy@baseline"\n')

    workspace = manifest.load(tmp_path)

    assert workspace.order == ["paper"]
    assert workspace.nodes["paper"].extends == "legacy@baseline"


@pytest.mark.parametrize(
    ("parent", "select", "message"),
    [
        ("conda_root", (), "select"),
        ("managed", ("numpy",), "select"),
        ("conda_root", ("my.pkg", "my_pkg"), "my-pkg"),
    ],
)
def test_select_requires_a_unique_package_list_and_a_conda_parent(
    tmp_path, parent, select, message
):
    manifest.init(tmp_path, "managed", "3.12")
    manifest.edit(tmp_path, "attach", "conda_root")
    before = (tmp_path / "rve.toml").read_bytes()

    with pytest.raises(Issue, match=message):
        manifest.edit(tmp_path, "create", "trial", extends=parent, select=select)

    assert (tmp_path / "rve.toml").read_bytes() == before


def test_init_refuses_overwrite_and_keeps_ignore_content(tmp_path):
    ignore = tmp_path / ".gitignore"
    ignore.write_text("# local settings\nconfig.private")

    workspace = manifest.init(tmp_path, "main", "3.12")
    assert workspace.main == "main"
    assert workspace.nodes["main"].python == "3.12"
    assert ignore.read_text().splitlines() == ["# local settings", "config.private", "/.rve/"]
    before = (tmp_path / "rve.toml").read_bytes()

    with pytest.raises(Issue, match="已存在"):
        manifest.init(tmp_path, "another", "3.11")

    assert (tmp_path / "rve.toml").read_bytes() == before


def test_edit_preserves_comments_and_bindings(tmp_path):
    path = tmp_path / "rve.toml"
    path.write_text(
        'schema = 1\n[workspace]\nmain = "base"\n'
        '# base comment\n[env.base]\npython = "3.12" # pin the minor\n'
        'add = ["packaging"] # required at runtime\n'
        '# target comment\n[target.start]\nmodule = "app.main"\nenv = "base"\n'
        '# directories comment\n[bindings.directories]\n"tools" = "base"\n'
    )

    workspace = manifest.edit(tmp_path, "add", "base", values=["requests"])

    assert workspace.nodes["base"].add == ("packaging", "requests")
    assert workspace.routing.targets == {"start": {"module": "app.main", "env": "base"}}
    assert workspace.directories == {"tools": "base"}
    for comment in (
        "# base comment",
        "# pin the minor",
        "# required at runtime",
        "# target comment",
        "# directories comment",
    ):
        assert comment in path.read_text()
    assert workspace.nodes["base"].source == "rve.toml [env.base]"


@pytest.mark.parametrize(
    "declaration",
    ['env = { base = { python = "3.12" } }', 'env.base.python = "3.12"'],
)
def test_inline_and_dotted_toml_declarations_remain_editable(tmp_path, declaration):
    path = tmp_path / "rve.toml"
    path.write_text(f"schema = 1\n{declaration}\n")

    manifest.edit(tmp_path, "add", "base", values=["packaging"])
    workspace = manifest.edit(tmp_path, "create", "trial", extends="base")

    assert workspace.nodes["base"].add == ("packaging",)
    assert workspace.nodes["trial"].extends == "base"


@pytest.mark.parametrize(
    "extra",
    [
        '[target.app]\nscript="app.py"\nmodule="app"\nenv="main"\n',
        '[target.app]\nmodule="app"\nenv="unknown"\n',
        '[target.app]\nmodule="app"\nenv="main"\nexports=["predict"]\n',
        '[bindings.directories]\n"tools"="unknown"\n',
    ],
)
def test_invalid_routing_has_configuration_source(tmp_path, extra):
    manifest.init(tmp_path, "main", "3.12")
    path = tmp_path / "rve.toml"
    path.write_text(path.read_text() + "\n" + extra)

    with pytest.raises(Issue) as error:
        manifest.load(tmp_path)

    assert error.value.source.startswith(("rve.toml [target.", "rve.toml [bindings."))


def test_remove_rejects_references_and_external_nodes(tmp_path):
    manifest.init(tmp_path, "main", "3.12")
    manifest.edit(tmp_path, "create", "child", extends="main")
    manifest.edit(tmp_path, "create", "leaf", extends="child")
    manifest.edit(tmp_path, "attach", "system")
    path = tmp_path / "rve.toml"
    path.write_text(path.read_text() + '\n[target.job]\nmodule="job"\nenv="leaf"\n')
    before = path.read_bytes()

    for name in ["main", "child", "leaf", "system"]:
        with pytest.raises(Issue):
            manifest.edit(tmp_path, "remove", name)
        assert path.read_bytes() == before


def test_empty_init_allows_external_attachment_and_default_selection(tmp_path):
    workspace = manifest.init(tmp_path)
    assert workspace.main is None and workspace.nodes == {}

    manifest.edit(tmp_path, "attach", "system", main=True)
    manifest.edit(tmp_path, "create", "trial", extends="system", select=["NumPy"])
    workspace = manifest.edit(tmp_path, "attach", "system")

    assert workspace.main == "system"
    assert workspace.nodes["system"].external == "conda"
    assert workspace.nodes["trial"].select == ("NumPy",)


def test_module_bindings_survive_edits_and_protect_referenced_environments(tmp_path):
    path = tmp_path / "rve.toml"
    path.write_text(
        'schema=1\n[workspace]\nmain="main"\n[env.main]\npython="3.12"\n'
        '[env.vision]\npython="3.11"\n[bindings.modules]\n"perception.detector"="vision@v1"\n'
    )
    workspace = manifest.edit(tmp_path, "add", "main", values=["requests"])
    assert workspace.modules == workspace.routing.modules == {"perception.detector": "vision@v1"}
    before = path.read_bytes()
    with pytest.raises(Issue, match="绑定"):
        manifest.edit(tmp_path, "remove", "vision")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("binding", "message"),
    [
        ('"pkg.*"="main"', "模块名"),
        ('"pkg..mod"="main"', "模块名"),
        ('"pkg.mod"="missing"', "未知环境"),
        ('"pkg.mod"="external@v1"', "外部环境"),
    ],
)
def test_module_bindings_validate_name_and_environment(tmp_path, binding, message):
    (tmp_path / "rve.toml").write_text(
        'schema=1\n[workspace]\nmain="main"\n[env.main]\npython="3.12"\n'
        f'[env.external]\nexternal="conda"\n[bindings.modules]\n{binding}\n'
    )
    with pytest.raises(Issue, match=message) as error:
        manifest.load(tmp_path)
    assert error.value.source.startswith("rve.toml [bindings.modules]")


def test_module_binding_requires_main(tmp_path):
    (tmp_path / "rve.toml").write_text(
        'schema=1\n[env.vision]\npython="3.11"\n[bindings.modules]\ndetector="vision"\n'
    )
    with pytest.raises(Issue, match="workspace.main"):
        manifest.load(tmp_path)

import pytest

from env_management.backends import conda
from env_management.errors import Issue
from env_management.workspace import install_edit, manifest, queries, revisions

BASE = """schema = 1
[env.base]
python = "3.12"
add = ["NumPy==1.26.4", "requests[socks]>=2"] # shared

[env.sibling]
extends = "base"

[env.vision]
extends = "base" # keep
"""


def test_install_overrides_only_in_child_and_does_not_write(tmp_path):
    path = tmp_path / "rve.toml"
    path.write_text(BASE)
    ws = manifest.load(tmp_path)

    content = install_edit.render(ws, BASE, "vision", ["numpy==2.2.6", "Pillow"])

    assert path.read_text() == BASE
    assert content.startswith(BASE)
    updated = manifest._parse(tmp_path, content)
    assert updated.nodes["vision"].override == ("numpy==2.2.6",)
    assert updated.nodes["vision"].add == ("pillow",)
    assert queries.effective(updated, "vision").requirements["numpy"] == "numpy==2.2.6"
    for name in ("base", "sibling"):
        assert queries.effective(updated, name) == queries.effective(ws, name)
    assert ws.nodes["vision"].override == ()


def test_replace_local_entries_in_place_and_merge_extras(tmp_path):
    original = BASE + (
        'override = ["numpy==2"] # citation\nadd = [\n    "foo[bar]==1", # why\n    "other",\n]\n'
    )
    result = install_edit.render(
        manifest._parse(tmp_path, original),
        original,
        "vision",
        ["NumPy==3", "foo[baz]", "requests==3"],
    )
    assert result == original.replace("numpy==2", 'numpy==3", "requests[socks]==3').replace(
        "foo[bar]", "foo[bar,baz]"
    )


def test_bare_and_identical_requests_preserve_existing_declarations(tmp_path):
    original = BASE + 'add = ["Local>=1,<5"]\noverride = ["NumPy==2"]\n'
    ws = manifest._parse(tmp_path, original)
    for name, requirements in [
        ("sibling", ["NumPy", "requests[socks]>=2"]),
        ("vision", ["local", "numpy", "requests"]),
        ("base", ["numpy", "requests"]),
    ]:
        assert install_edit.render(ws, original, name, requirements) == original


@pytest.mark.parametrize(
    "declaration",
    [
        'env = { base = { python = "3.12", add = ["x==1"] } }',
        'env.base.python = "3.12"\nenv.base.add = ["x==1"]',
    ],
)
def test_root_install_updates_add_for_inline_and_dotted_tables(tmp_path, declaration):
    original = f"schema = 1\n{declaration}\n"
    ws = manifest._parse(tmp_path, original)
    result = install_edit.render(ws, original, "base", ["x==2", "y"])
    assert result == original.replace('["x==1"]', '["x==2", "y"]')


def test_restore_inheritance_and_replace_exclusions_in_one_batch(tmp_path):
    original = BASE + 'override = ["numpy==2"]\nexclude = ["requests"] # keep\n'
    ws = manifest._parse(tmp_path, original)
    result = install_edit.render(ws, original, "vision", ["numpy==1.26.4", "requests"])
    assert result == BASE + "override = []\nexclude = [] # keep\n"
    result = install_edit.render(ws, original, "vision", ["requests[security]==3"])
    node = manifest._parse(tmp_path, result).nodes["vision"]
    assert node.exclude == ()
    assert node.override == ("numpy==2", "requests[security,socks]==3")


def test_follows_grandparent_overrides_and_exclusions(tmp_path):
    original = BASE + (
        'override = ["numpy==2"]\nexclude = ["requests"]\n[env.leaf]\nextends = "vision"\n'
    )
    ws = manifest._parse(tmp_path, original)
    result = install_edit.render(ws, original, "leaf", ["numpy==2", "requests"])
    node = manifest._parse(tmp_path, result).nodes["leaf"]
    assert node.override == ()
    assert node.add == ("requests",)


def test_uses_pinned_effective_parent_even_if_removed(tmp_path, monkeypatch):
    original = 'schema = 1\n[env.vision]\nextends = "old@v1"\n'

    def read(root, ref):
        assert (root, ref) == (tmp_path, "old@v1")
        return {
            "effective": {
                "python": "3.12",
                "requirements": {"x": "x==1"},
                "excluded": [],
                "origins": {},
            }
        }

    monkeypatch.setattr(revisions, "read", read)
    ws = manifest._parse(tmp_path, original)
    assert (
        install_edit.render(ws, original, "vision", ["x==2"]) == original + 'override = ["x==2"]\n'
    )


def test_external_parent_only_contributes_selected_packages(tmp_path, monkeypatch):
    original = (
        'schema=1\n[env.ext]\nexternal="conda"\n[env.vision]\nextends="ext"\nselect=["NumPy"]\n'
    )

    def projection(root, parent, selected):
        assert (root, parent, selected) == (tmp_path, "ext", ("NumPy",))
        return "3.12", {"numpy": "numpy==1"}

    monkeypatch.setattr(conda, "projection", projection)
    ws = manifest._parse(tmp_path, original)
    result = install_edit.render(ws, original, "vision", ["numpy==2", "torch"])
    node = manifest._parse(tmp_path, result).nodes["vision"]
    assert node.override == ("numpy==2",)
    assert node.add == ("torch",)


@pytest.mark.parametrize(
    ("name", "requirements", "message"),
    [
        ("missing", ["x"], "未知环境"),
        ("ext", ["x"], "外部"),
        ("vision", [], "至少"),
        ("vision", ["Foo_Bar", "foo.bar==1"], "重复"),
        ("vision", ["Foo", "foo"], "重复"),
        ("vision", ["valid", "x @ https://example.org/x.whl"], "仅支持"),
        ("vision", ["--upgrade"], "依赖"),
    ],
)
def test_rejects_invalid_batch(tmp_path, name, requirements, message):
    original = BASE + '[env.ext]\nexternal = "conda"\n'
    with pytest.raises(Issue, match=message) as error:
        install_edit.render(manifest._parse(tmp_path, original), original, name, requirements)
    assert error.value.code == 2


def test_upgrade_only_relaxes_requested_constraints_and_combines_extras(tmp_path):
    original = BASE + 'add = ["Local[abc]>=1,<5", "untouched==4"]\n'
    ws = manifest._parse(tmp_path, original)
    result = install_edit.render(
        ws, original, "vision", ["local[xyz]", "numpy", "requests<4"], upgrade=True
    )
    assert result.startswith(BASE)
    updated = manifest._parse(tmp_path, result)
    assert updated.nodes["vision"].add == ("local[abc,xyz]", "untouched==4")
    assert updated.nodes["vision"].override == ("numpy", "requests[socks]<4")
    assert queries.effective(updated, "sibling") == queries.effective(ws, "sibling")


def test_upgrade_replaces_local_pin_and_exclusion_without_losing_extras(tmp_path):
    original = BASE + 'override = ["numpy[extra]==2"]\nexclude = ["requests"]\n'
    ws = manifest._parse(tmp_path, original)
    result = install_edit.render(ws, original, "vision", ["numpy", "requests"], upgrade=True)
    node = manifest._parse(tmp_path, result).nodes["vision"]
    assert node.override == ("numpy[extra]", "requests[socks]")
    assert node.exclude == ()


def test_uninstall_drops_local_and_excludes_inherited_even_if_overridden(tmp_path):
    original = BASE + 'add = ["foo_bar[extra]==1", "other"] # keep\noverride = ["numpy==2"]\n'
    path = tmp_path / "rve.toml"
    path.write_text(original)
    ws = manifest.load(tmp_path)
    packages = ["foo.bar", "NumPy", "requests", "unknown", "numpy"]
    result = install_edit.uninstall(ws, original, "vision", packages)
    assert path.read_text() == original
    assert result.startswith(BASE + 'add = ["other"] # keep\n')
    updated = manifest._parse(tmp_path, result)
    node = updated.nodes["vision"]
    assert node.override == ()
    assert node.exclude == ("numpy", "requests")
    assert queries.effective(updated, "vision").requirements == {"other": "other"}
    assert install_edit.uninstall(updated, result, "vision", packages) == result
    path.write_text(result)
    restored = manifest.edit(tmp_path, "unset", "vision", values=["numpy"])
    assert queries.effective(restored, "vision").requirements["numpy"] == "numpy==1.26.4"


@pytest.mark.parametrize(
    ("name", "packages", "message"),
    [
        ("missing", ["x"], "未知环境"),
        ("ext", ["x"], "外部"),
        ("vision", [], "至少"),
        ("vision", ["numpy", "requests==2"], "包名"),
    ],
)
def test_uninstall_rejects_invalid_batch(tmp_path, name, packages, message):
    original = BASE + '[env.ext]\nexternal = "conda"\n'
    with pytest.raises(Issue, match=message) as error:
        install_edit.uninstall(manifest._parse(tmp_path, original), original, name, packages)
    assert error.value.code == 2


def test_parent_removal_repairs_only_affected_floating_descendants(tmp_path):
    original = BASE + (
        'override = ["numpy==2"]\n'
        '[env.leaf]\nextends = "vision"\n'
        'override = ["numpy==3"]\nexclude = ["requests"]\n'
        '[env.other]\nextends = "sibling"\noverride = ["requests[security]==3"]\n'
        '[env.pinned]\nextends = "base@v1"\nexclude = ["numpy"]\n'
    )
    ws = manifest._parse(tmp_path, original)
    content = install_edit.uninstall(ws, original, "base", ["numpy", "requests"])
    updated, result = install_edit.reconcile_children(
        ws, content, "base", queries.effective(ws, "base")
    )
    assert "add = [] # shared" in result
    assert updated.nodes["vision"].add == ("numpy==2",)
    assert updated.nodes["vision"].override == ()
    assert updated.nodes["leaf"].exclude == ()
    assert updated.nodes["leaf"].override == ("numpy==3",)
    assert queries.effective(updated, "leaf").requirements == {"numpy": "numpy==3"}
    assert queries.effective(updated, "sibling").requirements == {}
    assert updated.nodes["other"].add == ("requests[security]==3",)
    assert updated.nodes["pinned"] == ws.nodes["pinned"]


DIRECT = {
    "camera-sdk": {
        "kind": "wheel",
        "filename": "camera_sdk-1.0-py3-none-any.whl",
        "sha256": "a" * 64,
    }
}


def test_direct_wheel_overrides_identical_parent_pin_until_changed_or_uninstalled(tmp_path):
    original = BASE.replace("NumPy==1.26.4", "camera-sdk==1.0")
    ws = manifest._parse(tmp_path, original)
    content = install_edit.render(ws, original, "vision", ["camera-sdk==1.0"], direct=DIRECT)
    updated = manifest._parse(tmp_path, content)
    assert updated.nodes["vision"].override == ("camera-sdk==1.0",)
    assert updated.nodes["vision"].direct == DIRECT
    assert install_edit.render(updated, content, "vision", ["camera_sdk"]) == content
    assert updated.nodes["base"].direct == {}

    upgraded = install_edit.render(updated, content, "vision", ["camera-sdk"], upgrade=True)
    changed = install_edit.render(updated, content, "vision", ["camera-sdk==2.0"])
    removed = install_edit.uninstall(updated, content, "vision", ["camera-sdk"])
    for result in (upgraded, changed, removed):
        assert manifest._parse(tmp_path, result).nodes["vision"].direct == {}


def test_direct_wheel_survives_parent_add_and_removal_with_the_same_version(tmp_path):
    ws = manifest._parse(tmp_path, BASE)
    content = install_edit.render(ws, BASE, "vision", ["camera-sdk==1.0"], direct=DIRECT)
    updated = manifest._parse(tmp_path, content)
    before = queries.effective(updated, "base")
    added = install_edit.render(updated, content, "base", ["camera-sdk==1.0"])
    updated, content = install_edit.reconcile_children(updated, added, "base", before)
    assert updated.nodes["vision"].override == ("camera-sdk==1.0",)
    assert updated.nodes["vision"].direct == DIRECT

    before = queries.effective(updated, "base")
    removed = install_edit.uninstall(updated, content, "base", ["camera-sdk"])
    updated, _ = install_edit.reconcile_children(updated, removed, "base", before)
    assert updated.nodes["vision"].add == ("camera-sdk==1.0",)
    assert updated.nodes["vision"].direct == DIRECT


def test_direct_package_can_change_wheels_then_switch_to_index(tmp_path):
    original = 'schema = 1\nenv = { base = { python = "3.12" } }\n'
    ws = manifest._parse(tmp_path, original)
    content = install_edit.render(ws, original, "base", ["camera-sdk==1.0"], direct=DIRECT)
    updated = manifest._parse(tmp_path, content)
    replacement = {"camera-sdk": {**DIRECT["camera-sdk"], "sha256": "b" * 64}}
    content = install_edit.render(updated, content, "base", ["camera-sdk==1.0"], direct=replacement)
    updated = manifest._parse(tmp_path, content)
    assert updated.nodes["base"].direct == replacement
    changed = install_edit.render(updated, content, "base", ["camera-sdk==2"])
    assert "direct" not in changed
    assert (
        queries.effective(manifest._parse(tmp_path, changed), "base").requirements["camera-sdk"]
        == "camera-sdk==2"
    )

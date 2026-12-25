import hashlib
import json
import os
import subprocess
import sys

import pytest

from env_management.backends import conda
from env_management.errors import Issue


def _dist(site, name, version, *, installer="pip", direct_url=None):
    folder = site / f"{name.replace('-', '_')}-{version}.dist-info"
    folder.mkdir()
    (folder / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n\n", encoding="utf-8")
    if installer is not None:
        (folder / "INSTALLER").write_text(installer + "\n", encoding="utf-8")
    if direct_url is not None:
        (folder / "direct_url.json").write_text(json.dumps({"url": direct_url}), encoding="utf-8")
    return folder


def _record(directory, name, version, *, files=()):
    (directory / f"{name}-{version}-0.json").write_text(
        json.dumps({"name": name, "version": version, "build": "0", "files": list(files)}),
        encoding="utf-8",
    )


def _digest(prefix):
    return {
        file.relative_to(prefix): hashlib.sha256(file.read_bytes()).hexdigest()
        for file in prefix.rglob("*")
        if file.is_file()
    }


@pytest.fixture
def mixed_prefix(tmp_path):
    prefix = tmp_path / "external"
    records = prefix / "conda-meta"
    records.mkdir(parents=True)
    site = prefix / "lib/python3.12/site-packages"
    site.mkdir(parents=True)
    executable = prefix / "bin/python"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\nexit 71\n", encoding="utf-8")
    executable.chmod(0o755)
    _record(records, "python", "3.12.10")
    _record(records, "setuptools", "84.2.1")
    _record(
        records,
        "vendor-python",
        "1.0",
        files=[
            "lib/python3.12/site-packages/vendor_dist-1.0.dist-info/METADATA",
            "lib/python3.12/site-packages/lost_dist-1.0.dist-info/METADATA",
        ],
    )
    _dist(site, "setuptools", "78.1.0")
    _dist(site, "vendor-dist", "1.0")
    _dist(site, "plain-dist", "1.0")
    _dist(site, "other-dist", "1.0")
    _dist(site, "local-dist", "1.0+lab")
    _dist(site, "unknown-dist", "1.0", installer=None)
    _dist(site, "direct-dist", "1.0", direct_url="https://token@example.invalid/private.whl")
    return prefix, site


def test_scan_preserves_mixed_ownership_and_blocks_unreproducible_selections(mixed_prefix):
    prefix, _ = mixed_prefix
    before = _digest(prefix)
    inventory = conda.scan(prefix)
    assert inventory.python == "3.12"
    assert inventory.conflicts["setuptools"].versions == ("84.2.1", "78.1.0")
    assert "lost-dist" in inventory.missing_metadata
    projection = conda.select(
        inventory,
        [
            "Plain_Dist",
            "setuptools",
            "direct-dist",
            "local-dist",
            "unknown-dist",
            "vendor-dist",
            "lost-dist",
        ],
    )
    assert projection.selected == {"plain-dist": "plain-dist==1.0"}
    assert set(projection.blocked) == {
        "setuptools",
        "direct-dist",
        "local-dist",
        "unknown-dist",
        "vendor-dist",
        "lost-dist",
    }
    assert "other-dist" in projection.omitted
    assert "token" not in repr(inventory)
    assert _digest(prefix) == before


def test_symlinked_metadata_outside_prefix_is_omitted(mixed_prefix, tmp_path):
    prefix, site = mixed_prefix
    outside = tmp_path / "outside"
    outside.mkdir()
    direct = _dist(outside, "outside-dist", "4.0")
    (site / direct.name).symlink_to(direct, target_is_directory=True)
    inventory = conda.scan(prefix)
    projection = conda.select(inventory, ["outside-dist"])
    assert "outside-dist" not in projection.selected
    assert "outside-dist" in inventory.missing_metadata


def test_conda_ownership_tracks_files_shared_with_differently_named_distributions(mixed_prefix):
    prefix, site = mixed_prefix
    _record(
        prefix / "conda-meta",
        "vendor-native",
        "1.0",
        files=(
            "lib/python3.12/site-packages/vendor_package/__init__.py",
            "bin/vendor-entry",
            "bin/vendor-absolute",
        ),
    )
    owned = _dist(site, "vendor-package", "1.0")
    (owned / "RECORD").write_text("vendor_package/__init__.py,,\n", encoding="utf-8")
    entrypoint = _dist(site, "vendor-entrypoint", "1.0")
    (entrypoint / "RECORD").write_text("../../../bin/vendor-entry,,\n", encoding="utf-8")
    absolute = _dist(site, "vendor-absolute", "1.0")
    (absolute / "RECORD").write_text(f"{prefix}/bin/vendor-absolute,,\n", encoding="utf-8")
    candidate = conda.select(
        conda.scan(prefix), ["vendor-package", "vendor-entrypoint", "vendor-absolute"]
    )
    assert set(candidate.blocked) == {"vendor-package", "vendor-entrypoint", "vendor-absolute"}


def test_malformed_record_blocks_its_package_without_hiding_other_options(mixed_prefix):
    prefix, site = mixed_prefix
    broken = _dist(site, "broken-record", "1.0")
    (broken / "RECORD").write_text('"unterminated,path\n', encoding="utf-8")
    candidate = conda.select(conda.scan(prefix), ["broken-record", "plain-dist"])
    assert "broken-record" in candidate.blocked
    assert candidate.selected == {"plain-dist": "plain-dist==1.0"}


def test_attach_and_refresh_keep_a_read_only_local_binding(mixed_prefix, tmp_path):
    from env_management.workspace import manifest

    prefix, site = mixed_prefix
    root = tmp_path / "project"
    root.mkdir()
    manifest.init(root, None, None)
    before = _digest(prefix)
    conda.attach(root, "external", prefix, main=True)
    assert _digest(prefix) == before
    assert manifest.load(root).main == "external"
    assert manifest.load(root).nodes["external"].external == "conda"
    assert str(prefix) not in (root / "rve.toml").read_text(encoding="utf-8")
    original = conda.inspect(root, "external")
    assert original["fingerprint"] == original["current"]
    assert conda.projection(root, "external", ["plain-dist"]) == (
        "3.12",
        {"plain-dist": "plain-dist==1.0"},
    )
    with pytest.raises(Issue) as missing_selection:
        conda.projection(root, "external", [])
    assert missing_selection.value.code == 2

    selected_metadata = site / "plain_dist-1.0.dist-info/METADATA"
    selected_metadata.write_text("Name: plain-dist\nVersion: 2.0\n\n", encoding="utf-8")
    drift = conda.inspect(root, "external")
    assert original["fingerprint"] == drift["fingerprint"] != drift["current"]
    assert "plain-dist" in drift["differences"]["distributions"]
    with pytest.raises(Issue) as stale:
        conda.projection(root, "external", ["plain-dist"])
    assert stale.value.code == 5
    changed = _digest(prefix)
    conda.refresh(root, "external")
    assert conda.projection(root, "external", ["plain-dist"]) == (
        "3.12",
        {"plain-dist": "plain-dist==2.0"},
    )
    assert _digest(prefix) == changed

    unselected_metadata = site / "other_dist-1.0.dist-info/METADATA"
    unselected_metadata.write_text("Name: other-dist\nVersion: 2.0\n\n", encoding="utf-8")
    conda.refresh(root, "external")
    assert conda.projection(root, "external", ["plain-dist"]) == (
        "3.12",
        {"plain-dist": "plain-dist==2.0"},
    )

    (selected_metadata.parent / "direct_url.json").write_text(
        '{"url": "file:///private/plain.whl"}', encoding="utf-8"
    )
    conda.refresh(root, "external")
    assert "plain-dist" in conda.preview(root, "external", ["plain-dist"]).blocked
    with pytest.raises(Issue) as ineligible:
        conda.projection(root, "external", ["plain-dist"])
    assert ineligible.value.code == 3

    selected_metadata.unlink()
    conda.refresh(root, "external")
    assert "plain-dist" in conda.preview(root, "external", ["plain-dist"]).blocked
    with pytest.raises(Issue) as missing:
        conda.projection(root, "external", ["plain-dist"])
    assert missing.value.code == 3


def test_pinned_binding_can_be_checked_after_declaration_is_removed(mixed_prefix, tmp_path):
    from env_management.workspace import manifest

    prefix, _ = mixed_prefix
    root = tmp_path / "project"
    root.mkdir()
    manifest.init(root, None, None)
    conda.attach(root, "external", prefix)
    original = conda.inspect(root, "external")
    (root / "rve.toml").write_text("[env]\n", encoding="utf-8")
    with pytest.raises(Issue) as missing:
        conda.inspect(root, "external")
    assert missing.value.code == 2
    assert conda.inspect(root, "external", require_declared=False) == original


@pytest.mark.parametrize("conda_variable", ("CONDA_EXE", "RVE_CONDA_EXE"))
def test_external_command_restores_shims_after_conda_activation(
    mixed_prefix, tmp_path, monkeypatch, conda_variable
):
    prefix, _ = mixed_prefix
    shim = tmp_path / "shim path"
    shim.mkdir()
    fake_conda = tmp_path / "mock-conda"
    fake_conda.write_text(
        '#!/bin/sh\n[ "$1 $2 $3" = "run --no-capture-output -p" ] || exit 30\n'
        'PATH="$4/bin:$PATH"; export PATH\nshift 4\nexec "$@"\n',
        encoding="utf-8",
    )
    fake_conda.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv(conda_variable, str(fake_conda))
    argv = conda.command(
        prefix, ["/bin/sh", "-c", 'printf "%s\n%s\n" "$PATH" "$1"', "sh", "with spaces"], shims=shim
    )
    assert argv[0] == str(fake_conda)
    result = subprocess.run(argv, capture_output=True, text=True, check=True)
    path, argument = result.stdout.splitlines()
    assert path.split(os.pathsep)[:2] == [str(shim), str(prefix / "bin")]
    assert argument == "with spaces"


def test_without_conda_active_hooks_require_conda_executable(mixed_prefix, tmp_path, monkeypatch):
    prefix, _ = mixed_prefix
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert conda.command(prefix, ["python", "-V"]) == [str(prefix / "bin/python"), "-V"]
    hooks = prefix / "etc/conda/activate.d"
    hooks.mkdir(parents=True)
    (hooks / "requires-activation.sh").touch()
    with pytest.raises(Issue, match="Conda") as missing:
        conda.command(prefix, ["python", "-V"])
    assert missing.value.code == 4


def test_external_run_warns_on_drift_and_keeps_user_status(
    mixed_prefix, cli, tmp_path, monkeypatch
):
    prefix, site = mixed_prefix
    # Exercise the direct launcher even on runners with conda in /usr/bin.
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cli("init", "--empty").returncode == 0
    assert cli("attach", "external", "--conda", str(prefix)).returncode == 0
    (site / "plain_dist-1.0.dist-info/METADATA").write_text(
        "Name: plain-dist\nVersion: 2.0\n\n", encoding="utf-8"
    )
    before = _digest(prefix)
    result = cli("run", "external", "--", "python", "-V")
    assert result.returncode == 71, result.stderr
    assert "警告" in result.stderr and "external" in result.stderr
    assert _digest(prefix) == before


def test_selected_child_keeps_its_build_across_unselected_drift_and_source_outage(
    tmp_path, wheels, cli
):
    from wheelhouse import make_wheel

    def invoke(*argv, code=0):
        result = cli(*argv, "--json")
        assert result.returncode == code, (argv, result.stdout, result.stderr)
        return json.loads(result.stdout)

    def child_version():
        result = cli(
            "run", "child", "--", "python", "-c", "import plain_dist; print(plain_dist.__version__)"
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    prefix = tmp_path / "source prefix"
    records = prefix / "conda-meta"
    records.mkdir(parents=True)
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    _record(records, "python", f"{python}.{sys.version_info.micro}")
    site = prefix / f"lib/python{python}/site-packages"
    site.mkdir(parents=True)
    selected = _dist(site, "plain-dist", "1.0")
    omitted = _dist(site, "other-dist", "1.0")
    for version in ("1.0", "1.0+lab", "2.0"):
        make_wheel(wheels, "plain-dist", version)

    invoke("init", "--empty")
    invoke("attach", "external", "--conda", str(prefix), "--main")
    invoke("create", "child", "--extends", "external", code=2)
    invoke("create", "child", "--extends", "external", "--select", "plain-dist")
    before = _digest(prefix)
    initial = invoke("plan", "child")["data"]
    selection = initial["selections"]["child"]
    assert selection["selected"] == {"plain-dist": "plain-dist==1.0"}
    assert "other-dist" in selection["omitted"] and not selection["blocked"]
    assert selection["match"] == "version-only"
    assert invoke("apply", initial["id"])["data"]["built"] == ["child"]
    assert child_version() == "1.0"
    assert _digest(prefix) == before

    old_plan = invoke("plan", "child")["data"]
    (omitted / "METADATA").write_text("Name: other-dist\nVersion: 2.0\n\n", encoding="utf-8")
    invoke("apply", old_plan["id"], code=5)
    invoke("refresh", "external")
    relink = invoke("plan", "child")["data"]
    assert invoke("apply", relink["id"])["data"]["built"] == []
    assert child_version() == "1.0"

    (selected / "METADATA").write_text("Name: plain-dist\nVersion: 2.0\n\n", encoding="utf-8")
    invoke("refresh", "external")
    upgrade = invoke("plan", "child")["data"]
    assert upgrade["changes"]["child"]["plain-dist"] == ["1.0", "2.0"]
    assert child_version() == "1.0"
    assert invoke("apply", upgrade["id"])["data"]["built"] == ["child"]
    prefix.rename(tmp_path / "offline source prefix")
    assert child_version() == "2.0"

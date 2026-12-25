"""Exercise the release installer with an isolated HOME and a pinned local wheelhouse."""

import hashlib
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from wheelhouse import make_wheel

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def installer(tmp_path, monkeypatch):
    home = tmp_path / "user home"
    home.mkdir()
    profile = home / ".profile"
    profile.write_text("# user startup file\n")
    monkeypatch.setenv("HOME", str(home))
    uv = shutil.which("uv")
    assert uv, "installer integration tests require uv"
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    runtime_root = tmp_path / "runtime"
    python = runtime_root / "bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    runtime = tmp_path / "runtime.tar.gz"
    with tarfile.open(runtime, "w:gz") as archive:
        archive.add(python.parent, arcname="bin")

    def build(version, *, broken=False, interrupted=False):
        wheelhouse = tmp_path / f"wheels {version}"
        module = f"""import json
import os
import signal
import sys

def main():
    if sys.argv[1:] == ["--version"]:
        print("rve {version}")
    elif sys.argv[1:] == ["completion", "bash"]:
        print("complete -W 'activate' rve")
    else:
        if {interrupted}:
            os.kill(os.getppid(), signal.SIGTERM)
        print(json.dumps({{"ok": {not broken}}}))
        return {int(broken)}
"""
        make_wheel(
            wheelhouse,
            "rve-robotics",
            version,
            ["uv==0.14.0"],
            modules={
                "fixture_rve.py": module,
                f"rve_robotics-{version}.dist-info/entry_points.txt": "[console_scripts]\nrve = fixture_rve:main\n",
            },
        )
        make_wheel(
            wheelhouse,
            "uv",
            "0.14.0",
            modules={
                "uv-0.14.0.data/scripts/uv": f'#!/bin/sh\nexec {shlex.quote(uv)} "$@"\n',
            },
        )
        make_wheel(wheelhouse, "pip", "25.0")
        make_wheel(wheelhouse, "packaging", "24.0")
        make_wheel(wheelhouse, "tomlkit", "0.12.0")
        bundle = tmp_path / f"bundle {version}"
        subprocess.run(
            [
                sys.executable,
                str(REPO / "scripts/build_release.py"),
                "--runtime",
                str(runtime),
                "--wheels",
                str(wheelhouse),
                "--output",
                str(bundle),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return bundle

    def install(bundle, *args):
        return subprocess.run(
            ["/bin/sh", str(bundle / "install.sh"), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    return build, install, home / ".local/bin/rve", profile


def test_install_without_system_uv_and_repeat(installer):
    build, install, command, profile = installer
    bundle = build("1.0")
    result = install(bundle)
    assert result.returncode == 0, result.stderr
    assert 'export PATH="$HOME/.local/bin:$PATH"' in result.stdout
    original = command.readlink()
    assert subprocess.check_output([command, "--version"], text=True).strip() == "rve 1.0"
    result = install(bundle)
    assert result.returncode == 0, result.stderr
    assert command.readlink() == original
    assert profile.read_text() == "# user startup file\n"
    shell = subprocess.run(
        ["/bin/bash", "--noprofile", "-ic", "complete -p rve && rve --version"],
        check=False,
        text=True,
        capture_output=True,
    )
    assert shell.returncode == 0, shell.stderr
    assert shell.stdout.splitlines()[-1] == "rve 1.0"


def test_install_shell_setup_opt_out_and_invalid_option(installer):
    build, install, command, profile = installer
    bundle = build("1.0")
    assert install(bundle, "--help").returncode == 0
    assert not command.exists()
    assert install(bundle, "--no-such-option").returncode != 0
    assert not command.exists()
    assert install(bundle, "--no-modify-path").returncode == 0
    assert command.is_file()
    assert not (profile.parent / ".bashrc").exists()


def test_source_install_exposes_command_immediately_and_preserves_shell(installer, tmp_path):
    build, _, command, _ = installer
    bundle = build("1.0")
    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            """
            previous=$(umask)
            source "$INSTALLER" || exit 1
            [[ $(umask) == "$previous" && $- != *e* && $- != *u* ]] || exit 2
            complete -p rve && rve --version && command -v rve
            """,
        ],
        env={
            "HOME": str(command.parents[2]),
            "PATH": "/usr/bin:/bin",
            "INSTALLER": str(bundle / "install.sh"),
        },
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-2:] == ["rve 1.0", str(command)]


def test_shell_setup_problem_preserves_user_file_and_reports_manual_step(installer):
    build, install, command, profile = installer
    (profile.parent / ".bashrc").symlink_to(profile)
    result = install(build("1.0"))
    assert result.returncode == 0 and command.is_file()
    assert ".bashrc" in result.stderr
    assert "export PATH=" in result.stdout
    assert profile.read_text() == "# user startup file\n"


def test_install_finds_third_party_command_on_path(installer, tmp_path, monkeypatch):
    build, install, command, _ = installer
    other = tmp_path / "third party/rve"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\necho third-party\n")
    other.chmod(0o755)
    monkeypatch.setenv("PATH", f"{other.parent}:/usr/bin:/bin")
    result = install(build("1.0"))
    assert result.returncode
    assert str(other) in result.stderr
    assert not command.exists()
    assert not (command.parents[2] / ".bashrc").exists()
    assert subprocess.check_output([other], text=True).strip() == "third-party"


def test_failed_upgrade_retains_command(installer, monkeypatch):
    build, install, command, profile = installer
    result = install(build("1.0"))
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv("PATH", f"{command.parent}:/usr/bin:/bin")
    original = command.readlink()

    corrupt = build("1.1")
    next((corrupt / "packaging/wheels").glob("uv-*.whl")).write_bytes(b"wrong hash")
    result = install(corrupt)
    assert result.returncode
    assert "SHA-256" in result.stderr
    assert command.readlink() == original

    (corrupt / "packaging/runtime.tar.gz").write_bytes(b"wrong runtime hash")
    result = install(corrupt)
    assert result.returncode
    assert "Runtime SHA-256 mismatch" in result.stderr
    assert command.readlink() == original

    failed = install(build("1.2", broken=True))
    assert failed.returncode
    assert "doctor" in failed.stderr
    assert command.readlink() == original
    assert profile.read_text() == "# user startup file\n"

    interrupted = install(build("1.4", interrupted=True))
    assert interrupted.returncode == 143
    assert command.readlink() == original

    result = install(build("1.3"))
    assert result.returncode == 0, result.stderr
    assert command.readlink() != original
    assert original.is_file()
    assert subprocess.check_output([command, "--version"], text=True).strip() == "rve 1.3"


@pytest.fixture
def source_checkout(installer, tmp_path, monkeypatch):
    """Use a local PEP 517 backend and tiny pinned downloads, with no network."""
    build, install, command, profile = installer
    upstream = build("1.0") / "packaging"
    source = tmp_path / "source checkout"
    (source / "src/env_management").mkdir(parents=True)
    (source / "scripts").mkdir()
    shutil.copytree(REPO / "packaging", source / "packaging")
    shutil.copy(REPO / "install.sh", source)
    shutil.copy(REPO / "scripts/build_release.py", source / "scripts")
    for name in ("LICENSE", "README.md", "pyproject.toml"):
        shutil.copy(REPO / name, source)
    (source / "src/env_management/__init__.py").write_text("# installed from source\n")

    files = upstream / "wheels"
    wheel = next(files.glob("rve_robotics-*.whl"))
    backend = f"""
from pathlib import Path
def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    assert Path('src/env_management/__init__.py').read_text() == '# installed from source\\n'
    path = Path(wheel_directory) / {wheel.name!r}
    path.write_bytes({wheel.read_bytes()!r})
    return path.name
"""
    wheel.unlink()
    make_wheel(
        files,
        "setuptools",
        "84.0",
        modules={
            "setuptools/__init__.py": "",
            "setuptools/build_meta.py": backend,
            "setuptools/_vendor/packaging-24.0.dist-info/METADATA": "Name: packaging\nVersion: 24.0\n",
        },
    )
    runtime = files / "runtime.tar.gz"
    with tarfile.open(runtime, "w:gz") as archive:
        archive.add(tmp_path / "runtime/bin", arcname="python/bin")
    (source / "packaging/bootstrap.lock").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()} https://example.invalid/{path.name}\n"
            for path in [runtime, *sorted(files.glob("*.whl"))]
        )
    )
    curl = tmp_path / "curl"
    curl.write_text(
        """#!/bin/sh
set -eu
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output|-o) shift; output=$1 ;;
        https://example.invalid/*) file=${1##*/} ;;
    esac
    shift
done
cp "$FIXTURES/$file" "$output"
"""
    )
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("FIXTURES", str(files))
    return source, files, install, command, profile


def test_source_bootstraps_without_host_tools_and_produces_an_offline_bundle(
    source_checkout, tmp_path
):
    source, files, install, command, profile = source_checkout
    result = install(source)
    assert result.returncode == 0, result.stderr
    assert subprocess.check_output([command, "--version"], text=True).strip() == "rve 1.0"
    assert (profile.parent / ".bashrc").is_file()
    original = command.readlink()
    result = install(source)
    assert result.returncode == 0, result.stderr
    assert command.readlink() == original
    assert not (source / "build").exists()
    assert not (source / "packaging/release.json").exists()
    bundle = tmp_path / "offline bundle"
    built = install(source, "--build-bundle", bundle)
    assert built.returncode == 0, built.stderr
    files.rename(tmp_path / "unavailable")
    result = install(bundle)
    assert result.returncode == 0, result.stderr
    assert command.readlink() == original


@pytest.mark.parametrize("pattern", ["runtime.tar.gz", "uv-*.whl", "setuptools-*.whl"])
def test_source_rejects_corrupt_download_before_installation(source_checkout, pattern):
    source, files, install, command, profile = source_checkout
    next(files.glob(pattern)).write_bytes(b"truncated")
    result = install(source)
    assert result.returncode != 0
    assert "SHA-256" in result.stderr
    assert not command.exists()
    assert not (profile.parent / ".bashrc").exists()


def test_release_refuses_unrelated_wheels_before_writing_a_bundle(installer, tmp_path):
    build, _, _, _ = installer
    source = build("1.0") / "packaging"
    make_wheel(source / "wheels", "internal-demo", "1.0")
    destination = tmp_path / "public"
    result = subprocess.run(
        [
            sys.executable,
            REPO / "scripts/build_release.py",
            "--runtime",
            source / "runtime.tar.gz",
            "--wheels",
            source / "wheels",
            "--output",
            destination,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "internal-demo" in result.stderr
    assert not destination.exists()

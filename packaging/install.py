"""Install a verified RVE bundle with its bundled Python and uv."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

REQUIRED_WHEELS = {"rve-robotics", "uv", "packaging", "tomlkit", "pip"}


class InstallError(Exception):
    pass


def load_manifest(bundle, runtime_hash):
    contents = (bundle / "packaging/release.json").read_bytes()
    manifest = json.loads(contents)
    if manifest["schema"] != 1 or manifest["platform"] != "linux-x86_64":
        raise InstallError("Unsupported release manifest.")
    if manifest["runtime"] != "runtime.tar.gz" or manifest["runtime_sha256"] != runtime_hash:
        raise InstallError("Runtime SHA-256 disagrees with the release manifest.")
    if not REQUIRED_WHEELS <= manifest["wheels"].keys():
        raise InstallError("The release manifest is missing required wheels.")
    version = manifest["version"]
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+!_-]*", version)
        or version != manifest["wheels"]["rve-robotics"]["version"]
    ):
        raise InstallError("Invalid release version.")
    return manifest, hashlib.sha256(contents).hexdigest()


def verify_wheels(bundle, scratch, records):
    wheelhouse = scratch / "wheels"
    wheelhouse.mkdir()
    paths = {}
    for name, record in records.items():
        filename = record["filename"]
        if not re.fullmatch(r"[A-Za-z0-9_.+!-]+\.whl", filename):
            raise InstallError(f"Invalid wheel filename: {filename!r}")
        source = bundle / "packaging/wheels" / filename
        if not source.is_file():
            raise InstallError(f"Missing wheel: {filename}")
        target = wheelhouse / filename
        if target.exists():
            raise InstallError(f"Duplicate wheel in release manifest: {filename}")
        shutil.copyfile(source, target)
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != record["sha256"]:
            raise InstallError(f"SHA-256 mismatch for {filename}")
        paths[name] = target
    return paths


def bootstrap_uv(wheel_path, path):
    with zipfile.ZipFile(wheel_path) as wheel:
        binaries = [
            name for name in wheel.namelist() if re.fullmatch(r"uv-[^/]+\.data/scripts/uv", name)
        ]
        if len(binaries) != 1:
            raise InstallError("The pinned uv wheel does not provide exactly one uv binary.")
        with wheel.open(binaries[0]) as source, path.open("wb") as target:
            shutil.copyfileobj(source, target)
    path.chmod(0o700)


def run(argv, label, scratch):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTHON", "UV_", "PIP_", "RVE_", "CONDA", "_CONDA"))
        and key not in {"VIRTUAL_ENV", "LD_PRELOAD", "LD_LIBRARY_PATH", "__PYVENV_LAUNCHER__"}
    }
    env["TMPDIR"] = str(scratch)
    result = subprocess.run(
        argv,
        env=env,
        cwd=scratch,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or str(result.returncode)
        raise InstallError(f"{label} failed: {detail}")
    return result.stdout.strip()


def installed_digest(entry, versions):
    if not entry.is_symlink():
        return None
    try:
        prefix, env, bin_dir, name = entry.resolve().relative_to(versions.resolve()).parts
        marker = versions / prefix / "release.sha256"
        if (env, bin_dir, name) == ("env", "bin", "rve"):
            digest = marker.read_text().strip()
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                return digest
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def verify_entry(entry, versions):
    digest = installed_digest(entry, versions)
    if (entry.exists() or entry.is_symlink()) and digest is None:
        raise InstallError(f"Command conflict at {entry}")
    for directory in os.get_exec_path():
        candidate = Path(directory).absolute() / "rve"
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        if digest is None or candidate.resolve() != entry.resolve():
            raise InstallError(f"Command conflict at {candidate}")
    return digest


def check_tool(command, version, uv_version, scratch):
    if run([command, "--version"], "rve --version", scratch) != f"rve {version}":
        raise InstallError(f"The installed command did not report rve {version}.")
    backend = run([command.parent / "uv", "--version"], "uv --version", scratch).split()
    if backend[:2] != ["uv", uv_version]:
        raise InstallError(f"The installed backend did not report uv {uv_version}.")
    report = json.loads(run([command, "doctor", "--json"], "rve doctor", scratch))
    if report.get("ok") is not True:
        raise InstallError("rve doctor did not report a healthy tool installation.")


def prepare(scratch, generation, paths, manifest):
    runtime = generation / "runtime"
    shutil.copytree(scratch / "runtime", runtime, symlinks=True)
    python = runtime / "bin/python3"
    env = generation / "env"
    run(
        [python, "-I", "-m", "venv", "--without-pip", env], "Creating the tool environment", scratch
    )
    uv = scratch / "uv"
    bootstrap_uv(paths["uv"], uv)
    pins = scratch / "requirements.txt"
    pins.write_text(
        "".join(
            f"{path.as_uri()} --hash=sha256:{manifest['wheels'][name]['sha256']}\n"
            for name, path in paths.items()
        )
    )
    options = [uv, "--no-config", "--offline", "--no-cache", "--no-python-downloads", "pip"]
    run(
        [
            *options,
            "install",
            "--python",
            env / "bin/python",
            "--no-index",
            "--no-deps",
            "--require-hashes",
            "-r",
            pins,
        ],
        "Installing pinned wheels",
        scratch,
    )
    run([*options, "check", "--python", env / "bin/python"], "Checking wheel dependencies", scratch)
    command = env / "bin/rve"
    check_tool(command, manifest["version"], manifest["wheels"]["uv"]["version"], scratch)
    return command


def install(bundle, scratch, runtime_hash, *, setup_shell=True):
    if sys.implementation.name != "cpython" or sys.version_info < (3, 11):
        raise InstallError("The bundled Python must be CPython 3.11 or newer.")

    manifest, digest = load_manifest(bundle, runtime_hash)
    paths = verify_wheels(bundle, scratch, manifest["wheels"])
    home = Path.home()
    store = home / ".local/share/rve"
    versions = store / "versions"
    entry = home / ".local/bin/rve"
    entry.parent.mkdir(parents=True, exist_ok=True)
    versions.mkdir(parents=True, exist_ok=True)
    with (store / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        installed = verify_entry(entry, versions)
        version = manifest["version"]
        if installed == digest:
            check_tool(entry.resolve(), version, manifest["wheels"]["uv"]["version"], scratch)
        else:
            generation = Path(mkdtemp(prefix=f"{version}.", dir=versions))
            try:
                command = prepare(scratch, generation, paths, manifest)
                (generation / "release.sha256").write_text(digest + "\n")
                # A venv captures absolute paths. Prepare it in its final directory and
                # publish only its entry point, via a same-filesystem rename.
                if installed is None:
                    verify_entry(entry, versions)
                    entry.symlink_to(command)
                else:
                    with TemporaryDirectory(prefix=".rve-", dir=entry.parent) as temporary:
                        link = Path(temporary) / "rve"
                        link.symlink_to(command)
                        if installed != verify_entry(entry, versions):
                            raise InstallError(f"Command changed during installation: {entry}")
                        link.replace(entry)
            finally:
                if installed_digest(entry, versions) != digest:
                    shutil.rmtree(generation)

        if setup_shell:
            # The bundled interpreter runs in isolated mode (-I).
            sys.path.insert(0, str(bundle / "packaging"))
            from bash_setup import configure_bash

            try:
                configure_bash(home)
            except (OSError, ValueError) as exc:
                print(f"rve install: 未能自动配置 ~/.bashrc，{exc}", file=sys.stderr)
            else:
                print("已配置 Bash 命令和 Tab 补全，新开终端即可使用。")

    print(f"RVE {manifest['version']} 安装并自检成功  {entry}")
    if os.environ.get("RVE_INSTALL_SOURCED") != "1" and not any(
        Path(directory).resolve() == entry.parent.resolve() for directory in os.get_exec_path()
    ):
        print('如需在当前终端立即使用，运行 export PATH="$HOME/.local/bin:$PATH"')


def interrupted(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        install(
            Path(sys.argv[1]),
            Path(sys.argv[2]),
            sys.argv[3],
            setup_shell="--no-modify-path" not in sys.argv[4:],
        )
    except (InstallError, OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit(f"rve install: {exc}")

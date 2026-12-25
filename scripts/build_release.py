"""Assemble an offline Linux x86_64 release from prebuilt, trusted artifacts."""

import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import zipfile
from argparse import ArgumentParser
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
REQUIRED_WHEELS = {"rve-robotics", "uv", "packaging", "tomlkit", "pip"}
FILENAME = re.compile(r"[A-Za-z0-9_.+!-]+\.whl")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_-]*")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wheel_metadata(path):
    if not FILENAME.fullmatch(path.name):
        raise ValueError(f"Invalid wheel filename: {path.name}")
    with zipfile.ZipFile(path) as wheel:
        # Bundled dependencies (e.g. setuptools/_vendor) have nested metadata.
        files = [
            name
            for name in wheel.namelist()
            if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
        ]
        if len(files) != 1:
            raise ValueError(f"Expected one distribution in {path.name}")
        metadata = BytesParser().parsebytes(wheel.read(files[0]))
    name = re.sub(r"[-_.]+", "-", metadata.get("Name", "")).lower()
    version = metadata.get("Version", "")
    if not name or not VERSION.fullmatch(version):
        raise ValueError(f"Invalid wheel metadata: {path.name}")
    return name, version


def assemble(runtime, wheels, output):
    records = {}
    for wheel in sorted(wheels.glob("*.whl")):
        name, version = wheel_metadata(wheel)
        if name in records:
            raise ValueError(f"Supply one pinned wheel for {name}.")
        records[name] = {"version": version, "filename": wheel.name, "sha256": digest(wheel)}
    if missing := REQUIRED_WHEELS - records.keys():
        raise ValueError(f"Missing pinned wheels: {', '.join(sorted(missing))}")
    if unexpected := records.keys() - REQUIRED_WHEELS:
        raise ValueError(
            "Use a dedicated release wheelhouse. Unexpected wheels: "
            + ", ".join(sorted(unexpected))
        )

    with tarfile.open(runtime, "r:gz") as archive:
        members = {member.name.removeprefix("./"): member for member in archive}
        if not {"bin/python3", "python/bin/python3"}.intersection(members):
            raise ValueError("The runtime archive must contain bin/python3 or python/bin/python3.")

    output.mkdir(parents=True)
    packaging = output / "packaging"
    wheelhouse = packaging / "wheels"
    wheelhouse.mkdir(parents=True)
    shutil.copyfile(runtime, packaging / "runtime.tar.gz")
    runtime_hash = digest(packaging / "runtime.tar.gz")
    for record in records.values():
        filename = record["filename"]
        shutil.copyfile(wheels / filename, wheelhouse / filename)
        if digest(wheelhouse / filename) != record["sha256"]:
            raise ValueError(f"Wheel changed during assembly: {filename}")
    manifest = {
        "schema": 1,
        "platform": "linux-x86_64",
        "version": records["rve-robotics"]["version"],
        "runtime": "runtime.tar.gz",
        "runtime_sha256": runtime_hash,
        "wheels": records,
    }
    (packaging / "release.json").write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copyfile(REPO / "packaging/install.py", packaging / "install.py")
    shutil.copyfile(REPO / "packaging/bash_setup.py", packaging / "bash_setup.py")
    installer = output / "install.sh"
    shutil.copyfile(REPO / "install.sh", installer)
    installer.chmod(0o755)


def from_source(runtime, wheels, output):
    """Build only the checked-out tool, offline, with the verified bootstrap wheels."""
    sys.path.insert(0, str(REPO / "packaging"))
    from install import InstallError, bootstrap_uv, run

    with TemporaryDirectory(dir=runtime.parent) as temp:
        work = Path(temp)
        project = work / "project"
        shutil.copytree(
            REPO / "src/env_management",
            project / "src/env_management",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copyfile(REPO / name, project / name)
        selected = work / "wheels"
        selected.mkdir()
        uv = work / "uv"
        for wheel in wheels.glob("*.whl"):
            name, _ = wheel_metadata(wheel)
            if name == "uv":
                bootstrap_uv(wheel, uv)
            if name in REQUIRED_WHEELS - {"rve-robotics"}:
                shutil.copyfile(wheel, selected / wheel.name)
        # Make repeated source installs yield the same wheel and release identity.
        os.environ["SOURCE_DATE_EPOCH"] = "946684800"
        try:
            run(
                [
                    uv,
                    "--no-config",
                    "--offline",
                    "--no-cache",
                    "--no-python-downloads",
                    "build",
                    "--wheel",
                    "--python",
                    sys.executable,
                    "--no-index",
                    "--find-links",
                    wheels,
                    "--out-dir",
                    selected,
                    project,
                ],
                "Building RVE",
                work,
            )
        except InstallError as exc:
            raise ValueError(str(exc)) from exc
        assemble(runtime, selected, output)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--from-source", action="store_true")
    args = parser.parse_args()
    try:
        if args.from_source:
            from_source(args.runtime.resolve(), args.wheels.resolve(), args.output)
        else:
            assemble(args.runtime, args.wheels, args.output)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"build release: {exc}\n")


if __name__ == "__main__":
    main()

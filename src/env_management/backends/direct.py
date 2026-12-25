"""Build one direct dependency without installing into a published environment."""

import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile, ZipInfo

from packaging.requirements import Requirement
from packaging.utils import parse_wheel_filename

from ..errors import Issue
from .targets import Source, Target, clean_environment

# pip wheel -e may build a regular wheel. Invoke PEP 660 in the build environment
# instead. A separate result file lets backends log freely to stdout.
_HOOK = """
import importlib
import json
import sys
from pathlib import Path

spec, paths, hook, output = sys.argv[1:]
sys.path[:0] = json.loads(paths)
module, _, obj = spec.partition(":")
backend = importlib.import_module(module)
if obj:
    for part in obj.split("."):
        backend = getattr(backend, part)
if hook == "build_editable":
    result = backend.build_editable(output)
else:
    result = getattr(backend, hook, lambda: [])()
Path(output, "result.json").write_text(json.dumps(result))
"""


def _run(command, cwd, source, step, *, python):
    env = clean_environment()
    env.pop("_PIP_RUNNING_IN_SUBPROCESS", None)
    env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", os.defpath)
    env.update(
        PIP_CONFIG_FILE=os.devnull, PYTHONNOUSERSITE="1", NETRC=os.devnull, GIT_TERMINAL_PROMPT="0"
    )
    try:
        subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except OSError:
        raise Issue(4, f"无法启动 {step}", source=source.id) from None
    except subprocess.CalledProcessError as exc:
        raise Issue(3, f"{step} 失败，退出码为 {exc.returncode}", source=source.id) from None


def _pip(python, source, scratch, command, requirements):
    if not requirements:
        return
    if source.kind == "wheelhouse":
        options = ["--no-index", "--find-links", str(source.root / source.location)]
        lines = requirements
    elif source.kind == "index":
        options = []
        lines = [f"--index-url {source.location}", *requirements]
    else:
        raise Issue(2, "不支持的依赖来源类型", source=source.id)
    # Keep repository URLs and index credentials out of the command line.
    request = scratch / "requirements.txt"
    request.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run(
        [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "--python",
            str(python),
            "--isolated",
            command,
            "--disable-pip-version-check",
            "--no-input",
            "--no-cache-dir",
            *(["--no-deps"] if command == "wheel" else ["--require-virtualenv"]),
            *options,
            "-r",
            request.name,
        ],
        scratch,
        source,
        f"pip {command}",
        python=python,
    )


@contextmanager
def _build(source):
    try:
        with TemporaryDirectory(prefix="rve-build-") as tmp:
            yield Path(tmp)
    except (OSError, ValueError, BadZipFile, csv.Error):
        raise Issue(3, "无法读取构建配置或生成有效的 wheel", source=source.id) from None


def _output(path, dest, source):
    if path.is_symlink() or not path.is_file():
        raise Issue(3, "构建未生成有效 wheel", source=source.id)
    parse_wheel_filename(path.name)
    dest.mkdir(parents=True, exist_ok=True)
    result = dest / path.name
    with path.open("rb") as src, result.open("xb") as out:
        shutil.copyfileobj(src, out)
    return result


def build_git(url: str, target: Target, source: Source, dest: Path) -> Path:
    try:
        parts = urlsplit(url)
        valid = (
            (parts.scheme == "git+https" and parts.hostname and parts.port != 0)
            or (url.startswith("git+file:///") and not parts.netloc)
        ) and parts.path.startswith("/")
    except ValueError:
        valid = False
    if not valid or re.search(r"[\s\x00-\x1f\\]|\$\{", url):
        raise Issue(2, "Git 地址必须使用 git+https:// 或本地 git+file://", source=source.id)
    with _build(source) as scratch:
        _pip(target.path, source, scratch, "wheel", [url])
        (wheel,) = scratch.glob("*.whl")
        return _output(wheel, dest, source)


def _editable_metadata(wheel, directory, output):
    """Preserve the backend's wheel layout and record the live source directory."""
    data = json.dumps({"url": directory.as_uri(), "dir_info": {"editable": True}}).encode()
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    with ZipFile(wheel) as src, ZipFile(output, "w") as dest:
        (record,) = (name for name in src.namelist() if name.endswith(".dist-info/RECORD"))
        direct = record.removesuffix("RECORD") + "direct_url.json"
        for entry in src.infolist():
            if entry.filename not in (record, direct, record + ".jws", record + ".p7s"):
                with src.open(entry) as infile, dest.open(entry, "w") as outfile:
                    shutil.copyfileobj(infile, outfile)
        rows = csv.reader(io.StringIO(src.read(record).decode()))
        text = io.StringIO()
        writer = csv.writer(text, lineterminator="\n")
        writer.writerows(row for row in rows if row and row[0] not in (direct, record))
        writer.writerow((direct, "sha256=" + digest, len(data)))
        writer.writerow((record, "", ""))
        dest.writestr(ZipInfo(direct), data)
        dest.writestr(ZipInfo(record), text.getvalue())


def build_editable(directory: Path, target: Target, source: Source, dest: Path) -> Path:
    with _build(source) as scratch:
        directory = directory.resolve(strict=True)
        config = directory / "pyproject.toml"
        if not config.is_file() and not (directory / "setup.py").is_file():
            raise Issue(2, "可编辑项目缺少 pyproject.toml 或 setup.py", source=source.id)
        system = (
            tomllib.loads(config.read_text(encoding="utf-8")).get("build-system", {})
            if config.is_file()
            else {}
        )
        if not isinstance(system, dict):
            raise Issue(2, "无效的 build-system 配置", source=source.id)
        backend = system.get("build-backend", "setuptools.build_meta:__legacy__")
        if not isinstance(backend, str) or not backend.strip():
            raise Issue(2, "无效的 build-backend 配置", source=source.id)
        paths = system.get("backend-path", [])
        if not isinstance(paths, list) or any(
            not isinstance(path, str)
            or Path(path).is_absolute()
            or not (directory / path).resolve().is_relative_to(directory)
            for path in paths
        ):
            raise Issue(2, "backend-path 必须指向项目内的目录", source=source.id)

        venv = scratch / "venv"
        python = venv / "bin/python"
        _run(
            [target.path, "-I", "-m", "venv", "--without-pip", venv],
            scratch,
            source,
            "构建环境创建",
            python=target.path,
        )

        def install(requirements):
            if not isinstance(requirements, list) or any(
                not isinstance(req, str) or "\n" in req or "\r" in req or Requirement(req).url
                for req in requirements
            ):
                raise Issue(2, "构建依赖必须来自已配置的源", source=source.id)
            _pip(python, source, scratch, "install", requirements)

        def hook(name):
            _run(
                [python, "-I", "-c", _HOOK, backend, json.dumps(paths), name, scratch],
                directory,
                source,
                name,
                python=python,
            )
            return json.loads((scratch / "result.json").read_text())

        install(system.get("requires", ["setuptools>=64"]))
        install(hook("get_requires_for_build_editable"))
        name = hook("build_editable")
        if (
            not isinstance(name, str)
            or Path(name).name != name
            or (scratch / name).is_symlink()
            or not (scratch / name).is_file()
        ):
            raise Issue(3, "build_editable 未返回有效 wheel", source=source.id)
        parse_wheel_filename(name)
        output = scratch / "output" / name
        output.parent.mkdir()
        _editable_metadata(scratch / name, directory, output)
        return _output(output, dest, source)

import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import packaging

from ..errors import Issue


@dataclass(frozen=True)
class Target:
    path: Path
    identity: dict[str, str]
    tags: tuple[str, ...]


@dataclass(frozen=True)
class Source:
    root: Path
    id: str
    kind: str
    location: str = field(repr=False)


def clean_environment() -> dict[str, str]:
    """Use host settings without importing a caller's Python or tool overrides."""
    prefixes = (
        "CONDA",
        "_CONDA",
        "_CE_",
        "DYLD_",
        "PIP_",
        "PYTHON",
        "_PYTHON",
        "UV_",
        "VIRTUAL_ENV",
        "RVE_",
    )
    excluded = {"__PYVENV_LAUNCHER__", "LD_LIBRARY_PATH", "LD_PRELOAD"}
    return {
        name: value
        for name, value in os.environ.items()
        if name not in excluded and not name.startswith(prefixes)
    }


def _local(root: Path) -> dict:
    try:
        with (root / ".rve/local.toml").open("rb") as config:
            return tomllib.load(config)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise Issue(2, "无法读取 .rve/local.toml") from exc


def _executable(path: Path) -> Path:
    requested = path.name
    try:
        path = path.resolve(strict=True)
        if path.is_file() and os.access(path, os.X_OK):
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    raise Issue(4, f"解释器 {requested} 不存在或无法执行")


def _managed_python(version: str, download: bool) -> Path:
    from . import uv

    request = f"cpython@{version}"
    find = [
        "python",
        "find",
        "--managed-python",
        "--system",
        "--no-project",
        "--no-cache",
        "--offline",
        "--no-python-downloads",
        request,
    ]
    result = uv._run(find)
    if result.returncode and download:
        result = uv._run(["python", "install", "--no-bin", request])
        if result.returncode:
            raise Issue(
                4, f"uv 无法下载 CPython {version}，请检查网络或在 .rve/local.toml 中指定解释器"
            )
        result = uv._run(find)
    path = Path(result.stdout.strip())
    if result.returncode or not path.is_absolute():
        raise Issue(4, f"缺少 CPython {version}，请在 .rve/local.toml 中指定解释器")
    return path


def _matches(target: Target, version: str) -> bool:
    actual = target.identity["version"]
    return target.identity["implementation"] == "cpython" and (
        actual == version if version.count(".") == 2 else actual.startswith(version + ".")
    )


def resolve(root: Path, version: str, *, download: bool = False) -> Target:
    """Prefer explicit bindings and PATH. Only provisioning commands may fetch Python."""
    if not re.fullmatch(r"3\.[0-9]+(?:\.[0-9]+)?", version):
        raise Issue(2, f"Python 版本格式无效：{version}")
    minor = ".".join(version.split(".")[:2])
    configured = _local(root).get("python", {})
    if not isinstance(configured, dict):
        raise Issue(2, ".rve/local.toml 的 [python] 必须是表")
    key = version if version in configured else minor
    if key in configured:
        path = configured[key]
        if not isinstance(path, str) or not path.strip():
            raise Issue(2, f".rve/local.toml 的 python.{key} 必须是解释器路径")
        try:
            python = root / Path(path).expanduser()
        except RuntimeError as exc:
            raise Issue(2, f"无法展开 python.{key} 的解释器路径") from exc
    else:
        found = shutil.which(f"python{minor}")
        if found:
            target = identify(Path(found))
            if _matches(target, version):
                return target
        python = _managed_python(version, download)
    target = identify(python)
    if not _matches(target, version):
        raise Issue(4, f"需要 CPython {version}，实际识别为 {target.identity['version']}")
    return target


def interpreter(root: Path, version: str) -> Path:
    return resolve(root, version).path


def source(root: Path, *, index_url: str | None = None) -> Source:
    entry = _local(root).get(
        "source", {"id": "pypi", "kind": "index", "location": "https://pypi.org/simple"}
    )
    if not isinstance(entry, dict):
        raise Issue(2, ".rve/local.toml 的 [source] 必须是表")
    identifier, kind, location = (entry.get(key) for key in ("id", "kind", "location"))
    if not isinstance(identifier, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", identifier
    ):
        raise Issue(2, ".rve/local.toml 的 source.id 必须是稳定标识")
    if index_url is not None:
        kind, location = "index", index_url
    if index_url is None and (not isinstance(location, str) or not location.strip()):
        raise Issue(2, ".rve/local.toml 中缺少 source.location")
    if kind == "wheelhouse":
        try:
            directory = (root / Path(location).expanduser()).resolve(strict=True)
            if directory.is_dir():
                return Source(root, identifier, kind, str(directory))
        except (OSError, RuntimeError, ValueError):
            pass
        raise Issue(3, "配置的 wheelhouse 目录不可用", source=identifier)
    if kind == "index":
        try:
            address = urlsplit(location)
            valid_port = address.port is None or address.port > 0
            if (
                address.scheme in {"http", "https"}
                and address.hostname
                and valid_port
                and not re.search(r"[\s\x00-\x1f\x7f\\]", location)
            ):
                return Source(root, identifier, kind, location)
        except ValueError:
            pass
        raise Issue(2, "索引地址必须是 HTTP 或 HTTPS URL", source=identifier)
    raise Issue(2, ".rve/local.toml 的 source.kind 必须是 index 或 wheelhouse", source=identifier)


_PROBE = """
import hashlib
import importlib.util
import json
import platform
import sys
import sysconfig
from pathlib import Path

# Load just the tool's packaging library inside the target interpreter.
directory = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location(
    "packaging", directory / "__init__.py", submodule_search_locations=[str(directory)]
)
module = importlib.util.module_from_spec(spec)
sys.modules["packaging"] = module
spec.loader.exec_module(module)
from packaging.tags import sys_tags


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


binary = Path(sys.executable).resolve()
build = {"version": sys.version, "binary": digest(binary), "cache_tag": sys.implementation.cache_tag}
library = sysconfig.get_config_var("LDLIBRARY")
if library and sysconfig.get_config_var("Py_ENABLE_SHARED"):
    candidates = [Path(sys.base_prefix) / "lib" / library]
    libdir = sysconfig.get_config_var("LIBDIR")
    if libdir:
        candidates.append(Path(libdir) / library)
    for candidate in candidates:
        if candidate.is_file():
            build["shared_library"] = digest(candidate)
            break
tags = [str(tag) for tag in sys_tags()]
build["tags"] = tags
print(json.dumps({
    "identity": {
        "implementation": sys.implementation.name,
        "version": platform.python_version(),
        "abi": sysconfig.get_config_var("SOABI") or tags[0].split("-")[1],
        "platform": sysconfig.get_platform(),
        "fingerprint": hashlib.sha256(json.dumps(build, sort_keys=True).encode()).hexdigest(),
    },
    "tags": tags,
}))
"""


def identify(python: Path) -> Target:
    path = _executable(python)
    try:
        process = subprocess.run(
            [str(path), "-I", "-S", "-B", "-c", _PROBE, str(Path(packaging.__file__).parent)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=30,
            env=clean_environment(),
        )
        result = json.loads(process.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Issue(4, "无法读取目标解释器的构建身份") from exc
    return Target(path, result["identity"], tuple(result["tags"]))

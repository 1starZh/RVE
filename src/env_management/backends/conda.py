"""Inspect an existing Conda prefix and project explicitly chosen pip packages."""

import csv
import hashlib
import json
import os
import posixpath
import re
import shutil
from dataclasses import asdict, dataclass
from email.parser import BytesHeaderParser
from io import StringIO
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from ..errors import Issue
from ..storage import store
from ..workspace import manifest


@dataclass(frozen=True)
class CondaRecord:
    version: str
    build: str
    subdir: str
    source: str
    artifact: str
    ownership: str


@dataclass(frozen=True)
class Distribution:
    version: str
    installer: str
    direct_url: bool
    owners: tuple[str, ...]
    metadata: str
    provenance: str
    record: str


@dataclass(frozen=True)
class Conflict:
    versions: tuple[str, ...]
    owners: tuple[str, ...]


@dataclass(frozen=True)
class Inventory:
    python: str
    conda: dict[str, list[CondaRecord]]
    distributions: dict[str, list[Distribution]]
    conflicts: dict[str, Conflict]
    missing_metadata: tuple[str, ...]
    unreadable: tuple[str, ...]
    fingerprint: str


@dataclass(frozen=True)
class Projection:
    selected: dict[str, str]
    omitted: tuple[str, ...]
    blocked: dict[str, str]
    fingerprint: str
    python: str
    match: str = "version-only"


def _name(value):
    if isinstance(value, str):
        try:
            return str(canonicalize_name(value, validate=True))
        except InvalidName:
            pass
    return None


def _label(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.+-]+", value):
        return value
    return ""


def _read(prefix, path):
    try:
        resolved = path.resolve(strict=True)
        if resolved.is_relative_to(prefix) and resolved.is_file():
            return resolved.read_bytes()
    except (OSError, RuntimeError):
        pass
    return None


def _json_record(prefix, path):
    data = _read(prefix, path)
    if data is not None:
        try:
            record = json.loads(data)
            if isinstance(record, dict):
                return record
        except (ValueError, UnicodeError):
            pass
    return {}


def _footprint(record):
    files = record.get("files")
    files = files if isinstance(files, list) else []
    paths = record.get("paths_data")
    if isinstance(paths, dict) and isinstance(paths.get("paths"), list):
        files = files + [item.get("_path") for item in paths["paths"] if isinstance(item, dict)]
    return {
        str(PurePosixPath(item))
        for item in files
        if isinstance(item, str)
        and item
        and not item.startswith("/")
        and ".." not in PurePosixPath(item).parts
    }


def _source(record):
    channel = record.get("channel") or record.get("url")
    if not isinstance(channel, str):
        return "unknown"
    try:
        host = urlsplit(channel).hostname
    except ValueError:
        return "unknown"
    return _label(host or channel) or "unknown"


def _hint(folder):
    return _name(folder.removesuffix(".dist-info").rpartition("-")[0])


def _record_owners(record, prefix, site, files):
    owners = set()
    if record is not None:
        try:
            for row in csv.reader(StringIO(record.decode("utf-8")), strict=True):
                if not row:
                    continue
                if len(row) != 3 or not row[0]:
                    return None
                path = PurePosixPath(posixpath.normpath(posixpath.join(site, row[0])))
                if path.is_relative_to(prefix):
                    owners.update(files.get(path.relative_to(prefix).as_posix(), ()))
        except (csv.Error, UnicodeError):
            return None
    return owners


def _distribution(prefix, folder, owners, files):
    raw = _read(prefix, folder / "METADATA")
    if raw is None:
        return None
    headers = BytesHeaderParser().parsebytes(raw)
    names = headers.get_all("Name", [])
    versions = headers.get_all("Version", [])
    name = _name(names[0]) if len(names) == 1 else None
    if not name or len(versions) != 1:
        return None
    try:
        version = str(Version(versions[0]))
    except (InvalidVersion, TypeError):
        return None
    installer = (_read(prefix, folder / "INSTALLER") or b"").strip().lower()
    if installer not in {b"pip", b"conda", b"uv"}:
        installer = b"unknown"
    direct_url = folder / "direct_url.json"
    direct = direct_url.exists() or direct_url.is_symlink()
    provenance = _read(prefix, direct_url) if direct else None
    record_path = folder / "RECORD"
    record = _read(prefix, record_path)
    record_owners = _record_owners(record, prefix, folder.parent, files)
    if record is None:
        record_state = "unreadable" if record_path.exists() or record_path.is_symlink() else ""
    elif record_owners is None:
        record_state = "unreadable"
    else:
        record_state = hashlib.sha256(record).hexdigest()
    return name, Distribution(
        version,
        installer.decode("ascii"),
        direct,
        tuple(sorted(set(owners) | (record_owners or set()))),
        hashlib.sha256(raw).hexdigest(),
        hashlib.sha256(provenance).hexdigest() if provenance is not None else "",
        record_state,
    )


def _prefix(path):
    try:
        return Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise Issue(4, "无法访问外部 Conda 前缀", hint="请重新指定本机前缀。") from error


def scan(prefix: Path) -> Inventory:
    """Read metadata only, without importing packages or invoking the prefix."""
    prefix = _prefix(prefix)
    meta = prefix / "conda-meta"
    if meta.is_symlink() or not meta.is_dir():
        raise Issue(2, "外部 Conda 前缀缺少有效的 conda-meta 目录")
    records = {}
    ownership = {}
    owned_files = {}
    unreadable = []
    for path in sorted(meta.glob("*.json")):
        record = _json_record(prefix, path)
        name, version = _name(record.get("name")), _label(record.get("version"))
        if not name or not version:
            unreadable.append(_label(path.name) or "conda-meta")
            continue
        files = _footprint(record)
        for file in files:
            owned_files.setdefault(file, set()).add(name)
            if ".dist-info/" in file:
                for parent in PurePosixPath(file).parents:
                    if parent.name.endswith(".dist-info"):
                        ownership.setdefault(parent, set()).add(name)
                        break
        records.setdefault(name, []).append(
            CondaRecord(
                version,
                _label(record.get("build")),
                _label(record.get("subdir")),
                _source(record),
                _label(record.get("sha256") or record.get("md5")),
                store.digest(sorted(files)),
            )
        )
    pythons = records.get("python", [])
    match = re.fullmatch(r"(\d+\.\d+)(?:\.\d+)*", pythons[0].version) if len(pythons) == 1 else None
    if not match:
        raise Issue(2, "外部 Conda 前缀缺少唯一可读的 Python 版本记录")
    python = match[1]

    distributions = {}
    missing = set()
    folders = set()
    for subdir in (
        f"lib/python{python}/site-packages",
        f"lib64/python{python}/site-packages",
        "Lib/site-packages",
    ):
        site = prefix / subdir
        try:
            resolved = site.resolve()
        except (OSError, RuntimeError):
            unreadable.append(subdir)
            continue
        if not resolved.is_relative_to(prefix):
            unreadable.append(subdir)
            continue
        folders.update(folder.relative_to(prefix) for folder in resolved.glob("*.dist-info"))
    for relative in sorted(folders | ownership.keys()):
        folder = prefix / relative
        candidate = _distribution(prefix, folder, ownership.get(relative, ()), owned_files)
        if candidate is None:
            missing.add(_hint(folder.name) or "unknown")
            continue
        name, distribution = candidate
        if (hint := _hint(folder.name)) and hint != name:
            missing.update((name, hint))
        distributions.setdefault(name, []).append(distribution)

    conflicts = {}
    for name, candidates in distributions.items():
        owners = {owner for candidate in candidates for owner in candidate.owners}
        if name in records:
            owners.add(name)
        if owners or len(candidates) > 1:
            versions = tuple(item.version for owner in sorted(owners) for item in records[owner])
            versions += tuple(candidate.version for candidate in candidates)
            conflicts[name] = Conflict(versions, tuple(sorted(owners)))

    facts = {
        "python": python,
        "conda": records,
        "distributions": distributions,
        "conflicts": conflicts,
        "missing_metadata": tuple(sorted(missing)),
        "unreadable": tuple(sorted(set(unreadable))),
    }
    result = Inventory(**facts, fingerprint="")
    serialized = asdict(result)
    del serialized["fingerprint"]
    return Inventory(**facts, fingerprint=store.digest(serialized))


def select(inventory: Inventory, packages: list[str]) -> Projection:
    """Find ordinary pip requirement candidates. A resolver still verifies wheels."""
    selected = {}
    blocked = {}
    omitted = set(inventory.conda) | set(inventory.distributions) | set(inventory.missing_metadata)
    for package in packages:
        name = _name(package)
        if name is None:
            raise Issue(2, "--select 只接受 Python 分发包名称")
        omitted.discard(name)
        candidates = inventory.distributions.get(name, [])
        if name in inventory.conflicts or name in inventory.conda:
            blocked[name] = "存在 Conda 所有权或分发元数据歧义"
        elif not candidates or name in inventory.missing_metadata:
            blocked[name] = "缺少唯一且可读的 Python 分发元数据"
        else:
            candidate = candidates[0]
            if candidate.installer != "pip":
                blocked[name] = "缺少 pip 安装记录"
            elif candidate.record == "unreadable":
                blocked[name] = "无法读取分发包文件记录"
            elif candidate.direct_url:
                blocked[name] = "分发包来自直接 URL"
            elif Version(candidate.version).local is not None:
                blocked[name] = "分发包带本地版本后缀"
            else:
                selected[name] = f"{name}=={candidate.version}"
    return Projection(
        selected, tuple(sorted(omitted)), blocked, inventory.fingerprint, inventory.python
    )


def _binding_path(root, name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
        raise Issue(2, "无效的外部环境名称")
    return store.safe(root, root / ".rve/external" / f"{name}.json")


def _binding(root, name, *, require_declared=True):
    if require_declared:
        node = manifest.load(root).nodes.get(name)
        if node is None or node.external != "conda":
            raise Issue(2, "环境未声明为外部 Conda 前缀", node=name)
    binding = store.read_json(_binding_path(root, name), None)
    if binding is None:
        raise Issue(4, "缺少本机 Conda 绑定", node=name, hint=f"rve attach {name} --conda PATH")
    if (
        not isinstance(binding, dict)
        or not isinstance(binding.get("prefix"), str)
        or not isinstance(binding.get("inventory"), dict)
    ):
        raise Issue(5, "本机 Conda 绑定格式无效", node=name)
    if not Path(binding["prefix"]).is_absolute() or not re.fullmatch(
        r"[0-9a-f]{64}", str(binding.get("fingerprint"))
    ):
        raise Issue(5, "本机 Conda 绑定路径或指纹无效", node=name)
    if store.digest(binding["inventory"]) != binding["fingerprint"]:
        raise Issue(5, "本机 Conda 盘点指纹与记录不匹配", node=name)
    return binding


def _save(root, name, prefix, inventory):
    report = asdict(inventory)
    fingerprint = report.pop("fingerprint")
    store.write_json(
        _binding_path(root, name),
        {
            "prefix": str(prefix),
            "fingerprint": fingerprint,
            "inventory": report,
        },
    )


def attach(root, name, prefix: Path, main=False):
    prefix = _prefix(prefix)
    if root.is_relative_to(prefix) or prefix.is_relative_to(root / ".rve"):
        raise Issue(2, "外部前缀与 RVE 写入目录重叠", node=name)
    _binding_path(root, name)
    inventory = scan(prefix)
    manifest.edit(root, "attach", name, main=main)
    _save(root, name, prefix, inventory)


def _current(root, name, *, require_declared=True):
    binding = _binding(root, name, require_declared=require_declared)
    prefix = Path(binding["prefix"])
    if _prefix(prefix) != prefix:
        raise Issue(
            5, "外部 Conda 前缀路径已改变", node=name, hint=f"rve attach {name} --conda PATH"
        )
    return binding, scan(prefix)


def _changes(previous, current):
    before = previous.keys()
    after = current.keys()
    return {
        key: {"before": previous.get(key), "after": current.get(key)}
        for key in sorted(before | after)
        if previous.get(key) != current.get(key)
    }


def inspect(root, name, *, require_declared=True) -> dict:
    binding, inventory = _current(root, name, require_declared=require_declared)
    actual = asdict(inventory)
    actual.pop("fingerprint")
    # Saved JSON uses lists wherever the dataclasses use tuples.
    actual = json.loads(json.dumps(actual))
    before = binding["inventory"]
    differences = {}
    for field in (
        "python",
        "conda",
        "distributions",
        "conflicts",
        "missing_metadata",
        "unreadable",
    ):
        if before.get(field) != actual[field]:
            if isinstance(actual[field], dict):
                differences[field] = _changes(before.get(field, {}), actual[field])
            else:
                differences[field] = {"before": before.get(field), "after": actual[field]}
    return {
        "prefix": binding["prefix"],
        "fingerprint": binding["fingerprint"],
        "current": inventory.fingerprint,
        "python": inventory.python,
        "inventory": actual,
        "differences": differences,
        "probed": False,
    }


def refresh(root, name):
    binding, inventory = _current(root, name)
    _save(root, name, binding["prefix"], inventory)


def preview(root, name, packages) -> Projection:
    binding, inventory = _current(root, name)
    if inventory.fingerprint != binding["fingerprint"]:
        raise Issue(5, "外部 Conda 盘点已变化", node=name, hint=f"rve refresh {name}")
    return select(inventory, packages)


def projection(root, name, packages) -> tuple[str, dict[str, str]]:
    if not packages:
        raise Issue(2, "从外部 Conda 派生时必须提供非空 --select", node=name)
    result = preview(root, name, packages)
    if result.blocked:
        details = "，".join(
            f"{package}（{reason}）" for package, reason in sorted(result.blocked.items())
        )
        raise Issue(3, f"外部 Conda 选项阻断：{details}", node=name)
    return result.python, result.selected


def _conda_exe():
    for key in ("CONDA_EXE", "RVE_CONDA_EXE"):
        value = os.environ.get(key)
        if (
            value
            and Path(value).is_absolute()
            and Path(value).is_file()
            and os.access(value, os.X_OK)
        ):
            return value
    return shutil.which("conda")


def command(
    prefix: Path, argv: list[str], *, shims: Path | str | None = None, startup: str | None = None
) -> list[str]:
    """Build a child argv. Shell activation state stays inside the child process."""
    if not argv or not argv[0]:
        raise Issue(2, "缺少要运行的程序")
    prefix = Path(prefix)
    executable = prefix / "bin" / argv[0]
    if argv[0] in {"python", "python3"}:
        executable = prefix / "bin/python"
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise Issue(4, "外部 Conda 的 bin/python 不可执行")
        argv = [str(executable), *argv[1:]]
    elif "/" not in argv[0] and executable.is_file() and os.access(executable, os.X_OK):
        argv = [str(executable), *argv[1:]]

    # Conda itself runs under Python. Set the hook only on its final child.
    if startup:
        argv = ["/usr/bin/env", f"PYTHONPATH={startup}", *argv]
    conda_exe = _conda_exe()
    if conda_exe:
        if shims:
            argv = [
                "/bin/bash",
                "-c",
                'export PATH="$1:$PATH"; shift; exec "$@"',
                "rve-conda",
                str(shims),
                *argv,
            ]
        return [os.path.abspath(conda_exe), "run", "--no-capture-output", "-p", str(prefix), *argv]

    activation = prefix / "etc/conda/activate.d"
    state = prefix / "conda-meta/state"
    if any(activation.glob("*.sh")) or (
        state.exists() and _json_record(prefix, state).get("env_vars")
    ):
        raise Issue(
            4,
            "此外部前缀需要 Conda 激活，但找不到 Conda 可执行文件",
            hint="请设置 CONDA_EXE 或将 conda 加入 PATH。",
        )
    return argv

import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from ..errors import Issue
from ..storage.store import atomic_write, safe
from .targets import Source, Target, clean_environment

if TYPE_CHECKING:
    from ..workspace.inheritance import Effective


_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_HASH = r"[0-9a-f]{64}"
_PIN = re.compile(rf"({_NAME})==(\S+)((?:\s+--hash=sha256:{_HASH})+)")
_DIRECT = re.compile(rf"({_NAME})\s+@\s+file://\S+\s+--hash=sha256:({_HASH})")


def _binary() -> str:
    sibling = Path(sys.executable).with_name("uv")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    found = shutil.which("uv")
    if found:
        return str(Path(found).absolute())
    raise Issue(4, "UV_MISSING: 找不到 uv，请安装后将它加入 PATH")


def _run(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [_binary(), "--no-config", "--color", "never", *args],
            cwd=cwd,
            env=clean_environment(),
            # uv's managed Python store shares ~/.local/share with our verified wheels.
            umask=0o077 if args[0] == "python" else -1,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise Issue(4, "无法启动 uv") from exc


def version() -> str:
    result = _run(["--version"])
    if result.returncode:
        raise Issue(4, "无法读取 uv 版本")
    return result.stdout.strip()


def _reason(result: subprocess.CompletedProcess, source: Source) -> str:
    message = (result.stderr or result.stdout).strip()
    message = message.replace(source.location, "<source>")
    message = re.sub(r"(?i)\b(?:https?|file|ssh)://[^\s`'\"<>]+", "<url>", message)
    message = re.sub(r"(?<![\w.])/(?:[\w.:%@+~=-]+/)*[\w.:%@+~=-]+", "<path>", message)
    return message[:4000] or f"uv 退出码为 {result.returncode}"


def _source_args(source: Source) -> list[str]:
    if source.kind == "index":
        return ["--default-index", source.location]
    if source.kind == "wheelhouse":
        directory = source.root / source.location
        if not directory.is_dir():
            raise Issue(3, "配置的 wheelhouse 目录不可用", source=source.id)
        return ["--offline", "--no-index", "--find-links", str(directory)]
    raise Issue(2, "不支持的依赖来源类型", source=source.id)


def _python_args(path: Path, source: Source) -> list[str]:
    return [
        "--no-python-downloads",
        "--python",
        str(path),
        "--cache-dir",
        str(safe(source.root, source.root / ".rve/cache/uv")),
    ]


def _solve_issue(result: subprocess.CompletedProcess, source: Source) -> Issue:
    reason = _reason(result, source)
    detail = reason.lower()
    unavailable = (
        "failed to fetch",
        "connection refused",
        "network is unreachable",
        "dns error",
        "could not resolve host",
        "timed out",
        "authentication",
        "unauthorized",
        "403 forbidden",
        "401 unauthorized",
    )
    missing = (
        "was not found",
        "there is no version of",
        "there are no versions of",
        "no usable wheels",
        "no compatible wheels",
        "has no wheels",
        "does not have a wheel",
        "do not have wheels",
        "no wheels with a matching",
    )
    if any(fragment in detail for fragment in unavailable):
        code = "SOURCE_UNAVAILABLE"
    elif result.returncode == 1 and "no solution found" in detail:
        if any(fragment in detail for fragment in missing):
            code = "MISSING_WHEEL" if source.kind == "wheelhouse" else "SOLVE_ERROR"
        else:
            code = "UNSAT"
    else:
        code = "SOLVE_ERROR"
    return Issue(3, f"{code}: {reason}", source=source.id)


def _parse_lock(text: str, direct=None) -> tuple[dict, dict[str, set[str]]]:
    direct = direct or {}
    lock = {}
    incoming: dict[str, set[str]] = {}
    current = None
    for raw in text.replace("\\\n", " ").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            parent = line[1:].strip().removeprefix("via ").strip()
            if current and parent != "via" and re.fullmatch(_NAME, parent):
                incoming[current].add(canonicalize_name(parent))
            continue
        if match := _DIRECT.fullmatch(line):
            name, digest = match.groups()
            entry = direct.get(canonicalize_name(name))
            if not entry or digest != entry["sha256"]:
                raise Issue(3, "SOLVE_ERROR: 直接指定的 wheel 摘要不符")
            version = parse_wheel_filename(entry["filename"])[1]
            record = {"filename": entry["filename"], "version": str(version), "sha256": digest}
        elif match := _PIN.fullmatch(line):
            name, pin, hashes = match.groups()
            record = {"version": pin, "hashes": sorted(set(re.findall(_HASH, hashes)))}
        else:
            raise Issue(3, "SOLVE_ERROR: uv 未返回带制品哈希的 wheel 锁")
        current = canonicalize_name(name)
        if current in lock:
            raise Issue(3, f"SOLVE_ERROR: uv 为 {current} 返回多个版本")
        lock[current] = record
        incoming[current] = set()
    if any("sha256" not in lock.get(pkg, {}) for pkg in direct):
        raise Issue(3, "SOLVE_ERROR: 求解结果缺少直接指定的 wheel")
    return lock, incoming


def _chain(package: str, incoming: dict[str, set[str]], direct: set[str]) -> list[str] | None:
    paths = [(package,)]
    visited = set()
    while paths:
        path = paths.pop()
        name = path[-1]
        if name in direct:
            return list(reversed(path))
        if name not in visited:
            visited.add(name)
            paths.extend((*path, parent) for parent in sorted(incoming.get(name, ()), reverse=True))
    return None


def resolve(
    spec: "Effective",
    target: Target,
    source: Source,
    preferences: dict[str, str],
    *,
    direct_only=False,
) -> dict[str, dict]:
    if not target.path.is_file():
        raise Issue(4, "目标解释器不存在")
    args = _source_args(source)
    direct = getattr(spec, "direct", {})
    lines = []
    for raw in sorted(spec.requirements.values()):
        try:
            requirement = Requirement(raw)
        except InvalidRequirement as exc:
            raise Issue(2, "依赖要求格式无效") from exc
        if requirement.url or "\n" in raw or "\r" in raw:
            raise Issue(2, "依赖要求必须使用已配置的来源")
        name = canonicalize_name(requirement.name)
        if name in direct:
            from ..storage.artifacts import path_for

            extras = "[" + ",".join(sorted(requirement.extras)) + "]" if requirement.extras else ""
            lines.append(f"{name}{extras} @ {path_for(direct[name]).as_uri()}")
        else:
            lines.append(str(requirement))
    preferred = []
    for name, pin in sorted(preferences.items()):
        try:
            if not re.fullmatch(_NAME, name):
                raise ValueError
            preferred.append(f"{canonicalize_name(name)}=={Version(pin)}")
        except ValueError as exc:
            raise Issue(3, "包版本偏好格式无效") from exc

    with TemporaryDirectory(prefix="rve-solve-") as scratch:
        scratch = Path(scratch)
        (scratch / "requirements.in").write_text("\n".join(lines) + "\n", encoding="utf-8")
        output = scratch / "requirements.txt"
        if preferred:
            output.write_text("\n".join(preferred) + "\n", encoding="utf-8")
        result = _run(
            [
                "pip",
                "compile",
                "requirements.in",
                "--output-file",
                output.name,
                "--only-binary",
                ":all:",
                "--generate-hashes",
                *(["--no-deps"] if direct_only else []),
                "--no-header",
                "--annotation-style",
                "split",
                *_python_args(target.path, source),
                *args,
            ],
            cwd=scratch,
        )
        if result.returncode:
            raise _solve_issue(result, source)
        lock, incoming = _parse_lock(output.read_text(encoding="utf-8"), direct)

    for package in sorted(set(spec.excluded) & lock.keys()):
        path = _chain(package, incoming, set(spec.requirements))
        detail = " -> ".join(path) if path else f"{package}（依赖路径未知）"
        raise Issue(3, f"EXCLUDED_REQUIRED: {detail}", source=source.id)
    return lock


def _new_prefix(prefix: Path, source: Source) -> Path:
    area = source.root / ".rve/prefixes"
    prefix = prefix.absolute()
    if not prefix.is_relative_to(area) or len(prefix.relative_to(area).parts) != 2:
        raise Issue(4, "只能安装到新的受管前缀")
    safe(source.root, prefix)
    try:
        prefix.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise Issue(4, "只能安装到新的受管前缀") from exc
    # Mark the exclusively created directory before uv can leave a partial venv.
    try:
        atomic_write(prefix / ".rve-prefix", prefix.name)
    except BaseException:
        with suppress(OSError):
            prefix.rmdir()  # Only if still empty.
        raise
    return prefix


def _install_step(args: list[str], scratch: Path, source: Source) -> str:
    result = _run(args, cwd=scratch)
    if result.returncode:
        raise Issue(4, f"INSTALL_FAILED: {_reason(result, source)}", source=source.id)
    return result.stdout


def install(
    wheels: dict, prefix: Path, target: Target, source: Source, *, use_pip: bool = False
) -> None:
    from ..storage.artifacts import stage

    if not target.path.is_file():
        raise Issue(4, "目标解释器不存在")
    with TemporaryDirectory(prefix="rve-install-") as scratch:
        scratch = Path(scratch)
        staged = stage(wheels, scratch / "wheelhouse")
        prefix = _new_prefix(prefix, source)
        _install_step(
            [
                "venv",
                str(prefix),
                "--allow-existing",  # Preserve our marker in this new prefix.
                "--offline",
                *_python_args(target.path, source),
            ],
            scratch,
            source,
        )
        python = prefix / "bin/python"
        args = ["--offline", *_python_args(python, source)]
        lock = scratch / "requirements.txt"
        lock.write_text(
            "".join(
                f"{name}=={record['version']} --hash=sha256:{record['sha256']}\n"
                for name, record in sorted(wheels.items())
            ),
            encoding="utf-8",
        )
        if use_pip:
            from . import pip

            pip.install(python, lock, staged, source)
        else:
            _install_step(
                [
                    "pip",
                    "sync",
                    lock.name,
                    "--allow-empty-requirements",
                    "--require-hashes",
                    "--only-binary",
                    ":all:",
                    "--no-index",
                    "--find-links",
                    str(staged),
                    "--link-mode",
                    "copy",
                    *args,
                ],
                scratch,
                source,
            )
        _install_step(["pip", "check", *args], scratch, source)
        installed = json.loads(
            _install_step(["pip", "list", "--format", "json", *args], scratch, source)
        )
        actual = {canonicalize_name(item["name"]): Version(item["version"]) for item in installed}
        expected = {name: Version(record["version"]) for name, record in wheels.items()}
        if actual != expected:
            raise Issue(4, "实装包版本与 wheel 锁不一致", source=source.id)

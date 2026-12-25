"""Inspect the local tool and workspace without importing user code."""

import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from ..backends import targets
from ..errors import Issue


def _result(name, status, message, *, path=None, hint="", code=0):
    return {
        "name": name,
        "status": status,
        "message": message,
        "path": str(path) if path is not None else "",
        "hint": hint,
        "code": code,
    }


def _issue(name, issue, path=None, hint=""):
    return _result(
        name,
        "error",
        issue.message,
        path=path,
        hint=issue.hint or hint,
        code=issue.code,
    )


def _command(name, hint):
    path = shutil.which(name)
    if path:
        return _result(name, "ok", "命令可用", path=path)
    return _result(name, "error", "PATH 中找不到命令", hint=hint, code=4)


def _uv():
    from ..backends.uv import _binary

    path = None
    try:
        path = Path(_binary())
        process = subprocess.run(
            [path, "--no-config", "--offline", "--version"],
            cwd="/",
            env=targets.clean_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        version = process.stdout.strip()
        if not re.match(r"uv \d+\.\d+", version):
            raise Issue(4, "uv 版本响应无效")
        return _result("uv", "ok", version, path=path)
    except (Issue, OSError, subprocess.SubprocessError) as exc:
        message = exc.message if isinstance(exc, Issue) else "无法执行 uv 版本检查"
        return _result(
            "uv",
            "error",
            message,
            path=path,
            code=4,
            hint="重新安装 RVE 或将可用的 uv 加入 PATH。",
        )


def _filesystem(directory):
    try:
        with TemporaryDirectory(prefix=".rve-doctor-", dir=directory) as temporary:
            probe = Path(temporary)
            file = probe / "file"
            file.write_text("rve\n")
            checks = [_result("directory-write", "ok", "临时文件创建成功", path=directory)]
            try:
                link = probe / "link"
                link.symlink_to(file.name)
                if link.read_text() != "rve\n":
                    raise OSError("unexpected symlink target")
                checks.append(_result("symlink", "ok", "支持相对软链接", path=directory))
            except OSError:
                checks.append(
                    _result(
                        "symlink",
                        "notice",
                        "软链接不可用",
                        path=directory,
                        hint="安装制品时可使用复制回退。",
                    )
                )
            return checks
    except OSError:
        return [
            _result(
                "directory-write",
                "error",
                "无法创建或清理诊断临时文件",
                path=directory,
                hint="检查目录写权限及剩余空间。",
                code=4,
            )
        ]


def _tool_checks():
    system = platform.system()
    machine = platform.machine()
    supported_platform = (system, machine) == ("Linux", "x86_64")
    yield _result(
        "platform",
        "ok" if supported_platform else "error",
        f"{system} {machine}",
        code=0 if supported_platform else 4,
        hint="" if supported_platform else "使用 Linux x86_64 主机。",
    )
    supported = (
        sys.implementation.name == "cpython"
        and sys.version_info >= (3, 11)
        and os.access(sys.executable, os.X_OK)
    )
    yield _result(
        "tool-python",
        "ok" if supported else "error",
        f"{platform.python_implementation()} {platform.python_version()}",
        path=sys.executable,
        hint="" if supported else "重新安装使用 CPython 3.11 或更新版本的 RVE。",
        code=0 if supported else 4,
    )
    yield _command("bash", "安装 Bash 并将其加入 PATH，以支持 RVE 项目会话。")
    yield _uv()
    optional = {
        "conda": shutil.which("conda"),
        "gpu": shutil.which("nvidia-smi") or shutil.which("rocminfo"),
        "ros2": shutil.which("ros2"),
    }
    for name, path in optional.items():
        yield _result(name, "notice", "发现可选命令" if path else "未发现可选命令", path=path)


def _python(root, version):
    path = None
    minor = ".".join(version.split(".")[:2])
    try:
        target = targets.resolve(root, version)
        return _result(
            f"python:{version}", "ok", f"CPython {target.identity['version']}", path=target.path
        )
    except Issue as exc:
        if path is None and exc.code == 4:
            # The resolver intentionally keeps machine paths out of shared planning errors.
            # This diagnostic is local, so report the configured path if one was supplied.
            try:
                configured = targets._local(root).get("python", {}).get(minor)
                if isinstance(configured, str):
                    path = root / Path(configured).expanduser()
            except (Issue, AttributeError, RuntimeError):
                pass
        return _issue(
            f"python:{version}",
            exc,
            path or root / ".rve/local.toml",
            f'在 .rve/local.toml 的 [python] 中将 "{minor}" 映射到本机解释器路径。',
        )


def _project_checks(root):
    from ..backends import conda
    from ..workspace import manifest, revisions

    config = root / "rve.toml"
    try:
        workspace = manifest.load(root)
    except Issue as exc:
        yield _issue("workspace", exc, config)
        return
    yield _result("workspace", "ok", "项目声明可读", path=config)

    versions = {}
    managed = set()
    for name in workspace.order:
        node = workspace.nodes[name]
        if node.external:
            try:
                binding = conda.inspect(root, name)
                versions[name] = binding["python"]
                if binding["fingerprint"] != binding["current"]:
                    yield _result(
                        f"external:{name}",
                        "error",
                        "外部 Conda 登记已漂移",
                        path=binding["prefix"],
                        hint=f"核对盘点后运行 rve refresh {name}。",
                        code=5,
                    )
                else:
                    yield _result(
                        f"external:{name}",
                        "ok",
                        "外部 Conda 登记与盘点匹配",
                        path=binding["prefix"],
                    )
            except Issue as exc:
                yield _issue(
                    f"external:{name}",
                    exc,
                    root / ".rve/external" / f"{name}.json",
                    f"运行 rve attach {name} --conda PATH 登记本机前缀。",
                )
            continue

        version = node.python
        if node.extends and not version:
            if "@" in node.extends:
                try:
                    version = revisions.read(root, node.extends)["effective"]["python"]
                except Issue as exc:
                    yield _issue(f"parent:{name}", exc, root / "rve-locks")
            else:
                version = versions.get(node.extends)
        if version:
            versions[name] = version
            managed.add(version)

    for version in sorted(managed):
        yield _python(root, version)
    if any(not node.external for node in workspace.nodes.values()):
        try:
            source = targets.source(root)
            yield _result(
                "source",
                "ok",
                f"{source.id} ({source.kind})",
                path=source.location if source.kind == "wheelhouse" else None,
            )
        except Issue as exc:
            yield _issue(
                "source",
                exc,
                root / ".rve/local.toml",
                "核对 .rve/local.toml 的 [source]。",
            )

    lock = root / "rve-locks/workspace.json"
    if not (lock.exists() or lock.is_symlink()):
        yield _result(
            "workspace-lock",
            "notice",
            "尚无整套项目锁",
            path=lock,
            hint="准备好项目后运行 rve sync 生成项目锁。",
        )
        return

    from ..resolution import project_lock

    try:
        project_lock.verify(workspace)
        yield _result("workspace-lock", "ok", "项目锁校验通过", path=lock)
    except Issue as exc:
        yield _issue(
            "workspace-lock",
            exc,
            lock,
            "核对项目声明和锁，必要时运行 rve sync 重新生成。",
        )
    except (TypeError, KeyError, AttributeError):
        yield _result(
            "workspace-lock",
            "error",
            "项目锁字段无效",
            path=lock,
            code=5,
            hint="核对项目声明和锁，必要时运行 rve sync 重新生成。",
        )


def diagnose(root: Path | None) -> dict:
    root = root.resolve() if root is not None else None
    checks = list(_tool_checks())
    checks.extend(_filesystem(Path.home()))
    if root is not None:
        checks.extend(_filesystem(root))
        if (root / "rve.toml").exists() or (root / "rve.toml").is_symlink():
            checks.extend(_project_checks(root))
    code = next((check["code"] for check in checks if check["status"] == "error"), 0)
    return {
        "schema": 1,
        "ok": code == 0,
        "root": str(root) if root else None,
        "checks": checks,
        "code": code,
    }

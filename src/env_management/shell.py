"""Controlled Bash startup and absolute tool launchers for one session."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .cli import completion
from .errors import Issue
from .storage import store


def _shim(path: Path, module: str, command: str, *arguments: str) -> None:
    # Keep the tool venv path, including symlinks, just like a target venv path.
    interpreter = str(Path(sys.executable).absolute())
    source = str(Path(__file__).resolve().parents[1])
    program = f"import sys; sys.path.insert(0, {source!r}); from {module} import {command}; sys.exit({command}())"
    launcher = shlex.join([interpreter, "-I", "-c", program, *arguments])
    store.atomic_write(path, f'#!/bin/sh\nexec {launcher} "$@"\n')
    path.chmod(0o700)


def prepare(directory: Path) -> Path:
    shims = directory / "bin"
    for name in ("python", "python3", "pip", "pip3"):
        _shim(shims / name, "env_management.shell", "launcher", name)
    _shim(shims / "rve", "env_management.cli", "main")
    literal_tool = shlex.quote(str(shims / "rve"))
    # Mark nonprinting ANSI sequences for Readline so long commands wrap correctly.
    if os.environ.get("TERM", "") in ("", "dumb") or os.environ.get("NO_COLOR"):
        prompt = r"\u@\h:\w\$ "
    else:
        prompt = r"\[\033[01;32m\]\u@\h\[\033[00m\]:\[\033[01;34m\]\w\[\033[00m\]\$ "
    store.atomic_write(
        directory / "bashrc",
        f"""
unset -f rve python python3 pip pip3
unset PROMPT_COMMAND PS1
PS1={shlex.quote("(${RVE_ACTIVE}) " + prompt)}
rve() {{
    if [[ $# -eq 1 && $1 == deactivate ]]; then
        exit 0
    fi
    if [[ $# -eq 2 && $1 == activate && $2 != -* ]]; then
        RVE_SHELL_SWITCH=1 command {literal_tool} "$@" || return $?
        export RVE_ACTIVE="$2"
        return 0
    fi
    command {literal_tool} "$@"
}}
{completion.script()}
complete -o default -F _rve_complete pip pip3
""",
    )
    return shims


def enter(directory: Path, env: dict[str, str], fd: int) -> int:
    bash = shutil.which("bash")
    if bash is None:
        raise Issue(4, "找不到 Bash")
    command = [
        str(Path(bash).resolve()),
        "--noprofile",
        "--rcfile",
        str(directory / "bashrc"),
        "-i",
    ]
    try:
        code = subprocess.run(command, env=env, check=False, pass_fds=(fd,)).returncode
    except OSError as error:
        raise Issue(4, f"无法启动 Bash：{error}") from error
    return 128 - code if code < 0 else code


def launcher() -> int:
    command, *arguments = sys.argv[1:]
    if command in {"pip", "pip3"} or arguments[:2] == ["-m", "pip"]:
        from .cli import main

        return main(["pip", *(arguments if command in {"pip", "pip3"} else arguments[2:])])

    from .execution.session import execute

    try:
        root = os.environ.get("RVE_ROOT")
        if not root or not os.environ.get("RVE_SESSION_ID"):
            raise Issue(2, "找不到当前 RVE 会话", hint="请运行 rve activate。")
        result = execute(Path(root), [command, *arguments])
    except Issue as error:
        print(f"rve: {error.message}", file=sys.stderr)
        if error.hint:
            print(error.hint, file=sys.stderr)
        return error.code
    return result

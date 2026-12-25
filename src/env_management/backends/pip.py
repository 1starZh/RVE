"""Run the tool's pip on one selected wheel or a fresh managed environment."""

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ..errors import Issue
from .targets import Source, clean_environment


def _run(python: Path, cwd: Path, command: str, args: list[str], source: Source):
    env = clean_environment()
    # pip skips --python dispatch if its internal recursion guard is inherited.
    env.pop("_PIP_RUNNING_IN_SUBPROCESS", None)
    env.update(PIP_CONFIG_FILE=os.devnull, PYTHONNOUSERSITE="1", NETRC=os.devnull)
    try:
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "pip",
                "--python",
                str(python),
                "--isolated",
                command,
                "--no-deps",
                "--only-binary=:all:",
                "--no-index",
                "--no-cache-dir",
                "--disable-pip-version-check",
                "--no-input",
                *args,
            ],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except OSError:
        raise Issue(4, "无法启动 pip", source=source.id) from None
    except subprocess.CalledProcessError as error:
        # Raw pip diagnostics can include credentials, signed URLs and local paths.
        code = 3 if command == "download" else 4
        raise Issue(
            code, f"pip {command} 失败，退出码为 {error.returncode}", source=source.id
        ) from None


@contextmanager
def download(python: Path, location: str, filename: str, source: Source):
    with TemporaryDirectory(prefix="rve-download-") as scratch:
        directory = Path(scratch)
        # Keep signed links and credentials out of the process argument list.
        request = directory / "wheel.txt"
        request.write_text(location + "\n", encoding="utf-8")
        _run(python, directory, "download", ["--dest", ".", "-r", request.name], source)
        path = directory / filename
        if path.is_symlink() or not path.is_file():
            raise Issue(3, f"pip 未下载指定的 wheel {filename}", source=source.id)
        with path.open("rb") as wheel:
            yield wheel


def install(python: Path, lock: Path, staged: Path, source: Source):
    _run(
        python,
        lock.parent,
        "install",
        # Match uv's default. Let Python cache only the modules this environment imports.
        [
            "--require-virtualenv",
            "--require-hashes",
            "--no-compile",
            "--find-links",
            str(staged),
            "-r",
            lock.name,
        ],
        source,
    )

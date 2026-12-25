"""Install RVE's interactive Bash integration using only the bundled standard library."""

import fcntl
import os
import stat
from pathlib import Path

# As in env_management.completion.script(), ask the CLI for candidates only on
# Tab. Outside an active RVE shell we register only rve, never pip or pip3.
_BLOCK = rb"""# >>> rve initialize >>>
if [[ $- == *i* && -x "$HOME/.local/bin/rve" ]]; then
    case ":${PATH-}:" in
        *":$HOME/.local/bin:"*) ;;
        *) export PATH="${PATH:+$PATH:}$HOME/.local/bin" ;;
    esac
    _rve_complete() {
        local word
        COMPREPLY=()
        for word in "${COMP_WORDS[@]:1:COMP_CWORD-1}"; do
            [[ $word == -- ]] && return 0
        done
        mapfile -t COMPREPLY < <(
            "$HOME/.local/bin/rve" _complete "${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null
        )
    }
    complete -F _rve_complete rve
fi
# <<< rve initialize <<<
"""


def configure_bash(home: Path) -> None:
    """Append once without replacing the user's startup file, permissions or links."""
    rc = home / ".bashrc"
    if ":" in str(home):
        raise ValueError(f"Cannot add a directory containing ':' to PATH in {rc}")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(rc, flags, 0o600), "a+b", buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Expected a regular file with no other links at {rc}")
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        original = stream.read()
        start, *_, end = _BLOCK.splitlines()
        if start in original or end in original:
            if original.count(start) == original.count(end) == 1 and _BLOCK in original:
                return
            raise ValueError(f"Found modified or duplicate RVE setup in {rc}")
        addition = b"\n" + _BLOCK if original else _BLOCK
        if stream.write(addition) != len(addition):
            raise OSError(f"Incomplete write to {rc}")

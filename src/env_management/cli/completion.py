"""Read-only Bash completion from CLI declarations and project names."""

import argparse
import tomllib

from ..workspace.revisions import NAME
from .arguments import parser as make_parser
from .commands import find_root


def script() -> str:
    return r"""_rve_complete() {
    local word
    local -a prefix=()
    case "${COMP_WORDS[0]}" in pip|pip3) prefix=(pip) ;; esac
    COMPREPLY=()
    for word in "${COMP_WORDS[@]:1:COMP_CWORD-1}"; do
        [[ $word == -- ]] && return 0
    done
    mapfile -t COMPREPLY < <(rve _complete "${prefix[@]}" "${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null)
}
complete -F _rve_complete rve"""


def _names(section):
    # Do not expand inheritance, resolve dependencies or touch the project store.
    try:
        root = find_root()
        if root is None:
            return []
        with (root / "rve.toml").open("rb") as file:
            table = tomllib.load(file).get(section)
    except (OSError, ValueError, RecursionError):
        return []
    return [name for name in table if NAME.fullmatch(name)] if isinstance(table, dict) else []


def _values(action, command):
    if action is None:
        return []
    if action.choices:
        return action.choices
    if action.dest in {"extends", "env", "other"}:
        return _names("env")
    if action.dest == "name" and command not in {"create", "attach"}:
        return _names("target" if command == "target" else "env")
    return []


def candidates(words: list[str]) -> list[str]:
    """Complete the last (possibly empty) word following rve, without parsing user programs."""
    *before, current = words or [""]
    if "--" in before:
        return []
    if before[:3] == ["python", "-m", "pip"]:
        before = before[2:]
    parser = make_parser()
    command = pending = None
    position = 0
    for word in before:
        if pending:
            # Bash's default COMP_WORDBREAKS splits --env=NAME at '='.
            if word != "=":
                pending = None
            continue
        if word == "--json":
            continue
        if word.startswith("-"):
            flag, sep, _ = word.partition("=")
            action = parser._option_string_actions.get(flag)
            if not action:
                return []
            if action.nargs != 0 and not sep:
                pending = action
            continue
        actions = parser._get_positional_actions()
        if position >= len(actions):
            return []
        action = actions[position]
        if isinstance(action, argparse._SubParsersAction):
            if word not in action.choices:
                return []
            parser = action.choices[word]
            command = command or word
        elif action.nargs == argparse.REMAINDER:
            return []
        elif action.nargs not in ("*", "+"):
            position += 1

    actions = parser._get_positional_actions()
    action = actions[position] if position < len(actions) else None
    if action and action.nargs == argparse.REMAINDER and (position or command == "python"):
        return []
    if pending:
        choices = _values(pending, command)
        if current == "=":
            current = ""
    elif current.startswith("-"):
        flag, sep, _ = current.partition("=")
        options = parser._option_string_actions
        if sep:
            choices = [flag + "=" + value for value in _values(options.get(flag), command)]
        else:
            choices = set(options)
            if command not in {"run", "target"}:
                choices.add("--json")
    else:
        choices = _values(action, command)
    return sorted(value for value in choices if value.startswith(current))

"""Command entry point, argument boundaries and exit codes."""

import errno
import json
import sys

from ..errors import Blocked, Issue
from .arguments import parser
from .commands import execute
from .output import display


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_complete"]:
        from . import completion

        try:
            for value in completion.candidates(argv[1:]):
                print(value)
        except (Issue, OSError, UnicodeError):
            pass  # Incomplete projects should not interrupt interactive command editing.
        return 0
    if argv[:3] == ["python", "-m", "pip"]:
        argv = argv[2:]
    boundary = argv.index("--") if "--" in argv else len(argv)
    if argv and argv[0] in ("python", "run", "target"):
        boundary = 1
    as_json = "--json" in argv[:boundary]
    argv = [v for v in argv[:boundary] if v != "--json"] + argv[boundary:]
    if argv and argv[0] == "python":
        argv.insert(1, "--")
    # argparse does not accept an optional positional after an option on a subcommand.
    if argv[:3] == ["cache", "export", "--locked"]:
        argv = ["cache", "--locked", "export", *argv[3:]]
    data, issues, code = {}, [], 0
    try:
        program = parser()
        args, trailing = program.parse_known_args(argv)
        # argparse stops a variadic positional at the first option. pip also accepts
        # options between package names. Keep unknown flags as hard errors.
        if trailing:
            if (
                args.command == "pip"
                and args.operation in {"install", "uninstall"}
                and not any(value.startswith("-") for value in trailing)
            ):
                packages = args.requirements if args.operation == "install" else args.packages
                packages.extend(trailing)
            else:
                program.error("unrecognized arguments: " + " ".join(trailing))
        if args.command in ("python", "which") and args.argv[:1] == ["--"]:
            args.argv = args.argv[1:]
        data = execute(args)
        if isinstance(data, int):
            return data
        if (args.command == "plan" or (args.command == "pip" and data.get("dry_run"))) and not data[
            "applicable"
        ]:
            issues = data["issues"]
            code = 3
        elif args.command == "doctor":
            code = data.get("code", 0)
        elif args.command == "cache" and data.get("issues"):
            code = 4
    except Blocked as error:
        code, issues = error.code, error.issues
    except Issue as error:
        code, issues = error.code, [vars(error)]
    except (OSError, UnicodeError, EOFError) as error:
        code, issues = 4, [{"message": str(error), "code": 4}]
        if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
            issues[0]["hint"] = (
                "空间或配额不足。用 rve storage 查看占用，rve clean 预览清理范围，释放空间后重试。"
            )
    except KeyboardInterrupt:
        return 130
    if as_json:
        print(
            json.dumps(
                {"schema": 1, "ok": not code, "data": data, "issues": issues},
                ensure_ascii=False,
                default=str,
            )
        )
    else:
        if data or (not issues and args.command == "list"):
            print(display(data, args.command))
        for issue in issues:
            print(
                "rve:",
                " · ".join(
                    str(issue[k]) for k in ("node", "source", "message", "hint") if issue.get(k)
                ),
                file=sys.stderr,
            )
    return code

"""Expected, user-actionable failures at the CLI boundary."""


class Issue(Exception):
    def __init__(self, code: int, message: str, *, node="", source="", hint=""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.node = node
        self.source = source
        self.hint = hint


class Blocked(Issue):
    """Keep each solver diagnostic intact for CLI clients and human readers."""

    def __init__(self, message, issues):
        super().__init__(
            3, message + "\n" + "\n".join(f"{e['node']}: {e['message']}" for e in issues)
        )
        self.issues = issues


def unknown_environment(name, names):
    from difflib import get_close_matches

    matches = get_close_matches(name, names, n=1)
    prefix = f"相近的环境名为 {matches[0]}。" if matches else ""
    return Issue(2, f"未知环境：{name}", node=name, hint=prefix + "运行 rve list 查看环境。")

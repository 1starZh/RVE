"""Define the command tree used by the CLI and Bash completion."""

import argparse
from importlib.metadata import version
from pathlib import Path

from ..errors import Issue


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Issue(2, message)


def parser():
    p = Parser(
        prog="rve",
        description="Robotics Virtual Environment · 管理、复现和运行机器人项目环境",
        allow_abbrev=False,
    )
    p.add_argument("--version", action="version", version="rve " + version("rve-robotics"))
    p.add_argument("--json", action="store_true", help="为查询和计划输出 JSON")
    commands = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def cmd(name, help, *positional):
        sub = commands.add_parser(name, help=help, description=help, allow_abbrev=False)
        for key in positional:
            sub.add_argument(key)
        return sub

    init = cmd("init", "创建项目 rve.toml")
    init.add_argument("--empty", action="store_true")
    init.add_argument("--main")
    init.add_argument("--python")
    create = cmd("create", "创建根环境或派生子环境", "name")
    create.add_argument("--extends")
    create.add_argument("--select", action="append", default=[])
    create.add_argument("--python")
    for action, text in [
        ("add", "添加依赖"),
        ("override", "重写继承的依赖"),
        ("exclude", "排除依赖"),
        ("unset", "撤销本层操作"),
    ]:
        sub = cmd(action, text, "name")
        sub.add_argument("values", nargs="*" if action == "add" else "+")
        if action == "add":
            sub.add_argument("-r", type=Path)
    cmd("remove", "移除未引用的叶节点声明", "name")
    cmd("rename", "重命名受管环境并更新浮动引用，保留固定修订", "name", "new_name")
    cmd("status", "查看当前环境、依赖差异和同步状态").add_argument("name", nargs="?")
    cmd("completion", "生成终端补全脚本").add_argument("shell", choices=["bash"])
    cmd("tree", "查看环境树").add_argument("--links", action="store_true")
    cmd("list", "查看项目环境和版本")
    cmd("show", "查看有效声明", "name")
    cmd("diff", "比较两个环境", "name", "other").add_argument("--locked", action="store_true")
    cmd("why", "追溯依赖来源", "name", "package")
    plan = cmd("plan", "预览更新与冲突", "name")
    plan.add_argument("--tree", action="store_true")
    plan.add_argument("--upgrade")
    cmd("apply", "应用已核对的计划", "id")
    sync = cmd("sync", "准备全部环境或按锁恢复")
    for flag in ("locked", "offline", "yes"):
        sync.add_argument("--" + flag, action="store_true")
    sync.add_argument("--wheelhouse", type=Path)
    pip = cmd("pip", "在激活环境或指定环境中安装和查看 Python 包")
    pip_commands = pip.add_subparsers(dest="operation", required=True)
    for action in ("show", "list", "check", "freeze"):
        query = pip_commands.add_parser(action, allow_abbrev=False)
        query.add_argument("--env", help="目标环境，默认使用当前激活环境，未激活时使用项目主环境")
        if action == "show":
            query.add_argument("packages", nargs="+")
        if action == "list":
            query.add_argument("--format", choices=["columns", "freeze", "json"])
    install = pip_commands.add_parser(
        "install", allow_abbrev=False, help="将包安装到受管环境并记录到 rve.toml"
    )
    install.add_argument("--env", help="目标环境，默认使用当前激活环境，未激活时使用项目主环境")
    install.add_argument(
        "--dry-run", action="store_true", help="预览依赖冲突和各环境的变化，不安装"
    )
    install.add_argument("-r", "--requirement", type=Path, action="append", default=[])
    install.add_argument("-U", "--upgrade", action="store_true", help="升级指定包")
    install.add_argument(
        "-e", "--editable", type=Path, action="append", default=[], help="以可编辑方式安装本地项目"
    )
    install.add_argument("-i", "--index-url", help="只在本次安装中使用的包索引地址")
    install.add_argument("requirements", nargs="*")
    uninstall = pip_commands.add_parser("uninstall", allow_abbrev=False, help="从当前环境卸载包")
    uninstall.add_argument("--env", help="指定受管环境")
    uninstall.add_argument("-y", "--yes", action="store_true", help="跳过卸载确认")
    uninstall.add_argument("packages", nargs="+")
    cmd("activate", "激活环境或切换当前会话的环境", "name")
    cmd("reload", "刷新当前会话")
    cmd("deactivate", "退出当前会话")
    for name, help in [("run", "指定环境运行命令"), ("target", "运行命名目标")]:
        cmd(name, help, "name").add_argument("argv", nargs=argparse.REMAINDER)
    for name, help in [("python", "按配置选择解释器"), ("which", "说明 Python 命令使用的环境")]:
        cmd(name, help).add_argument("argv", nargs=argparse.REMAINDER)
    attach = cmd("attach", "登记已有 Conda 环境", "name")
    attach.add_argument("--conda", required=True, type=Path)
    attach.add_argument("--main", action="store_true")
    for name, help in [
        ("refresh", "更新外部盘点"),
        ("inspect", "查看实装状态"),
        ("check", "检查环境"),
        ("restore", "按修订重建环境"),
        ("rollback", "切回历史修订"),
        ("history", "显示切换记录"),
    ]:
        cmd(name, help, "name")
    cmd("snapshot", "为当前修订创建标签", "name", "tag")
    cache = cmd("cache", "查看、核验和导出安装包")
    cache.add_argument("operation", choices=["info", "verify", "export"])
    cache.add_argument("--locked", action="store_true")
    cache.add_argument("dest", nargs="?", type=Path)
    cmd("storage", "统计当前项目的环境、历史版本和缓存占用")
    clean = cmd("clean", "预览可清理的旧环境和未完成的构建，指定 --yes 才执行")
    clean.add_argument(
        "--keep", type=int, default=0, metavar="N", help="每个环境额外保留最近 N 个历史安装"
    )
    clean.add_argument(
        "--cache", action="store_true", help="同时清理项目 uv 缓存和本项目不再需要的 wheel"
    )
    mode = clean.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只预览（默认）")
    mode.add_argument("-y", "--yes", action="store_true", help="执行清理")
    cmd("doctor", "诊断工具和当前项目")
    return p

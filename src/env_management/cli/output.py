"""Human-readable text for command results."""

import json
import os


def display(data, command):
    if command == "completion":
        return data["script"]
    if command == "status":
        from . import status

        return status.display(data)
    if command == "rename":
        message = f"已在 rve.toml 中将 {data['old']} 改为 {data['new']}。运行 rve sync 准备新环境。"
        if data["pinned"]:
            message += "\n保留原名的固定引用  " + ", ".join(data["pinned"])
        if os.environ.get("RVE_SESSION_ID"):
            message += "\n当前终端仍使用旧配置，完成同步后请重新激活环境。"
        return message
    if command in ("storage", "clean"):
        from ..storage import maintenance

        return maintenance.display(data, command)
    if command == "list":
        lines = []
        for name, row in data.items():
            status = "就绪" if row["ready"] else "未就绪"
            if row.get("changed"):
                status += " · 声明或父版本已改"
            if row.get("pending"):
                status += " · 本地待汇总"
            if row.get("team") and row.get("team") != row.get("revision"):
                status += " · 与团队锁不同"
            tag = "Conda" if row.get("external") else (row["revision"] or "-")[:12]
            lines.append(f"{name:<18} Python {row.get('python') or '-':<6} {tag:<14} {status}")
        return "\n".join(lines) or "暂无环境"
    if command == "which":
        result = f"{data['ref']}  ·  {data['key']}  ·  {data['python'] or '未安装'}"
        if not data["ready"]:
            result += "\n未就绪  " + data["issue"]["message"]
        return result
    if command == "init":
        return f"已创建 {data['project']}"
    if command in ("snapshot", "restore"):
        return f"{command}  {data[command]}"
    if command in ("add", "create", "override", "exclude", "unset", "remove"):
        return f"已更新 {data['file']} 中的 {data['updated']}，运行 rve sync 准备环境。"
    if command == "pip":
        if data.get("dry_run"):
            from . import pip_command

            return pip_command.display_preview(data)
        if data.get("operation") == "uninstall":
            message = f"已从 {data['env']} 卸载  " + "  ".join(data["requirements"])
            if not data["requirements"]:
                message = f"{data['env']} 中没有需要卸载的包"
        else:
            message = f"已安装到 {data['env']}  " + "  ".join(data["requirements"])
        if data["overrides"]:
            message += "\n子环境覆盖  " + ", ".join(data["overrides"])
        if data.get("warning"):
            message += "\n" + data["warning"]
        if data.get("reuse", {}).get("files"):
            from ..storage.maintenance import reuse_summary

            message += "\n" + reuse_summary(data["reuse"])
        return message
    if command in ("sync", "apply", "rollback"):
        lines = [
            f"{title}  {', '.join(data[k])}"
            for k, title in (("built", "构建"), ("reused", "复用"), ("switched", "切换"))
            if data[k]
        ]
        stats = data["cache"]
        lines.append(
            f"安装包获取 {stats['fetched']} 个（{stats['fetched_bytes']} B），缓存命中 {stats['hits']} 次。"
        )
        if data.get("reuse", {}).get("status") not in (None, "idle"):
            from ..storage.maintenance import reuse_summary

            lines.append(reuse_summary(data["reuse"]))
        return "\n".join(lines)
    if command == "tree" and "links" in data:
        return "\n".join(
            [
                data["links"],
                *(
                    f"{name}  {row['prefix']}  {', '.join(row['wheels'])}"
                    for name, row in data["environments"].items()
                ),
            ]
        )
    if "tree" in data and isinstance(data["tree"], list):
        return "\n".join(data["tree"]) or "暂无环境"
    if "status" in data and "applicable" in data:
        lines = ["计划 " + data["id"]]
        for name, status in data["status"].items():
            delta = data["changes"].get(name, {})
            lines.append(
                f"  {name:<20} {status:<16} "
                + ", ".join(f"{k} {v[0] or '-'} → {v[1] or '-'}" for k, v in delta.items())
            )
            selection = data["selections"].get(name)
            if selection:
                lines.append(
                    f"    按版本重新求解 {selection['selected']}，未选 {selection['omitted']}，阻断 {selection['blocked']}"
                )
        if data["applicable"]:
            lines.append("应用计划：rve apply " + data["id"])
        return "\n".join(lines)
    if "checks" in data:
        return "\n".join(
            f"[{r['status']}] {r['name']}  {r['message']} {r.get('hint', '')}"
            for r in data["checks"]
        )
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)

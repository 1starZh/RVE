"""Portable, content-addressed records. Local build paths belong only to state."""

import re
from dataclasses import asdict

from ..errors import Issue
from ..storage import store

NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")
ID = re.compile("[0-9a-f]{64}")
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


def declaration(node):
    fields = asdict(node)
    fields.pop("source", None)
    if not fields.get("direct"):
        fields.pop("direct", None)  # Preserve declarations in existing workspace locks.
    for key in ("add", "override", "exclude", "imports", "select"):
        fields[key] = sorted(fields.get(key, ()))
    return store.digest(fields)


def validate_editables(root, origins, *, exporting=False):
    from .inheritance import direct_artifacts

    for package, artifact in direct_artifacts(origins).items():
        if artifact["kind"] != "editable":
            continue
        if exporting:
            raise Issue(3, f"{package} 依赖本机可编辑源码，请先换成普通 wheel 再导出")
        if artifact["workspace"] != store.digest(str(root)):
            raise Issue(3, f"{package} 的可编辑安装来自其他路径，请在本机重新执行 pip install -e")


def resolve(root, ref, state=None):
    name, sep, tag = ref.partition("@")
    if not NAME.fullmatch(name):
        raise Issue(2, f"环境名无效：{name}")
    if not sep:
        state = state if state is not None else store.state(root)
        rid = state["active"].get(name)
    elif ID.fullmatch(tag):
        return tag
    elif TAG.fullmatch(tag):
        tags = store.read_json(store.safe(root, root / "rve-locks/tags.json"), {})
        rid = tags.get(name, {}).get(tag)
    else:
        raise Issue(2, f"环境引用无效：{ref}")
    if not rid or not ID.fullmatch(rid):
        raise Issue(
            4, f"环境尚未就绪或找不到修订：{ref}", node=name, hint="检查 rve list 和 rve history"
        )
    return rid


def _directory(root, name, rid):
    if not NAME.fullmatch(name) or not ID.fullmatch(rid):
        raise Issue(5, "环境修订路径无效")
    return store.safe(root, root / "rve-locks" / name / rid)


def requirements(record):
    return "".join(
        f"{name}=={wheel['version']} --hash=sha256:{wheel['sha256']}\n"
        for name, wheel in sorted(record["wheels"].items())
    )


def save(root, record):
    rid = store.digest(record)
    directory = _directory(root, record["name"], rid)
    if (directory / "revision.json").exists():
        load(root, record["name"], rid)
    else:
        store.atomic_write(directory / "requirements.txt", requirements(record))
        store.write_json(directory / "revision.json", record)
    return rid


def load(root, name, rev_id):
    directory = _directory(root, name, rev_id)
    record = store.read_json(store.safe(root, directory / "revision.json"))
    if store.digest(record) != rev_id or record.get("name") != name:
        raise Issue(5, f"修订摘要不符：{name}@{rev_id}")
    pins = store.safe(root, directory / "requirements.txt")
    if not pins.is_file() or pins.read_text() != requirements(record):
        raise Issue(5, f"安装锁缺失或已被修改：{name}@{rev_id}")
    return record


def read(root, ref, state=None):
    return load(root, ref.partition("@")[0], resolve(root, ref, state))

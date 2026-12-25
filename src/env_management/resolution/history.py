"""Immutable named references and verified local recovery."""

from pathlib import Path

from ..errors import Issue
from ..storage import store
from ..workspace import revisions


def snapshot(root: Path, name: str, tag: str) -> str:
    if not revisions.NAME.fullmatch(name) or not revisions.TAG.fullmatch(tag):
        raise Issue(2, f"环境标签无效：{name}@{tag}", node=name)
    revision = revisions.resolve(root, name)
    revisions.load(root, name, revision)
    path = store.safe(root, root / "rve-locks/tags.json")
    tags = store.read_json(path, {})
    node_tags = tags.setdefault(name, {})
    existing = node_tags.get(tag)
    if existing is not None and existing != revision:
        raise Issue(5, f"标签 {name}@{tag} 已绑定到 {existing}", node=name, hint="请使用新标签")
    if existing is None:
        node_tags[tag] = revision
        store.write_json(path, tags)
    return f"{name}@{tag}"


def history(root: Path, name: str) -> list[dict]:
    if not revisions.NAME.fullmatch(name):
        raise Issue(2, f"环境名无效：{name}")
    return [event for event in store.state(root)["history"] if event["name"] == name]


def _ensure(
    root: Path, ref: str, state: dict, *, stats: dict | None = None
) -> tuple[str, str, Path]:
    from . import publish

    name = ref.partition("@")[0]
    revision = revisions.resolve(root, ref, state)
    record = revisions.load(root, name, revision)
    return name, revision, publish.ensure(root, state, record, stats=stats)


def restore(root: Path, ref: str) -> Path:
    state = store.state(root)
    name, revision, prefix = _ensure(root, ref, state)
    state["history"].append({"name": name, "revision": revision, "action": "restore"})
    store.commit_state(root, state)
    return prefix


def rollback(root: Path, ref: str) -> dict:
    from . import publish

    state = store.state(root)
    publication = publish.report()
    name, revision, _ = _ensure(root, ref, state, stats=publication)
    publish.switch(state, name, revision, "rollback", publication)
    state["pending"].pop(name, None)
    store.commit_state(root, state)
    return publication

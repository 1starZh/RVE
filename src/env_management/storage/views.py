"""Regenerate relative link views from a published state snapshot."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ..errors import Issue
from ..workspace import revisions
from . import artifacts, store


def _component(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Issue(5, "视图引用的环境名或修订无效")
    return value


def _layout(root, view, state):
    active = state["active"]
    positions = {}
    visiting = set()
    directories = {view}
    external = {}
    markers = {}
    links = {}
    cached = {}

    def record_external(name, fingerprint, *, registered=False):
        name = _component(name, revisions.NAME)
        fingerprint = _component(fingerprint, revisions.ID)
        label = f"{name}@external" if name in active else name
        position = view / label
        directories.add(position)
        marker = position / "@external.json"
        entry = external.setdefault(marker, {"type": "conda", "fingerprints": set()})
        if registered:
            entry["registered"] = fingerprint
        entry["fingerprints"].add(fingerprint)
        return position

    def place(name, rev_id):
        name = _component(name, revisions.NAME)
        rev_id = _component(rev_id, revisions.ID)
        key = (name, rev_id)
        if key in positions:
            return positions[key]
        if key in visiting:
            raise Issue(5, f"已发布修订的父链存在环：{name}@{rev_id}", node=name)

        visiting.add(key)
        record = revisions.load(root, name, rev_id)
        parent = record["parent"]
        container = view
        if parent is not None and "revision" in parent:
            container = place(parent["name"], parent["revision"])
        elif parent is not None:
            container = record_external(parent["name"], parent["external"])

        label = name if active.get(name) == rev_id else f"{name}@{rev_id}"
        position = container / label
        wheel_directory = position / "@wheels"
        directories.update((position, wheel_directory))
        if rev_id not in state["prefixes"] and active.get(name) != rev_id:
            markers[position / "@revision.json"] = {"name": name, "revision": rev_id}
        else:
            prefix = store.prefix(root, state, rev_id)
            if prefix.parent.name != name:
                raise Issue(5, f"视图引用的前缀归属不符：{name}@{rev_id}", node=name)
            if not prefix.is_dir():
                raise Issue(4, f"视图引用的前缀缺失：{name}@{rev_id}", node=name)
            links[position / "@env"] = prefix
        for wheel in record["wheels"].values():
            key_for_wheel = (wheel["filename"], wheel["sha256"])
            if key_for_wheel not in cached:
                cached[key_for_wheel] = artifacts.path_for(wheel)
            artifact = cached[key_for_wheel]
            link = wheel_directory / artifact.name
            if link in links and links[link] != artifact:
                raise Issue(5, f"视图引用了同名的不同制品：{artifact.name}", node=name)
            links[link] = artifact

        visiting.remove(key)
        positions[key] = position
        return position

    for name, rev_id in sorted(active.items()):
        place(name, rev_id)
    registrations = store.safe(root, root / ".rve/external")
    for path in sorted(registrations.glob("*.json")):
        binding = store.read_json(store.safe(root, path))
        if store.digest(binding["inventory"]) != binding["fingerprint"]:
            raise Issue(5, "外部环境登记指纹与记录不匹配", node=path.stem)
        record_external(path.stem, binding["fingerprint"], registered=True)
    for marker, entry in external.items():
        markers[marker] = {**entry, "fingerprints": sorted(entry["fingerprints"])}

    return directories, links, markers


def _write_links(root, view, directories, links, markers):
    for directory in directories:
        store.safe(root, directory)
        if directory.exists() and not directory.is_dir():
            raise Issue(5, f"视图目录被占用：{directory.name}")
        if (
            directory.name == "@wheels"
            and directory.exists()
            and any(entry not in links for entry in directory.iterdir())
        ):
            raise Issue(5, "视图制品目录包含未登记条目", hint="移走该条目后重新生成视图")

    changed = {}
    for link, target in links.items():
        relative = os.path.relpath(target, start=link.parent)
        if link.is_symlink():
            if str(link.readlink()) == relative:
                continue
        elif link.exists():
            raise Issue(5, f"视图链接路径被占用：{link.name}")
        changed[link] = relative

    for marker in markers:
        store.safe(root, marker)
        if marker.exists() and not marker.is_file():
            raise Issue(5, f"视图记录路径被占用：{marker.name}")

    for directory in sorted(directories, key=lambda path: len(path.parts)):
        directory.mkdir(parents=True, exist_ok=True)
    if changed:
        with TemporaryDirectory(prefix=".links-", dir=view.parent) as directory:
            staged = Path(directory) / "link"
            for link, relative in changed.items():
                staged.symlink_to(relative)
                staged.replace(link)
    for marker, entry in markers.items():
        store.write_json(marker, entry)


def render_links(root: Path, state: dict) -> Path:
    """Render the published ancestry and return its generation-specific directory."""
    generation = state.get("generation")
    if type(generation) is not int or generation < 0:
        raise Issue(5, "视图引用的状态代号无效")
    view = store.safe(root, root / ".rve/views" / str(generation))
    try:
        layout = _layout(root, view, state)
        _write_links(root, view, *layout)
    except OSError as error:
        raise Issue(4, "无法生成环境链接视图", hint="可使用 rve tree 查看环境声明") from error
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise Issue(5, "无法读取视图引用的已发布修订") from error
    return view

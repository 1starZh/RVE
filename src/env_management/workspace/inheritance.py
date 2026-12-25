"""Expand explicit package operations without changing shared parent data."""

from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from ..errors import Issue

if TYPE_CHECKING:
    from .manifest import Node


@dataclass(frozen=True)
class Effective:
    python: str
    requirements: dict[str, str]
    excluded: tuple[str, ...]
    origins: dict[str, list[dict]]

    @property
    def direct(self) -> dict[str, dict]:
        return direct_artifacts(self.origins)


def direct_artifacts(origins):
    """Only the winning operation determines the artifact, including in pinned parents."""
    return {pkg: chain[-1]["direct"] for pkg, chain in origins.items() if "direct" in chain[-1]}


def package_name(value: str, *, node: str = "", source: str = "") -> str:
    try:
        return canonicalize_name(value, validate=True)
    except InvalidName:
        raise Issue(2, "需要合法的 Python 分发包名", node=node, source=source) from None


def parse_requirement(value: str, *, node: str = "", source: str = "") -> tuple[str, str]:
    """Return the canonical package key and complete requirement."""
    try:
        requirement = Requirement(value)
        for specifier in requirement.specifier:
            if specifier.operator == "===":
                Version(specifier.version)
    except (InvalidRequirement, InvalidVersion):
        raise Issue(2, "依赖需要包名及可选的 extras 和版本约束", node=node, source=source) from None
    if requirement.marker is not None or requirement.url is not None:
        raise Issue(2, "直接要求仅支持包名、版本约束和 extras", node=node, source=source)
    name = canonicalize_name(requirement.name)
    extras = sorted({canonicalize_name(extra) for extra in requirement.extras})
    extra_text = "[" + ",".join(extras) + "]" if extras else ""
    return name, f"{name}{extra_text}{requirement.specifier}"


def local_operations(node: "Node") -> dict[str, tuple[str, str | None]]:
    """Parse the entire node before applying any operation."""
    operations = {}
    for operation in ("add", "override", "exclude"):
        source = f"{node.source}.{operation}"
        for value in getattr(node, operation):
            if operation == "exclude":
                name = package_name(value, node=node.name, source=source)
                requirement = None
            else:
                name, requirement = parse_requirement(value, node=node.name, source=source)
            if name in operations:
                previous, _ = operations[name]
                raise Issue(
                    2,
                    f"同一层的包 {name} 有重复操作（{previous}、{operation}）",
                    node=node.name,
                    source=source,
                )
            operations[name] = (operation, requirement)
    return operations


def expand(node: "Node", parent: Effective | None) -> Effective:
    operations = local_operations(node)
    if parent is None and node.extends is not None:
        raise Issue(2, "父环境尚未解析", node=node.name, source=node.source)
    python = node.python or (parent.python if parent else None)
    if not python:
        raise Issue(2, "受管环境缺少 Python 版本", node=node.name, source=node.source)
    requirements = dict(parent.requirements) if parent else {}
    excluded = set(parent.excluded) if parent else set()
    origins = deepcopy(parent.origins) if parent else {}

    for name, (operation, requirement) in operations.items():
        previous = requirements.get(name)
        if operation == "add" and previous is not None:
            raise Issue(
                2,
                f"{name} 已从父环境继承，可使用 override 替换",
                node=node.name,
                source=f"{node.source}.add",
                hint="不需要替换时，删除本层重复声明",
            )
        if operation != "add" and previous is None:
            raise Issue(
                2,
                f"{operation} 找不到继承项 {name}",
                node=node.name,
                source=f"{node.source}.{operation}",
                hint="检查父环境要求，或撤销本层操作",
            )
        if requirement is None:
            del requirements[name]
            excluded.add(name)
        else:
            requirements[name] = requirement
            excluded.discard(name)
        origins.setdefault(name, []).append(
            {
                "node": node.name,
                "source": node.source,
                "op": operation,
                "requirement": requirement,
                "previous": previous,
                **({"direct": node.direct[name]} if name in node.direct else {}),
            }
        )

    return Effective(python, requirements, tuple(sorted(excluded)), origins)


def explain(effective: Effective, package: str) -> list[dict]:
    return deepcopy(effective.origins.get(package_name(package), []))

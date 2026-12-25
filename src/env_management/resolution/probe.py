"""Read and verify an installed prefix in its own target interpreter."""

import json
import os
import subprocess
from collections import deque
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import unquote, urlsplit

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from ..backends.targets import clean_environment
from ..errors import Issue

_METADATA_SCRIPT = """
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import platform
import sys
import sysconfig

prefix = Path(sys.argv[1]).resolve()
config_path = prefix / 'pyvenv.cfg'
if config_path.is_symlink():
    raise ValueError('symlinked venv configuration')
config = dict(
    (key.strip().lower(), value.strip().lower())
    for key, _, value in (line.partition('=') for line in config_path.read_text().splitlines())
)
if config.get('include-system-site-packages') != 'false':
    raise ValueError('venv must exclude system packages')

scheme = 'venv' if 'venv' in sysconfig.get_scheme_names() else 'posix_prefix'
paths = sysconfig.get_paths(scheme=scheme, vars={'base': str(prefix), 'platbase': str(prefix)})
sites = {Path(paths[key]).resolve() for key in ('purelib', 'platlib')}
for directory in sites:
    if not directory.is_relative_to(prefix):
        raise ValueError('site-packages left the prefix')
    if any(entry.is_symlink() for extension in ('*.dist-info', '*.egg-info')
           for entry in directory.glob(extension)):
        raise ValueError('symlinked distribution metadata')

version = sys.implementation.version
implementation_version = f'{version.major}.{version.minor}.{version.micro}'
if version.releaselevel != 'final':
    implementation_version += f'{version.releaselevel[0]}{version.serial}'
markers = {
    'implementation_name': sys.implementation.name,
    'implementation_version': implementation_version,
    'os_name': os.name,
    'platform_machine': platform.machine(),
    'platform_release': platform.release(),
    'platform_system': platform.system(),
    'platform_version': platform.version(),
    'python_full_version': platform.python_version(),
    'platform_python_implementation': platform.python_implementation(),
    'python_version': '.'.join(platform.python_version_tuple()[:2]),
    'sys_platform': sys.platform,
}
target = {
    'implementation': markers['implementation_name'],
    'version': markers['python_full_version'],
    'abi': sysconfig.get_config_var('SOABI'),
    'platform': sysconfig.get_platform(),
}
packages = []
for distribution in distributions(path=sorted(str(path) for path in sites)):
    metadata = distribution.metadata
    packages.append([
        metadata['Name'], metadata['Version'], metadata.get('Requires-Python'),
        metadata.get_all('Requires-Dist', []), distribution.read_text('direct_url.json'),
    ])
print(json.dumps([markers, target, packages]))
"""

_IMPORT_SCRIPT = """
import importlib
import os
import sys

with os.fdopen(int(sys.argv[1]), 'w', encoding='ascii') as status:
    for index, module in enumerate(sys.argv[2:]):
        print(index, file=status, flush=True)
        importlib.import_module(module)
    print('done', file=status, flush=True)
"""


def _metadata(prefix: Path):
    try:
        result = subprocess.run(
            [str(prefix / "bin/python"), "-I", "-S", "-B", "-c", _METADATA_SCRIPT, str(prefix)],
            env=clean_environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        )
        markers, target, rows = json.loads(result.stdout)
        packages = {}
        for raw_name, version, python, requirements, direct in rows:
            name = canonicalize_name(raw_name, validate=True)
            Version(version)
            if direct:
                metadata = json.loads(direct)
                if metadata.get("dir_info", {}).get("editable"):
                    url = urlsplit(metadata.get("url", ""))
                    if url.scheme != "file" or not Path(unquote(url.path)).is_dir():
                        raise Issue(
                            4,
                            f"{name} 的可编辑源码目录已失效",
                            hint="请在新的源码位置重新运行 pip install -e .",
                        )
            if name in packages:
                raise Issue(4, f"发现重复安装的包：{name}")
            packages[name] = (version, python, requirements)
        return markers, target, packages
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        raise Issue(4, "无法读取目标环境的已安装包元数据") from error


def inventory(prefix: Path) -> dict[str, str]:
    """Return installed distribution names and versions without importing them."""
    _, _, packages = _metadata(prefix)
    return {name: packages[name][0] for name in sorted(packages)}


def _check_inventory(packages, revision, target):
    node = revision.get("name", "")
    for key, actual in target.items():
        expected = revision.get("target", {}).get(key)
        if expected is not None and expected != actual:
            raise Issue(4, f"目标解释器的 {key} 与修订不符", node=node)

    wheels = revision["wheels"]
    missing = sorted(wheels.keys() - packages.keys())
    unexpected = sorted(packages.keys() - wheels.keys())
    changed = sorted(
        name
        for name in wheels.keys() & packages.keys()
        if Version(wheels[name]["version"]) != Version(packages[name][0])
    )
    details = [
        f"{label} {', '.join(names)}"
        for label, names in (
            ("缺少", missing),
            ("多出", unexpected),
            ("版本不符", changed),
        )
        if names
    ]
    if details:
        raise Issue(4, "已安装包与修订不符（" + "；".join(details) + "）", node=node)


def _edges(packages, revision, markers):
    node = revision.get("name", "")
    versions = {name: Version(values[0]) for name, values in packages.items()}
    edges = {name: set() for name in packages}
    pending = deque((name, "") for name in sorted(packages))
    seen = set(pending)

    def require(requirement, owner, extra):
        if requirement.marker and not requirement.marker.evaluate({**markers, "extra": extra}):
            return
        name = canonicalize_name(requirement.name)
        if name not in versions:
            raise Issue(4, f"{owner or node} 缺少依赖 {name}", node=node)
        if requirement.url is not None or not requirement.specifier.contains(
            versions[name],
            prereleases=True,
        ):
            raise Issue(4, f"{owner or node} 的依赖 {name} 与实际安装不符", node=node)
        if owner is not None:
            edges[owner].add(name)
        for requested in sorted(requirement.extras):
            selection = (name, canonicalize_name(requested))
            if selection not in seen:
                seen.add(selection)
                pending.append(selection)

    parsed = {}
    for name, (_, python, requires) in packages.items():
        if python and not SpecifierSet(python).contains(
            markers["python_full_version"], prereleases=True
        ):
            raise Issue(4, f"{name} 与目标 Python 版本不兼容", node=node)
        parsed[name] = [Requirement(spec) for spec in requires]

    for spec in revision["effective"]["requirements"].values():
        require(Requirement(spec), None, "")
    while pending:
        name, extra = pending.popleft()
        for requirement in parsed[name]:
            require(requirement, name, extra)
    return {name: sorted(edges[name]) for name in sorted(edges)}


def _check_imports(prefix, modules, node):
    env = clean_environment()
    env["PATH"] = os.pathsep.join(filter(None, (str(prefix / "bin"), env.get("PATH"))))
    try:
        with TemporaryFile(mode="w+", encoding="ascii") as status:
            descriptor = status.fileno()
            result = subprocess.run(
                [
                    str(prefix / "bin/python"),
                    "-I",
                    "-B",
                    "-c",
                    _IMPORT_SCRIPT,
                    str(descriptor),
                    *modules,
                ],
                env=env,
                pass_fds=(descriptor,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=120,
            )
            status.seek(0)
            progress = status.read().splitlines()
    except (OSError, subprocess.SubprocessError) as error:
        raise Issue(4, "配置的导入探测无法完成", node=node) from error

    if result.returncode != 0 or not progress or progress[-1] != "done":
        started = min(len(progress), len(modules))
        last = modules[max(0, started - 1)]
        raise Issue(4, f"导入探测失败：{last}", node=node)


def check_prefix(prefix: Path, revision: dict, *, imports: bool = False) -> dict[str, list[str]]:
    """Match a revision's lock and produce the graph of active direct dependencies."""
    node = revision.get("name", "")
    try:
        markers, target, packages = _metadata(prefix)
        _check_inventory(packages, revision, target)
        edges = _edges(packages, revision, markers)
    except (ValueError, KeyError, TypeError) as error:
        raise Issue(4, "修订或已安装包的依赖元数据无效", node=node) from error
    modules = revision.get("imports", ())
    if imports and modules:
        _check_imports(prefix, modules, node)
    return edges

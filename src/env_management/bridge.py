"""Prepare import bindings in the CLI and verify each lazy worker before exec."""

import json
import os
import sys
from pathlib import Path

from .errors import Issue
from .execution import runtime
from .execution.routing import _python_entry
from .storage import leases


def prepare_imports(routes, selection, generation, env, state):
    refs = set(routes.modules.values()) | {route.ref for route in routes.directories}
    if not refs - {selection.ref}:
        return
    kind, entry = _python_entry(selection.argv[1:], require_site=True)
    bindings = {}
    unavailable = {}
    for ref in refs:
        if ref == selection.ref:
            continue
        if generation:
            if ref in generation.unavailable:
                unavailable[ref] = generation.unavailable[ref]["message"]
            else:
                bindings[ref] = generation.bindings[ref]
        else:
            try:
                bindings[ref] = runtime.binding(routes.root, ref, state=state)
            except Issue as error:
                unavailable[ref] = error.message
    env["RVE_IMPORTS"] = json.dumps(
        {
            "root": str(routes.root),
            "source": str(Path(__file__).resolve().parents[1]),
            "tool": sys.executable,
            "chain": [selection.ref],
            "entry_module": entry if kind == "module" else None,
            "modules": routes.modules,
            "directories": [(route.path, route.ref) for route in routes.directories],
            "bindings": bindings,
            "unavailable": unavailable,
        }
    )


def exec_worker():
    # Executed by the tool interpreter. Project environments need no RVE installation.
    config = json.loads(os.environ["RVE_IMPORTS"])
    ref = config["chain"][-1]
    bound = config["bindings"][ref]
    try:
        root = Path(config["root"])
        with leases.usage(root) as fd:
            runtime.validate_binding(root, bound)
            prefix = Path(bound["prefix"])
            env = runtime._child_env(prefix, dict(os.environ), external=bound["external"])
            env["RVE_CALLER"] = ref
            code = (
                f"import sys;sys.path.insert(0,{config['source']!r});"
                "from env_management._bridge.worker import serve;sys.path.pop(0);serve()"
            )
            argv = ["python", "-I", "-u", "-c", code]
            if bound["external"]:
                from .backends import conda

                command = conda.command(prefix, argv, shims=env.get("RVE_SHIMS"))
            else:
                command = [str(prefix / "bin/python"), *argv[1:]]
            os.set_inheritable(fd, True)
            os.execvpe(command[0], command, env)
    except Issue as error:
        sys.exit(f"RVE {ref}: {error.message} {error.hint or ''}")

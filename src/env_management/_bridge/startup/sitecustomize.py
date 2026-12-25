"""Run once in an RVE-launched interpreter, before Python processes the entry point."""

import importlib.machinery
import importlib.util
import json
import os
import sys


def _start():
    config = json.loads(os.environ.pop("RVE_IMPORTS"))
    startup = os.path.dirname(__file__)
    sys.path.remove(startup)
    os.environ.pop("PYTHONPATH", None)
    # Preserve the environment's own sitecustomize, without passing our hook to children.
    original = importlib.machinery.PathFinder.find_spec("sitecustomize")
    if original is not None:
        module = importlib.util.module_from_spec(original)
        sys.modules["sitecustomize"] = module
        original.loader.exec_module(module)
    sys.path.insert(0, config["source"])
    try:
        from env_management._bridge.client import install
    finally:
        sys.path.pop(0)
    install(config)


# Python normally logs and ignores sitecustomize errors. A failed binding must stop
# execution before a project accidentally imports the wrong copy of a dependency.
if "RVE_IMPORTS" in os.environ:
    try:
        _start()
    except Exception as error:
        raise SystemExit(f"RVE 无法初始化模块绑定：{error}") from error

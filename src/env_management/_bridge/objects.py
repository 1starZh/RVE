"""Object references local to one worker interpreter."""

from __future__ import annotations

import importlib
import inspect
import io
import socket
import types
from itertools import count

from .wire import MAX_DEPTH, MAX_VALUES, Handle, WireError, is_numpy

_PRIVATE = (
    io.IOBase,
    socket.socket,
    types.CodeType,
    types.FrameType,
    types.TracebackType,
    types.GeneratorType,
    types.AsyncGeneratorType,
    Handle,
)
_METADATA = ("__all__", "__doc__", "__name__")


def map_values(value, leaf):
    """Transform objects or handles within containers, leaving wire values intact."""
    return _map(value, leaf, count(), 0)


def _map(value, leaf, budget, depth):
    # Check limits before copying a graph that may be recursive or heavily shared.
    if depth > MAX_DEPTH or next(budget) >= MAX_VALUES:
        raise WireError("跨环境数据嵌套过深或元素过多")
    kind = type(value)
    if kind in (list, tuple):
        return kind(_map(item, leaf, budget, depth + 1) for item in value)
    if kind is dict:
        return {
            _map(key, leaf, budget, depth + 1): _map(item, leaf, budget, depth + 1)
            for key, item in value.items()
        }
    if value is None or kind in (bool, int, float, str, bytes) or is_numpy(value):
        return value
    return leaf(value)


class Objects:
    def __init__(self):
        self._objects = {}
        self._next = self._start = 1

    def discard_result(self):
        """Drop only references created for a reply that failed to encode."""
        for key in range(self._start, self._next):
            self._objects.pop(key, None)
        self._start = self._next

    def _resolve(self, value):
        if type(value) is not Handle or value.key not in self._objects:
            raise WireError("跨环境对象引用无效或已释放")
        return self._objects[value.key]

    def _export(self, value):
        if inspect.iscoroutine(value):
            value.close()
        if isinstance(value, _PRIVATE) or inspect.isawaitable(value):
            raise WireError(f"不支持跨环境传输类型 {type(value).__name__}")
        if isinstance(value, types.ModuleType):
            kind = "module"
        elif isinstance(value, type):
            kind = "class"
        elif callable(value):
            kind = "callable"
        elif type(value).__module__ == "builtins":
            raise WireError(f"不支持跨环境传输类型 {type(value).__name__}")
        else:
            kind = "object"
        key = self._next
        self._next += 1
        self._objects[key] = value
        return Handle(key, kind)

    def dispatch(self, request: dict):
        self._start = self._next
        for key in request.get("release", ()):
            if type(key) is not int:
                raise WireError("跨环境对象引用必须是整数")
            self._objects.pop(key, None)
        result = self._invoke(request)
        try:
            return map_values(result, self._export)
        except BaseException:
            self.discard_result()
            raise

    def _invoke(self, request):
        op = request["op"]
        if op == "import":
            return importlib.import_module(request["name"])
        target = self._resolve(request["target"])
        if op == "call":
            args = map_values(request["args"], self._resolve)
            kwargs = map_values(request["kwargs"], self._resolve)
            return target(*args, **kwargs)
        if op in ("get", "set"):
            name = request["name"]
            if name.startswith("__") and (op != "get" or name not in _METADATA):
                raise AttributeError(name)
            if op == "get":
                if name == "__all__" and isinstance(target, types.ModuleType):
                    return getattr(
                        target, name, [key for key in vars(target) if not key.startswith("_")]
                    )
                return getattr(target, name)
            return setattr(target, name, map_values(request["value"], self._resolve))
        raise WireError(f"未知跨环境操作 {op!r}")

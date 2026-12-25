"""Project-only import hook and proxies, loaded inside a target interpreter."""

from __future__ import annotations

import atexit
import importlib.machinery
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import types
import weakref
from pathlib import Path

from . import wire
from .objects import map_values

_ERRORS = {
    cls.__name__: cls
    for cls in (
        AttributeError,
        ImportError,
        ModuleNotFoundError,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        ZeroDivisionError,
        FileNotFoundError,
        NotImplementedError,
    )
}


class _Proxy:
    def __init__(self, peer, handle):
        object.__setattr__(self, "_peer", peer)
        object.__setattr__(self, "_handle", handle)
        weakref.finalize(self, peer.release, handle.key)

    def __getattr__(self, name):
        return self._peer.request("get", target=self._handle, name=name)

    def __setattr__(self, name, value):
        self._peer.request("set", target=self._handle, name=name, value=value)


class _Callable(_Proxy):
    def __call__(self, *args, **kwargs):
        return self._peer.request("call", target=self._handle, args=args, kwargs=kwargs)


class _Peer:
    """One sequential request stream per importing process and environment."""

    def __init__(self, ref, config):
        self.ref = ref
        self.owner = os.getpid()
        self.lock = threading.Lock()
        self.pending = []
        self.sequence = 0
        self.socket, child = socket.socketpair()
        self.socket.settimeout(300)
        source = config["source"]
        code = (
            f"import sys;sys.path.insert(0,{source!r});"
            "from env_management.bridge import exec_worker;exec_worker()"
        )
        env = dict(os.environ, RVE_IMPORTS=json.dumps(config))
        # stdin crosses 'conda run' as well. The worker detaches it before user
        # imports, leaving stdout/stderr available for ordinary project logs.
        with child:
            self.process = subprocess.Popen(
                [config["tool"], "-I", "-c", code], stdin=child, env=env, start_new_session=True
            )
        atexit.register(self.close)

    def close(self):
        if self.socket.fileno() == -1:
            return
        self.socket.close()
        if self.owner != os.getpid():
            return
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._signal(signal.SIGKILL)
                self.process.wait()
        # A model may have started helpers in the same private process group.
        self._signal(signal.SIGKILL)

    def _signal(self, sig):
        try:
            os.killpg(self.process.pid, sig)
        except ProcessLookupError:
            pass

    def release(self, key):
        self.pending.append(key)

    def _encode(self, value):
        if not isinstance(value, _Proxy) or value._peer is not self:
            raise TypeError(f"不能将 {type(value).__name__} 传入环境 {self.ref}，请传递数据")
        return value._handle

    def _decode(self, handle):
        proxy = _Callable if handle.kind in ("class", "callable") else _Proxy
        return proxy(self, handle)

    def request(self, op, **fields):
        if os.getpid() != self.owner:
            raise RuntimeError(f"不能在 fork 后复用环境 {self.ref} 的跨进程对象")
        for key in ("args", "kwargs", "value"):
            if key in fields:
                fields[key] = map_values(fields[key], self._encode)
        with self.lock:
            if self.socket.fileno() < 0:
                raise RuntimeError(f"环境 {self.ref} 的进程已退出，不会自动重试")
            self.sequence += 1
            request = dict(fields, op=op, id=self.sequence, release=self.pending)
            self.pending = []
            try:
                try:
                    wire.send(self.socket, request)
                except wire.WireError:
                    self.sequence -= 1
                    self.pending.extend(request["release"])
                    raise
                response = wire.receive(self.socket)
                if response["id"] != self.sequence:
                    raise RuntimeError(f"环境 {self.ref} 返回的请求序号不匹配")
            except wire.WireError:
                raise
            except (EOFError, OSError) as error:
                self.close()
                raise RuntimeError(f"环境 {self.ref} 通信中断，不会自动重试：{error}") from error
            except BaseException:
                self.close()
                raise

        if "error" in response:
            kind, message, trace = response["error"]
            error = _ERRORS.get(kind, RuntimeError)(message)
            detail = f"RVE 环境 {self.ref} 中的 {kind}\n{trace}"
            if hasattr(error, "add_note"):
                error.add_note(detail)
            else:
                error.args = (f"{message}\n{detail}",)
            raise error
        return map_values(response["value"], self._decode)


class _Module(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__") and name != "__all__":
            raise AttributeError(name)
        value = getattr(self.__dict__["_rve_remote"], name)
        if (
            isinstance(value, _Proxy)
            and value._handle.kind == "module"
            and "__path__" in self.__dict__
            and value.__name__ == self.__name__ + "." + name
        ):
            return importlib.import_module(value.__name__)
        return value

    def __setattr__(self, name, value):
        if name.startswith("__") or (
            isinstance(value, types.ModuleType) and value.__name__ == self.__name__ + "." + name
        ):
            # importlib attaches submodules to their parent package in this interpreter.
            super().__setattr__(name, value)
        else:
            setattr(self.__dict__["_rve_remote"], name, value)


class _Loader:
    def __init__(self, finder, ref):
        self.finder = finder
        self.ref = ref

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        peer = self.finder.peer(self.ref)
        remote = peer.request("import", name=module.__name__, origin=module.__file__)

        module.__dict__["_rve_remote"] = remote
        module.__class__ = _Module


class _Finder:
    def __init__(self, config):
        self.config = config
        self.root = Path(config["root"])
        self.directories = [(Path(path), ref) for path, ref in config["directories"]]
        self.peers = {}
        self.lock = threading.Lock()

    def peer(self, ref):
        if ref in self.config["unavailable"]:
            raise ImportError(f"环境 {ref} 不可用：{self.config['unavailable'][ref]}")
        chain = self.config["chain"]
        if ref in chain:
            raise ImportError("跨环境循环导入：" + " -> ".join([*chain, ref]))
        with self.lock:
            if ref not in self.peers:
                # Only share project search roots, never the caller's site-packages.
                paths = []
                for item in sys.path:
                    path = Path(item).resolve()
                    if path.is_relative_to(self.root) and not _private(path, self.root):
                        paths.append(str(path))
                config = dict(self.config, chain=[*chain, ref], paths=paths)
                self.peers[ref] = _Peer(ref, config)
            return self.peers[ref]

    def find_spec(self, fullname, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if not spec or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
            return spec
        entry = self.config["entry_module"]
        if len(self.config["chain"]) == 1 and entry and fullname in (entry, entry + ".__main__"):
            return spec
        location = Path(spec.origin)
        if not location.is_relative_to(self.root) or _private(location, self.root):
            return spec
        real = location.resolve()
        if not real.is_relative_to(self.root) or _private(real, self.root):
            raise ImportError(f"模块路径越出项目源码目录：{location}")
        ref = self.config["modules"].get(fullname)
        if not ref:
            ref = next(
                (r for directory, r in self.directories if real.is_relative_to(directory)), None
            )
        if ref and ref != self.config["chain"][-1]:
            spec.loader = _Loader(self, ref)
        return spec


def _private(path, root):
    return any(
        part in {".rve", ".venv", "site-packages", "dist-packages"}
        for part in path.relative_to(root).parts
    )


def install(config):
    sys.meta_path.insert(sys.meta_path.index(importlib.machinery.PathFinder), _Finder(config))

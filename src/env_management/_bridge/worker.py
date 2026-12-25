"""Serve calls in the pinned interpreter, exiting when the importer disconnects."""

import importlib.util
import json
import os
import select
import socket
import sys
import threading
import traceback
from pathlib import Path

from . import wire
from .client import install
from .objects import Objects


def _watch_disconnect(sock, stopped):
    # Unexpected parent death can leave user code blocked rather than reading EOF.
    poll = select.poll()
    poll.register(sock, select.POLLRDHUP)
    poll.poll()
    if not stopped.wait(1):
        os._exit(1)


def serve():
    config = json.loads(os.environ.pop("RVE_IMPORTS"))
    sys.path[:0] = config["paths"]
    install(config)
    objects = Objects()
    with socket.socket(fileno=os.dup(0)) as sock:
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        stopped = threading.Event()
        threading.Thread(target=_watch_disconnect, args=(sock, stopped), daemon=True).start()
        try:
            _loop(sock, objects)
        except (EOFError, ConnectionError):
            return
        finally:
            stopped.set()


def _loop(sock, objects):
    identifier = 0
    while True:
        identifier += 1
        try:
            try:
                request = wire.receive(sock)
            except (EOFError, ConnectionError):
                return
            if request["id"] != identifier:
                raise RuntimeError("跨环境请求序号不匹配")
            if request["op"] == "import":
                name = request["name"]
                spec = importlib.util.find_spec(name)
                if (
                    not spec
                    or not spec.origin
                    or Path(spec.origin).resolve() != Path(request["origin"]).resolve()
                ):
                    raise ImportError(f"子环境中模块 {name} 的来源与项目绑定不符")
            value = objects.dispatch(request)
            try:
                wire.send(sock, {"id": identifier, "value": value})
            except wire.WireError:
                objects.discard_result()
                raise
        except Exception as error:  # noqa: BLE001 - report user exceptions to the importer
            info = type(error).__name__, str(error), traceback.format_exc()
            wire.send(sock, {"id": identifier, "error": info})

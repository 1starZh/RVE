"""Length-prefixed, typed values on a private socket between Python interpreters."""

from __future__ import annotations

import math
import re
import struct
import sys
from dataclasses import dataclass
from socket import socket
from typing import Any

_MAX_FRAME = 64 * 1024 * 1024
MAX_DEPTH = 64
MAX_VALUES = 1_000_000
_CONTAINERS = {dict: b"m", list: b"l", tuple: b"u"}


class WireError(ValueError):
    """Invalid or unsupported bridge data."""


@dataclass(frozen=True)
class Handle:
    key: int
    kind: str


def is_numpy(value: Any) -> bool:
    """Recognize arrays and scalars without importing NumPy in the sending interpreter."""
    np = sys.modules.get("numpy")
    if np is None:
        return False
    # Another thread may still be initializing the module.
    return isinstance(value, (vars(np).get("ndarray", ()), vars(np).get("generic", ())))


def _check_size(size):
    if size > _MAX_FRAME:
        raise WireError(f"跨环境消息超过 {_MAX_FRAME} 字节")


def _check_complexity(depth, count):
    if depth > MAX_DEPTH or count > MAX_VALUES:
        raise WireError("跨环境消息嵌套过深或元素过多")


def _check_handle(handle):
    if type(handle.key) is not int or type(handle.kind) is not str:
        raise WireError("跨环境对象引用无效")


def _write_numpy(frame, item):
    import numpy as np

    if item.dtype.kind not in "biufc" or item.dtype.hasobject:
        raise WireError(f"不支持跨环境传输 NumPy 类型 {item.dtype}")
    # Fixed-width dtype string, rank, dimensions, then raw C-order bytes.
    tag = b"g" if isinstance(item, np.generic) else b"a"
    _check_size(len(frame) + 6 + 8 * item.ndim + item.nbytes)
    frame.extend(struct.pack("!c4sB", tag, item.dtype.str.encode(), item.ndim))
    for dim in item.shape:
        frame.extend(dim.to_bytes(8, "big"))
    frame.extend(item.tobytes())


def _read_numpy(take, scalar):
    code, rank = struct.unpack("!4sB", take(5))
    code = code.rstrip(b"\0")
    if not re.fullmatch(rb"[<>|][biufc](1|2|4|8|16|32)", code) or rank > 64 or (scalar and rank):
        raise WireError("跨环境 NumPy 类型或维数无效")
    try:
        import numpy as np
    except ImportError as error:
        raise WireError("接收跨环境数组需要安装 NumPy") from error

    dtype = np.dtype(code.decode("ascii"))
    shape = tuple(int.from_bytes(take(8), "big") for _ in range(rank))
    data = take(math.prod(shape) * dtype.itemsize)
    array = np.frombuffer(data, dtype=dtype).reshape(shape)
    return array[()] if scalar else array.copy()


def send(sock: socket, value: Any) -> None:
    """Encode before sending so a rejected value leaves the stream intact."""
    frame = bytearray()
    count = 0

    def write(item, depth):
        nonlocal count
        count += 1
        _check_complexity(depth, count)
        kind = type(item)
        if item is None:
            frame.extend(b"n")
        elif kind is bool:
            frame.extend(b"t" if item else b"f")
        elif kind is float:
            frame.extend(struct.pack("!cd", b"d", item))
        elif kind in (str, bytes, int):
            size = item.bit_length() // 8 + 1 if kind is int else len(item)
            _check_size(len(frame) + 5 + size)
            if kind is int:
                data, tag = item.to_bytes(size, "big", signed=True), b"i"
            elif kind is str:
                data, tag = item.encode(), b"s"
                _check_size(len(frame) + 5 + len(data))
            else:
                data, tag = item, b"b"
            frame.extend(struct.pack("!cI", tag, len(data)))
            frame.extend(data)
        elif kind in _CONTAINERS:
            _check_complexity(depth, count + len(item))
            frame.extend(struct.pack("!cI", _CONTAINERS[kind], len(item)))
            for child in item:
                write(child, depth + 1)
                if kind is dict:
                    write(item[child], depth + 1)
        elif kind is Handle:
            _check_handle(item)
            frame.extend(b"h")
            write(item.key, depth + 1)
            write(item.kind, depth + 1)
        elif is_numpy(item):
            _write_numpy(frame, item)
        else:
            raise WireError(f"不支持跨环境传输类型 {kind.__name__}")
        _check_size(len(frame))

    try:
        write(value, 0)
    except UnicodeEncodeError as error:
        raise WireError("跨环境字符串必须为有效 UTF-8") from error
    sock.sendall(struct.pack("!I", len(frame)))
    sock.sendall(frame)


def _read_exact(sock, size):
    data = bytearray(size)
    view = memoryview(data)
    while view:
        received = sock.recv_into(view)
        if not received:
            raise EOFError("跨环境连接已关闭")
        view = view[received:]
    return memoryview(data)


def receive(sock: socket) -> Any:
    size = int.from_bytes(_read_exact(sock, 4), "big")
    _check_size(size)
    frame = _read_exact(sock, size)
    count = 0

    def take(length):
        nonlocal frame
        if length > len(frame):
            raise WireError("跨环境消息不完整")
        chunk, frame = frame[:length], frame[length:]
        return chunk

    def read(depth):
        nonlocal count
        count += 1
        _check_complexity(depth, count)
        tag = bytes(take(1))
        if tag == b"n":
            return None
        if tag in (b"t", b"f"):
            return tag == b"t"
        if tag == b"d":
            return struct.unpack("!d", take(8))[0]
        if tag == b"h":
            handle = Handle(read(depth + 1), read(depth + 1))
            _check_handle(handle)
            return handle
        if tag in (b"a", b"g"):
            return _read_numpy(take, scalar=tag == b"g")
        length = int.from_bytes(take(4), "big")
        if tag == b"i" and length:
            return int.from_bytes(take(length), "big", signed=True)
        if tag == b"s":
            return bytes(take(length)).decode()
        if tag == b"b":
            return bytes(take(length))
        if tag == b"m":
            result = {read(depth + 1): read(depth + 1) for _ in range(length)}
            if len(result) != length:
                raise WireError("跨环境字典键重复")
            return result
        if tag in (b"l", b"u"):
            items = [read(depth + 1) for _ in range(length)]
            return items if tag == b"l" else tuple(items)
        raise WireError("未知跨环境数据类型")

    try:
        value = read(0)
    except WireError:
        raise
    except (TypeError, ValueError, OverflowError) as error:
        raise WireError("跨环境消息格式无效") from error
    if frame:
        raise WireError("跨环境消息包含多余数据")
    return value

import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType

import pytest

from env_management._bridge import wire


@pytest.fixture
def pair():
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.settimeout(2)
        receiver.settimeout(2)
        yield sender, receiver


def test_nested_values_and_successive_messages(pair):
    sender, receiver = pair
    ref = wire.Handle(42, "object")
    value = {("输入", 3): [True, False, None, 0.25, -(2**100), b"\x00\xff", ref]}
    wire.send(sender, value)
    wire.send(sender, 0)
    result = wire.receive(receiver)
    assert result == value
    assert result[("输入", 3)][0] is True
    second = wire.receive(receiver)
    assert type(second) is int and second == 0


def test_payload_larger_than_socket_buffer(pair):
    sender, receiver = pair
    sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    payload = bytes(range(256)) * 4096
    with ThreadPoolExecutor(max_workers=1) as pool:
        sent = pool.submit(wire.send, sender, payload)
        assert wire.receive(receiver) == payload
        sent.result()


def test_partial_numpy_import_does_not_break_unsupported_type_errors(pair, monkeypatch):
    sender, _ = pair
    monkeypatch.setitem(sys.modules, "numpy", ModuleType("numpy"))
    with pytest.raises(wire.WireError):
        wire.send(sender, object())


def test_rejected_value_does_not_write_partial_frame(pair, monkeypatch):
    sender, receiver = pair
    monkeypatch.setattr(wire, "_MAX_FRAME", 64)
    monkeypatch.setattr(wire, "MAX_VALUES", 10)
    cycle = []
    cycle.append(cycle)
    for value in (
        cycle,
        object(),
        wire.Handle(True, "module"),
        b"x" * 64,
        [b"x" * 30] * 2,
        [None] * 10,
        "\ud800",
    ):
        with pytest.raises(wire.WireError):
            wire.send(sender, value)
    wire.send(sender, "still usable")
    assert wire.receive(receiver) == "still usable"


def test_oversized_header_rejected_before_reading_body(pair, monkeypatch):
    sender, receiver = pair
    monkeypatch.setattr(wire, "_MAX_FRAME", 64)
    sender.sendall((65).to_bytes(4, "big"))
    sender.close()
    with pytest.raises(wire.WireError):
        wire.receive(receiver)


@pytest.mark.parametrize("data", [b"", b"\0\0", b"\0\0\0\2n"])
def test_stream_terminating_mid_message(pair, data):
    sender, receiver = pair
    sender.sendall(data)
    sender.close()
    with pytest.raises(EOFError):
        wire.receive(receiver)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"nn",
        b"?\0\0\0\0",
        b"s\0\0\0\1\xff",
        b"b\0\0\0\2z",
        b"m\0\0\0\1l\0\0\0\0n",
        b"m\0\0\0\2ntnf",
        b"hnt",
        b"l\0\0\0\1" * 65 + b"n",
        b"a|O8\0\0" + bytes(8),
        b"a<u4\0\1" + (2**63).to_bytes(8, "big"),
        b"g<i4\0\1" + bytes(8),
    ],
)
def test_malformed_or_too_complex_payload(pair, payload):
    sender, receiver = pair
    sender.sendall(len(payload).to_bytes(4, "big") + payload)
    with pytest.raises(wire.WireError):
        wire.receive(receiver)


def test_receiver_limits_value_count(pair, monkeypatch):
    sender, receiver = pair
    wire.send(sender, [None, None, None])
    monkeypatch.setattr(wire, "MAX_VALUES", 3)
    with pytest.raises(wire.WireError):
        wire.receive(receiver)


def test_receiving_array_without_numpy(pair, monkeypatch):
    sender, receiver = pair
    monkeypatch.setitem(sys.modules, "numpy", None)
    payload = b"a|u1\0\0\1"
    sender.sendall(len(payload).to_bytes(4, "big") + payload)
    with pytest.raises(wire.WireError, match="NumPy"):
        wire.receive(receiver)


def test_numpy_arrays_and_scalars(pair):
    np = pytest.importorskip("numpy")
    sender, receiver = pair
    values = [
        np.arange(24, dtype=">i4").reshape(4, 6)[:, ::-2],
        np.array([True, False]),
        np.array(1.25),
        np.zeros((0, 2)),
        np.float64(1.25),
        np.complex64(2 - 3j),
        np.uint32(9),
        np.bool_(True),
    ]
    wire.send(sender, values)
    results = wire.receive(receiver)
    for source, result in zip(values, results, strict=True):
        assert type(result) is type(source)
        assert result.dtype == source.dtype
        assert result.shape == source.shape
        np.testing.assert_array_equal(result, source)
    results[0][0, 0] = 123
    assert values[0][0, 0] == 5


def test_reject_unsafe_or_oversized_arrays_before_materializing(pair, monkeypatch):
    np = pytest.importorskip("numpy")
    sender, _ = pair
    monkeypatch.setattr(wire, "_MAX_FRAME", 128)
    for array in (np.array([object()]), np.broadcast_to(np.uint8(2), (2**34,))):
        with pytest.raises(wire.WireError):
            wire.send(sender, array)

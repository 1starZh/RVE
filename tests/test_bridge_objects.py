import gc
import io
import weakref

import pytest


class Counter:
    def __init__(self, value):
        self.value = value

    def add(self, group, *, extra):
        self.value += group[0]["items"][0].value + extra.value
        return {(0, "values"): [self, (None, True, 0.5, b"ok", self.value)]}


@pytest.fixture
def dispatch():
    from env_management._bridge.objects import Objects

    return Objects().dispatch


def test_nested_arguments_and_results_preserve_remote_state(dispatch):
    module = dispatch({"op": "import", "name": __name__})
    cls = dispatch({"op": "get", "target": module, "name": "Counter"})
    counter = dispatch({"op": "call", "target": cls, "args": (1,), "kwargs": {}})
    add = dispatch({"op": "get", "target": counter, "name": "add"})
    assert [x.kind for x in (module, cls, counter, add)] == [
        "module",
        "class",
        "object",
        "callable",
    ]

    other = dispatch({"op": "call", "target": cls, "args": (), "kwargs": {"value": 3}})
    dispatch({"op": "set", "target": counter, "name": "peer", "value": [other]})
    dispatch({"op": "set", "target": other, "name": "value", "value": 4})
    peers = dispatch({"op": "get", "target": counter, "name": "peer"})
    result = dispatch(
        {
            "op": "call",
            "target": add,
            "args": ([{"items": (other,)}],),
            "kwargs": {"extra": peers[0]},
        }
    )
    alias, values = result[(0, "values")]
    assert values == (None, True, 0.5, b"ok", 9)
    assert alias.kind == "object" and alias.key != counter.key
    assert dispatch({"op": "get", "target": counter, "name": "value"}) == 9


def aliases(fail=False):
    global last_counter
    counter = Counter(42)
    last_counter = weakref.ref(counter)
    return [counter, io.BytesIO() if fail else counter]


def test_releasing_one_alias_keeps_the_other_alive(dispatch):
    from env_management._bridge.wire import WireError

    module = dispatch({"op": "import", "name": __name__})
    fn = dispatch({"op": "get", "target": module, "name": "aliases"})
    first, second = dispatch({"op": "call", "target": fn, "args": (), "kwargs": {}})
    assert first.key != second.key
    with pytest.raises(WireError):
        dispatch({"op": "get", "target": first, "name": "value", "release": [first.key]})
    assert dispatch({"op": "get", "target": second, "name": "value"}) == 42
    dispatch({"op": "import", "name": "sys", "release": [second.key, first.key]})
    gc.collect()
    assert last_counter() is None


def test_failed_result_does_not_leak_handles(dispatch):
    from env_management._bridge.wire import WireError

    module = dispatch({"op": "import", "name": __name__})
    fn = dispatch({"op": "get", "target": module, "name": "aliases"})
    with pytest.raises(WireError, match="BytesIO"):
        dispatch({"op": "call", "target": fn, "args": (True,), "kwargs": {}})
    gc.collect()
    assert last_counter() is None


def test_unsent_result_can_be_discarded_without_invalidating_older_handles():
    from env_management._bridge.objects import Objects
    from env_management._bridge.wire import WireError

    objects = Objects()
    module = objects.dispatch({"op": "import", "name": __name__})
    fn = objects.dispatch({"op": "get", "target": module, "name": "aliases"})
    first, second = objects.dispatch({"op": "call", "target": fn, "args": (), "kwargs": {}})
    objects.discard_result()
    gc.collect()
    assert last_counter() is None
    assert objects.dispatch({"op": "get", "target": fn, "name": "__name__"}) == "aliases"
    for ref in first, second:
        with pytest.raises(WireError):
            objects.dispatch({"op": "get", "target": ref, "name": "value"})


async def coroutine():
    return 1


def generator():
    yield 1


def cycle():
    x = []
    x.append(x)
    return x


def code():
    return code.__code__


def unsupported_set():
    return {1, 2}


@pytest.mark.parametrize("name", ["generator", "coroutine", "cycle", "code", "unsupported_set"])
def test_refuses_unrepresentable_results(dispatch, name):
    from env_management._bridge.wire import WireError

    module = dispatch({"op": "import", "name": __name__})
    fn = dispatch({"op": "get", "target": module, "name": name})
    with pytest.raises(WireError):
        dispatch({"op": "call", "target": fn, "args": (), "kwargs": {}})


def test_protects_dunder_attributes_but_allows_import_metadata(dispatch):
    module = dispatch({"op": "import", "name": __name__})
    assert dispatch({"op": "get", "target": module, "name": "__name__"}) == __name__
    with pytest.raises(AttributeError):
        dispatch({"op": "get", "target": module, "name": "__dict__"})
    with pytest.raises(AttributeError):
        dispatch({"op": "set", "target": module, "name": "__doc__", "value": None})


def test_preserves_python_exceptions(dispatch):
    module = dispatch({"op": "import", "name": "math"})
    fn = dispatch({"op": "get", "target": module, "name": "sqrt"})
    with pytest.raises(ValueError, match="math domain error"):
        dispatch({"op": "call", "target": fn, "args": (-1,), "kwargs": {}})


def test_array_and_scalar_arguments_and_results_stay_by_value(dispatch):
    np = pytest.importorskip("numpy")
    module = dispatch({"op": "import", "name": "numpy"})
    add = dispatch({"op": "get", "target": module, "name": "add"})
    for item in (np.int32(2), np.array([2, 2], dtype="i4")):
        result = dispatch({"op": "call", "target": add, "args": (item, np.int32(3)), "kwargs": {}})
        assert type(result) is type(item)
        assert np.all(result == 5)


def test_map_values_only_converts_non_wire_leaves():
    from env_management._bridge.objects import map_values

    class UserList(list):
        pass

    values = {(1, "a"): [UserList([1]), None, b"b", False, 0.5]}
    assert map_values(values, lambda x: type(x).__name__) == {
        (1, "a"): ["UserList", None, b"b", False, 0.5]
    }

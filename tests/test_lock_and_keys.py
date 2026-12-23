"""Nothing of the caller's runs while a document holds its lock, and an edit made between a
check and the call it allows is seen."""

import pytest

import oneyaml
from oneyaml import FrozenMapping, Tagged, parse

SEEN: list[str] = []
LOCK = []


def _watch(name):
    if LOCK and LOCK[0]._is_owned():
        SEEN.append(name)


def _watched(base, *names):
    def method(name):
        real = getattr(base, name)

        def call(self, *args):
            _watch(f"{base.__name__}.{name}")
            return real(self, *args)

        return call

    return type(f"Watched{base.__name__}", (base,), {n: method(n) for n in names})


Str = _watched(str, "__hash__", "__eq__", "__str__", "__lt__")
Int = _watched(int, "__hash__", "__eq__", "__str__", "__lt__", "__add__", "__gt__", "__le__")
Float = _watched(float, "__hash__", "__eq__", "__str__", "__lt__")
Tuple = _watched(tuple, "__hash__", "__eq__", "__iter__", "__len__")
Frozen = _watched(FrozenMapping, "__hash__", "__eq__", "__iter__", "items")
Tag = _watched(Tagged, "__hash__", "__eq__")


@pytest.fixture
def doc(api):
    made = parse(
        "m:\n  a: 1\n  2: b\n  2.5: c\n  ? [1]\n  : d\n  ? {k: 1}\n  : e\n  ? !t x\n  : f\n"
        "l: [1, 2, 3]\n"
    )
    LOCK[:] = [made._core.lock]
    SEEN.clear()
    yield made
    LOCK.clear()


KEYS = [
    lambda: Str("a"),
    lambda: Int(2),
    lambda: Float(2.5),
    lambda: Tuple((Int(1),)),
    lambda: Frozen({Str("k"): Int(1)}),
    lambda: Tag(Str("!t"), Str("x")),
]


@pytest.mark.parametrize("make", KEYS)
def test_a_key_of_the_callers_type_runs_no_code_under_the_lock(doc, make):
    view = doc["m"]
    key = make()
    value = view[key]
    assert key in view
    view[key] = "new"
    assert view[key] == "new"
    view.set_comment(key, eol="c")
    assert doc.locate(["m", key]).comment == "# c"
    view[key] = value
    del view[key]
    assert key not in view
    view.insert(Int(0), key, value)
    assert next(iter(view.values())) == value
    assert SEEN == []


def test_positions_of_the_callers_type_run_no_code_under_the_lock(doc):
    view = doc[Str("l")]
    assert view[Int(-1)] == 3
    view[Int(-1)] = 4
    view.insert(Int(-1), 5)
    del view[Int(0)]
    assert view == [2, 5, 4]
    assert doc.documents[Int(0)].at(Str("/l/0"), document=Int(0)) == 2
    assert doc.locate(Str("/l"), document=Int(0)).line == 11
    doc.patch(Str('[{"op": "remove", "path": "/l/0"}]'), document=Int(0))
    doc.merge_patch({"z": 1}, document=Int(0))
    assert SEEN == []


class _Interrupted:
    """A handle that makes an edit just after one of its calls, as a finalizer or a signal
    handler running on this thread could."""

    def __init__(self, handle, name, edit):
        self._handle, self._name, self._edit = handle, name, edit

    def __getattr__(self, name):
        real = getattr(self._handle, name)
        if name != self._name:
            return real

        def call(*args):
            edit, self._edit = self._edit, None
            if name == "keys" and edit is not None:
                edit()
                return real(*args)
            result = real(*args)
            if edit is not None:
                edit()
            return result

        return call


def test_locate_reads_again_when_the_document_is_edited_under_it(api):
    doc = parse("m:\n  1: a\n")

    def retype():
        del doc["m"][1]
        doc["m"]["1"] = "b"

    core = doc._core
    handle = core.h
    # The pointer led to the key 1; by the time it is located, the key is the string "1".
    core.h = _Interrupted(handle, "resolve", retype)
    where = doc.locate("/m/1")
    core.h = handle
    assert where == doc.locate("/m/1")


def test_clear_does_not_read_the_keys_of_another_item(api):
    doc = parse("l:\n  - {a: 1}\n")
    item = doc["l"][0]
    core = doc._core
    core.h = _Interrupted(core.h, "keys", lambda: doc["l"].insert(0, {}))
    with pytest.raises(oneyaml.StaleViewError):
        item.clear()

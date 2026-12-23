"""Code of the caller running inside a document call: its methods, and code that interrupts a
read (a finalizer, a signal handler) and edits the document."""

import pytest

import oneyaml
from oneyaml import FrozenMapping, Tagged, YAMLError, _pure
from oneyaml._pure._handle import Handle


class Watched:
    """A lock that knows whether it is held."""

    def __init__(self, lock):
        self.lock, self.held = lock, 0

    def __enter__(self):
        self.lock.acquire()
        self.held += 1

    def __exit__(self, *exc):
        self.held -= 1
        self.lock.release()


def watched(text):
    doc = oneyaml.parse(text)
    doc._core.lock = lock = Watched(doc._core.lock)
    return doc, lock


class Recorder:
    """Records the methods that run while the lock is held."""

    lock = None

    def __init__(self):
        self.ran = []

    def note(self, name):
        if self.lock.held:
            self.ran.append(name)


class Stranger(Recorder):
    def __eq__(self, other):
        self.note("eq")
        return NotImplemented

    def __hash__(self):
        self.note("hash")
        return 1

    def __repr__(self):
        self.note("repr")
        return "Stranger()"


@pytest.mark.parametrize(
    "wrap",
    [lambda x: (x,), lambda x: ("a", (x,)), lambda x: FrozenMapping({"k": x}),
     lambda x: Tagged("!t", x)],
    ids=["tuple", "nested", "mapping", "tagged"],
)  # fmt: skip
@pytest.mark.parametrize(
    "use",
    [
        lambda d, k: d[k],
        lambda d, k: d.__setitem__(k, 1),
        lambda d, k: d.__delitem__(k),
        lambda d, k: k in d,
        lambda d, k: d.set_comment(k, eol="c"),
        lambda d, k: d.insert(0, k, 1),
        lambda d, k: d.locate([k]),
    ],
    ids=["get", "set", "delete", "in", "comment", "insert", "locate"],
)
def test_an_object_inside_a_key_is_refused_before_the_lock(api, wrap, use):
    doc, lock = watched("? [1]\n: 2\n")
    stranger = Stranger()
    stranger.lock = lock
    key = wrap(stranger)
    with pytest.raises(TypeError, match="cannot be a YAML mapping key"):
        use(doc, key)
    assert stranger.ran == []
    assert str(doc) == "? [1]\n: 2\n"


def test_a_sequence_still_compares_its_items_with_any_object(api):
    doc = oneyaml.parse("- [1]\n")
    assert (object(),) not in doc


class Position(Recorder):
    def __index__(self):
        self.note("index")
        return -1

    def __lt__(self, other):
        self.note("lt")
        return False


def test_an_insert_position_is_read_before_the_lock(api):
    doc, lock = watched("- a\n- b\n")
    position = Position()
    position.lock = lock
    doc.insert(position, "new")
    assert position.ran == []
    assert str(doc) == "- a\n- new\n- b\n"


# ---- an edit made while the pure backend is walking the rows ---------------------------------

TEXT = "a: {x: 0}\nb: !t\n  k: target\n  l: [p, q]\n  m: 3\n"

WHILE_READING = {
    "item": lambda d, v: v["k"],
    "pointer": lambda d, v: d.at("/b/k"),
    "value": lambda d, v: v.to_python(),
    "keys": lambda d, v: list(v),
    "length": lambda d, v: len(v),
    "tag": lambda d, v: v.tag,
    "location": lambda d, v: d.locate("/b/k"),
    "comment": lambda d, v: v.set_comment("k", eol="c"),
    "insert": lambda d, v: v.insert(0, "n", 1),
    "append": lambda d, v: v["l"].append("n"),
}


def outcome(use, doc):
    view = doc["b"]
    return use(doc, view)


@pytest.mark.parametrize("case", WHILE_READING)
def test_an_edit_that_shifts_the_rows_during_a_call(monkeypatch, case):
    """Entries added above the item leave its path and the version alone, but move its rows."""
    monkeypatch.setattr(oneyaml._api, "_impl", _pure)
    use = WHILE_READING[case]
    expected = oneyaml.parse(TEXT)
    expected["a"]["y"] = [1, 2]
    wanted = outcome(use, expected)

    doc = oneyaml.parse(TEXT)
    view = doc["b"]
    find, pending = Handle._find, [True]

    def find_then_edit(self, *args):
        found = find(self, *args)
        if pending:
            pending.clear()
            doc["a"]["y"] = [1, 2]
        return found

    monkeypatch.setattr(Handle, "_find", find_then_edit)
    assert use(doc, view) == wanted
    assert not pending
    assert str(doc) == str(expected)


def test_a_read_that_is_overtaken_every_time_gives_up(monkeypatch):
    monkeypatch.setattr(oneyaml._api, "_impl", _pure)
    doc = oneyaml.parse("a: 0\nb: 1\n")
    find, busy, turn = Handle._find, [], [0]

    def find_then_edit(self, *args):
        found = find(self, *args)
        if not busy:
            busy.append(True)
            turn[0] += 1
            doc["a"] = turn[0]  # other text every time
            busy.clear()
        return found

    monkeypatch.setattr(Handle, "_find", find_then_edit)
    with pytest.raises(YAMLError, match="edited during each"):
        doc["b"]

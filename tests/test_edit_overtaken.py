"""Views and edits that another edit gets ahead of, and edits the pure editor must not corrupt.

The other edit is made at a chosen step, by wrapping the backend call it gets ahead of."""

import pytest

import oneyaml
from oneyaml import (
    Block,
    DoubleQuoted,
    Flow,
    Folded,
    FrozenMapping,
    Literal,
    Plain,
    SingleQuoted,
    Tagged,
    YAMLError,
    _api,
    _pure,
)
from oneyaml._document import StaleViewError


class Before:
    """A backend handle that runs ``action`` once, before its first ``name`` call."""

    def __init__(self, doc, name, action):
        self._real, self._name, self._action = doc._core.h, name, action
        doc._core.h = self

    def __getattr__(self, name):
        real = getattr(self._real, name)
        if name != self._name:
            return real

        def call(*args):
            action, self._action = self._action, None
            if action is not None:
                action()
            return real(*args)

        return call


ON_AN_ITEM = {
    "set": ("set", lambda v: v.__setitem__("a", "NEW")),
    "styled set": ("set", lambda v: v.__setitem__("a", DoubleQuoted("NEW"))),
    "add": ("set", lambda v: v.__setitem__("z", 7)),
    "insert": ("insert_entry", lambda v: v.insert(0, "z", 7)),
    "insert from the end": ("insert_entry", lambda v: v.insert(-1, "z", 7)),
    "delete": ("remove", lambda v: v.__delitem__("a")),
    "read": ("read", lambda v: v["a"]),
    "length": ("length", len),
    "keys": ("keys", list),
    "value": ("value", lambda v: v.to_python()),
}


@pytest.mark.parametrize("case", ON_AN_ITEM)
def test_nothing_reaches_the_item_that_took_the_place(api, case):
    name, use = ON_AN_ITEM[case]
    doc = oneyaml.parse("- {a: 1}\n- {a: 2}\n")
    view = doc[0]
    Before(doc, name, lambda: doc.__delitem__(0))
    with pytest.raises(StaleViewError):
        use(view)
    assert str(doc) == "- {a: 2}\n"


@pytest.mark.parametrize(
    ("name", "use"),
    [
        ("insert", lambda v: v.append(7)),
        ("insert", lambda v: v.insert(0, 7)),
        ("remove", lambda v: v.__delitem__(0)),
    ],
    ids=["append", "insert", "delete"],
)
def test_a_sequence_that_moved_is_not_edited(api, name, use):
    doc = oneyaml.parse("- [1]\n- [2]\n")
    view = doc[0]
    Before(doc, name, lambda: doc.__delitem__(0))
    with pytest.raises(StaleViewError):
        use(view)
    assert str(doc) == "- [2]\n"


def test_a_view_used_before_an_edit_is_noted_does_not_reach_another_item(api, monkeypatch):
    doc = oneyaml.parse("- {a: 1}\n- {a: 2}\n- {a: 3}\n")
    second = doc[1]
    core = type(doc._core)
    record = core.record
    seen = []

    def use_then_record(*args):
        monkeypatch.setattr(core, "record", record)
        with pytest.raises(StaleViewError):
            second["a"] = "NEW"
        seen.append(doc[1]["a"])
        record(*args)

    monkeypatch.setattr(core, "record", use_then_record)
    del doc[0]
    assert seen == [3]
    assert str(doc) == "- {a: 2}\n- {a: 3}\n"


WRAPPED = [
    Literal("x\ny\n"),
    Folded("a b\n"),
    SingleQuoted("q"),
    DoubleQuoted("q"),
    Plain("q"),
    Flow([1, 2]),
    Flow({"k": 1}),
    Block([1]),
    [Flow([1]), {"k": SingleQuoted("v")}],
]


@pytest.mark.parametrize("value", WRAPPED, ids=repr)
def test_a_style_under_a_tag_is_written(api, monkeypatch, value):
    def written(impl, new):
        monkeypatch.setattr(_api, "_impl", impl)
        doc = oneyaml.parse("a: 1\n")
        doc["a"] = new
        return str(doc)

    for new in (Tagged("!t", value), [Tagged("!t", value)]):
        assert written(api.impl, new) == written(_pure, new)
    tagged = written(api.impl, Tagged("!t", value))
    assert tagged.replace("!t ", "").replace(" !t", "") == written(api.impl, value)


class Loud(int):
    def __repr__(self):
        raise RuntimeError("not to be called")


def test_the_duplicate_key_message_runs_no_code_of_the_keys(api):
    doc = oneyaml.parse("80: a\n")
    with pytest.raises(YAMLError) as caught:
        doc.insert(0, Loud(80), "b")
    assert caught.value.message == "the mapping already has the key 80"


BEFORE_MARKER = "k:\n  - a\n  # note\n---\nx: 1\n"
ML = "a\nb\n"
AT_THE_END = {
    "set": (lambda d: d.__setitem__("k", ML), {"k": ML}),
    "add": (lambda d: d.__setitem__("zz", ML), {"k": ["a"], "zz": ML}),
    "append": (lambda d: d["k"].append(ML), {"k": ["a", ML]}),
    "insert": (lambda d: d.insert(1, "zz", ML), {"k": ["a"], "zz": ML}),
    "patch": (
        lambda d: d.patch([{"op": "add", "path": "/zz", "value": ML}]),
        {"k": ["a"], "zz": ML},
    ),
    "merge patch": (lambda d: d.merge_patch({"zz": ML}), {"k": ["a"], "zz": ML}),
}


@pytest.mark.parametrize("case", AT_THE_END)
def test_a_string_never_takes_in_the_comment_after_its_document(api, case):
    edit, first = AT_THE_END[case]
    doc = oneyaml.parse(BEFORE_MARKER)
    edit(doc)
    assert list(oneyaml.loads_all(str(doc))) == [first, {"x": 1}]
    assert "  # note\n---\nx: 1\n" in str(doc)


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (Flow({(1, 2): 3}), "a: {? [1, 2]: 3}\n"),
        (Flow([{(): "x"}]), "a: [{? []: x}]\n"),
        (Flow({Tagged("!t", "k"): 1}), "a: {!t k: 1}\n"),
        (Flow({FrozenMapping({"k": 1}): {(2,): 3}}), "a: {? {k: 1}: {? [2]: 3}}\n"),
    ],
)
def test_a_collection_key_in_a_flow_collection(api, value, written):
    doc = oneyaml.parse("a: 1\n")
    doc["a"] = value
    assert str(doc) == written


def test_an_emptied_collection_keeps_its_tag(api):
    doc = oneyaml.parse("a: !t {k: 1}\nb: 2\n")
    del doc["a"]["k"]
    assert str(doc) == "a: !t {}\nb: 2\n"
    doc = oneyaml.parse("a: !t\n  k: 1\nb: 2\n")
    del doc["a"]["k"]
    assert oneyaml.loads(str(doc))["a"] == Tagged("!t", {})

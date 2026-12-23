"""Styled edits and inserts at a position, which the native engine makes itself: it writes the
bytes the pure backend writes."""

from collections.abc import Mapping

import pytest

import oneyaml
from oneyaml import (
    Block,
    DoubleQuoted,
    Flow,
    Folded,
    Literal,
    Plain,
    SingleQuoted,
    YAMLError,
    _api,
    _pure,
)
from oneyaml._pure import _handle as pure_handle

EDITS = {
    "set": lambda doc, value: doc.__setitem__("a", value),
    "add": lambda doc, value: doc.__setitem__("new", value),
    "item": lambda doc, value: doc["s"].__setitem__(0, value),
    "append": lambda doc, value: doc["s"].append(value),
    "insert": lambda doc, value: doc["s"].insert(1, value),
    "first entry": lambda doc, value: doc.insert(0, "new", value),
    "middle entry": lambda doc, value: doc.insert(1, "new", value),
    "last entry": lambda doc, value: doc.insert(9, "new", value),
}
VALUES = {
    "literal": Literal("x\ny\n"),
    "folded": Folded("a b\nc\n"),
    "single": SingleQuoted("it's"),
    "double": DoubleQuoted("q"),
    "plain": Plain("w"),
    "plain that reads as a bool": Plain("true"),
    "flow": Flow([1, {"k": Literal("v\n")}]),
    "block": Block({"k": [1]}),
    "nested": {"x": SingleQuoted("y"), "f": Flow({"a": 1}), "t": [Folded("t"), Plain("u")]},
    "under other keys": {1: DoubleQuoted("i"), None: SingleQuoted("n"), 1.5: Literal("f")},
    "not styled": "two\nlines\n",
}
SOURCE = "a: 1  # c\nb: 'two'\ns:\n  - x\n  - y\n"


def written(impl, monkeypatch, edit, value):
    monkeypatch.setattr(_api, "_impl", impl)
    doc = oneyaml.parse(SOURCE)
    edit(doc, value)
    return str(doc)


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize("edit", EDITS)
def test_both_backends_write_the_same_bytes(api, monkeypatch, edit, value):
    expected = written(_pure, monkeypatch, EDITS[edit], VALUES[value])
    assert written(api.impl, monkeypatch, EDITS[edit], VALUES[value]) == expected


@pytest.mark.parametrize("edit", EDITS)
def test_the_native_engine_makes_the_edit_itself(api, monkeypatch, edit):
    if api.name != "native":
        pytest.skip("the pure backend is the pure editor")
    doc = oneyaml.parse(SOURCE)

    def refuse(*args):
        raise AssertionError("the edit went through the pure editor")

    monkeypatch.setattr(pure_handle, "parse", refuse)
    EDITS[edit](doc, VALUES["nested"])


@pytest.mark.parametrize("key", ["a", 80, True, None])
def test_a_key_that_is_there_is_not_inserted_again(api, key):
    src = "a: 1\n80: 2\ntrue: 3\nnull: 4\n"
    doc = oneyaml.parse(src)
    with pytest.raises(YAMLError) as caught:
        doc.insert(0, key, Literal("x"))
    assert caught.value.category == "duplicate-key"
    assert caught.value.message == f"the mapping already has the key {key!r}"
    assert str(doc) == src


@pytest.mark.parametrize("value", [Literal("one"), Folded("one")])
def test_a_block_scalar_does_not_take_in_the_comment_after_it(api, value):
    # The indented comment before `---` is not part of the first document's text, and a block
    # scalar written before it would read it as content.
    doc = oneyaml.parse("k:\n  - a\n  # note\n---\nx: 1\n")
    doc.insert(1, "zz", value)
    assert str(doc) == 'k:\n  - a\nzz: "one"\n  # note\n---\nx: 1\n'
    assert list(oneyaml.loads_all(str(doc))) == [{"k": ["a"], "zz": "one"}, {"x": 1}]


class EditsWhenRead(Mapping):
    """A mapping that edits a document while its items are read."""

    def __init__(self, doc):
        self.doc = doc

    def __getitem__(self, key):
        self.doc["added"] = 1
        return Literal("v")

    def __iter__(self):
        return iter(["k"])

    def __len__(self):
        return 1


def test_an_edit_made_while_a_styled_value_is_read_is_kept(api):
    doc = oneyaml.parse("a: 1\n")
    doc.insert(0, "m", EditsWhenRead(doc))
    assert str(doc) == "m:\n  k: |-\n    v\na: 1\nadded: 1\n"


@pytest.mark.parametrize("value", ["one", SingleQuoted("one")])
def test_the_tag_of_a_collection_does_not_move_to_a_string(api, value):
    doc = oneyaml.parse("a: !point\n  x: 1\nb: 1\n")
    doc["a"] = value
    assert doc.to_python() == {"a": "one", "b": 1}
    assert "!point" not in str(doc)

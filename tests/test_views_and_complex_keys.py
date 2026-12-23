"""A view that answers ``to_python()`` with a view again, and collection keys written back into a
document. Every test runs on both backends."""

from __future__ import annotations

import pytest

import oneyaml
from oneyaml import Block, Flow, Limits, Tagged, YAMLError
from oneyaml._document import MappingView, SequenceView


def view_answering(base, wrap, path, text):
    calls = []

    class Own(base):
        __slots__ = ()

        def to_python(self):
            # Stops the test where an unfixed library would go on for ever.
            calls.append(1)
            assert len(calls) < 20, "to_python() is called without end"
            return wrap(self)

    view = oneyaml.parse(text)[path]
    view.__class__ = Own
    return view


@pytest.mark.parametrize("wrap", [Flow, Block, lambda v: v], ids=["flow", "block", "itself"])
@pytest.mark.parametrize(
    ("base", "text"),
    [(MappingView, "a: {b: 1}\n"), (SequenceView, "a: [1]\n")],
    ids=["mapping", "sequence"],
)
@pytest.mark.parametrize("options", [{"sort_keys": True}, {"default": str}], ids=str)
@pytest.mark.parametrize("hold", [lambda v: v, lambda v: {"k": [v]}], ids=["alone", "inside"])
def test_dumping_a_view_that_answers_with_a_view_is_refused(api, wrap, base, text, options, hold):
    view = view_answering(base, wrap, "a", text)
    with pytest.raises(TypeError, match="gave a view"):
        oneyaml.dumps(hold(view), **options)


KEYS = [
    "!t [a]",
    "!t {a: b}",
    "!t []",
    "[!t [a]]",
    "[[a]]",
    "[&x [a]]",
    "{b: !t [a]}",
    "{b: [c]}",
    "!t [[a]]",
    "!t {a: [b]}",
    "!!set {a}",
    "!!omap [b: a]",
    "!!pairs [b: a]",
    "!!binary aGk=",
]


@pytest.mark.parametrize("key", KEYS)
def test_a_loaded_collection_key_can_be_written_back(api, key):
    value = oneyaml.loads(f"? {key}\n: 1\n")
    doc = oneyaml.parse("a: 0\n")
    doc["a"] = value
    assert oneyaml.loads(str(doc)) == {"a": value}
    assert oneyaml.loads(oneyaml.dumps(value)) == value
    added = oneyaml.parse("- 0\n")
    added.append(value)
    assert oneyaml.loads(str(added)) == [0, value]


@pytest.mark.parametrize("wrap", [Flow, Block, lambda v: v], ids=["flow", "block", "itself"])
@pytest.mark.parametrize("fresh", [False, True], ids=["same", "fresh"])
@pytest.mark.parametrize(
    "edit",
    [
        lambda d, v: d.__setitem__("s", v),
        lambda d, v: d.__setitem__("s", {"k": [v]}),
        lambda d, v: d["s"].append(v),
        lambda d, v: d.insert(0, "n", v),
        lambda d, v: d.patch([{"op": "add", "path": "/s", "value": v}]),
        lambda d, v: d.merge_patch({"s": v}),
        lambda d, v: oneyaml.dumps([v]),
        lambda d, v: oneyaml.dumps(v),
    ],
    ids=["set", "inside", "append", "insert", "patch", "merge", "dumps inside", "dumps"],
)
def test_a_view_that_answers_with_a_view_is_refused_by_edits(api, wrap, fresh, edit):
    if fresh:
        view = view_answering(
            MappingView, lambda v: wrap(view_answering(*again)), "a", "a: {b: 1}\n"
        )
        again = (MappingView, wrap, "a", "a: {b: 1}\n")
    else:
        view = view_answering(MappingView, wrap, "a", "a: {b: 1}\n")
    doc = oneyaml.parse("s: []\n")
    with pytest.raises(TypeError):
        edit(doc, view)
    assert str(doc) == "s: []\n"


@pytest.mark.parametrize(
    "key",
    [b"x" * 2000, 10**1100, "\n" * 1020, Tagged("!" + "t" * 2000, "v")],
    ids=["bytes", "int", "escaped str", "long tag"],
)
def test_a_key_written_longer_than_an_implicit_key_may_be_reads_back(api, key):
    doc = oneyaml.parse("a: 0\n")
    doc["a"] = {key: 1}
    assert oneyaml.loads(str(doc)) == {"a": {key: 1}}


def test_a_part_shared_by_a_value_and_a_key_takes_the_shape_of_each(api):
    part = (("a",),)
    tagged = Tagged("!t", part)
    for value in ([part, {part: 1}, part], [{tagged: 1}, tagged, {(tagged,): 2}]):
        doc = oneyaml.parse("a: 0\n")
        doc["a"] = value
        assert oneyaml.loads(str(doc)) == oneyaml.loads(oneyaml.dumps({"a": value}))


def test_a_key_too_deep_to_hash_safely_never_crashes(api):
    key: object = 1
    for _ in range(10_001):
        key = (key,)

    class Pairs(dict):
        def items(self):
            return [(key, 1)]

    doc = oneyaml.parse("a: 0\n", limits=Limits(depth=1_000_000))
    try:
        doc["a"] = Pairs()
    except YAMLError as exc:
        assert api.name == "pure" and exc.category == "limit"
    else:
        assert api.name == "native"

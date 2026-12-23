"""A subclass of ``Document`` may give anything from ``to_python``. Whatever it gives ends in the
edit or output, or in a clean error: never in a crash, a loop or a ``RecursionError``."""

import pytest

import oneyaml


def giving(result):
    """A document whose ``to_python`` returns ``result(document)``."""

    class Own(oneyaml.Document):
        __slots__ = ()

        def to_python(self):
            return result(self)

    doc = oneyaml.parse("a: 1\n")
    doc.__class__ = Own
    return doc


def another(_):
    return giving(another)


EDITS = {
    "set": lambda d, v: d.__setitem__("x", v),
    "nested": lambda d, v: d.__setitem__("x", [{"k": v}]),
    "append": lambda d, v: d["s"].append(v),
    "patch": lambda d, v: d.patch([{"op": "add", "path": "/x", "value": v}]),
    "merge": lambda d, v: d.merge_patch({"x": v}),
    "merge_whole": lambda d, v: d.merge_patch(v),
}
# A document that is written by itself is its text; inside another value it is read.
WRITES = {
    "dumps_nested": lambda v: oneyaml.dumps([v], sort_keys=True),
}
VIEWS = {
    "itself": lambda d: d,
    "a new one each time": another,
    "a view of a part": lambda d: d["a"],
}


def result_for(name):
    if name == "a view of a part":
        return lambda _: oneyaml.parse("a: [1]\n")["a"]
    return VIEWS[name]


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("edit", EDITS)
def test_a_view_as_the_result_is_refused_by_edits(api, edit, view):
    doc = oneyaml.parse("s: []\n")
    with pytest.raises(TypeError, match="gave a view"):
        EDITS[edit](doc, giving(result_for(view)))
    assert str(doc) == "s: []\n"


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("write", WRITES)
def test_a_view_as_the_result_is_refused_by_dumps(api, write, view):
    with pytest.raises(TypeError, match="gave a view"):
        WRITES[write](giving(result_for(view)))


@pytest.mark.parametrize("view", VIEWS)
def test_dumps_of_a_document_is_its_text_and_asks_nothing(api, view):
    assert oneyaml.dumps(giving(result_for(view))) == "a: 1\n"


@pytest.mark.parametrize(
    "result", [lambda d: d, another, lambda d: [d]], ids=["itself", "new", "list"]
)
def test_comparing_and_printing_do_not_ask_the_callers_method(api, result):
    doc = giving(result)
    assert repr(doc) == "<Document {'a': 1}>"
    assert doc == {"a": 1}
    assert doc == giving(result)

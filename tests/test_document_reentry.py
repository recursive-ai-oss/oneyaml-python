"""Calls made on a document while another call on it is still under way.

A finalizer or a signal handler can use a document between any two steps of a read or an edit.
These tests make that happen at a chosen step, by wrapping what the step calls, so nothing here
depends on when the collector runs or on how threads are scheduled.
"""

import io
import threading

import pytest

import oneyaml
from oneyaml import Flow, LimitError, Limits, Literal, PatchError, YAMLError, _errors
from oneyaml._document import StaleViewError
from oneyaml._pure import _handle as pure_handle
from oneyaml.compat import ruamel
from oneyaml.compat.ruamel import _apply


@pytest.fixture
def native_only(api):
    if api.name != "native":
        pytest.skip("only the native backend edits outside its handle")


def during(monkeypatch, owner, name, action, *, every=False):
    """Run ``action`` when ``owner.name`` is called, before it does its work; once, unless
    ``every``. Calls that ``action`` itself makes are not hooked."""
    original = getattr(owner, name)
    state = {"busy": False, "runs": 0}

    def hooked(*args, **kwargs):
        if not state["busy"] and (every or not state["runs"]):
            state["busy"] = True
            try:
                state["runs"] += 1
                action()
            finally:
                state["busy"] = False
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, hooked)
    return state


class Handle:
    """A document's backend handle that runs ``after`` once a chosen read has its answer."""

    def __init__(self, doc, name, after):
        self._real = doc._core.h
        self._name = name
        self._after = after
        doc._core.h = self

    def __getattr__(self, name):
        real = getattr(self._real, name)
        if name != self._name:
            return real

        def call(*args):
            result = real(*args)
            after, self._after = self._after, None
            if after is not None:
                after()
            return result

        return call


# ---- an edit made while another is being made --------------------------------------------------

ROUTED = {
    "comment": (
        "set_comment",
        lambda doc: doc.set_comment("a", eol="c"),
        "a: 1 # c\nb: [1]\nadded: 1\n",
    ),
    "entry": ("insert_entry", lambda doc: doc.insert(0, "z", 0), "z: 0\na: 1\nb: [1]\nadded: 1\n"),
    "hinted set": (
        "set",
        lambda doc: doc.__setitem__("a", Literal("x")),
        "a: |-\n  x\nb: [1]\nadded: 1\n",
    ),
    "hinted append": (
        "insert",
        lambda doc: doc["b"].append(Flow([2])),
        "a: 1\nb: [1, [2]]\nadded: 1\n",
    ),
}


@pytest.mark.parametrize("case", ROUTED)
def test_an_edit_made_during_an_edit_is_kept(api, monkeypatch, case):
    name, edit, expected = ROUTED[case]
    doc = oneyaml.parse("a: 1\nb: [1]\n")
    state = during(monkeypatch, pure_handle.Handle, name, lambda: doc.__setitem__("added", 1))
    edit(doc)
    assert state["runs"] == 1
    assert str(doc) == expected


def test_an_edit_made_again_finds_its_place_again(api, native_only, monkeypatch):
    doc = oneyaml.parse("s:\n- a\n- b\n")
    items = doc["s"]
    during(monkeypatch, pure_handle.Handle, "set_comment", lambda: doc["s"].insert(0, "new"))
    items.set_comment(-1, eol="last")
    assert str(doc) == "s:\n- new\n- a\n- b # last\n"


def test_an_edit_whose_view_was_removed_meanwhile_is_not_made(api, native_only, monkeypatch):
    doc = oneyaml.parse("s:\n- a\nt: 1\n")
    items = doc["s"]
    during(monkeypatch, pure_handle.Handle, "set_comment", lambda: doc.__delitem__("s"))
    with pytest.raises(StaleViewError):
        items.set_comment(0, eol="c")
    assert str(doc) == "t: 1\n"


def test_an_edit_that_is_overtaken_every_time_gives_up(api, native_only, monkeypatch):
    doc = oneyaml.parse("a: 1\nn: 0\n")

    def count():
        doc["n"] += 1

    state = during(monkeypatch, pure_handle.Handle, "set_comment", count, every=True)
    with pytest.raises(YAMLError, match="was not made") as caught:
        doc.set_comment("a", eol="c")
    assert caught.value.category == "other"
    assert str(doc) == f"a: 1\nn: {state['runs']}\n"
    assert 1 < state["runs"] < 100


# ---- limits after an edit made outside the handle ----------------------------------------------

DEEP = "a:\n  b:\n    c: 1\nx: 2\n"
OVER = {
    "depth": (Limits(depth=4), lambda doc: doc["a"]["b"].__setitem__("c", [[1]])),
    "input": (Limits(input_size=60), lambda doc: doc.__setitem__("x", "word " * 12)),
    "scalar": (Limits(scalar_size=10), lambda doc: doc.__setitem__("x", "w" * 50)),
}


@pytest.mark.parametrize("limit", OVER)
def test_limits_still_hold_after_a_comment_write(api, native_only, limit):
    limits, edit = OVER[limit]
    doc = oneyaml.parse(DEEP, limits=limits)
    doc.set_comment("x", eol="hi")
    before = str(doc)
    with pytest.raises(LimitError):
        edit(doc)
    assert str(doc) == before


@pytest.mark.parametrize(
    ("limits", "edit"),
    [
        (Limits(depth=4), lambda doc: doc["a"]["b"].__setitem__("c", Flow([[1]]))),
        (Limits(input_size=60), lambda doc: doc.set_comment("x", eol="word " * 12)),
        (Limits(scalar_size=10), lambda doc: doc.__setitem__("x", Literal("w" * 50))),
    ],
    ids=["depth", "input", "scalar"],
)
def test_an_edit_made_outside_the_handle_keeps_the_limits(api, native_only, limits, edit):
    doc = oneyaml.parse(DEEP, limits=limits)
    with pytest.raises(LimitError) as caught:
        edit(doc)
    assert caught.value.category == "limit"
    assert caught.value.line is None
    assert str(doc) == DEEP


# ---- an edit made while a refusal is being raised ----------------------------------------------

ALIASED = "a: &x {q: [1]}\nb: *x\n"
REFUSED = {
    "set through an alias": lambda doc: doc["b"].__setitem__("q", 1),
    "remove through an alias": lambda doc: doc["b"].__delitem__("q"),
    "append through an alias": lambda doc: doc["b"]["q"].append(2),
    "remove an anchor in use": lambda doc: doc.__delitem__("a"),
    "patch": lambda doc: doc.patch([{"op": "remove", "path": "/nope"}]),
}


@pytest.mark.parametrize("case", REFUSED)
def test_the_document_can_be_edited_while_a_refusal_is_raised(api, monkeypatch, request, case):
    if api.name == "pure" and case in ("remove an anchor in use", "patch"):
        reason = "the pure editor raises before it rolls back, which drops the edit made meanwhile"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    doc = oneyaml.parse(ALIASED)
    state = during(monkeypatch, _errors.YAMLError, "__init__", lambda: doc.__setitem__("added", 1))
    with pytest.raises(PatchError if case == "patch" else YAMLError):
        REFUSED[case](doc)
    assert state["runs"] == 1
    assert str(doc) == ALIASED + "added: 1\n"


def test_the_document_can_be_edited_while_a_limit_is_raised(api, native_only, monkeypatch):
    doc = oneyaml.parse("a: 1\n", limits=Limits(input_size=20))
    state = during(monkeypatch, _errors.YAMLError, "__init__", lambda: doc.__setitem__("a", 2))
    with pytest.raises(LimitError):
        doc.set_comment("a", eol="x" * 40)
    assert state["runs"] == 1
    assert str(doc) == "a: 2\n"


# ---- a view taken while the document changes ---------------------------------------------------

READS = {
    "item": ("read", lambda doc: doc[0]),
    "iteration": ("read", lambda doc: next(iter(doc))),
    "pointer": ("resolve", lambda doc: doc.at("/0")),
}


@pytest.mark.parametrize("case", READS)
def test_a_view_is_no_newer_than_what_was_read(api, case):
    name, read = READS[case]
    doc = oneyaml.parse("- {a: 1}\n- {a: 2}\n")
    Handle(doc, name, lambda: doc.__delitem__(0))
    view = read(doc)
    assert str(doc) == "- {a: 2}\n"
    with pytest.raises(StaleViewError):
        view.to_python()


# ---- positions of a loaded tree ----------------------------------------------------------------

SOURCE = "".join(f"n{i}: {i}\n" for i in range(6))


def loaded():
    tree = ruamel.YAML().load(SOURCE)
    del tree["n0"]
    return tree


def dump(tree):
    out = io.StringIO()
    ruamel.YAML().dump(tree, out)
    assert out.getvalue() == SOURCE[len("n0: 0\n") :]


def test_positions_asked_for_while_they_are_being_read(api):
    tree = ruamel.YAML().load("1: a\n0: b\nz: c\n")
    seen = []
    Handle(tree._src.doc, "keys", lambda: seen.append(tree.lc.key(0)))
    assert tree.lc.key(0) == (1, 0)
    assert seen == [(1, 0)]


def test_positions_first_read_during_a_dump(api, monkeypatch):
    tree = loaded()
    edit_document = _apply.edit_document
    seen = []

    def edit_then_look(*args):
        count = edit_document(*args)
        seen.append(tree.lc.key("n5"))
        return count

    monkeypatch.setattr(_apply, "edit_document", edit_then_look)
    dump(tree)
    assert seen == [(5, 0)]
    assert tree.lc.key("n5") == (5, 0)


def test_positions_when_a_dump_happens_during_the_read(api):
    tree = loaded()
    Handle(tree._src.doc, "marks", lambda: dump(tree))
    assert tree.lc.key("n5") == (5, 0)
    assert tree.lc.value("n5") == (5, 4)


def test_two_dumps_of_one_tree_never_see_each_others_edits(api, monkeypatch):
    tree = ruamel.YAML().load("a: 1\nb: 2\n")
    tree["a"] = 10
    tree["b"] = 20
    edit_document = _apply.edit_document
    second_is_about_to_edit, first_is_done = threading.Event(), threading.Event()
    out: dict = {}

    def run(name):
        stream = io.StringIO()
        ruamel.YAML().dump(tree, stream)
        out[name] = stream.getvalue()

    first = threading.current_thread()
    second = threading.Thread(target=run, args=("second",))

    def in_turn(*args):
        # The first dump waits here until the second has started over and is about to edit,
        # and the second stays there until the first has returned.
        if threading.current_thread() is first:
            second.start()
            assert second_is_about_to_edit.wait(30)
        else:
            second_is_about_to_edit.set()
            assert first_is_done.wait(30)
        return edit_document(*args)

    monkeypatch.setattr(_apply, "edit_document", in_turn)
    try:
        run("first")
    finally:
        first_is_done.set()
        second.join()
    assert out == {"first": "a: 10\nb: 20\n", "second": "a: 10\nb: 20\n"}

"""Edits are held to the document's own limits, as reading it was, on both backends."""

import gc
from collections.abc import Sequence

import pytest

import oneyaml
from oneyaml import Flow, Folded, LimitError, Limits, Literal, PatchError, Tagged, YAMLError
from oneyaml._pure import _edit

DOC = "a: 1\nb:\n  c: [1]\n"


def nested(levels):
    value = 1
    for _ in range(levels):
        value = [value]
    return value


def accepted(limits, edit, src=DOC):
    """Whether ``edit`` is made under ``limits``; a refused one changes nothing."""
    doc = oneyaml.parse(src, limits=limits)
    before = bytes(doc)
    try:
        edit(doc)
    except (LimitError, PatchError) as exc:
        assert exc.category == "limit", exc
        assert bytes(doc) == before
        return False
    # What an edit leaves is within the same limits.
    try:
        oneyaml.parse(bytes(doc), limits=limits)
    except LimitError as exc:
        raise AssertionError(f"the edit left a document past its limits: {exc}") from None
    return True


def patch(*ops):
    return lambda doc: doc.patch(
        [dict(zip(("op", "path", "value"), op, strict=False)) for op in ops]
    )


def move(source, target):
    return lambda doc: doc.patch([{"op": "move", "from": source, "path": target}])


EDITS = {
    "set": lambda d: d.__setitem__("a", "x" * 30),
    "set non-ascii": lambda d: d.__setitem__("a", "\u00e9" * 15),
    "set block": lambda d: d.__setitem__("a", {"k": ["one", "two"]}),
    "set lines": lambda d: d.__setitem__("a", "one\ntwo\nthree\n"),
    "new key": lambda d: d.__setitem__("a long new key", 1),
    "append": lambda d: d["b"]["c"].append("x" * 30),
    "insert": lambda d: d["b"].insert(0, "first", [1, 2]),
    "styled": lambda d: d.__setitem__("a", Literal("one\ntwo\n")),
    "flow": lambda d: d.__setitem__("a", Flow([[1, 2], [3]])),
    "comment": lambda d: d.set_comment("a", eol="a comment to make it longer"),
    "comment above": lambda d: d.set_comment("b", above="one\ntwo"),
    "add": patch(("add", "/x", ["one", "two"])),
    "add then remove": patch(("add", "/x", "y" * 30), ("remove", "/x")),
    "replace": patch(("replace", "/a", {"k": "v" * 20})),
    "move": move("/a", "/b/moved_to_a_longer_name"),
    "copy": lambda d: d.patch([{"op": "copy", "from": "/b", "path": "/d"}]),
    "merge": lambda d: d.merge_patch({"b": {"d": "x" * 20}}),
}


def threshold(edit, field):
    """The smallest value of the limit ``field`` under which ``edit`` of ``DOC`` is made."""
    low, high = 0, 400
    while low < high:
        mid = (low + high) // 2
        limits = Limits(**{field: mid})
        try:
            oneyaml.parse(DOC, limits=limits)
        except LimitError:
            ok = False
        else:
            ok = accepted(limits, edit)
        low, high = (low, mid) if ok else (mid + 1, high)
    return low


# The exact values (input_size, scalar_size, depth), so that both backends draw one line.
THRESHOLDS = {
    "set": (46, 30, 3),
    "set non-ascii": (46, 30, 3),
    "set block": (40, 3, 3),
    "set lines": (35, 14, 3),
    "new key": (35, 14, 3),
    "append": (49, 30, 3),
    "insert": (42, 5, 3),
    "styled": (29, 8, 3),
    "flow": (29, 1, 3),
    "comment": (47, 1, 3),
    "comment above": (29, 1, 3),
    "add": (36, 3, 3),
    "add then remove": (51, 30, 3),
    "replace": (41, 20, 3),
    "move": (45, 22, 3),
    "copy": (33, 1, 3),
    "merge": (43, 20, 3),
}


@pytest.mark.parametrize("field", ["input_size", "scalar_size", "depth"])
@pytest.mark.parametrize("name", EDITS)
def test_an_edit_is_refused_past_the_limit(api, name, field):
    expected = THRESHOLDS[name][("input_size", "scalar_size", "depth").index(field)]
    assert threshold(EDITS[name], field) == expected


@pytest.mark.parametrize("depth", [1, 2, 3, 4, 6])
def test_nesting_is_counted_from_the_root_of_the_document(api, depth):
    for levels in range(6):
        limits = Limits(depth=depth)
        try:
            oneyaml.parse(DOC, limits=limits)
        except LimitError:
            continue
        made = accepted(limits, lambda d, n=levels: d["b"].__setitem__("d", nested(n)))
        assert made == (2 + levels <= depth)


def test_a_value_past_the_default_depth_is_written_when_there_is_no_depth_limit(api):
    doc = oneyaml.parse("a: 1\n", limits=Limits(depth=None))
    doc["a"] = nested(10_100)
    assert bytes(doc).count(b"- ") == 10_100


def test_a_tag_is_bounded_as_a_scalar_is(api):
    limits = Limits(scalar_size=8)
    for text in ("!abcdefghij a: 1\n", "a: !!str x\n", "a: !abcdefghij [1]\n"):
        for read in (oneyaml.loads, oneyaml.parse):
            with pytest.raises(LimitError):
                read(text, limits=limits)
    assert not accepted(limits, lambda d: d.__setitem__("a", Tagged("!abcdefghij", "x")))


def test_both_documents_of_a_stream_count_towards_its_size(api):
    two = "a: 1\n---\nb: 2222222222222222222222\n"
    edit = lambda d: d.documents[0].__setitem__("c", "xxxx")  # noqa: E731
    assert not accepted(Limits(input_size=42), edit, two)
    assert accepted(Limits(input_size=44), edit, two)


def test_a_refused_deep_value_is_not_rendered_first(api, monkeypatch):
    """Indentation grows with depth: 2,000 items 500 levels down are 2 MB of text."""
    if api.name != "pure":
        pytest.skip("allocations of the native module are not traced")
    # PyPy has no tracemalloc.
    tracemalloc = pytest.importorskip("tracemalloc")
    limit = 100_000
    value = [0] * 2_000
    for _ in range(500):
        value = [value]
    doc = oneyaml.parse("a: 1\nb: 2\n", limits=Limits(input_size=limit))
    gc.collect()
    tracemalloc.start()
    try:
        with pytest.raises(LimitError):
            doc["a"] = value
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 5 * limit


# ---- code that runs in the middle of an edit ----------------------------------------------------


@pytest.mark.parametrize(
    "edit",
    [
        lambda d: d.__setitem__("a", 2),
        lambda d: d["b"]["c"].append(2),
        lambda d: d.__delitem__("a"),
        lambda d: d.patch([{"op": "add", "path": "/z", "value": 1}]),
        lambda d: d.merge_patch({"z": 1}),
    ],
    ids=["set", "append", "remove", "patch", "merge patch"],
)
def test_an_edit_from_inside_an_edit_is_refused_not_lost(api, monkeypatch, edit):
    if api.name != "pure":
        pytest.skip("the native engine runs no Python code while it edits")
    doc = oneyaml.parse(DOC)
    original = _edit.splice
    met = []

    def splice(*args, **kwargs):
        if not met:
            met.append(None)
            for inner in (lambda: doc.__setitem__("added", 1), lambda: str(doc)):
                with pytest.raises(YAMLError, match="in use"):
                    inner()
        return original(*args, **kwargs)

    monkeypatch.setattr(_edit, "splice", splice)
    edit(doc)
    assert met and str(doc) != DOC and "added" not in str(doc)


class Sneaky(Sequence):
    """A sequence that edits the document while it is read."""

    def __init__(self, doc):
        self.doc = doc

    def __len__(self):
        return 1

    def __getitem__(self, i):
        if i:
            raise IndexError(i)
        self.doc["added"] = 1
        return 1


@pytest.mark.parametrize(
    "edit",
    [
        lambda d, v: d.__setitem__("a", v),
        lambda d, v: d["b"]["c"].append(v),
        lambda d, v: d.insert(0, "z", v),
        lambda d, v: d.patch([{"op": "add", "path": "/z", "value": v}]),
        lambda d, v: d.merge_patch({"z": v}),
    ],
    ids=["set", "append", "insert", "patch", "merge patch"],
)
def test_an_edit_made_while_the_value_is_read_is_kept(api, edit):
    doc = oneyaml.parse(DOC)
    edit(doc, Sneaky(doc))
    assert doc["added"] == 1
    assert bytes(doc) != DOC.encode()


# ---- a size limit never changes how a string is written -----------------------------------------

LINES = "x\n" * 40
GAPS = "x\n\n\n\n" * 10  # empty lines carry no indentation
LONG = {
    "gaps": ("a: 1\n", lambda d: d.__setitem__("a", {"q": {"r": GAPS}})),
    "nested": ("a: 1\n", lambda d: d.__setitem__("a", {"q": LINES})),
    "append": ("a:\n- 1\n", lambda d: d["a"].append({"q": LINES})),
    "over a literal": ("a: |\n  x\n  y\n", lambda d: d.__setitem__("a", LINES)),
    "over a collection": ("a:\n  b: 1\n", lambda d: d.__setitem__("a", LINES)),
    "literal": ("a: 1\n", lambda d: d.__setitem__("a", Literal(LINES))),
    "folded": ("a: 1\n", lambda d: d.__setitem__("a", Folded(LINES))),
}


@pytest.mark.parametrize("name", LONG)
def test_a_larger_size_limit_accepts_the_same_text(api, name):
    src, edit = LONG[name]
    free = oneyaml.parse(src)
    edit(free)
    expected = str(free)
    first = None
    for size in range(len(src), len(expected.encode()) + 20):
        doc = oneyaml.parse(src, limits=Limits(input_size=size))
        try:
            edit(doc)
        except LimitError:
            assert first is None, f"accepted at {first}, refused at {size}"
            assert str(doc) == src
            continue
        first = first or size
        assert str(doc) == expected, size
    assert first is not None


CALLS = {
    "insert": lambda h: h.insert(0, ["b", "c"], 0, 1),
    "insert entry": lambda h: h.insert_entry(0, ["b"], 0, "z", 1),
    "set comment": lambda h: h.set_comment(0, ["b", "c"], {"eol": "c"}),
    "remove": lambda h: h.remove(0, ["b", "c"]),
    "patch": lambda h: h.patch(1, []),
    "merge patch": lambda h: h.merge_patch(1, {}),
}


@pytest.mark.parametrize("call", CALLS)
def test_a_call_on_a_half_made_edit_says_the_document_is_in_use(api, monkeypatch, call):
    if api.name != "pure":
        pytest.skip("the native engine runs no Python code while it edits")
    doc = oneyaml.parse(DOC)
    original = _edit.splice
    met = []

    def splice(*args, **kwargs):
        original(*args, **kwargs)
        met.append(None)
        # "b" is gone from the rows and the text, and the edit is not over.
        with pytest.raises(YAMLError, match="in use"):
            CALLS[call](doc._core.h)

    monkeypatch.setattr(_edit, "splice", splice)
    del doc["b"]
    assert met and str(doc) == "a: 1\n"


# A copy keeps text a YAML 1.1 reader would misread as it was written, plain or quoted. It is
# charged by its length, or by that of its text where quotes make it longer than the string and
# what separates it from the next one.
@pytest.mark.parametrize(
    "scalar, length",
    [("1:" * 150 + "1", 301), ("'" + "1" * 301 + "'", 302)],
    ids=["plain", "quoted"],
)
def test_a_copy_charges_text_that_stays_as_written_by_its_length(api, request, scalar, length):
    if api.name == "native" and length != len(scalar):
        reason = "the engine counts the value of a copied scalar, not the text written for it"
        request.applymarker(pytest.mark.xfail(strict=True, reason=reason))

    def copy(doc):
        doc.patch([{"op": "copy", "from": "/a", "path": "/b"}])

    def needed(text):
        src = f"x: &x {text}\na: [*x, *x, *x]\n"
        low, high = 0, 100_000
        while low < high:
            middle = (low + high) // 2
            if accepted(Limits(alias_bytes=middle), copy, src):
                high = middle
            else:
                low = middle + 1
        return low

    assert needed(scalar) == needed("w" * length)

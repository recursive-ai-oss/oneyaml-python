"""Reading every entry of a long collection of a lossless document does work in proportion to its
length, and reads after an edit, or after an edit that was refused, see the text as it is.

Work is counted in rows looked at, never timed."""

import importlib

import pytest

import oneyaml
from oneyaml import Limits, PatchError, Tagged, YAMLError, _api
from oneyaml._types import WideFloat

N = 600


class Counted(list):
    """A column of the row table that counts the rows looked at in it."""

    seen = 0

    def __getitem__(self, i):
        Counted.seen += 1
        return super().__getitem__(i)

    def __contains__(self, x):
        Counted.seen += len(self)
        return super().__contains__(x)


def counted(text, monkeypatch):
    monkeypatch.setattr(_api, "_impl", importlib.import_module("oneyaml._pure"))
    doc = oneyaml.parse(text)
    rows = doc._core.h._p.docs[0]
    rows.sz, rows.kind = Counted(rows.sz), Counted(rows.kind)
    Counted.seen = 0
    return doc


SEQ = "".join(f"- [{i}]\n" for i in range(N))
STR_KEYS = "".join(f"k{i}: [{i}]\n" for i in range(N))
INT_KEYS = "".join(f"{i}: [{i}]\n" for i in range(N))

TAGGED_KEYS = "".join(f"!t k{i}: [{i}]\n" for i in range(N))
WIDE_KEYS = "".join(f"{i + 1}e400: [{i}]\n" for i in range(N))

READS = {
    "by index": (SEQ, lambda d: [d[i].to_python() for i in range(N)]),
    "from the end": (SEQ, lambda d: [d[i].to_python() for i in range(-N, 0)]),
    "by iteration": (SEQ, lambda d: [v.to_python() for v in d]),
    "by length": (SEQ, lambda d: [[len(d)] for _ in range(N)]),
    "views as a new value": (SEQ, lambda d: oneyaml.parse("q: 0\n").__setitem__("q", list(d))),
    "by text key": (STR_KEYS, lambda d: [d[f"k{i}"].to_python() for i in range(N)]),
    "by number key": (INT_KEYS, lambda d: [d[i].to_python() for i in range(N)]),
    "by tagged key": (TAGGED_KEYS, lambda d: [d[Tagged("!t", f"k{i}")] for i in range(N)]),
    "by a float past a double": (
        WIDE_KEYS,
        lambda d: [d[WideFloat(float("inf"), f"{i + 1}e400")] for i in range(N)],
    ),
    "absent keys": (STR_KEYS, lambda d: [f"no{i}" in d for i in range(N)]),
}


@pytest.mark.parametrize("name", READS)
def test_reading_all_of_a_collection_walks_its_rows_a_few_times(name, monkeypatch):
    text, read = READS[name]
    doc = counted(text, monkeypatch)
    read(doc)
    # Four rows an entry at most, each looked at a handful of times; a walk from the start for
    # every read would be hundreds of times this.
    assert Counted.seen < 40 * N


def check_sequence(doc, want):
    view = doc["s"]
    assert len(view) == len(want)
    assert [view[i] for i in range(len(want))] == want
    assert [view[i] for i in range(-len(want), 0)] == want
    assert list(view) == want
    with pytest.raises(IndexError):
        view[len(want)]


def check_mapping(doc, want):
    view = doc["m"]
    assert len(view) == len(want)
    assert list(view) == list(want)
    for k, v in want.items():
        assert k in view
        assert view[k] == v
    for k in ("gone", 999, 2.5, None):
        assert (k in view) == (k in want)


TEXT = "a: 0\ns:\n- s0\n- s1\n- s2\n- s3\nm:\n  x: 1\n  7: 2\n  true: 3\n  y: 4\nz: 0\n"
S = ["s0", "s1", "s2", "s3"]
M = {"x": 1, 7: 2, True: 3, "y": 4}


def op(kind, path, **more):
    return {"op": kind, "path": path, **more}


def without(d, key):
    return {k: v for k, v in d.items() if k is not key and k != key}


EDITS = {
    "replace an item": (
        lambda d: d["s"].__setitem__(1, "a much longer item than it was"),
        ["s0", "a much longer item than it was", "s2", "s3"],
        M,
    ),
    "replace by a collection": (
        lambda d: d["s"].__setitem__(0, {"p": [1, 2]}),
        [{"p": [1, 2]}, *S[1:]],
        M,
    ),
    "insert an item": (lambda d: d["s"].insert(1, "new"), ["s0", "new", *S[1:]], M),
    "delete an item": (lambda d: d["s"].__delitem__(0), S[1:], M),
    "append an item": (lambda d: d["s"].append("new"), [*S, "new"], M),
    "a sibling before": (lambda d: d.__setitem__("a", [1, 2, 3]), S, M),
    "the parent": (lambda d: d.__setitem__("s", ["other"]), ["other"], M),
    "delete a key": (lambda d: d["m"].__delitem__("x"), S, without(M, "x")),
    "delete a number key": (lambda d: d["m"].__delitem__(7), S, without(M, 7)),
    "add a number key": (lambda d: d["m"].__setitem__(999, 5), S, {**M, 999: 5}),
    "add a key at a position": (
        lambda d: d["m"].insert(0, "gone", 5),
        S,
        {"gone": 5, **M},
    ),
    "patch": (
        lambda d: d.patch(
            [op("remove", "/s/0"), op("move", "/s/0", **{"from": "/s/2"}), op("remove", "/m/x")]
        ),
        ["s3", "s1", "s2"],
        without(M, "x"),
    ),
    "merge patch": (
        lambda d: d.merge_patch({"m": {"x": None, "gone": 1}}),
        S,
        {**without(M, "x"), "gone": 1},
    ),
    "a comment": (lambda d: d["s"].set_comment(1, above="why"), S, M),
}


@pytest.mark.parametrize("name", EDITS)
def test_reads_after_an_edit_see_it(api, name):
    edit, seq, mapping = EDITS[name]
    doc = oneyaml.parse(TEXT)
    check_sequence(doc, S)
    check_mapping(doc, M)
    edit(doc)
    check_sequence(doc, seq)
    check_mapping(doc, mapping)


REFUSED = {
    "a patch that fails late": (
        lambda d: d.patch([op("add", "/s/0", value=[1, 2, 3]), op("test", "/s/3", value=0)]),
        PatchError,
    ),
    "a value over the limits": (lambda d: d["s"].__setitem__(0, [[[[1]]]]), YAMLError),
}


@pytest.mark.parametrize("name", REFUSED)
def test_reads_after_a_refused_edit_see_the_old_text(api, name):
    edit, error = REFUSED[name]
    doc = oneyaml.parse(TEXT, limits=Limits(depth=4))
    check_sequence(doc, S)
    check_mapping(doc, M)
    with pytest.raises(error):
        edit(doc)
    assert str(doc) == TEXT
    check_sequence(doc, S)
    check_mapping(doc, M)


def test_number_keys_are_told_apart_as_before(api):
    doc = oneyaml.parse("1: int\n1.5: float\nfalse: bool\nnull: none\n.nan: nan\n")
    for key, value in ((1, "int"), (1.5, "float"), (False, "bool"), (None, "none")):
        assert doc[key] == value
    assert doc[float("nan")] == "nan"
    for absent in (1.0, True, 0, 2):
        assert absent not in doc


LONG = [f"s{i}" for i in range(N)]
LONG_EDITS = {
    "replace": (lambda d: d["s"].__setitem__(1, [1, 2]), ["s0", [1, 2], *LONG[2:]]),
    "insert": (lambda d: d["s"].insert(1, "new"), ["s0", "new", *LONG[1:]]),
    "delete": (lambda d: d["s"].__delitem__(0), LONG[1:]),
    "a sibling before": (lambda d: d.__setitem__("a", [1, 2, 3]), LONG),
    "patch": (lambda d: d.patch([op("remove", "/s/0")]), LONG[1:]),
}


@pytest.mark.parametrize("name", LONG_EDITS)
def test_reading_all_again_after_an_edit_walks_the_rows_a_few_times(name, monkeypatch):
    edit, want = LONG_EDITS[name]
    doc = counted("a: 0\ns:\n" + "".join(f"- {v}\n" for v in LONG), monkeypatch)
    assert list(doc["s"]) == LONG
    edit(doc)
    Counted.seen = 0
    assert [doc["s"][i] for i in range(len(want))] == want
    assert Counted.seen < 40 * N

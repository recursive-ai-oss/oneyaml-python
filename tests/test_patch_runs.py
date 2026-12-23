"""A patch with many removals from one collection, or many appends to one sequence, writes what
its operations write one by one, and does not go over the document once for each."""

import pytest

import oneyaml
from oneyaml import _api, _pure
from oneyaml._pure import _edit, _tree


def lines(n):
    return "".join(f"k{i}: v{i}\n" for i in range(n))


MAPPING = (
    "# head\nk0: a\nk1: 'b'\nk2: c # c2\nk3: d\n# about e\nk4: e\nk5: f\n\nk6: g\nk7: |\n  h\n"
    'k8: i\nk9: &x j\nk10: *x\nk11: "l\n  # m"\nk12: n\nk13:\nk14: o\n  # p\n'
    "k15: q\nk16: r\nk17: s\nk18: t\nk19: u\n"
)
SEQUENCE = "s:\n- a\n- 'b'\n- c # c\n- d\n# e\n- e\n- |\n  f\n- g\n- h\n- i\n- j\nt: z\n"
MIXED_KEYS = [1, 2, 3, 4, 5, 6, 8, 11, 12, 15, 16, 17, 18]


def removes(*paths):
    return [{"op": "remove", "path": p} for p in paths]


def adds(path, *values):
    return [{"op": "add", "path": path, "value": v} for v in values]


def copies(source, path, n):
    return [{"op": "copy", "from": source, "path": path}] * n


RUNS = {
    "keys": (MAPPING, removes(*[f"/k{i}" for i in MIXED_KEYS])),
    "keys, backwards": (MAPPING, removes(*[f"/k{i}" for i in reversed(MIXED_KEYS)])),
    "keys, crlf": (MAPPING.replace("\n", "\r\n"), removes(*[f"/k{i}" for i in MIXED_KEYS])),
    "keys with a test between": (
        lines(20),
        removes("/k1", "/k2", "/k3", "/k4", "/k5")
        + [{"op": "test", "path": "/k6", "value": "v6"}]
        + removes("/k6", "/k7", "/k8", "/k9"),
    ),
    "keys up to the last and the first": (lines(8), removes(*[f"/k{i}" for i in range(7, -1, -1)])),
    "items": (SEQUENCE, removes(*["/s/1"] * 7)),
    "items, apart": (SEQUENCE, removes("/s/8", "/s/6", "/s/3", "/s/3", "/s/1")),
    "flow appends": ("f: ['a']\ng: 1\n", adds("/f/-", "b", "yes", 2, [3], {"k": "v"}, "c")),
    "flow appends, empty": ('v: "x"\nf: []\n', copies("/v", "/f/-", 6)),
    "flow appends after comments": ("f: [a, # c\n  ]\n", adds("/f/-", "b", "c", "d", "e")),
    "block appends": ("- 'a'\n- b\n", adds("/-", "c", "no", 1, None, "d")),
    "block appends that end in a long one": (
        "s:\n- a\nt: 1\n",
        adds("/s/-", "b", "c", "d", "e\nf", [1], "g", "h", "i", "j"),
    ),
    "appends before a comment": ("s:\n- a\n  # c\nt: 1\n", adds("/s/-", "b", "c", "d", "e")),
    "a copy of the list it appends to": ("f: [a]\n", copies("/f", "/f/-", 5)),
    "a copy of an alias of the list": ("f: &f [a]\ng: *f\n", copies("/g", "/f/-", 5)),
}


@pytest.mark.parametrize("source, ops", RUNS.values(), ids=RUNS)
def test_a_patch_writes_what_its_operations_write_one_by_one(api, source, ops):
    together, apart = oneyaml.parse(source), oneyaml.parse(source)
    together.patch(ops)
    for op in ops:
        apart.patch([op])
    assert str(together) == str(apart)
    assert together.to_python() == oneyaml.parse(str(together)).to_python()


MERGE = {f"k{i}": None for i in [*MIXED_KEYS, 30, 31]}


def test_a_merge_patch_that_removes_many_keys_writes_what_single_removals_write(api):
    together, apart = oneyaml.parse(MAPPING), oneyaml.parse(MAPPING)
    together.merge_patch(MERGE)
    for name, value in MERGE.items():
        apart.merge_patch({name: value})
    assert str(together) == str(apart)


REFUSED = {
    "a key that is gone": (lines(9), removes("/k1", "/k2", "/k3", "/k4", "/k2"), 4),
    "an index past the end": (SEQUENCE, removes("/s/1", "/s/2", "/s/3", "/s/4", "/s/40"), 4),
    "a source that is not there": (
        "f: []\nv: 1\n",
        copies("/v", "/f/-", 5) + copies("/w", "/f/-", 1),
        5,
    ),
    "a faulty operation": (
        "f: []\n",
        [*adds("/f/-", 1, 2, 3, 4), {"op": "add", "path": "/f/-"}],
        4,
    ),
}


@pytest.mark.parametrize("source, ops, index", REFUSED.values(), ids=REFUSED)
def test_a_refused_run_names_the_operation_and_changes_nothing(api, source, ops, index):
    doc = oneyaml.parse(source)
    with pytest.raises(oneyaml.PatchError) as err:
        doc.patch(ops)
    assert err.value.index == index
    assert str(doc) == source


def test_a_run_of_appends_is_held_to_the_size_limit(api):
    source = "f: []\n"
    doc = oneyaml.parse(source, limits=oneyaml.Limits(input_size=40))
    with pytest.raises(oneyaml.PatchError) as err:
        doc.patch(adds("/f/-", *["abcdefgh"] * 8))
    assert err.value.category == "limit"
    assert err.value.index == 3
    assert str(doc) == source


def counting(counts, name, real):
    def counted(*args):
        counts[name] += 1
        return real(*args)

    return counted


def work(monkeypatch, source, patch, backend):
    """How often the patch changes the text, looks a key up and lists a whole collection."""
    monkeypatch.setattr(_api, "_impl", backend)
    doc = oneyaml.parse(source)
    counts = {"splice": 0, "find_member": 0, "items": 0, "starts": 0}
    for module, name in (
        (_edit, "splice"),
        (_tree, "find_member"),
        (_edit, "items"),
        (_tree, "starts"),
    ):
        monkeypatch.setattr(module, name, counting(counts, name, getattr(module, name)))
    patch(doc)
    monkeypatch.undo()
    return counts


SHARED = {
    "removals": (
        lines,
        lambda n: lambda doc: doc.patch(removes(*[f"/k{i}" for i in range(1, n - 1)])),
    ),
    "merge removals": (
        lines,
        lambda n: lambda doc: doc.merge_patch({f"k{i}": None for i in range(1, n - 1)}),
    ),
    "flow appends": (
        lambda n: "v: x\nf: []\n",
        lambda n: lambda doc: doc.patch(copies("/v", "/f/-", n)),
    ),
    "block appends": (lambda n: "- x\n", lambda n: lambda doc: doc.patch(adds("/-", *["y"] * n))),
}


@pytest.mark.parametrize("source, patch", SHARED.values(), ids=SHARED)
def test_the_work_on_the_document_does_not_grow_with_the_run(monkeypatch, source, patch):
    monkeypatch.setattr(_api, "_impl", _pure)
    small = work(monkeypatch, source(50), patch(50), _pure)
    large = work(monkeypatch, source(800), patch(800), _pure)
    assert small == large

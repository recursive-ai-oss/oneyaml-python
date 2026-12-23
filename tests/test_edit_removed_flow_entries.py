"""Removing from a flow collection takes the comments of the entry and no others; a merge patch
may take an anchor away together with the aliases of it."""

import pytest

import oneyaml


def remove(path):
    return lambda doc: doc.patch([{"op": "remove", "path": path}])


# source, path removed, the text left
REMOVALS = {
    "above, middle": ("[\n  a,\n  # b\n  b,\n  c\n]\n", "/1", "[\n  a,\n  c\n]\n"),
    "above, first": ("[\n  # a\n  a,\n  b\n]\n", "/0", "[\n  b\n]\n"),
    "above, mapping": ("{\n  a: 1,\n  # b\n  b: 2,\n  c: 3\n}\n", "/b", "{\n  a: 1,\n  c: 3\n}\n"),
    "trailing comma": ("[\n  a,\n  b, # b\n]\n", "/1", "[\n  a,\n]\n"),
    "the one before keeps its own": (
        "[\n  a, # a\n  b, # b\n  # end\n]\n",
        "/1",
        "[\n  a, # a\n  # end\n]\n",
    ),
    "the one before keeps its own, no comma": ("[\n  a, # a\n  b\n]\n", "/1", "[\n  a # a\n]\n"),
    "its own, no comma after": ("[\n  a,\n  b # b\n]\n", "/1", "[\n  a\n]\n"),
    "the one below keeps its own": (
        "[\n  a, # a\n  # b\n  b\n]\n",
        "/0",
        "[\n  # b\n  b\n]\n",
    ),
    "indented below, last": ("[\n  a,\n  b\n    # b\n]\n", "/1", "[\n  a\n]\n"),
    "shared line": ("[\n  a, b, # b\n  # c\n  c\n]\n", "/1", "[\n  a,\n  # c\n  c\n]\n"),
    "leading commas": (
        "[\n  a\n  # b\n  , b\n  , c\n]\n",
        "/1",
        "[\n  a\n  , c\n]\n",
    ),
    "only item": ("[\n # only\n 1\n # after\n]\n", "/0", "[\n # after\n]\n"),
    "only item, comma": ("[\n  1, # one\n  # after\n]\n", "/0", "[\n  # after\n]\n"),
    "only member": ("{\n  k: 1\n  # after\n}\n", "/k", "{\n  # after\n}\n"),
    "only item below a comment on the bracket": ("[ # all\n  1\n]\n", "/0", "[ # all\n]\n"),
    "only item of a nested one": (
        "&k k: !t [\n  1,\n  # after\n  ]\n",
        "/k/0",
        "&k k: !t [\n  # after\n  ]\n",
    ),
}


@pytest.mark.parametrize("case", REMOVALS)
def test_a_removed_flow_entry_takes_its_comments_only(api, case):
    source, path, expected = REMOVALS[case]
    doc = oneyaml.parse(source)
    remove(path)(doc)
    assert str(doc) == expected
    assert doc.to_python() == api.loads(expected)


# source, merge patch, the text left
MERGED = {
    "sequence replaced": ("n: &n 1\nk:\n- *n\n", {"n": None, "k": {"a": 1}}, "k:\n  a: 1\n"),
    "alias in a merged mapping": (
        "n: &n 1\nk: {x: *n}\n",
        {"n": None, "k": {"x": 2}},
        "k: {x: 2}\n",
    ),
    "alias removed in a merged mapping": (
        "n: &n 1\nk: {x: *n, y: 2}\n",
        {"n": None, "k": {"x": None}},
        "k: {y: 2}\n",
    ),
    "alias removed later": ("n: &n 1\nk: *n\nz: 1\n", {"n": None, "k": None}, "z: 1\n"),
    "several aliases, all go": (
        "n: &n 1\nk: *n\nj: [*n]\nz: 1\n",
        {"n": None, "k": None, "j": 2},
        "j: 2\nz: 1\n",
    ),
    "a chain of anchors": (
        "a: &a 1\nb: &b [*a]\nc: [*b]\nz: 1\n",
        {"a": None, "b": None, "c": None},
        "z: 1\n",
    ),
    "anchor inside a replaced value": (
        "a: {x: &n 1}\nk: *n\n",
        {"a": 5, "k": None},
        "a: 5\n",
    ),
}


@pytest.mark.parametrize("case", MERGED)
def test_a_merge_patch_may_take_an_anchor_with_its_aliases(api, case):
    source, patch, expected = MERGED[case]
    doc = oneyaml.parse(source)
    doc.merge_patch(patch)
    assert str(doc) == expected
    assert doc.to_python() == api.loads(expected)


@pytest.mark.parametrize(
    "patch",
    [
        {"n": None},
        {"n": None, "k": 2},
        {"z": 2, "n": None, "j": None},
        {"n": None, "k": {"a": 1}, "new": 1},
    ],
)
def test_a_merge_patch_that_leaves_an_alias_changes_nothing(api, patch):
    source = "n: &n 1\nk: [*n]\nj: *n\nz: 1\n"
    doc = oneyaml.parse(source)
    with pytest.raises(oneyaml.PatchError) as refused:
        doc.merge_patch(patch)
    assert refused.value.category == "refused-alias"
    assert str(doc) == source
    assert doc.to_python() == api.loads(source)

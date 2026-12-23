"""A tab may stand before a scalar at the root, but cannot indent a block collection: the tab goes
with the scalar that a collection replaces."""

from __future__ import annotations

import pytest

import oneyaml

# What precedes the scalar and what follows it, then what of each stays. A comment on the line of
# a replaced value goes with it.
PLACES = {
    "alone": ("\t", "\n", "", "\n"),
    "no final break": ("\t", "", "", ""),
    "spaces around the tab": (" \t ", "\n", "", "\n"),
    "after a marker line": ("---\n\t", "\n", "---\n", "\n"),
    "after a comment on the marker": ("--- # c\n\t", "\n", "--- # c\n", "\n"),
    "after a comment": ("# c\n\t", "\n# d\n", "# c\n", "\n# d\n"),
    "before a comment": ("\t", " # c\n", "", "\n"),
    "after a byte order mark": ("\ufeff\t", "\n", "\ufeff", "\n"),
    "in a second document": ("a: 1\n...\n\t", "\n", "a: 1\n...\n", "\n"),
}

# The edit, and the text it puts where the scalar was.
EDITS = {
    "replace with a list": ("replace", [1], "- 1"),
    "replace with a mapping": ("replace", {"k": 1}, "k: 1"),
    "add a list": ("add", [1], "- 1"),
    "merge a mapping": ("merge", {"m": {"a": 1}}, "m:\n  a: 1"),
}


def edit(doc, kind, value):
    last = len(doc.documents) - 1
    if kind == "merge":
        doc.documents[last].merge_patch(value)
    else:
        doc.documents[last].patch([{"op": kind, "path": "", "value": value}])


@pytest.mark.parametrize("change", EDITS)
@pytest.mark.parametrize("place", PLACES)
def test_a_collection_takes_the_tab_before_the_root_with_it(api, place, change):
    before, after, kept_before, kept_after = PLACES[place]
    kind, value, written = EDITS[change]
    doc = oneyaml.parse(before + "b" + after)
    edit(doc, kind, value)
    assert str(doc) == kept_before + written + kept_after
    list(oneyaml.loads_all(str(doc)))


@pytest.mark.parametrize("scalar", ['"b"', "|\n x", "b\n c"])
def test_a_longer_scalar_goes_with_its_tab_too(api, scalar):
    doc = oneyaml.parse(f"\t{scalar}\n")
    edit(doc, "replace", [1])
    assert str(doc) == "- 1\n"

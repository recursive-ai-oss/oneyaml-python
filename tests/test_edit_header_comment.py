"""The comment on the header line of a block scalar is not part of its value: it stays when the
value is replaced, however the new one is written.
"""

import pytest

import oneyaml
from oneyaml import Literal, YAMLError

# name, source, path, new value, the text both ways of setting it give
CASES = [
    ("block", "a: | # c\n  x\nb: 1\n", "a", "y\n", "a: | # c\n  y\nb: 1\n"),
    ("strip", "a: | # c\n  x\nb: 1\n", "a", "y", "a: |- # c\n  y\nb: 1\n"),
    ("indicator", "a: |2 # c\n  x\n", "a", "p\nq\n", "a: |2 # c\n  p\n  q\n"),
    ("folded", "a: >- # c\n  x\n", "a", "y\n", "a: > # c\n  y\n"),
    ("number", "a: | # c\n  x\nb: 1\n", "a", 5, "a: 5 # c\nb: 1\n"),
    ("null", "a: |+ # c\n  x\n\nb: 1\n", "a", None, "a: null # c\nb: 1\n"),
    ("empty mapping", "a: | # c\n  x\n", "a", {}, "a: {} # c\n"),
    ("sequence", "a: | # c\n  x\nb: 1\n", "a", [1], "a: # c\n  - 1\nb: 1\n"),
    ("item", "- | # c\n  x\n- 1\n", 0, 5, "- 5 # c\n- 1\n"),
    ("properties", "a: &n !t | # c\n  x\n", "a", "y\n", "a: &n !t | # c\n  y\n"),
    ("end of input", "a: | # c\n  x", "a", 5, "a: 5 # c"),
]


def _pointer(path):
    return f"/{path}"


@pytest.mark.parametrize(
    ("src", "path", "new", "text"), [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_replacing_a_block_scalar_keeps_its_header_comment(api, src, path, new, text):
    viewed, patched = oneyaml.parse(src), oneyaml.parse(src)
    viewed[path] = new
    patched.patch([{"op": "replace", "path": _pointer(path), "value": new}])
    assert str(viewed) == text
    assert str(patched) == text
    assert oneyaml.loads(text) == viewed.to_python()


def test_a_hint_keeps_the_header_comment_too(api):
    doc = oneyaml.parse("a: | # c\n  x\n")
    doc["a"] = Literal("y\n")
    assert str(doc) == "a: | # c\n  y\n"


# The native engine refuses the first two; the last it writes in another style.
ELSEWHERE = [
    ("- | # c\n  x\n- 1\n", "/0", [1], "- # c\n  - 1\n- 1\n"),
    ("--- | # c\n  x\n", "", [1], "--- # c\n- 1\n"),
    ("| # c\n  x\n", "", [1], "# c\n- 1\n"),
    ("a:\n  | # c\n    x\nb: 1\n", "/a", [1], "a:\n  # c\n  - 1\nb: 1\n"),
]


@pytest.mark.parametrize(("src", "path", "new", "text"), ELSEWHERE, ids=range(len(ELSEWHERE)))
def test_a_collection_in_its_place_keeps_the_header_comment(api, src, path, new, text):
    doc = oneyaml.parse(src)
    try:
        doc.patch([{"op": "replace", "path": path, "value": new}])
    except YAMLError:
        assert api.name == "native" and str(doc) == src
        return
    assert "# c" in str(doc)
    if api.name == "pure":
        assert str(doc) == text
    assert oneyaml.loads(str(doc)) == doc.to_python()

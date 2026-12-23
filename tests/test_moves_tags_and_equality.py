"""Moved block scalars, the comments an entry keeps, tags written back, and equality of the
value types and their subclasses."""

import copy
import io
import pickle

import pytest

import oneyaml
from oneyaml import FrozenMapping, Tagged
from oneyaml.compat.ruamel import YAML


def native_differs(api, request, why):
    if api.name == "native":
        request.applymarker(pytest.mark.xfail(strict=True, reason=why))


def patched(text, op, source, target):
    doc = oneyaml.parse(text)
    doc.patch([{"op": op, "from": source, "path": target}])
    return str(doc)


# ---- moving a block scalar -----------------------------------------------------------------------


def comment_of(where):
    return where.eol or where.above or where.below


@pytest.mark.parametrize(
    "text, expected",
    [
        ("a: |+\n  v\n\nz: 1\n", "z: 1\nw: |+\n  v\n\n"),
        ("a: |2\n   a\n   \n", "w: |2\n   a\n   \n"),
        ("a: !t |\n  v\nz: 1\n", "z: 1\nw: !t |\n  v\n"),
    ],
)
def test_a_moved_block_scalar_keeps_its_bytes(api, text, expected):
    assert patched(text, "move", "/a", "/w") == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("a: |-\n  v\nz: 1\n", "z: 1\nw: |-\n  v\n"),
        ("a: >\n  v w\n  x\nz: 1\n", "z: 1\nw: >\n  v w\n  x\n"),
        ("a: | # why\n  v\nz: 1\n", "z: 1\nw: | # why\n  v\n"),
        ("a: |2\n  v\nz: 1\n", "z: 1\nw: |2\n  v\n"),
    ],
)
def test_a_moved_block_scalar_keeps_its_header(api, request, text, expected):
    native_differs(api, request, "the native engine writes a moved block scalar anew")
    assert patched(text, "move", "/a", "/w") == expected


def test_a_moved_block_scalar_that_would_take_in_a_line_is_quoted(api, request):
    native_differs(api, request, "the native engine drops the keep indicator instead of quoting")
    out = patched("- |+\n  v\n- y\n\n", "move", "/0", "/1")
    assert out == '- y\n- "v\\n"\n\n'
    assert oneyaml.loads(out) == ["y", "v\n"]


def test_a_moved_item_goes_after_the_comment_of_the_item_before(api, request):
    native_differs(api, request, "the native engine puts the item between an entry and its comment")
    out = patched("- |\n  v\n- y\n  # c\n", "move", "/0", "/1")
    assert out == "- y\n  # c\n- |\n  v\n"


# ---- an indented comment after an entry ----------------------------------------------------------


@pytest.mark.parametrize(
    "text, above, below",
    [
        ("a: 1\n  # c\nb: 2\n", "/a", "/b"),
        ("- 1\n  # c\n- 2\n", "/0", "/1"),
        ("k:\n  a: 1\n    # c\n  b: 2\n", "/k/a", "/k/b"),
        ("- k: 1\n    # c\n  j: 2\n", "/0/k", "/0/j"),
        ("a:\n- 1\n  # c\nb: 2\n", "/a/0", "/b"),
        ("- a\n  # c\n- b\n", "/0", "/1"),
        ("a: |\n  v\n # c\nb: 2\n", "/a", "/b"),
    ],
)
def test_an_indented_comment_belongs_to_the_entry_before_it(api, request, text, above, below):
    native_differs(api, request, "the native engine reads the comment with the entry below")
    doc = oneyaml.parse(text)
    assert comment_of(doc.locate(above)) == "# c"
    assert comment_of(doc.locate(below)) is None


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\n\n  # c\nb: 2\n",  # a blank line: the comment does not follow the entry
        "a:\n    # c\n  b: 2\n",  # no entry before it in that mapping
        "a: 1\n# c\nb: 2\n",
        "a: 1\n  # c\n# d\nb: 2\n",
    ],
)
def test_other_comments_above_an_entry_stay_with_it(api, request, text):
    if text.startswith("a: 1\n  # c\n"):
        native_differs(api, request, "the native engine reads the comment with the entry below")
    doc = oneyaml.parse(text)
    path = "/a/b" if text.startswith("a:\n") else "/b"
    expected = {"a: 1\n  # c\n# d\nb: 2\n": "# d"}.get(text, "# c")
    assert comment_of(doc.locate(path)) == expected


def test_writing_the_comment_above_an_entry_leaves_the_one_of_the_entry_before(api, request):
    y = YAML()
    data = y.load("a: 1\n  # c\nb: 2\n")
    data.yaml_set_comment_before_after_key("b", before="new")
    out = io.StringIO()
    y.dump(data, out)
    assert out.getvalue() == "a: 1\n  # c\n# new\nb: 2\n"


# ---- tags ----------------------------------------------------------------------------------------

TAGS = [
    "!a%21",
    "!a%20b",
    "!a%7B",
    "!!str%21",
    "!%21",
    "!<!a%21>",
    "!<tag:example.com,2000:a%20b>",
    "!a%b2",
]


# A tag of the yaml.org family says what kind of node it is on, so it goes on a scalar only.
@pytest.mark.parametrize(
    "tag, node",
    [(t, n) for t in TAGS for n in ("x", "[x]", "{a: 1}") if n == "x" or t[:2] != "!!"],
)
def test_a_moved_value_keeps_its_escaped_tag(api, tag, node):
    text = f"k: {tag} {node}\nz: 1\n"
    before = oneyaml.loads(text)["k"]
    assert oneyaml.loads(patched(text, "move", "/k", "/n"))["n"] == before
    y = YAML()
    data = y.load(text)
    data["n"] = data.pop("k")
    out = io.StringIO()
    y.dump(data, out)
    assert oneyaml.loads(out.getvalue()) == {"z": 1, "n": before}


@pytest.mark.parametrize(
    "text",
    [
        "k: !a%21 x\nz: 1\n",
        "%TAG !e! tag:example.com,2000:\n---\nk: !e!x%21 [v]\nz: 1\n",
        "k: !<tag:example.com,2000:%41> v\nz: 1\n",
    ],
)
def test_an_unchanged_tag_is_written_as_it_stood(api, text):
    y = YAML()
    data = y.load(text)
    data["z"] = 2
    out = io.StringIO()
    y.dump(data, out)
    assert out.getvalue() == text.replace("z: 1", "z: 2")


@pytest.mark.parametrize(
    "text",
    ["k: !a%b2 x\n", "k: !l 'x'\n", "k: !l |\n  x\n", "{k: !l x}\n", "- !l x\n"],
)
def test_a_string_put_where_a_tagged_one_was_has_no_tag(api, text):
    y = YAML()
    data = y.load(text)
    key = 0 if isinstance(data, list) else "k"
    data[key] = "changed"
    out = io.StringIO()
    y.dump(data, out)
    back = oneyaml.loads(out.getvalue())
    assert back[key] == "changed" and type(back[key]) is str, out.getvalue()


# ---- equality ------------------------------------------------------------------------------------


class MyTagged(Tagged):
    pass


class MyMapping(FrozenMapping):
    pass


def test_subclasses_compare_by_what_they_hold():
    assert MyTagged("!t", "v") == MyTagged("!t", "v")
    assert MyTagged("!t", "v") == Tagged("!t", "v")
    assert Tagged("!t", "v") == MyTagged("!t", "v")
    assert MyTagged("!t", "v") != MyTagged("!t", "w")
    assert MyTagged("!t", "v") != MyTagged("!u", "v")
    assert MyTagged("!t", "v") != "v"
    assert MyMapping({1: 2}) == MyMapping({1: 2}) == FrozenMapping({1: 2}) == {1: 2}
    assert MyMapping({1: 2}) != MyMapping({1: 3})
    assert MyMapping({1: 2}) != [(1, 2)]
    assert [MyTagged("!t", 1)] == [Tagged("!t", 1)]
    assert hash(MyTagged("!t", "v")) == hash(Tagged("!t", "v"))
    assert hash(MyMapping({1: 2})) == hash(FrozenMapping({1: 2}))


@pytest.mark.parametrize("cls", [Tagged, MyTagged])
def test_deeply_nested_values_compare_without_recursion(cls):
    def build(leaf):
        value = leaf
        for i in range(20_000):
            kind = i % 4
            if kind == 0:
                value = cls("!t", value)
            elif kind == 1:
                value = [value]
            elif kind == 2:
                value = {"k": value}
            else:
                value = FrozenMapping({"k": value})
        return cls("!top", value)

    assert build(1) == build(1)
    assert build(1) != build(2)


def test_values_that_contain_themselves_compare_and_end():
    a: list = []
    a.append(a)
    b: list = []
    b.append(b)
    assert Tagged("!t", a) == Tagged("!t", b)


@pytest.mark.parametrize(
    "value",
    [MyTagged("!t", [1]), MyTagged("!t", "v"), MyMapping({"a": MyMapping({"b": 1})})],
)
def test_copies_of_a_subclass_stay_that_subclass(value):
    value_type = type(value)
    for made in (copy.copy(value), copy.deepcopy(value), pickle.loads(pickle.dumps(value))):
        assert type(made) is value_type
        assert made == value


def test_a_copy_of_a_subclass_keeps_its_attributes():
    class Noted(FrozenMapping):
        def __init__(self, note):
            super().__init__({"a": 1})
            self.note = note

    made = copy.copy(Noted("n"))
    assert type(made) is Noted and made.note == "n" and made == {"a": 1}

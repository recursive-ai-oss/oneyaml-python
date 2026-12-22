"""Style wrappers on assigned values, a mapping entry at a position, and comment writes.

Every case states the exact text after the edit, so both backends are held to the same bytes,
and reads that text again to check the data.
"""

import copy
import pickle
import random

import pytest

import oneyaml
from oneyaml import (
    Block,
    DoubleQuoted,
    Flow,
    Folded,
    Literal,
    Plain,
    SingleQuoted,
    YAMLError,
)

WRAPPERS = (Literal, Folded, SingleQuoted, DoubleQuoted, Plain, Flow, Block)


def plain(value):
    if isinstance(value, WRAPPERS):
        return plain(value.value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def check(src, edit, expected, value):
    doc = oneyaml.parse(src)
    edit(doc)
    assert str(doc) == expected
    assert doc.to_python() == value
    assert oneyaml.loads(expected) == value


def assign(key, value):
    return lambda doc: doc.__setitem__(key, value)


SET = [
    # a block scalar takes the place of an inline value; the line's comment goes to its header
    ("a: 1  # c\nb: 2\n", Literal("x\ny\n"), "a: |  # c\n  x\n  y\nb: 2\n"),
    ("a: |\n  old\nb: 2\n", Folded("x y\nz\n"), "a: >\n  x y\n\n  z\nb: 2\n"),
    ("a: 1\nb: 2\n", Literal("one line"), "a: |-\n  one line\nb: 2\n"),
    ("a: 1\nb: 2\n", SingleQuoted("x"), "a: 'x'\nb: 2\n"),
    ("a: 'old'\nb: 2\n", DoubleQuoted("x"), 'a: "x"\nb: 2\n'),
    ('a: "old"\nb: 2\n', Plain("x"), "a: x\nb: 2\n"),
    ('a: "old"\nb: 2\n', Plain("true"), "a: 'true'\nb: 2\n"),
    ("a: 1\nb: 2\n", SingleQuoted("x\ny"), 'a: "x\\ny"\nb: 2\n'),
    # a block style that cannot hold the text there is double-quoted
    ("a: 1\nb: 2\n", Literal("bell\a"), 'a: "bell\\a"\nb: 2\n'),
    ("{a: 1}\n", Literal("x\ny"), '{a: "x\\ny"}\n'),
    ("a: 1\n  # deeper\nb: 2\n", Literal("x"), 'a: "x"\n  # deeper\nb: 2\n'),
    # folding cannot keep a leading space, a literal block can
    ("a: 1\n", Folded(" x\ny\n"), "a: |2\n   x\n  y\n"),
    # collections
    ("a: 1\nb: 2\n", Flow([1, {"k": Literal("q\n")}]), 'a: [1, {k: "q\\n"}]\nb: 2\n'),
    ("a: [1]\nb: 2\n", Block([1, 2]), "a:\n  - 1\n  - 2\nb: 2\n"),
    ("a:\n  - 1\nb: 2\n", Flow([1, 2]), "a: [1, 2]\nb: 2\n"),
    ("a: {x: 1} # c\n", Block({"x": 2}), "a: # c\n  x: 2\n"),
    ("a: x\n", Flow({}), "a: {}\n"),
    (
        "a: 1\n",
        {"x": SingleQuoted("y"), "f": Flow({"a": 1}), "s": [Folded("t"), Plain("u")]},
        "a:\n  x: 'y'\n  f: {a: 1}\n  s:\n    - >-\n      t\n    - u\n",
    ),
]


@pytest.mark.parametrize(("src", "value", "expected"), SET)
def test_a_wrapped_value_is_written_in_its_style(api, src, value, expected):
    key = "a"
    data = oneyaml.loads(src)
    data[key] = plain(value)
    check(src, assign(key, value), expected, data)


def test_style_wrappers_on_new_entries_and_items(api):
    check("a: 1\n", assign("b", Literal("x\n")), "a: 1\nb: |\n  x\n", {"a": 1, "b": "x\n"})
    check(
        "- 1\n",
        lambda d: d.append(Folded("a\n\nb\n")),
        "- 1\n- >\n  a\n\n\n  b\n",
        [1, "a\n\nb\n"],
    )
    check(
        "- 1\n- 2\n",
        lambda d: d.insert(1, Flow({"x": 1})),
        "- 1\n- {x: 1}\n- 2\n",
        [1, {"x": 1}, 2],
    )
    check("[1]\n", lambda d: d.append(Block([2])), "[1, [2]]\n", [1, [2]])
    check("--- x\n", lambda d: d.merge_patch(DoubleQuoted("y")), "--- y\n", "y")


def test_patches_drop_style_wrappers(api):
    check(
        "a: 1\n",
        lambda d: d.patch([{"op": "add", "path": "/b", "value": Flow([Literal("x")])}]),
        "a: 1\nb:\n  - x\n",
        {"a": 1, "b": ["x"]},
    )


INSERT = [
    ("a: 1\nb: 2\n", 1, 3, "a: 1\nc: 3\nb: 2\n", "acb"),
    ("a: 1\nb: 2\n", -1, 3, "a: 1\nc: 3\nb: 2\n", "acb"),
    ("a: 1\nb: 2\n", 9, 3, "a: 1\nb: 2\nc: 3\n", "abc"),
    ("a: 1\nb: 2\n", -9, 3, "c: 3\na: 1\nb: 2\n", "cab"),
    # a header set apart by a blank line stays on top; a comment above the first entry is its own
    ("# h\n\n# a\na: 1\nb: 2\n", 0, 3, "# h\n\nc: 3\n# a\na: 1\nb: 2\n", "cab"),
    ("a: 1\n# b\nb: 2\n", 1, 3, "a: 1\nc: 3\n# b\nb: 2\n", "acb"),
    ("{a: 1, b: 2}\n", 1, Flow([1]), "{a: 1, c: [1], b: 2}\n", "acb"),
    ("a: 'x'\nb: 'y'\n", 1, "z", "a: 'x'\nc: 'z'\nb: 'y'\n", "acb"),
    ("a: 1\r\nb: 2\r\n", 1, {"d": 1}, "a: 1\r\nc:\r\n  d: 1\r\nb: 2\r\n", "acb"),
    ("a: |\n  t\nb: 2\n", 1, Literal("u\n"), "a: |\n  t\nc: |\n  u\nb: 2\n", "acb"),
]


@pytest.mark.parametrize(("src", "index", "value", "expected", "order"), INSERT)
def test_insert_a_mapping_entry(api, src, index, value, expected, order):
    data = oneyaml.loads(src)
    data["c"] = plain(value)
    doc = oneyaml.parse(src)
    doc.insert(index, "c", value)
    assert str(doc) == expected
    assert list(doc) == list(order)
    assert doc.to_python() == data == oneyaml.loads(expected)


def test_edits_in_each_document_of_a_stream(api):
    doc = oneyaml.parse("a: 1\n...\n\ufeff# c\nb: 2\n")
    second = doc.documents[1]
    second.insert(0, "z", Flow([1]))
    second.set_comment("b", eol="e")
    second["b"] = Literal("x")
    assert str(doc) == "a: 1\n...\n\ufeffz: [1]\n# c\nb: |- # e\n  x\n"
    assert list(oneyaml.loads_all(str(doc))) == [{"a": 1}, {"z": [1], "b": "x"}]


def test_insert_into_a_nested_and_compact_mapping(api):
    check(
        "- a: 1\n  b: 2\n",
        lambda d: d[0].insert(0, "c", 3),
        "- c: 3\n  a: 1\n  b: 2\n",
        [{"c": 3, "a": 1, "b": 2}],
    )


def test_insert_refuses_and_changes_nothing(api):
    doc = oneyaml.parse("a: &x {b: 1}\nc: *x\ns: [1]\n")
    before = str(doc)
    with pytest.raises(YAMLError) as e:
        doc.insert(0, "a", 2)
    assert e.value.category == "duplicate-key"
    with pytest.raises(YAMLError) as e:
        doc["c"].insert(0, "d", 2)
    assert e.value.category == "refused-alias"
    with pytest.raises(TypeError):
        doc.insert("0", "d", 2)
    with pytest.raises(TypeError):
        doc.insert(0, ["d"], 2)
    assert str(doc) == before


COMMENTS = [
    (
        "a: 1 # c\nb: 2\n",
        "a",
        {"eol": "new", "above": "top\n two"},
        "# top\n#  two\na: 1 # new\nb: 2\n",
    ),
    ("a: 1   # c\nb: 2\n", "a", {"eol": "# d"}, "a: 1   # d\nb: 2\n"),
    ("a: 1 # c\nb: 2\n", "a", {"eol": None}, "a: 1\nb: 2\n"),
    ("a: 1\n# x\n# y\nb: 2\n", "b", {"above": None}, "a: 1\nb: 2\n"),
    ("a: 1\n\n# x\nb: 2\n", "b", {"above": "z\n"}, "a: 1\n\n# z\nb: 2\n"),
    ("a:\n  - 1\n", "a", {"eol": "c"}, "a: # c\n  - 1\n"),
    ("k: [1,\n  2]\nz: 1\n", "k", {"eol": "x"}, "k: [1,\n  2] # x\nz: 1\n"),
    ("a: 1\r\nb: 2\r\n", "b", {"above": "c", "eol": "d"}, "a: 1\r\n# c\r\nb: 2 # d\r\n"),
]


@pytest.mark.parametrize(("src", "key", "changes", "expected"), COMMENTS)
def test_set_comment(api, src, key, changes, expected):
    check(src, lambda d: d.set_comment(key, **changes), expected, oneyaml.loads(src))


def test_set_comment_on_items_and_nested_entries(api):
    check(
        "- a: 1\n- [1, 2]\n",
        lambda d: d.set_comment(1, eol="x", above="y"),
        "- a: 1\n# y\n- [1, 2] # x\n",
        [{"a": 1}, [1, 2]],
    )
    check(
        "b:\n  # y\n  c: 2\n",
        lambda d: d["b"].set_comment("c", above="# z", eol="e"),
        "b:\n  # z\n  c: 2 # e\n",
        {"b": {"c": 2}},
    )


def test_a_written_comment_is_what_comment_reads(api):
    doc = oneyaml.parse("a:\n  b: 1\n")
    doc.set_comment("a", above="one\ntwo")
    assert doc["a"].comment == "# one\n# two"
    doc.set_comment("a", eol=doc["a"].comment.split("\n")[0])
    assert doc["a"].comment == "# one"
    assert doc.locate("/a").comment == "# one"


@pytest.mark.parametrize(
    ("src", "key", "changes"),
    [
        ("- a: 1\n", 0, {"eol": "x"}),  # the line goes on with the item's first entry
        ("k: |\n  x\n", "k", {"eol": "x"}),
        ("[1, 2]\n", 0, {"above": "x"}),
        ("[1, 2]\n", 0, {"eol": "x"}),
        ("- a: 1\n", 0, {"above": "y", "eol": "x"}),  # the first edit is undone too
    ],
)
def test_a_comment_with_no_place_is_refused(api, src, key, changes):
    doc = oneyaml.parse(src)
    with pytest.raises(YAMLError) as e:
        doc.set_comment(key, **changes)
    assert e.value.category == "other"
    assert str(doc) == src


def test_set_comment_arguments(api):
    doc = oneyaml.parse("a: 1\n")
    for kwargs, error in [
        ({}, TypeError),
        ({"eol": 1}, TypeError),
        ({"above": ["x"]}, TypeError),
        ({"eol": "x\ny"}, ValueError),
        ({"eol": "\x00"}, ValueError),
        ({"above": "\ud800"}, ValueError),
    ]:
        with pytest.raises(error):
            doc.set_comment("a", **kwargs)
    with pytest.raises(KeyError):
        doc.set_comment("b", eol="x")
    assert str(doc) == "a: 1\n"


def test_views_stay_good_after_the_new_edits(api):
    doc = oneyaml.parse("a:\n  b: [1]\n")
    view = doc["a"]["b"]
    doc["a"].insert(0, "z", Literal("t"))
    doc["a"].set_comment("b", eol="c")
    assert view == [1]
    assert str(doc) == "a:\n  z: |-\n    t\n  b: [1] # c\n"


def test_encodings_and_byte_order_marks_survive(api):
    for codec, bom in [("utf-8", "\ufeff"), ("utf-16-le", "\ufeff"), ("utf-32-be", "\ufeff")]:
        doc = oneyaml.parse((bom + "a: 1\n").encode(codec))
        doc["a"] = Literal("é")
        doc.insert(0, "b", 2)
        assert bytes(doc) == (bom + "b: 2\na: |-\n  é\n").encode(codec)


DUMPS = [
    (Literal("x"), "|-\n  x\n"),
    (Flow([1]), "[1]\n"),
    ({"a": Literal("x"), "b": Folded("p\nq\n")}, "a: |-\n  x\nb: >\n  p\n\n  q\n"),
    ({"c": Flow([Literal("a\nb")]), "d": DoubleQuoted("d")}, 'c: ["a\\nb"]\nd: "d"\n'),
    (
        [Literal("k\n\n"), SingleQuoted("a\nb"), Plain("true")],
        "- |+\n  k\n\n- \"a\\nb\"\n- 'true'\n",
    ),
    ({"e": Block([1]), "f": Flow({})}, "e:\n- 1\nf: {}\n"),
    (oneyaml.Tagged("!t", Flow([1])), "!t [1]\n"),
]


@pytest.mark.parametrize(("value", "expected"), DUMPS)
def test_dumps_honours_wrappers(api, value, expected):
    assert oneyaml.dumps(value) == expected
    assert oneyaml.dumps(value, default=str) == expected


def test_wrappers_are_plain_values_of_their_own(api):
    value = Flow([Literal("x")])
    assert value == Flow([Literal("x")]) != Block([Literal("x")])
    assert pickle.loads(pickle.dumps(value)) == copy.deepcopy(value) == value
    with pytest.raises(AttributeError):
        value.value = []
    for wrapper, bad in [(Literal, 1), (Plain, None), (Flow, "ab"), (Block, 1)]:
        with pytest.raises(TypeError):
            wrapper(bad)
    with pytest.raises(TypeError):
        {Literal("k"): 1}  # noqa: B018 - a wrapper is never a key


def test_a_deep_wrapped_value_needs_no_recursion(api):
    value = []
    for _ in range(3000):
        value = Flow([value])
    doc = oneyaml.parse("a: 1\n")
    doc["a"] = value
    assert str(doc) == "a: " + "[" * 3001 + "]" * 3001 + "\n"


def test_a_value_that_contains_itself_is_refused(api):
    value: list = []
    value.append(Flow(value))
    doc = oneyaml.parse("a: 1\n")
    with pytest.raises(YAMLError):
        doc["a"] = value
    with pytest.raises(ValueError):
        oneyaml.dumps(value)


# ---- random edits -----------------------------------------------------------------------------

PIECES = ["a", "b c", " ", "\n", "\t", "#", ": ", " #", "- ", "'", '"', "é", "{", "[", ",", "|"]
PIECES += [">", "&", "*", "!", "null", "true", "1", "---"]


def random_value(rng, depth=0):
    text = "".join(rng.choice(PIECES) for _ in range(rng.randrange(6)))
    kind = rng.randrange(10 if depth < 3 else 6)
    if kind < 5:
        return (Literal, Folded, SingleQuoted, DoubleQuoted, Plain)[kind](text)
    if kind == 5:
        return Literal(text + "\n" * rng.randrange(3))
    items = [random_value(rng, depth + 1), random_value(rng, depth + 1)]
    wrap = Flow if kind % 2 else Block
    return wrap(items) if kind < 8 else wrap({"p": items[0], "q": items[1]})


BASES = [
    "a: 1\nb: two # e\nc:\n  - x\n  - |\n    y\n",
    "# h\n\n- a: 1\n  b: [1, {c: 2}]\n-\n  d: >-\n    f\n# t\n",
    "--- # m\nk: &x\n  l: 'q'\nm: *x\n",
    "a: |+\n  keep\n\nb: 1",
    "{a: 1, b: [x]}\r\n",
]


def containers(value, path=()):
    if isinstance(value, (dict, list)) and value:
        yield path, value
        for k, v in value.items() if isinstance(value, dict) else enumerate(value):
            yield from containers(v, (*path, k))


@pytest.mark.parametrize("seed", range(40))
def test_random_styled_edits_read_back_as_given(api, seed):
    rng = random.Random(seed)
    doc = oneyaml.parse(rng.choice(BASES))
    for step in range(5):
        model = doc.to_python()
        path, node = rng.choice(list(containers(model)))
        view = doc
        for key in path:
            view = view[key]
        before = str(doc)
        value = random_value(rng)
        key = rng.choice(list(node) if isinstance(node, dict) else range(len(node)))
        try:
            if rng.random() < 0.5:
                view[key] = value
                node[key] = plain(value)
            elif isinstance(node, dict):
                view.insert(1, f"new{step}", value)
                node[f"new{step}"] = plain(value)
            else:
                view.insert(1, value)
                node.insert(1, plain(value))
        except YAMLError as e:
            assert e.category == "refused-alias", (before, path, key, value)
            assert str(doc) == before
            continue
        context = (before, path, key, value, str(doc))
        # An alias shows what its anchor holds, so the whole is compared with a fresh reading.
        assert oneyaml.loads(str(doc)) == doc.to_python(), context
        if "*x" not in before:
            assert doc.to_python() == model, context

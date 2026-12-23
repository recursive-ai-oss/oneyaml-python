"""A block scalar whose last line of text the input ends, with no line break, has no final line
break in its value (production 165). Edits that write after it say so with ``-``.
"""

import io

import pytest

import oneyaml
import oneyaml.compat.pyyaml as pyyaml
import oneyaml.compat.ruamel as ruamel
from oneyaml import Literal

READS = [
    ("clip", "a: |\n  x", {"a": "x"}),
    ("keep", "a: |+\n  x", {"a": "x"}),
    ("folded", "a: >\n  x", {"a": "x"}),
    ("indicator", "a: |2 # c\n  x", {"a": "x"}),
    ("root", "--- |\n  x", "x"),
    ("bare root", "|\nx", "x"),
    ("tab", "|\n\t", "\t"),
    ("lone CR", "a: |\r  x", {"a": "x"}),
    ("CR LF", "a: |\r\n  x\r\n  y", {"a": "x\ny"}),
    ("blank inside", "- |\n  x\n\n  y", ["x\n\ny"]),
    ("after a mark", "\ufeffa: |\n  x", {"a": "x"}),
]


@pytest.mark.parametrize(("src", "value"), [r[1:] for r in READS], ids=[r[0] for r in READS])
def test_a_block_scalar_the_input_ends_has_no_final_break(api, src, value):
    assert api.loads(src) == value
    assert api.loads(src.encode("utf-16")) == value
    doc = oneyaml.parse(src)
    assert doc.to_python() == value
    assert str(doc) == src


def test_only_the_last_document_ends_with_the_input(api):
    src = "--- |\n  x\n--- >\n  y"
    assert list(api.loads_all(src)) == ["x\n", "y"]


@pytest.mark.parametrize(
    ("src", "value"),
    [
        ("a: |\n  x\n ", "x\n"),
        ("a: |\n  x\n  ", "x\n"),
        ("a: |+\n  x\n  ", "x\n\n"),
        ("a: |\n  x\n", "x\n"),
        ("a: |\n  x\r", "x\n"),
    ],
    ids=["spaces", "indentation", "kept spaces", "LF", "CR"],
)
def test_a_last_line_of_spaces_or_a_final_break_reads_as_before(api, src, value):
    assert api.loads(src) == {"a": value}
    doc = oneyaml.parse(src)
    doc["b"] = 1
    assert oneyaml.loads(str(doc)) == {"a": value, "b": 1}


def test_the_compat_modules_read_it_without_a_break(api):
    assert pyyaml.safe_load("a: |\n  x") == {"a": "x"}
    assert ruamel.YAML().load("a: >+\n  x")["a"] == "x"


def _patch(*ops):
    return lambda doc: doc.patch(list(ops))


def _set(key, value):
    return lambda doc: doc.__setitem__(key, value)


ADD = _patch({"op": "add", "path": "/b", "value": 1})

# name, source, edit, the text it gives, the value that text reads as
EDITS = [
    ("add", "a: |\n  x", ADD, "a: |-\n  x\nb: 1", {"a": "x", "b": 1}),
    ("add keep", "a: |+\n  x", ADD, "a: |-\n  x\nb: 1", {"a": "x", "b": 1}),
    ("add folded", "a: >\n  x", _set("b", 1), "a: >-\n  x\nb: 1", {"a": "x", "b": 1}),
    ("add header", "a: |2 # c\n  x", ADD, "a: |-2 # c\n  x\nb: 1", {"a": "x", "b": 1}),
    ("add outside", "k:\n  a: |\n    x", ADD, "k:\n  a: |-\n    x\nb: 1",
     {"k": {"a": "x"}, "b": 1}),
    ("append", "- |\n  x", lambda d: d.at("").append(2), "- |-\n  x\n- 2", ["x", 2]),
    ("append literal", "- |\n  x", lambda d: d.at("").append(Literal("y\n")),
     "- |-\n  x\n- |\n  y\n", ["x", "y\n"]),
    ("merge", "a: |\n  x", lambda d: d.merge_patch({"b": 1}), "a: |-\n  x\nb: 1",
     {"a": "x", "b": 1}),
    ("copy", "a: |\n  x", _patch({"op": "copy", "from": "/a", "path": "/b"}),
     "a: |-\n  x\nb: x", {"a": "x", "b": "x"}),
    ("move", "a: |\n  x", _patch({"op": "move", "from": "/a", "path": "/b"}),
     "b: |-\n  x", {"b": "x"}),
    ("move keep", "- |2+\n  x\n- 1\n- |+\n  y",
     _patch({"op": "move", "from": "/2", "path": "/0"}),
     "- |-\n  y\n- |2+\n  x\n- 1", ["y", "x\n", 1]),
    ("add then remove", "a: |\n  x",
     _patch({"op": "add", "path": "/b", "value": 1}, {"op": "remove", "path": "/a"}),
     "b: 1", {"b": 1}),
    ("set a break", "a: |\n  x", _set("a", "y\n"), "a: |\n  y\n", {"a": "y\n"}),
    ("set a break, keep", "a: |+\n  x", _set("a", "y\n"), "a: |+\n  y\n", {"a": "y\n"}),
    ("set no break", "a: |\n  x", _set("a", "y"), "a: |-\n  y", {"a": "y"}),
    ("literal at the end", "a: 1", _set("b", Literal("p\n")), "a: 1\nb: |\n  p\n",
     {"a": 1, "b": "p\n"}),
    ("literal over the end", "a: 1", _set("a", Literal("p\n")), "a: |\n  p\n", {"a": "p\n"}),
    ("comment above", "a: |\n  x", lambda d: d.set_comment("a", above="c"),
     "# c\na: |\n  x", {"a": "x"}),
    ("remove what is before", "b: 1\na: |\n  x", lambda d: d.__delitem__("b"),
     "a: |\n  x", {"a": "x"}),
    ("edit what is before", "b: 1\na: |\n  x", _set("b", 2), "b: 2\na: |\n  x",
     {"b": 2, "a": "x"}),
    ("insert before", "a: |\n  x", lambda d: d.at("").insert(0, "b", 1), "b: 1\na: |\n  x",
     {"b": 1, "a": "x"}),
]  # fmt: skip


@pytest.mark.parametrize(
    ("src", "edit", "text", "value"), [e[1:] for e in EDITS], ids=[e[0] for e in EDITS]
)
def test_an_edit_keeps_the_value_of_a_scalar_at_the_end(api, src, edit, text, value):
    doc = oneyaml.parse(src)
    edit(doc)
    assert str(doc) == text
    assert doc.to_python() == value
    assert api.loads(text) == value


def test_removing_what_follows_leaves_a_scalar_with_its_break(api):
    doc = oneyaml.parse("a: |\n  x\nb: 1")
    del doc["b"]
    assert str(doc) == "a: |\n  x\n"


def test_a_ruamel_add_keeps_the_value_of_a_scalar_at_the_end(api):
    yaml = ruamel.YAML()
    data = yaml.load("a: |\n  x")
    data["c"] = 1
    out = io.StringIO()
    yaml.dump(data, out)
    assert out.getvalue() == "a: |-\n  x\nc: 1"


def test_a_header_that_grows_is_held_to_the_size_limit(api):
    src = "a: |\n  x"
    size = len("a: |-\n  x\nb: 1")
    doc = oneyaml.parse(src, limits=oneyaml.Limits(input_size=size - 1))
    with pytest.raises(oneyaml.YAMLError) as caught:
        doc.patch([{"op": "add", "path": "/b", "value": 1}])
    assert caught.value.category == "limit"
    assert str(doc) == src


@pytest.mark.parametrize(
    ("together", "one_by_one"),
    [
        (
            _patch(
                {"op": "add", "path": "/b", "value": "p\n"},
                {"op": "replace", "path": "/b", "value": "q"},
            ),
            [_set("b", "p\n"), _set("b", "q")],
        ),
        (lambda d: d.merge_patch({"b": "p\n", "c": 1}), [_set("b", "p\n"), _set("c", 1)]),
    ],
    ids=["patch", "merge patch"],
)
def test_a_patch_ends_the_text_as_its_edits_one_by_one_do(api, together, one_by_one):
    patched, edited = oneyaml.parse("a: 1"), oneyaml.parse("a: 1")
    together(patched)
    for edit in one_by_one:
        edit(edited)
    assert str(patched) == str(edited)

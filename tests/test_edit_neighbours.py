"""An edit changes what it was asked to change and no other value.

Each case reads the whole output again and compares every value with the value before the edit,
changed only where the edit was.
"""

import io
import re

import pytest

import oneyaml
import oneyaml.compat.ruamel as ruamel
from oneyaml import Flow, Folded, Literal, Tagged, YAMLError


def check(src, edit, change, text=None):
    """Run ``edit`` on the document and ``change`` on its plain data: both must agree."""
    doc = oneyaml.parse(src)
    want = doc.to_python()
    edit(doc)
    change(want)
    assert oneyaml.loads(str(doc)) == want, str(doc)
    assert doc.to_python() == want
    if text is not None:
        assert str(doc) == text


def edited_or_refused(api, src, edit, change):
    """The native engine may refuse an edit it cannot write; it must not change anything else."""
    try:
        check(src, edit, change)
    except YAMLError as exc:
        assert api.name == "native" and "would not read back" in str(exc), exc


# A block scalar whose last line holds only spaces, past its indentation: a new entry goes after
# that line's break. (source, path to the collection)
SEQUENCES = [
    ("- |2-\n   a\n   \n", ()),
    ("- |2\n   a\n   \n", ()),
    ("- >2-\n   a\n   \n", ()),
    ("- |-\n  a\n   \n", ()),
    ("- >\n  a\n     \n\n", ()),
    ("- |2-\n     \n", ()),
    ("- |4-\n      e\n     d\n    \n", ()),
    ("k:\n  - |2-\n     a\n     \n", ("k",)),
    ("- - |1-\n     a\n     \n", (0,)),
    ("- |2-\n   a\n   ", ()),
]
MAPPINGS = [
    ("k: |2-\n   a\n   \n", ()),
    ("k: >1\n  a\n  \n", ()),
    ("k: |\n  a\n   \n", ()),
    ("o:\n  k: |2+\n     a\n     \n", ("o",)),
    ("o:\n  k:\n    |2-\n     a\n     \n", ("o",)),
    ("? k\n: |2-\n   a\n   \n", ()),
]


def at(value, path):
    for key in path:
        value = value[key]
    return value


@pytest.mark.parametrize(("src", "path"), SEQUENCES)
@pytest.mark.parametrize("new", ["z", "two\nlines\n", Literal("l\n"), Folded("f\n"), {"m": "n"}])
def test_appending_after_a_block_scalar_keeps_its_value(api, src, path, new):
    plain = new.value if isinstance(new, (Literal, Folded)) else new
    for edit in (
        lambda d: at(d, path).append(new),
        lambda d: at(d, path).insert(1, new),
    ):
        edited_or_refused(api, src, edit, lambda v: at(v, path).append(plain))


@pytest.mark.parametrize(("src", "path"), MAPPINGS)
@pytest.mark.parametrize("new", ["z", "two\nlines\n", Literal("l\n"), Folded("f\n"), {"m": "n"}])
def test_adding_a_key_after_a_block_scalar_keeps_its_value(api, src, path, new):
    plain = new.value if isinstance(new, (Literal, Folded)) else new
    for edit in (
        lambda d: at(d, path).__setitem__("new", new),
        lambda d: at(d, path).insert(1, "new", new),
    ):
        edited_or_refused(api, src, edit, lambda v: at(v, path).__setitem__("new", plain))


def pointer(path, last):
    return "".join(f"/{key}" for key in (*path, last))


@pytest.mark.parametrize(("src", "path"), MAPPINGS)
def test_patches_around_a_block_scalar_keep_its_value(api, src, path):
    old = at(oneyaml.loads(src), path)["k"]
    for op, expected in [
        ({"op": "add", "path": pointer(path, "new"), "value": "z"}, {"k": old, "new": "z"}),
        ({"op": "copy", "from": pointer(path, "k"), "path": pointer(path, "new")}, None),
        ({"op": "move", "from": pointer(path, "k"), "path": pointer(path, "new")}, {"new": old}),
    ]:
        expected = {"k": old, "new": old} if expected is None else expected

        def change(v, expected=expected):
            target = at(v, path)
            target.clear()
            target.update(expected)

        edited_or_refused(api, src, lambda d, op=op: d.patch([op]), change)


def refused(src, edit):
    """An edit the native engine does not make yet: it says so and changes nothing. These fail
    once it can, and then want the same checks as the pure backend."""
    doc = oneyaml.parse(src)
    with pytest.raises(YAMLError, match="would not read back"):
        edit(doc)
    assert str(doc) == src


# (source, index to remove, on the pure backend the exact output)
REMOVALS = [
    ("- |-\n  a\n- b\n   \n- c\n", 1, "- |-\n  a\n- c\n"),
    ("- |\n  a\n- b\n   \n- c\n", 1, "- |\n  a\n- c\n"),
    ("- |2-\n   a\n- b\n\n   \n- c\n", 1, "- |2-\n   a\n\n- c\n"),
    ("- |+\n  a\n- b\n\n- c\n", 1, "- |+\n  a\n- c\n"),
    ("- x\n- |2-\n   a\n   \n- c\n", 1, "- x\n- c\n"),
]


@pytest.mark.parametrize(("src", "index", "text"), REMOVALS)
def test_a_removal_leaves_the_block_scalar_before_it_alone(api, src, index, text):
    if api.name == "native" and src in [row[0] for row in REMOVALS[:3]]:
        refused(src, lambda d: d.__delitem__(index))
        return
    check(
        src,
        lambda d: d.__delitem__(index),
        lambda v: v.__delitem__(index),
        text if api.name == "pure" else None,
    )


@pytest.mark.parametrize("new", ["z", [1], Literal("k\n\n"), Folded("f g\n")])
@pytest.mark.parametrize("src", ["--- |1\n\n  ", "--- >\n  \n  ", "|1-\n \n\n   \n"])
def test_replacing_a_root_block_scalar_reads_back(api, src, new):
    plain = new.value if isinstance(new, (Literal, Folded)) else new
    doc = oneyaml.parse(src)
    try:
        doc.patch([{"op": "replace", "path": "", "value": new}])
    except YAMLError as exc:
        assert "would not read back" in str(exc)
        return
    assert oneyaml.loads(str(doc)) == (new.value if isinstance(new, (Literal, Folded)) else plain)


@pytest.mark.parametrize("new", [{"m": "n"}, [1, 2], {}, []])
def test_a_collection_for_an_explicit_key_without_a_colon(api, new):
    for src in ("? k\n", "? k\n? l\n", "- ? k\n  # c\n"):
        doc = oneyaml.parse(src)
        want = doc.to_python()
        target = doc[0] if src.startswith("-") else doc
        (want[0] if src.startswith("-") else want)["k"] = new
        target["k"] = new
        assert oneyaml.loads(str(doc)) == want, str(doc)


@pytest.mark.parametrize(
    ("src", "key"),
    [
        ("{? a: b, ? }\n", None),
        ("{a: 1, ? }\n", None),
        ("[x, {? }]\n", None),
        ("{&y , k: 1}\n", None),
        ("{!!null , k: 1}\n", None),
        ("? a\n?\n", None),
    ],
)
@pytest.mark.parametrize("new", ["x", 2, [1]])
def test_setting_the_value_of_an_empty_flow_key_reads_back(api, src, key, new):
    seq = src.startswith("[")
    if api.name == "native" and src != "? a\n?\n":
        refused(src, lambda d: (d[1] if seq else d).__setitem__(key, new))
        return
    doc = oneyaml.parse(src)
    want = doc.to_python()
    (want[1] if seq else want)[key] = new
    (doc[1] if seq else doc)[key] = new
    assert oneyaml.loads(str(doc)) == want, str(doc)


def test_a_tagged_key_that_was_read_names_its_entry(api):
    doc = oneyaml.parse("!local yes: 1\nyes: 2\n!t [a]: 3\n")
    scalar, plain, seq = list(doc)
    assert isinstance(scalar, Tagged) and plain == "yes"
    assert doc[scalar] == 1 and doc[seq] == 3 and scalar in doc
    doc[scalar] = 10
    doc.set_comment(scalar, eol="c")
    del doc[seq]
    assert str(doc) == "!local yes: 10 # c\nyes: 2\n"
    missing = Tagged("!local", "no")
    assert missing not in doc
    doc[missing] = 4
    doc.insert(0, Tagged("!local", "first"), 0)
    assert str(doc) == "!local first: 0\n!local yes: 10 # c\nyes: 2\n!local no: 4\n"
    assert doc.to_python() == oneyaml.loads(str(doc))


@pytest.mark.parametrize("src", ["a: |\n  x\nb: 1\n", "a: 1\n", "a: 'q'\n"])
@pytest.mark.parametrize(
    "new", [Literal("y\n"), Folded("y"), oneyaml.SingleQuoted("y"), oneyaml.Plain("y"), Flow(["y"])]
)
def test_a_read_after_a_styled_edit_is_exactly_str(api, src, new):
    doc = oneyaml.parse(src)
    doc["a"] = new
    doc["n"] = new
    for key in ("a", "n"):
        for got in (doc[key], doc.to_python()[key]):
            assert type(got if type(new) is not Flow else got[0]) is str


# An explicit key with nothing after its "?": in a flow collection the "?" needs white space
# before the "," or the bracket that follows it.
BARE_MARK = re.compile(r"\?[,\[\]{}]")
ADDS = [
    "{a: 1, ? }",
    "{? }",
    "{\n? explicit: entry,\nimplicit: entry,\n?\n}\n",
    "{?\n}",
    "{a: 1, ? # c\n}",
]


@pytest.mark.parametrize("src", ADDS)
def test_an_add_after_an_empty_explicit_key_keeps_its_white_space(api, src):
    doc = oneyaml.parse(src)
    want = doc.to_python() | {"zz_new": 1}
    doc["zz_new"] = 1
    assert oneyaml.loads(str(doc)) == want
    assert not BARE_MARK.search(str(doc)), str(doc)


@pytest.mark.parametrize("src", ADDS)
def test_a_ruamel_add_after_an_empty_explicit_key_keeps_its_white_space(api, src):
    yaml = ruamel.YAML()
    data = yaml.load(src)
    data["zz_new"] = 1
    out = io.StringIO()
    yaml.dump(data, out)
    assert oneyaml.loads(out.getvalue())["zz_new"] == 1
    assert not BARE_MARK.search(out.getvalue()), out.getvalue()


# (source, path, index to remove or None to add an item, the new value)
MARKS = [
    ("{? , b: 1}", (), "b", None),
    ("[? , a]", (), 1, None),
    ("[?\n]", (), None, "N"),
    ("[a, ? ]", (1,), None, 1),
    ("[? ]", (0,), None, 1),
]


@pytest.mark.parametrize(("src", "path", "drop", "value"), MARKS)
def test_no_edit_writes_against_an_empty_explicit_key(api, src, path, drop, value):
    def edit(doc):
        view = doc.documents[0]
        for key in path:
            view = view[key]
        if drop is not None:
            del view[drop]
        elif path:
            view["zz"] = value
        else:
            view.append(value)

    def change(data):
        data = at(data, path)
        if drop is not None:
            del data[drop]
        elif path:
            data["zz"] = value
        else:
            data.append(value)

    doc = oneyaml.parse(src)
    check(src, edit, change)
    edit(doc)
    assert not BARE_MARK.search(str(doc)), str(doc)


@pytest.mark.parametrize("src", ["[? ]", "[a, ? ]"])
def test_a_member_inserted_before_an_empty_explicit_key_of_a_pair(api, src):
    doc = oneyaml.parse(src)
    index = len(doc.to_python()) - 1
    doc.documents[0][index].insert(0, "zz", 1)
    assert oneyaml.loads(str(doc))[index] == {"zz": 1, None: None}
    assert not BARE_MARK.search(str(doc)), str(doc)


# The "?" of an entry may stand on the line before its key: it goes when the entry goes.
@pytest.mark.parametrize("src", ["{?\n d: 3, ?\n}", "{?\n d: 3, e: 4}", "{? # c\n d: 3, ? e}"])
def test_a_removed_flow_entry_takes_its_mark_from_the_line_before(api, src):
    check(src, lambda doc: doc.__delitem__("d"), lambda data: data.__delitem__("d"))


# A plain scalar may end in "?", which is then no mark of the entry on the next line.
@pytest.mark.parametrize("first", ["a: what ?", "a: ?x ?"])
def test_an_insert_after_a_plain_scalar_that_ends_in_a_question_mark(api, first):
    src = first + "\nb: 1\n"
    doc = oneyaml.parse(src)
    doc.at("").insert(1, "zz", 1)
    assert str(doc) == first + "\nzz: 1\nb: 1\n"


@pytest.mark.parametrize("src", ["{a: 1,\nb: 2}\n", "{\n? a: 1,\nb: 2,\n?\n}\n"])
def test_an_entry_is_inserted_before_one_that_starts_a_line_in_flow(api, src):
    doc = oneyaml.parse(src)
    want = doc.to_python() | {"zz": 1}
    doc.at("").insert(1, "zz", 1)
    assert oneyaml.loads(str(doc)) == want
    assert list(oneyaml.loads(str(doc)))[1] == "zz"


# In block style too the "?" may stand on the line before its key, and the entry begins there.
MARK_ABOVE = [
    "?\n  a\n:\nb: 1\n",
    "?\n  a\nb: 1\n",
    "b: 1\n?\n  a\n",
    "o:\n  ?\n    a\n  : 3\n  b: 1\n",
]


@pytest.mark.parametrize("src", MARK_ABOVE)
@pytest.mark.parametrize("op", ["remove", "add", "set"])
def test_a_block_entry_begins_at_its_mark_on_the_line_before(api, src, op):
    def edit(data):
        data = data.get("o", data)
        if op == "remove":
            del data["a"]
        else:
            data["a" if op == "set" else "zz"] = 2

    edited_or_refused(api, src, lambda doc: edit(doc.documents[0]), edit)

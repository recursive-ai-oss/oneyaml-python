"""The shape of the public API: what calls take, return and raise."""

import copy
import dataclasses
import io
import json
import sys

import pytest

import oneyaml
from oneyaml import (
    EditError,
    LimitError,
    Limits,
    Location,
    PatchError,
    StaleViewError,
    YAMLError,
)

TEXT = "# head\n\nname: api  # pub\nn: 1.0\nports: [80, 443]\n---\nb: 2\n"


# ---- dumps of a document -----------------------------------------------------------------------


def test_dumps_and_dump_of_a_document_write_its_text(api):
    doc = oneyaml.parse(TEXT)
    assert oneyaml.dumps(doc) == TEXT
    text, binary = io.StringIO(), io.BytesIO()
    oneyaml.dump(doc, text)
    oneyaml.dump(doc, binary)
    assert (text.getvalue(), binary.getvalue()) == (TEXT, TEXT.encode())
    assert oneyaml.dumps(doc["ports"]) == "- 80\n- 443\n"


@pytest.mark.parametrize(
    "option",
    [
        {"indent": 2},
        {"indent": 4},
        {"flow": True},
        {"explicit_start": True},
        {"sort_keys": True},
        {"default": str},
    ],
)
def test_a_layout_option_does_not_apply_to_a_document(api, option):
    doc = oneyaml.parse(TEXT)
    out = io.StringIO()
    with pytest.raises(TypeError, match=r"doc\.to_python\(\)"):
        oneyaml.dumps(doc, **option)
    with pytest.raises(TypeError, match=r"doc\.to_python\(\)"):
        oneyaml.dump(doc, out, **option)
    assert out.getvalue() == ""


# ---- patches from text -------------------------------------------------------------------------


@pytest.mark.parametrize("wrap", [str, str.encode, lambda s: bytearray(s.encode())])
def test_patch_text_is_json_for_both_methods(api, wrap):
    doc = oneyaml.parse("a: 0\n")
    doc.merge_patch(wrap('{"b": [1, -2.5e1, true, null, "\\ud83d\\ude00"], "c": {}}'))
    assert doc.to_python() == {"a": 0, "b": [1, -25.0, True, None, "\U0001f600"], "c": {}}
    doc.patch(wrap('[{"op": "remove", "path": "/b"}]'))
    assert doc.to_python() == {"a": 0, "c": {}}
    doc.merge_patch(wrap('"x"'))
    assert doc.to_python() == "x"


@pytest.mark.parametrize(
    "text",
    [
        "a: 1",
        "x",
        "",
        "{'a': 1}",
        "[1,]",
        '{"a": 1,}',
        '{"a": 1} x',
        "[NaN]",
        '{"a": 01}',
        '{"a": 1, "a": 2}',
        "[" * 5000,
        b"\xff\xfe\x00",
    ],
)
@pytest.mark.parametrize("how", ["patch", "merge_patch"])
def test_text_that_is_not_json_is_refused(api, how, text):
    doc = oneyaml.parse("a: 1\n")
    with pytest.raises(PatchError) as e:
        getattr(doc, how)(text)
    assert (
        e.value.category == "patch-invalid"
        and "JSON" in e.value.message
        or (e.value.category == "patch-invalid" and "twice" in e.value.message)
    )
    assert str(doc) == "a: 1\n"


@pytest.mark.parametrize(
    "limits, text",
    [
        (Limits(depth=3), "[[[[1]]]]"),
        (Limits(input_size=8), '{"a": 123456}'),
        (Limits(scalar_size=3), '{"a": "long"}'),
        (Limits(int_digits=3), '{"a": 12345}'),
        (Limits(), '{"a": ' + "[" * 20000 + "]" * 20000 + "}"),
    ],
)
def test_patch_text_is_held_to_the_limits(api, limits, text):
    doc = oneyaml.parse("a: 1\n", limits=limits)
    with pytest.raises(PatchError) as e:
        doc.merge_patch(text)
    assert e.value.category == "limit" and str(doc) == "a: 1\n"


def test_patch_takes_any_iterable_of_operations(api):
    doc = oneyaml.parse("a: 1\n")
    doc.patch({"op": "add", "path": f"/{k}", "value": 2} for k in "bc")
    assert doc.to_python() == {"a": 1, "b": 2, "c": 2}


# ---- pop ---------------------------------------------------------------------------------------


def test_pop_gives_plain_data_that_can_be_put_back(api):
    doc = oneyaml.parse("env: {A: 1}\nx: 2\nl: [[1], {b: 2}]\n")
    doc["moved"] = doc.pop("env")
    last = doc["l"].pop()
    first = doc["l"].pop(0)
    assert (type(last), last, type(first), first) == (dict, {"b": 2}, list, [1])
    assert doc.to_python() == {"x": 2, "l": [], "moved": {"A": 1}}
    assert doc.pop("nothing", 7) == 7
    with pytest.raises(KeyError):
        doc.pop("nothing")
    with pytest.raises(IndexError):
        doc["l"].pop()
    assert oneyaml.parse("- {A: 1}\n").pop()["A"] == 1


def test_a_pop_that_cannot_convert_leaves_the_document(api):
    text = "a: {1e400: 1}\nl: [{1e400: 1}]\n"
    doc = oneyaml.parse(text)
    for call in (lambda: doc.pop("a"), lambda: doc["l"].pop(), doc.popitem):
        with pytest.raises(LimitError):
            call()
        assert str(doc) == text


# ---- comments ----------------------------------------------------------------------------------


def test_the_comments_above_and_at_the_end_of_a_line_are_told_apart(api):
    doc = oneyaml.parse("# h\n\n# above\na: {x: 1}  # eol\nb: [2]\n")
    view = doc["a"]
    assert (view.above, view.eol, view.below) == ("# above", "# eol", None)
    assert (doc.above, doc.eol) == ("# h", None)
    assert not hasattr(view, "comment")
    where = doc.locate("/a")
    assert (where.above, where.eol, where.below) == ("# above", "# eol", None)
    doc.set_comment("b", above=where.above, eol=where.eol)
    assert (doc["b"].above, doc["b"].eol) == ("# above", "# eol")


def test_location_is_a_frozen_class_with_named_fields(api):
    where = oneyaml.parse("a: 1  # c\n").locate("/a")
    assert where == Location(line=1, column=4, end_line=1, end_column=5, eol="# c")
    with pytest.raises(dataclasses.FrozenInstanceError):
        where.line = 2
    with pytest.raises(TypeError):
        Location(1, 4, 1, 5)
    with pytest.raises(TypeError):
        tuple(where)


# ---- limits and errors -------------------------------------------------------------------------


def test_limits_takes_keywords_only_and_works_with_copy_replace(api):
    with pytest.raises(TypeError):
        Limits(10, 5)
    assert Limits.__replace__(Limits(), depth=3) == Limits(depth=3)
    if sys.version_info >= (3, 13):
        assert copy.replace(Limits(), depth=3) == Limits(depth=3)


def test_the_debugging_members_of_an_error_are_private(api):
    with pytest.raises(YAMLError) as e:
        oneyaml.loads("a: [")
    assert not hasattr(e.value, "events") and not hasattr(e.value, "set_source")
    with pytest.raises(TypeError):
        YAMLError("m", events=[])


def test_there_is_no_document_parameter(api):
    doc = oneyaml.parse("a: 1\n")
    for name, arg in (("at", "/a"), ("locate", "/a"), ("patch", []), ("merge_patch", {})):
        with pytest.raises(TypeError):
            getattr(doc, name)(arg, document=0)


SHARED = "d: &d {a: 1}\nj: *d\n1: x\n'1': y\n"


@pytest.mark.parametrize(
    "call, category",
    [
        (lambda d: d.__delitem__("d"), "refused-alias"),
        (lambda d: d["j"].__setitem__("a", 2), "refused-alias"),
        (lambda d: d.at("a"), "patch-invalid"),
        (lambda d: d.locate("a"), "patch-invalid"),
        (lambda d: d.at("/1"), "refused-ambiguous"),
        (lambda d: d.locate("/1"), "refused-ambiguous"),
        (lambda d: d.insert(0, "j", 1), "duplicate-key"),
    ],
)
def test_a_refused_edit_or_pointer_is_an_edit_error(api, call, category):
    doc = oneyaml.parse(SHARED)
    with pytest.raises(EditError) as e:
        call(doc)
    assert type(e.value) is EditError and e.value.category == category
    assert str(doc) == SHARED


def test_patch_errors_comments_and_stale_views_have_their_own_kinds(api):
    doc = oneyaml.parse(SHARED)
    for how, arg in (("patch", [{"op": "remove", "path": "/d"}]), ("merge_patch", {"d": None})):
        with pytest.raises(PatchError):
            getattr(doc, how)(arg)
    assert issubclass(PatchError, EditError) and issubclass(StaleViewError, EditError)
    items = oneyaml.parse("[1, {a: 1}]\n")
    with pytest.raises(EditError) as e:
        items.set_comment(0, eol="x")
    assert e.value.category == "refused-comment"
    view = items[1]
    del items[0]
    with pytest.raises(StaleViewError) as stale:
        view["a"] = 2
    assert stale.value.category == "stale-view"
    with pytest.raises(TypeError):
        items["a"] = 1


# ---- empty documents ---------------------------------------------------------------------------

EMPTY = [
    ("", ""),
    ("# c\n", "# c\n"),
    ("# c", "# c\n"),
    ("# c\n\n# d\n", "# c\n\n# d\n"),
    ("---\n# c\n", "---\n# c\n"),
]


@pytest.mark.parametrize("text, kept", EMPTY)
def test_an_empty_document_has_no_entries(api, text, kept):
    doc = oneyaml.parse(text)
    assert not doc and len(doc) == 0 and list(doc) == [] and "a" not in doc
    assert doc.get("a") is None and list(doc.keys()) == [] and doc.root is None
    with pytest.raises(KeyError):
        doc["a"]
    with pytest.raises(KeyError):
        del doc["a"]
    with pytest.raises(TypeError):
        doc[1] = 2
    assert str(doc) == text


@pytest.mark.parametrize("text, kept", EMPTY)
@pytest.mark.parametrize(
    "call",
    [
        lambda d: d.__setitem__("a", 1),
        lambda d: d.merge_patch({"a": 1, "gone": None}),
        lambda d: d.merge_patch('{"a": 1}'),
        lambda d: d.update(a=1),
        lambda d: d.setdefault("a", 1),
        lambda d: d.insert(0, "a", 1),
    ],
)
def test_the_first_key_makes_a_block_mapping_below_the_comments(api, text, kept, call):
    doc = oneyaml.parse(text)
    call(doc)
    assert str(doc) == kept + "a: 1\n"
    assert doc and doc.to_python() == {"a": 1}


def test_the_first_key_of_a_later_document_and_of_bytes(api):
    stream = oneyaml.parse("a: 1\n---\n# c\n...\n")
    stream.documents[1]["b"] = [2]
    assert str(stream) == "a: 1\n---\n# c\nb:\n  - 2\n...\n"
    doc = oneyaml.parse("# c\r\n".encode("utf-16"))
    doc["a"] = 1
    assert bytes(doc) == "# c\r\na: 1\r\n".encode("utf-16")


def test_a_refused_first_key_changes_nothing(api):
    doc = oneyaml.parse("# c\n", limits=Limits(input_size=8))
    with pytest.raises(LimitError):
        doc["a"] = "long enough to pass the limit"
    with pytest.raises(PatchError):
        doc.merge_patch({"a": "long enough to pass the limit"})
    assert str(doc) == "# c\n"


def test_a_document_that_is_a_scalar_keeps_its_truth_value(api):
    assert not oneyaml.parse("0\n") and oneyaml.parse("x\n")
    assert not oneyaml.parse("[]\n") and not oneyaml.parse("null\n")


# ---- tags --------------------------------------------------------------------------------------


def test_a_double_bang_key_of_tags_names_the_full_tag(api):
    got = api.loads("d: !!timestamp 2024", tags={"!!timestamp": int})
    assert got == {"d": 2024}
    full = {"tag:yaml.org,2002:timestamp": int}
    assert api.loads("d: !!timestamp 2024", tags=full) == {"d": 2024}


@pytest.mark.parametrize("key", ["date", "!!", "", "a b:c"])
def test_a_key_of_tags_that_is_no_tag_is_refused(api, key):
    with pytest.raises(ValueError, match="tags"):
        api.loads("a: 1", tags={key: str})


# ---- types -------------------------------------------------------------------------------------


def test_the_root_is_the_document_itself(api):
    doc = oneyaml.parse("a: [1]\n")
    assert isinstance(doc.root, oneyaml.MappingView)
    doc.root["b"] = 2
    assert doc["b"] == 2
    assert isinstance(oneyaml.parse("[1]\n").root, oneyaml.SequenceView)
    assert oneyaml.parse("5\n").root == 5


# ---- calls that write more than once -----------------------------------------------------------


def test_reverse_of_collections_is_refused_before_anything_is_written(api):
    text = "- {a: 1}\n- {a: 2}\n"
    doc = oneyaml.parse(text)
    with pytest.raises(EditError):
        doc.reverse()
    assert str(doc) == text
    scalars = oneyaml.parse("- 1  # one\n- 2\n- 3\n")
    scalars.reverse()
    assert str(scalars) == "- 3  # one\n- 2\n- 1\n"


@pytest.mark.parametrize(
    "text, call, error",
    [
        ("l: [1]\n", lambda d: d["l"].extend([2, object()]), TypeError),
        ("l: [1]\n", lambda d: d["l"].__iadd__([2, object()]), TypeError),
        ("a: 1\n", lambda d: d.update({"b": 2, "c": object()}), TypeError),
        ("# c\n", lambda d: d.update({"b": 2, "c": object()}), TypeError),
        ("d: &d 1\nj: *d\n", lambda d: d.update({"new": 2, "d": [0]}), EditError),
        ("m: {k: &k 1}\nj: *k\n", lambda d: d["m"].clear(), EditError),
        ("- 0\n- &d 1\n- *d\n", lambda d: d.reverse(), EditError),
    ],
)
def test_a_call_that_is_refused_partway_changes_nothing(api, text, call, error):
    doc = oneyaml.parse(text)
    before = doc.to_python()
    try:
        call(doc)
    except error:
        assert str(doc) == text
    else:  # it may also work, but then as a whole
        assert error is EditError and doc.to_python() != before


def test_update_and_extend_stop_at_a_limit_without_a_change(api):
    doc = oneyaml.parse("l: [1]\n", limits=Limits(input_size=24))
    for call in (
        lambda: doc["l"].extend([2, "x" * 30]),
        lambda: doc.update({"b": 2, "c": "x" * 30}),
    ):
        with pytest.raises(LimitError):
            call()
        assert str(doc) == "l: [1]\n"


def test_clear_removes_an_anchor_together_with_its_aliases(api):
    doc = oneyaml.parse("d: &d 1\nj: *d\n")
    doc.clear()
    assert doc.to_python() == {}


@pytest.mark.parametrize(
    "items",
    [lambda d: [d], lambda d: [1, d], lambda d: d, lambda d: d.documents],
)
def test_dumps_all_refuses_a_document(api, items):
    doc = oneyaml.parse("a: 1  # c\n")
    out = io.StringIO()
    with pytest.raises(TypeError, match=r"str\(doc\).*doc\.to_python\(\)"):
        oneyaml.dumps_all(items(doc))
    with pytest.raises(TypeError, match=r"str\(doc\)"):
        oneyaml.dump_all(items(doc), out)
    assert out.getvalue() == ""


def test_patch_text_past_what_json_reads_is_a_limit_error(api):
    doc = oneyaml.parse("a: 1\n", limits=Limits.none())
    for text in ("[" * 200_000, '{"a": ' + "1" * 5000 + "}"):
        with pytest.raises(PatchError) as e:
            doc.merge_patch(text)
        assert e.value.category == "limit" and str(doc) == "a: 1\n"


# ``json.loads`` recurses: how deep it reads depends on the interpreter and on the caller's
# stack. The result of a patch must not.
JSON_TEXTS = [
    '[{"op": "add", "path": "/k", "value": [1, -2.5e1, true, null, {}, [], {"x": "\\u00e9"}]}]',
    ' { "k" : { "a" : [ 1 , 2 ] } } ',
    '{"a": 1, "a": 2}',
    '{"a": [1,]}',
    '{"a" 1}',
    "{a: 1}",
    "[1] x",
    "[NaN]",
    "[[",
    "",
    '{"k": 1}'.encode("utf-16"),
    b"\xff\xfe\x00",
]


@pytest.mark.parametrize("text", JSON_TEXTS)
def test_patch_text_reads_alike_when_json_gives_up(api, monkeypatch, text):
    def outcome():
        doc = oneyaml.parse("a: 1\n")
        try:
            doc.merge_patch(text) if text[:1] != "[" else doc.patch(text)
        except PatchError as e:
            return e.category
        return str(doc)

    def give_up(*args, **kwargs):
        raise RecursionError

    expected = outcome()
    monkeypatch.setattr(json, "loads", give_up)
    assert outcome() == expected

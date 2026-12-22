"""Edges of the loading and dumping contracts where both backends must give the same answer."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
import yaml as pyyaml

import oneyaml
from oneyaml import FrozenMapping, LimitError, Limits, Tagged, YAMLError, _types
from oneyaml.compat import pyyaml as compat

# ---- dumping values made without their constructor ----------------------------------------------


def _replaced_entries():
    m = FrozenMapping({})
    m._items = [1, 2]
    return m


def _tag_only():
    t = Tagged.__new__(Tagged)
    object.__setattr__(t, "tag", "!x")
    return t


BROKEN = {
    "mapping with replaced entries": _replaced_entries,
    "mapping with no entries": lambda: FrozenMapping.__new__(FrozenMapping),
    "tagged with nothing": lambda: Tagged.__new__(Tagged),
    "tagged with no value": _tag_only,
}


@pytest.mark.parametrize("sort_keys", [False, True])
@pytest.mark.parametrize("name", BROKEN)
def test_a_value_made_without_its_constructor_is_a_type_error(api, name, sort_keys):
    bad = BROKEN[name]()
    kind = "Tagged" if "tagged" in name else "FrozenMapping"
    for value in (bad, [bad], {"a": bad}):
        with pytest.raises(TypeError, match=f"a {kind} without .* is not YAML serializable"):
            oneyaml.dumps(value, sort_keys=sort_keys)


# ---- integers -----------------------------------------------------------------------------------


@pytest.mark.parametrize("digits", [641, 1280, 5001, 20_000])
def test_a_long_integer_is_read_exactly(api, digits):
    text = ("-" + "1234567890" * (digits // 10 + 1))[: digits + 1]
    value = api.loads(f"a: {text}", limits=Limits(int_digits=None))["a"]
    assert value < 0 and -value % 10**18 == int(text[-18:])
    assert _types.int_text(value) == text


def test_joining_a_long_integer_does_not_grow_one_piece_at_a_time(monkeypatch):
    """Counts the size of the larger factor of every multiplication: balanced joining costs a
    few times the number's size, adding pieces one by one costs its square."""
    work = [0]

    class Counted(int):
        def __mul__(self, other):
            work[0] += max(self.bit_length(), int.bit_length(other))
            return Counted(int.__mul__(self, other))

        def __add__(self, other):
            return Counted(int.__add__(self, other))

        __radd__ = __add__

    monkeypatch.setattr(_types, "int", Counted, raising=False)
    text = "9" * 64_000
    value = _types.big_int(text)
    monkeypatch.undo()
    assert value == 10**64_000 - 1
    assert work[0] < 20 * value.bit_length()


@pytest.mark.parametrize(
    "text, cap",
    [
        ("0x7f", 1),
        ("0xff", 2),
        ("0o777", 2),
        ("!!int 0x7f", 1),
        ("[a, {b: 0xfff}]", 3),
        ("0x" + "f" * 40, 40),
    ],
)
def test_the_digit_limit_counts_decimal_digits_in_every_base(api, text, cap):
    with pytest.raises(LimitError) as info:
        api.loads(f"k: {text}", limits=Limits(int_digits=cap))
    assert info.value.category == "limit"
    assert info.value.line == 1


@pytest.mark.parametrize(
    "text, cap, value", [("0x7f", 3, 127), ("0o7", 1, 7), ("0x0000000001", 2, 1)]
)
def test_an_integer_within_the_digit_limit_loads(api, text, cap, value):
    assert api.loads(text, limits=Limits(int_digits=cap)) == value


# ---- an alias to a collection that was written inside a key -------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("? &k [1, 2]\n: v\nw: *k\n", [1, 2]),
        ("? &k {a: [1]}\n: v\nw: *k\n", {"a": [1]}),
        ("? [&k [1]]\n: v\nw: *k\n", [1]),
        ("? {x: &k {y: 1}}\n: v\nw: *k\n", {"y": 1}),
        ("? &o [&k [1], *k]\n: v\nw: *k\n", [1]),
        ("? &k !t [1]\n: v\nw: *k\n", Tagged("!t", [1])),
        ("{&k [a]: 1, w: *k}\n", ["a"]),
    ],
)
def test_an_alias_outside_a_key_is_a_list_or_dict(api, text, expected):
    got = api.loads(text)["w"]
    assert type(got) is type(expected)
    assert got == expected
    if type(expected) is Tagged:
        assert type(got.value) is list


def test_aliases_to_a_collection_from_a_key_share_it_and_still_work_as_keys(api):
    got = api.loads("? &k [1]\n: v\nx: *k\ny: *k\nz: {*k : 2}\n")
    assert got["x"] is got["y"]
    assert got["x"] == [1]
    assert got["z"] == {(1,): 2}
    assert got[(1,)] == "v"


def test_an_anchored_key_nested_too_deeply_is_a_limit(api):
    with pytest.raises(LimitError):
        api.loads("? &k " + "[" * 201 + "]" * 201 + "\n: v\n")
    assert api.loads("? &k " + "[" * 200 + "]" * 200 + "\n: v\n")


@pytest.mark.parametrize(
    "tagged, expected",
    [
        ("!!pairs [a: 1]", [("a", 1)]),
        ("!!set {a}", {"a"}),
    ],
)
def test_a_yaml11_collection_from_a_key_reads_as_itself_elsewhere(api, tagged, expected):
    got = compat.safe_load(f"? &k {tagged}\n: v\nw: *k\n")["w"]
    assert type(got) is type(expected)
    assert got == expected


def test_a_registered_tag_inside_an_anchored_key(api):
    class Loader(compat.SafeLoader):
        pass

    Loader.add_constructor("!p", lambda loader, node: loader.construct_scalar(node).upper())
    got = compat.load("? &k [!p x]\n: v\nw: *k\n", Loader)
    assert got == {("X",): "v", "w": ["X"]}


# ---- !!omap and !!pairs over tagged mappings ----------------------------------------------------


@pytest.mark.parametrize("kind", ["omap", "pairs"])
@pytest.mark.parametrize(
    "items",
    [
        "[!foo {a: 1}]",
        "[!foo {a: !foo {b: 2}}, {c: 3}]",
        "[&m !foo {a: 1}, {m: *m}]",
        "[!unknown {a: 1}, !foo {[1]: 2}]",
    ],
)
def test_pairs_ignore_the_tag_of_an_item(api, kind, items):
    def loader_of(module):
        class Loader(module.SafeLoader):
            pass

        Loader.add_constructor("!foo", lambda loader, node: ("foo", loader.construct_mapping(node)))
        return Loader

    text = f"!!{kind} {items}"
    assert compat.load(text, loader_of(compat)) == pyyaml.load(text, loader_of(pyyaml))


# ---- messages and attributes --------------------------------------------------------------------


def test_several_documents_name_the_function_that_reads_them(api):
    with pytest.raises(YAMLError, match=r"use loads_all \(load_all for a file\)"):
        api.loads("a\n---\nb\n")


def test_keys_python_cannot_tell_apart_say_what_to_do(api):
    for read in (api.loads, lambda t: oneyaml.parse(t).to_python()):
        with pytest.raises(YAMLError, match="quote one of them"):
            read("1: a\ntrue: b\n")


def test_with_libyaml_follows_the_backend(impl):
    code = "from oneyaml.compat import pyyaml as y; print(y.__with_libyaml__)"
    env = {**os.environ, "ONEYAML_BACKEND": impl.BACKEND, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == str(impl.BACKEND == "native")


# ---- shapes the two backends once read differently ----------------------------------------------


@pytest.mark.parametrize("text", ["\t{}: \n", "\t[a]: 1\n", "- \t[a]: 1\n"])
def test_a_tab_cannot_indent_a_mapping_that_starts_with_a_flow_key(api, text):
    with pytest.raises(YAMLError) as info:
        api.loads(text)
    assert info.value.category == "syntax"
    assert (info.value.line, info.value.column) == (1, text.index(":") + 1)


def test_a_flow_collection_after_a_tab_is_still_read(api):
    assert api.loads("\t[a]\n") == ["a"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("'\ufeffq'", "\ufeffq"),
        ('a: "x\ufeff\ufeffy"', {"a": "x\ufeff\ufeffy"}),
        ("\ufeff['\ufeff', \"b\"]", ["\ufeff", "b"]),
    ],
)
def test_a_quoted_scalar_may_hold_a_byte_order_mark(api, text, expected):
    assert api.loads(text) == expected


@pytest.mark.parametrize("text", ["a\ufeffb", "a: 'q' # \ufeff", "['q', b\ufeff]"])
def test_a_byte_order_mark_inside_a_line_is_still_refused_outside_quotes(api, text):
    with pytest.raises(YAMLError) as info:
        api.loads(text)
    assert info.value.category == "syntax"


@pytest.mark.parametrize(
    "data, category, column",
    [
        (b"\x00\x00\x00", "encoding", 2),
        (b"\x00\x00a\x00", "syntax", 1),
        (b"\xff\xfe\xff\xfe-", "encoding", 1),
    ],
)
def test_the_encoding_of_a_stream_without_a_mark_and_where_it_breaks(api, data, category, column):
    with pytest.raises(YAMLError) as info:
        api.loads(data)
    assert (info.value.category, info.value.line, info.value.column) == (category, 1, column)


@pytest.mark.parametrize("prefix", ["&a ", "!!int ", "? &a "])
def test_an_anchored_or_tagged_integer_over_the_limit_is_a_limit_error(api, prefix):
    with pytest.raises(LimitError):
        api.loads(prefix + "1234567", limits=Limits(int_digits=2))


def test_a_verbatim_tag_needs_a_scheme_or_a_leading_bang(api):
    for text, column in (("!<az> x", 5), ("!<a%zz> x", 5), ("!<1:b> x", 3)):
        with pytest.raises(YAMLError) as info:
            api.loads(text)
        assert (info.value.category, info.value.column) == ("syntax", column), text
    assert api.loads("!<t:az> x") == Tagged("t:az", "x")
    with pytest.raises(ValueError, match="URI with a scheme"):
        oneyaml.dumps(Tagged("az", "x"))
    assert api.loads(oneyaml.dumps(Tagged("t:az", "x"))) == Tagged("t:az", "x")


@pytest.mark.parametrize("text", ["!a%b2 x", "!a%25b x", "!<tag:y,2000:%C3%A9> x"])
def test_an_escape_the_reader_keeps_is_written_back(api, text):
    value = api.loads(text)
    assert api.loads(oneyaml.dumps(value)) == value


@pytest.mark.parametrize(
    "text, depth",
    [
        ("[[]]: 1", 2),
        ("a:\n  [[]]: 1", 3),
        ("? {}\n: \n  [[]]: \n", 3),
        ("[[[]]: 1]", 3),
        ("[[: ]: ]]", 3),
    ],
)
def test_a_collection_key_counts_the_mapping_around_it_against_the_depth_limit(api, text, depth):
    with pytest.raises(LimitError):
        api.loads(text, limits=Limits(depth=depth))
    if text != "[[: ]: ]]":  # not well formed once it is deep enough to be read
        api.loads(text, limits=Limits(depth=depth + 1))


@pytest.mark.parametrize("sort_keys", [False, True])
@pytest.mark.parametrize("name", ["Literal", "Folded", "SingleQuoted", "DoubleQuoted", "Plain"])
def test_a_style_wrapper_made_without_its_constructor_is_a_type_error(api, name, sort_keys):
    kind = getattr(oneyaml, name)
    unset = kind.__new__(kind)
    wrong = kind.__new__(kind)
    object.__setattr__(wrong, "value", 5)
    for value in (unset, wrong):
        with pytest.raises(TypeError, match=f"type {name} is not YAML serializable"):
            oneyaml.dumps([value], sort_keys=sort_keys)


@pytest.mark.parametrize("name", ["Flow", "Block"])
def test_a_collection_wrapper_with_nothing_in_it_is_a_type_error(api, name):
    kind = getattr(oneyaml, name)
    for sort_keys in (False, True):
        with pytest.raises(TypeError, match=f"type {name} is not YAML serializable"):
            oneyaml.dumps([kind.__new__(kind)], sort_keys=sort_keys)

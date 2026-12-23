"""Keys of a caller's own types, keys that hold aliases or numbers past a double, and views
inside other values."""

import pickle

import pytest

import oneyaml
from oneyaml import FrozenMapping, Tagged, YAMLError, parse
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel.scalarstring import LiteralScalarString

INF = float("inf")


# ---- keys that hold aliases ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, key",
    [
        ("x: &x 1\n? [*x]\n: v\n", ("x", (1,))),
        ("? [&x 1, *x]\n: v\n", ((1, 1),)),
        ("x: &x {a: 1}\n? {b: *x}\n: v\n", ("x", FrozenMapping({"b": FrozenMapping({"a": 1})}))),
    ],
)
def test_the_keys_of_a_mapping_may_hold_aliases(api, text, key):
    doc = parse(text)
    assert tuple(doc.keys()) == key
    assert doc[key[-1]] == "v"


def test_aliases_inside_keys_are_charged_to_one_budget(api):
    keys = "".join(f"? [{i}, *x, *x, *x, *x]\n: v\n" for i in range(20))
    doc = parse(
        "x: &x [1, 1, 1, 1, 1, 1, 1, 1]\n" + keys,
        limits=oneyaml.Limits(alias_nodes=(0, 100)),
    )
    with pytest.raises(YAMLError) as caught:
        list(doc.keys())
    assert caught.value.category == "limit"


# ---- views inside other values ---------------------------------------------------------------


@pytest.mark.parametrize(
    "wrap",
    [
        lambda v: [v],
        lambda v: {"q": v},
        lambda v: (1, {"q": [v]}),
        lambda v: Tagged("!o", [v]),
        lambda v: [LiteralScalarString("a\n"), v],
        lambda v: [v, LiteralScalarString("a\n")],
    ],
)
@pytest.mark.parametrize("source", ["a: !t {b: 1}\n", "a: !t [1, 2]\n", "a: {b: [1]}\n"])
def test_a_view_inside_a_value_is_written_as_its_value(api, source, wrap):
    view = parse(source)["a"]
    assert oneyaml.dumps(wrap(view)) == oneyaml.dumps(wrap(view.to_python()))
    assert oneyaml.dumps_all([wrap(view)]) == oneyaml.dumps_all([wrap(view.to_python())])


def test_a_document_inside_a_value(api):
    doc = parse("!t {b: 1}\n")
    assert oneyaml.dumps([doc]) == "- !t\n  b: 1\n"


# ---- floats past a double as keys ------------------------------------------------------------


@pytest.mark.parametrize(
    "written, canonical",
    [
        ("1e400", "1.0e+400"),
        ("-1.50E+400", "-1.5e+400"),
        (".0015e403", "1.5e+400"),
        ("00012e400", "1.2e+401"),
        ("-12.30e-400", "-1.23e-399"),
        ("!!float 1" + "0" * 400, "1.0e+400"),
    ],
)
def test_copy_and_move_keep_a_number_past_a_double(api, written, canonical):
    doc = parse(f"m: {{{written}: [{written}]}}\n")
    doc.patch([{"op": "copy", "from": "/m", "path": "/c"}])
    assert str(doc).endswith(f"c:\n  {canonical}:\n    - {canonical}\n")
    doc = parse(f"m:\n  k: {{{written}: 1}}\n")
    doc.patch([{"op": "move", "from": "/m/k", "path": "/n"}])
    assert f"{canonical}: 1" in str(doc) or str(doc).endswith(f"n: {{{written}: 1}}\n")


def test_copy_keeps_three_keys_apart(api):
    doc = parse("m: {1e400: a, 2e400: b, .inf: c}\n")
    doc.patch([{"op": "copy", "from": "/m", "path": "/w"}])
    assert str(doc).endswith("w:\n  1.0e+400: a\n  2.0e+400: b\n  .inf: c\n")


@pytest.mark.parametrize(
    "written, asked",
    [("1e400", INF), ("-1e400", -INF), ("1e-400", 0.0), ("!!float 1e400", INF)],
)
def test_a_float_does_not_name_a_key_past_a_double(api, written, asked):
    doc = parse(f"{written}: a\nb: 1\n")
    assert asked not in doc
    with pytest.raises(KeyError):
        doc[asked]
    with pytest.raises(KeyError):
        del doc[asked]


def test_infinity_names_the_infinite_key_beside_larger_ones(api):
    doc = parse("1e400: a\n.inf: c\n-1e400: d\n")
    assert doc[INF] == "c"
    doc[INF] = "e"
    assert str(doc) == "1e400: a\n.inf: e\n-1e400: d\n"


def test_the_keys_a_mapping_lists_name_their_entries(api):
    doc = parse("m: {1e400: a, 2e400: b, .inf: c}\n")
    view = doc["m"]
    keys = list(view)
    assert [view[k] for k in keys] == ["a", "b", "c"]
    assert len(set(keys)) == 3 and keys[2] == INF
    assert pickle.loads(pickle.dumps(keys)) == keys
    del view[keys[1]]
    assert str(doc) == "m: {1e400: a, .inf: c}\n"
    view = doc["m"]
    view[keys[1]] = "z"
    assert str(doc) == "m: {1e400: a, .inf: c, 2.0e+400: z}\n"


def test_a_pointer_names_a_key_past_a_double_by_its_text(api):
    doc = parse("1e400: {x: 1}\n.inf: {x: 2}\n")
    assert doc.at("/1e400/x") == 1
    assert doc.at("/1e400") == {"x": 1}
    assert doc.locate("/1e400/x").line == 1


def test_a_patch_test_tells_a_larger_key_from_infinity(api):
    doc = parse("m: {1e400: a}\n")
    with pytest.raises(oneyaml.PatchError) as caught:
        doc.patch([{"op": "test", "path": "/m", "value": {INF: "a"}}])
    assert caught.value.category == "patch-test"


# ---- broken Tagged and FrozenMapping objects -------------------------------------------------


def _unset_tag():
    node = Tagged("!t", [1])
    Tagged.tag.__delete__(node)
    return node


def _unset_value():
    node = Tagged("!t", [1])
    Tagged.value.__delete__(node)
    return node


def _number_tag():
    node = Tagged("!t", [1])
    object.__setattr__(node, "tag", 1)
    return node


def _no_entries():
    mapping = FrozenMapping({1: 2})
    del mapping._items
    return mapping


def _list_entries():
    mapping = FrozenMapping({1: 2})
    mapping._items = [1]
    return mapping


BROKEN = [
    lambda: Tagged.__new__(Tagged),
    lambda: FrozenMapping.__new__(FrozenMapping),
    _unset_tag,
    _unset_value,
    _no_entries,
    _list_entries,
]


@pytest.mark.parametrize("make", [*BROKEN, _number_tag])
def test_a_broken_value_is_refused_by_an_edit(api, make):
    doc = parse("a: 1\n")
    with pytest.raises(TypeError):
        doc["a"] = make()
    with pytest.raises(TypeError):
        doc.patch([{"op": "add", "path": "/b", "value": [make()]}])
    assert str(doc) == "a: 1\n"


@pytest.mark.parametrize("make", BROKEN)
def test_a_broken_value_is_refused_by_the_pyyaml_dump(api, make):
    with pytest.raises(TypeError):
        pyyaml.dump(make())

"""Floats a double cannot hold: written, listed, looked up and loaded. Repeated keys under the
load options.
Every test runs on both backends."""

from __future__ import annotations

import copy
import io
import pickle

import pytest

import oneyaml
from oneyaml import FrozenMapping, Limits, Tagged, YAMLError
from oneyaml._types import WideFloat
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML

WIDE = "1e400: a\n2e400: b\n-1e400: c\n1e-400: d\n"


def wide_keys():
    return list(oneyaml.parse(WIDE))


def exact(keys):
    return [k.exact for k in keys]


@pytest.mark.parametrize("sort_keys", [False, True])
def test_a_wide_float_is_dumped_as_its_number(api, sort_keys):
    keys = wide_keys()
    text = oneyaml.dumps({k: k for k in keys}, sort_keys=sort_keys)
    assert "inf" not in text
    back = oneyaml.parse(text)
    assert exact(back) == exact(sorted(keys) if sort_keys else keys)
    assert oneyaml.dumps([keys[0]]) == "- 1.0e+400\n"
    assert oneyaml.dumps(Tagged("!t", keys[1])) == "!t 2.0e+400\n"


EDITS = {
    "key": lambda d, k: d.__setitem__(k, 1),
    "value": lambda d, k: d.__setitem__("v", k),
    "inside a value": lambda d, k: d.__setitem__("v", [{k: k}]),
    "inside a key": lambda d, k: d.insert(0, (k,), 1),
    "at a position": lambda d, k: d.insert(0, k, 1),
    "styled": lambda d, k: d.__setitem__("v", oneyaml.Flow([k])),
    "patch": lambda d, k: d.patch([{"op": "add", "path": "/v", "value": [k]}]),
}


@pytest.mark.parametrize("edit", EDITS)
def test_a_wide_float_is_written_into_a_document_as_its_number(api, edit):
    key = wide_keys()[0]
    doc = oneyaml.parse("a: 0\n")
    EDITS[edit](doc, key)
    assert "1.0e+400" in str(doc)
    assert "inf" not in str(doc)


COLLECTION_KEYS = [
    "? [1e400]\n: 1\n",
    "? [1e400]\n: 1\n? [2e400]\n: 2\n? [.inf]\n: 3\n",
    "? {a: 1e400}\n: 1\n? {a: 1e-400}\n: 2\n? {a: 0.0}\n: 3\n",
    "? {1e400: a, 2e400: b}\n: 1\n",
    "? !t [[-1e400]]\n: 1\n",
    "x: &x 1e400\n? [*x, {k: *x}]\n: 1\n",
    "x: &x [1e400]\n? *x\n: 1\n",
]


@pytest.mark.parametrize("text", COLLECTION_KEYS)
def test_a_listed_key_finds_its_entry(api, text):
    doc = oneyaml.parse(text)
    keys = list(doc)
    assert len(set(keys)) == len(keys)
    for n, key in enumerate(keys):
        assert key in doc
        doc[key]
        if key != "x":
            doc[key] = 10 + n
            assert doc[key] == 10 + n
    assert list(doc) == keys


def test_a_listed_key_holds_the_exact_number(api):
    (key,) = oneyaml.parse("? [1e400, {a: 2e400}]\n: 1\n")
    assert key[0].exact == "1.0e+400"
    assert key[1]["a"].exact == "2.0e+400"
    doc = oneyaml.parse("? {1e400: a}\n: 1\n")
    (key,) = doc
    assert exact(key) == ["1.0e+400"]
    assert doc.at("") is not None
    assert key != FrozenMapping({float("inf"): "a"})


@pytest.mark.parametrize("small", [".inf", "0.0"])
def test_each_document_judges_its_own_float_keys(api, small):
    wide = "1e999" if small == ".inf" else "1e-999"
    text = f"- {wide}\n- {{{small}: 1}}\n---\n{small}: {wide}\n---\n- {small}: {wide}\n"
    assert len(api.loads_all(text, limits=Limits())) == 3
    with pytest.raises(YAMLError) as info:
        api.loads(f"[{small}, {wide}, {{{wide}: 1}}]")
    assert info.value.category == "limit"


@pytest.mark.parametrize(
    "options", [{"parse_float": str}, {"tags": {"!k": str}}], ids=["float", "tags"]
)
def test_the_first_repeated_key_is_the_one_reported(api, options):
    with pytest.raises(YAMLError) as info:
        api.loads("a: 1\nb: {c: 1, c: 2}\nd: 1\nd: 2\nd: 3\na: 2\n", **options)
    assert (info.value.category, info.value.line) == ("duplicate-key", 2)
    with pytest.raises(YAMLError) as info:
        api.loads("a: 1\nb: 2\nb: 3\na: 4\n", **options)
    assert (info.value.category, info.value.line) == ("duplicate-key", 3)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (float("inf"), "1\nevil: 1"),
        (float("inf"), "1e400 "),
        (float("inf"), "1_0e400"),
        (float("inf"), "\u0661e400"),
        (float("inf"), "inf"),
        (float("inf"), "3"),
        (float("inf"), "-1e400"),
        (1.5, "3"),
        (1.5, "1.5"),
        (0.0, "0.0"),
        (0.0, "0e400"),
        (0.0, "1e400"),
    ],
)
def test_a_wide_float_is_only_its_own_number(value, text):
    with pytest.raises(ValueError):
        WideFloat(value, text)


def test_a_long_text_that_is_no_number_is_refused():
    for text in ("0" * 100_000 + "x", "1" * 100_000 + "e", "." * 100_000):
        with pytest.raises(ValueError):
            WideFloat(0.0, text)


def test_a_wide_float_cannot_be_changed_but_can_be_copied():
    wide = WideFloat(float("inf"), "+10e399")
    with pytest.raises(AttributeError):
        wide.exact = "1\nevil: 1"
    with pytest.raises(AttributeError):
        del wide.exact
    for other in (copy.copy(wide), copy.deepcopy(wide), pickle.loads(pickle.dumps(wide))):
        assert type(other) is WideFloat and other == wide and other.exact == "1.0e+400"
    assert WideFloat(-0.0, "-1e-400").exact == "-1.0e-400"


def ruamel_dump(data):
    out = io.StringIO()
    YAML().dump(data, out)
    return out.getvalue()


@pytest.mark.parametrize("dump", [ruamel_dump, pyyaml.dump, pyyaml.safe_dump])
def test_the_compat_modules_write_the_number(api, dump):
    keys = wide_keys()
    for data in ({k: "v" for k in keys}, {"v": keys}, [keys[0]]):
        text = dump(data)
        assert "inf" not in text and "python" not in text
        assert "1.0e+400" in text
    # PyYAML sorts the keys of a mapping.
    assert sorted(exact(oneyaml.parse(dump({k: "v" for k in keys})))) == sorted(exact(keys))


# PyPy gives equal floats one identity: a float written plainly must not be taken for the
# one past a double that reads as the same value.
TWINS = [
    "- 1.0e+999\n- {.inf: 1}\n",
    "- 1.0e-999\n- &k 0.0\n- {*k : 1, b: {0.0: 2}}\n",
    "a: !!float '-1.0e+999'\nb: {-.inf: 1, c: 2}\n",
]


@pytest.mark.parametrize("text", TWINS, ids=["plain", "alias", "tagged"])
def test_a_float_is_not_taken_for_an_equal_one_past_a_double(api, text):
    value = api.loads(text)
    assert oneyaml.parse(text).to_python() == value
    assert api.loads(text, merge_keys=True) == value
    assert pyyaml.safe_load(text) == value


def test_a_merge_does_not_hide_which_key_is_past_a_double(api):
    text = "- 1e-999\n- &m {x: 1}\n- {<<: *m, 0.0: 2}\n"
    assert api.loads(text, merge_keys=True)[2] == {"x": 1, 0.0: 2}
    with pytest.raises(YAMLError) as info:
        api.loads("- &m {x: 1}\n- {<<: *m, 1e-999: 2}\n", merge_keys=True)
    assert (info.value.category, info.value.line) == ("limit", 2)

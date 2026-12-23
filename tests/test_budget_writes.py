"""Every way of writing into a document is held to the limits, and a refused one changes nothing."""

import io
import json

import pytest

import oneyaml
from oneyaml import LimitError, Limits, PatchError
from oneyaml._pure._prepare import prepare
from oneyaml._styles import StyledStr
from oneyaml.compat.ruamel import YAML

LONG = "x" * 300
SMALL = Limits(alias_bytes=(0, 2000))
ALIASED = f"a: &a {LONG}\nb: [" + ", ".join(["*a"] * 40) + "]\n"
# Entries of a mapping, each an alias.
MAPPED = f"a: &a {LONG}\nm: {{" + ", ".join(f"k{i}: *a" for i in range(40)) + "}\n"


def refused(doc, write):
    """``write`` is refused by a limit and leaves ``doc`` as it was."""
    before = str(doc)
    with pytest.raises((LimitError, PatchError)) as err:
        write(doc)
    assert err.value.category == "limit"
    assert str(doc) == before


READS_AS_ONE = {
    "extend with a view": ("b", lambda d: d["c"].extend(d["b"])),
    "add a view in place": ("b", lambda d: d["c"].__iadd__(d["b"])),
    "update with a view": ("m", lambda d: d["n"].update(d["m"])),
    "update with a document's mapping": ("m", lambda d: d.update(d["m"])),
    "reverse": ("b", lambda d: d["b"].reverse()),
    "pop a sequence": ("b", lambda d: d.pop("b")),
    "pop a mapping": ("m", lambda d: d.pop("m")),
    "popitem": ("b", lambda d: d.popitem()),
}


@pytest.mark.parametrize("part, write", READS_AS_ONE.values(), ids=READS_AS_ONE)
def test_what_one_call_reads_is_counted_together(api, part, write):
    source = (ALIASED if part == "b" else MAPPED) + "c: []\nn: {}\n"
    if write is READS_AS_ONE["popitem"][1]:
        source = ALIASED
    refused(oneyaml.parse(source, limits=SMALL), write)
    # With room for it the same call goes through.
    write(oneyaml.parse(source))


BIG = {
    "input_size": ["y" * 100] * 5,
    "scalar_size": ["y", "y" * 100],
    "depth": [[[[[1]]]]],
}
LIMITED = {
    "input_size": Limits(input_size=200),
    "scalar_size": Limits(scalar_size=50),
    "depth": Limits(depth=4),
}
OPS = lambda v: [{"op": "add", "path": "/k", "value": v}]  # noqa: E731
TAKES = {
    "patch of JSON text": ("a: 1\n", lambda d, v: d.patch(json.dumps(OPS(v)))),
    "patch of JSON bytes": ("a: 1\n", lambda d, v: d.patch(json.dumps(OPS(v)).encode())),
    "patch of an iterator": ("a: 1\n", lambda d, v: d.patch(iter(OPS(v)))),
    "merge of JSON text": ("a: 1\n", lambda d, v: d.merge_patch(json.dumps({"k": v}))),
    "merge into nothing": ("# c\n", lambda d, v: d.merge_patch({"k": v})),
    "merge of text into nothing": ("# c\n", lambda d, v: d.merge_patch(json.dumps({"k": v}))),
    "first key": ("# c\n", lambda d, v: d.__setitem__("k", v)),
    "first update": ("# c\n", lambda d, v: d.update({"j": 1, "k": v})),
    "first setdefault": ("# c\n", lambda d, v: d.setdefault("k", v)),
    "first insert": ("# c\n", lambda d, v: d.insert(0, "k", v)),
    "update": ("a: 1\n", lambda d, v: d.update({"j": 1, "k": v})),
    "extend": ("a: []\n", lambda d, v: d["a"].extend([1, v])),
}


@pytest.mark.parametrize("limit", LIMITED)
@pytest.mark.parametrize("source, write", TAKES.values(), ids=TAKES)
def test_a_value_past_a_limit_is_refused_whole(api, source, write, limit):
    doc = oneyaml.parse(source, limits=LIMITED[limit])
    refused(doc, lambda d: write(d, BIG[limit]))


def test_patch_text_longer_than_the_input_limit_is_refused(api):
    doc = oneyaml.parse("a: 1\n", limits=Limits(input_size=64))
    refused(doc, lambda d: d.patch("[" + " " * 64 + "]"))
    refused(doc, lambda d: d.merge_patch("{" + " " * 64 + "}"))


def test_a_copy_asked_for_in_patch_text_is_charged(api):
    ops = [{"op": "copy", "from": "/b", "path": "/c"}]
    refused(oneyaml.parse(ALIASED, limits=SMALL), lambda d: d.patch(json.dumps(ops)))


@pytest.mark.parametrize("source", ["# c\n", "a: 1\n"], ids=["into nothing", "into a mapping"])
def test_a_view_of_aliases_brought_from_another_document_is_charged(api, source):
    other = oneyaml.parse(ALIASED, limits=SMALL)
    doc = oneyaml.parse(source)
    refused(doc, lambda d: d.merge_patch({"k": other["b"]}))
    refused(doc, lambda d: d.update({"k": other["b"]}))
    refused(doc, lambda d: d.__setitem__("k", other["b"]))


MERGED = {
    "merged keys": f"a: &a {{k: {LONG}}}\nb:\n" + "- <<: *a\n" * 40,
    "long dates": f"a: &a 2001-12-14T21:59:43.{'1' * 300}\nb:\n" + "- *a\n" * 40,
}


@pytest.mark.parametrize("typ", ["rt", "safe"])
@pytest.mark.parametrize("text", MERGED.values(), ids=MERGED)
def test_dates_and_merged_keys_of_a_ruamel_tree_are_charged(api, typ, text):
    y = YAML(typ=typ)
    y.limits = SMALL
    with pytest.raises(Exception, match="limit|alias|expand"):
        y.load(text)
    y.limits = Limits()
    out = io.StringIO()
    y.dump(y.load(text), out)
    assert out.getvalue()


WRAPPED = {
    "plain": lambda s: s,
    "literal": oneyaml.Literal,
    "single-quoted": oneyaml.SingleQuoted,
    "kept plain": oneyaml.Plain,
}


@pytest.mark.parametrize("wrap", WRAPPED.values(), ids=WRAPPED)
def test_a_shared_string_costs_the_same_however_it_is_to_be_written(api, wrap):
    shared = [wrap(LONG)]
    doc = oneyaml.parse("a: 1\n", limits=SMALL)
    refused(doc, lambda d: d.__setitem__("k", [shared] * 40))


def test_a_string_already_marked_with_its_style_is_charged_as_text():
    marked = StyledStr(LONG)
    marked.hint = ":"
    shared = [marked]
    with pytest.raises(LimitError):
        prepare([shared] * 40, SMALL)

"""A string an edit writes is quoted where a YAML 1.1 reader would take it for something else,
unless it takes the place of a plain string that is such text itself. Every case runs on both
backends."""

from __future__ import annotations

import importlib
import io

import pytest

import oneyaml
from oneyaml import DoubleQuoted, Flow, Plain, SingleQuoted, Tagged, _api
from oneyaml._pure import _write
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML


def put(key, value):
    return lambda d: d.__setitem__(key, value)


def patch(*ops):
    return lambda d: d.patch(list(ops))


def op(kind, path, **more):
    return {"op": kind, "path": path, **more}


CASES = {
    # A new string, wherever it goes.
    "set": ("a: se\n", put("a", "no"), "a: 'no'\n"),
    "set a time": ("a: x\n", put("a", "12:30"), "a: '12:30'\n"),
    "set a date": ("a: x\n", put("a", "2024-05-01"), "a: '2024-05-01'\n"),
    "set over an integer": ("a: 1\n", put("a", "1_000"), "a: '1_000'\n"),
    "set over a null": ("a: ~\n", put("a", "off"), "a: 'off'\n"),
    "set an empty value": ("a:\n", put("a", "off"), "a: 'off'\n"),
    "new key and value": ("a: 1\n", put("yes", "y"), "a: 1\n'yes': 'y'\n"),
    "new entry in flow": ("{a: 1}\n", put("on", "y"), "{a: 1, 'on': 'y'}\n"),
    "key at a position": ("a: 1\n", lambda d: d.insert(0, "no", "n"), "'no': 'n'\na: 1\n"),
    "append": ("- a\n", lambda d: d.append("12:30"), "- a\n- '12:30'\n"),
    "append in flow": ("[a]\n", lambda d: d.append("on"), "[a, 'on']\n"),
    "insert an item": ("- a\n", lambda d: d.insert(0, "on"), "- 'on'\n- a\n"),
    "extend": ("- a\n", lambda d: d.extend(["on", "b"]), "- a\n- 'on'\n- b\n"),
    "new collection": (
        "a: yes\n",
        put("a", {"no": ["on", "x", 1, True, None]}),
        "a:\n  'no':\n    - 'on'\n    - x\n    - 1\n    - true\n    - null\n",
    ),
    "patch add": ("a: 1\n", patch(op("add", "/b", value="no")), "a: 1\nb: 'no'\n"),
    "patch replace": ("a: se\n", patch(op("replace", "/a", value="no")), "a: 'no'\n"),
    "merge patch": (
        "a: se\n",
        lambda d: d.merge_patch({"a": "no", "on": "off"}),
        "a: 'no'\n'on': 'off'\n",
    ),
    "flow wrapper": ("a: x\n", put("a", Flow(["no"])), "a: ['no']\n"),
    "plain wrapper": ("a: x\n", put("a", Plain("no")), "a: no\n"),
    "plain wrapper over quotes": ("a: 'x'\n", put("a", Plain("no")), "a: no\n"),
    "plain wrapper beside quotes": ("- 'q'\n", lambda d: d.append(Plain("on")), "- 'q'\n- on\n"),
    "plain wrapper in a new collection": (
        "a: x\n",
        put("a", [Plain("no"), "on"]),
        "a:\n  - no\n  - 'on'\n",
    ),
    # A patch is data: it takes no styles.
    "plain wrapper in a patch": (
        "a: x\n",
        patch(op("add", "/b", value=Plain("12:30"))),
        "a: x\nb: '12:30'\n",
    ),
    # Core reads this as a boolean, so it cannot be written plain.
    "plain wrapper that cannot be": ("a: x\n", put("a", Plain("true")), "a: 'true'\n"),
    "single quoted wrapper": ("a: yes\n", put("a", SingleQuoted("no")), "a: 'no'\n"),
    "double quoted wrapper": ("a: yes\n", put("a", DoubleQuoted("no")), 'a: "no"\n'),
    "a YAML 1.1 directive": (
        "%YAML 1.1\n---\na: x\n",
        put("a", "no"),
        "%YAML 1.1\n---\na: 'no'\n",
    ),
    # The one exception: the string replaced is such text too, and plain.
    "over such text": ("a: yes\n", put("a", "no"), "a: no\n"),
    "over a date": ("a: 2024-05-01\n", put("a", "12:30"), "a: 12:30\n"),
    "over such text in flow": ("[yes]\n", put(0, "no"), "[no]\n"),
    "over an anchored one": ("a: &x yes\n", put("a", "no"), "a: &x no\n"),
    "patch over such text": ("a: yes\n", patch(op("replace", "/a", value="no")), "a: no\n"),
    "merge over such text": (
        "a: yes\n",
        lambda d: d.merge_patch({"a": "no", "b": "off"}),
        "a: no\nb: 'off'\n",
    ),
    "plain wrapper over such text": ("a: yes\n", put("a", Plain("no")), "a: no\n"),
    "collection over such text": ("a: yes\n", put("a", ["no"]), "a:\n  - 'no'\n"),
    # What is not "such text" gives no exception.
    "over a tagged one": ("a: !x yes\nb: 0\n", put("b", "no"), "a: !x yes\nb: 'no'\n"),
    "a string tag stays": ("a: !!str yes\n", put("a", "no"), "a: !!str 'no'\n"),
    "a custom tag stays": ("a: !t yes\n", put("a", "no"), "a: !t 'no'\n"),
    "patch replace under a tag": (
        "a: !t x\n",
        patch(op("replace", "/a", value="no")),
        "a: !t 'no'\n",
    ),
    "patch add under a tag": ("a: !t x\n", patch(op("add", "/a", value="no")), "a: !t 'no'\n"),
    "over a double-quoted one, the other plain": (
        'a: "x"\nb: se\n',
        put("b", "no"),
        "a: \"x\"\nb: 'no'\n",
    ),
    "the quote of a sibling": ('n: "Kari"\nk: 5\n', put("z", "no"), 'n: "Kari"\nk: 5\nz: "no"\n'),
    "an anchored sibling decides": ('- &a "q"\n', lambda d: d.append("no"), '- &a "q"\n- "no"\n'),
    "a tagged sibling does not": ('- !t "q"\n', lambda d: d.append("no"), "- !t \"q\"\n- 'no'\n"),
    "nor one tagged as a string": (
        '- !!str "q"\n',
        lambda d: d.append("no"),
        "- !!str \"q\"\n- 'no'\n",
    ),
    "over a single-quoted one": ("a: 'yes'\n", put("a", "no"), "a: 'no'\n"),
    "over a double-quoted one": ('a: "yes"\n', put("a", "no"), 'a: "no"\n'),
    "over a block scalar": ("a: |-\n  yes\n", put("a", "no"), "a: |-\n  no\n"),
    "a non-string": ("a: yes\n", put("a", 12), "a: 12\n"),
    "a tagged value": ("a: x\n", put("a", Tagged("!t", "no")), "a: !t no\n"),
    # The target of a move is a new key, also when the move stays inside one mapping.
    "rename of such text": (
        "yes: 1\n",
        patch(op("move", "/no", **{"from": "/yes"})),
        "'no': 1\n",
    ),
    "rename": ("a: 1\n", patch(op("move", "/no", **{"from": "/a"})), "'no': 1\n"),
    "rename of a quoted key": (
        "'yes': 1\n",
        patch(op("move", "/no", **{"from": "/yes"})),
        "'no': 1\n",
    ),
    "move to another mapping": (
        "no: 1\nm:\n  z: 2\n",
        patch(op("move", "/m/no", **{"from": "/no"})),
        "m:\n  z: 2\n  'no': 1\n",
    ),
    "copy to a new key": (
        "a: 1\n",
        patch(op("copy", "/no", **{"from": "/a"})),
        "a: 1\n'no': 1\n",
    ),
    # Copy and move keep the text as written.
    "copy plain": ("a: no\nb: x\n", patch(op("copy", "/b", **{"from": "/a"})), "a: no\nb: no\n"),
    "move plain": ("a: no\nb: 1\n", patch(op("move", "/c", **{"from": "/a"})), "b: 1\nc: no\n"),
    "copy double-quoted": (
        'a: "no"\nb: yes\n',
        patch(op("copy", "/b", **{"from": "/a"})),
        'a: "no"\nb: "no"\n',
    ),
    "copy single-quoted": (
        "a: 'no'\nb: yes\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: 'no'\nb: 'no'\n",
    ),
    "copy a collection": (
        "a: {no: on, q: '12:30'}\nb: x\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: {no: on, q: '12:30'}\nb:\n  no: on\n  q: '12:30'\n",
    ),
    # What is copied or moved is written as it was.
    "copy a plain URL into flow": (
        "a: http://x\nb: [1]\n",
        patch(op("copy", "/b/0", **{"from": "/a"})),
        "a: http://x\nb: [http://x, 1]\n",
    ),
    "copy an empty block scalar": (
        "a: >-\nz: 1\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: >-\nz: 1\nb: >-\n",
    ),
    "move a collection to a new key": (
        'yes: {"on": 1}\n',
        patch(op("move", "/on", **{"from": "/yes"})),
        "'on':\n  \"on\": 1\n",
    ),
    "a moved entry is no neighbour": (
        'c: 2\n"a": 1\n',
        patch(op("move", "/no", **{"from": "/a"})),
        "c: 2\n'no': 1\n",
    ),
    "a moved entry is no neighbour in flow": (
        '{c: 2, "a": 1}\n',
        patch(op("move", "/no", **{"from": "/a"})),
        "{c: 2, 'no': 1}\n",
    ),
    "copy under a custom tag": (
        "a: !t yes\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: !t yes\nb: !t yes\n",
    ),
    "copy a tagged number": (
        "a: !Square 2.0\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: !Square 2.0\nb: !Square 2.0\n",
    ),
    "copy a string tag": (
        "a: !!str 1\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: !!str 1\nb: !!str 1\n",
    ),
    "copy an empty tagged value": (
        "a: !t\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: !t\nb: !t\n",
    ),
    "copy a number as spelled": (
        "a: 0x1F\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: 0x1F\nb: 0x1F\n",
    ),
    "copy a null as spelled": (
        "a: ~\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: ~\nb: ~\n",
    ),
    "copy a tagged block scalar": (
        "a: !t |-\n  no\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: !t |-\n  no\nb: !t |-\n  no\n",
    ),
    "copy a block scalar over a value": (
        "a: |-\n  no\nb: 1\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "a: |-\n  no\nb: |-\n  no\n",
    ),
    "a block scalar into flow": (
        'a:\n  "k": !t 0x1F\n  n: |-\n    no\nb: [1]\n',
        patch(op("copy", "/b/0", **{"from": "/a"})),
        'a:\n  "k": !t 0x1F\n  n: |-\n    no\nb: [{"k": !t 0x1F, n: \'no\'}, 1]\n',
    ),
    "copy nested spellings": (
        "a: {\"no\": 'on', n: {on: \"off\", z: !t 1.50, 'y': [yes, \"yes\", 'yes']}}\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        (
            "a: {\"no\": 'on', n: {on: \"off\", z: !t 1.50, 'y': [yes, \"yes\", 'yes']}}\n"
            "b:\n  \"no\": 'on'\n  n:\n    on: \"off\"\n    z: !t 1.50\n    'y':\n"
            "      - yes\n      - \"yes\"\n      - 'yes'\n"
        ),
    ),
    "copy under a declared tag handle": (
        "%TAG !e! tag:e,2000:\n---\na: !e!x yes\n",
        patch(op("copy", "/b", **{"from": "/a"})),
        "%TAG !e! tag:e,2000:\n---\na: !e!x yes\nb: !<tag:e,2000:x> yes\n",
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_an_edit_quotes_what_a_yaml_1_1_reader_would_misread(api, case):
    source, edit, expected = CASES[case]
    doc = oneyaml.parse(source)
    edit(doc)
    assert str(doc) == expected


def test_a_collection_written_as_a_key_is_quoted_inside(api):
    doc = oneyaml.parse("a: 0\n")
    doc["a"] = {("no",): "off"}
    # The backends lay a collection key out differently.
    assert "'no'" in str(doc) and "'off'" in str(doc)


# A new string that could be plain takes no quotes a sibling needs; one that must be quoted takes
# the quote character of the nearest sibling, needed or not.
SIBLINGS = {
    "after a needed quote": ("country: 'no'\n", put("city", "Oslo"), "country: 'no'\ncity: Oslo\n"),
    "a quoted number": ('- "3.8"\n', lambda d: d.append("x"), '- "3.8"\n- x\n'),
    "next to a choice": (
        "- 'Kari'\n- 'no'\n",
        lambda d: d.append("Ola"),
        "- 'Kari'\n- 'no'\n- 'Ola'\n",
    ),
    "the nearest before decides": (
        "- 'Kari'\n- a\n- 'no'\n",
        lambda d: d.append("b"),
        "- 'Kari'\n- a\n- 'no'\n- b\n",
    ),
    "then those after": (
        "- 'no'\n- 'Kari'\n",
        lambda d: d.insert(1, "x"),
        "- 'no'\n- 'x'\n- 'Kari'\n",
    ),
    "at the front": (
        "- 'no'\n- 'Kari'\n",
        lambda d: d.insert(0, "x"),
        "- 'x'\n- 'no'\n- 'Kari'\n",
    ),
    "in flow": ("['a: b']\n", lambda d: d.append("c"), "['a: b', c]\n"),
    "keys": ("'on': 'off'\n", put("city", "Oslo"), "'on': 'off'\ncity: Oslo\n"),
    "a key at a position": ("'on': 1\n", lambda d: d.insert(0, "a", 2), "a: 2\n'on': 1\n"),
    "in a flow mapping": ("{'on': 'off'}\n", put("a", "b"), "{'on': 'off', a: b}\n"),
    "a new collection in flow": ("['no']\n", lambda d: d.append(["x"]), "['no', [x]]\n"),
    # It must be quoted anyway.
    "the sibling's quote character": (
        '- "3.8"\n',
        lambda d: d.append("3.9"),
        '- "3.8"\n- "3.9"\n',
    ),
    "the nearest quote character": (
        "- 'Kari'\n- \"no\"\n",
        lambda d: d.append("on"),
        '- \'Kari\'\n- "no"\n- "on"\n',
    ),
}


@pytest.mark.parametrize("case", SIBLINGS)
def test_a_new_string_takes_no_quotes_that_a_sibling_needs(api, case):
    source, edit, expected = SIBLINGS[case]
    doc = oneyaml.parse(source)
    edit(doc)
    assert str(doc) == expected


@pytest.mark.parametrize(("needed", "written"), [(15, "'x'"), (16, "x")])
def test_sixteen_siblings_are_looked_at(api, needed, written):
    doc = oneyaml.parse("- 'Kari'\n" + "- 'no'\n" * needed)
    doc.append("x")
    assert str(doc).endswith(f"\n- {written}\n")


# The new entry takes its quoting from its neighbours; what is inside a new collection does not.
NESTED = {
    "append a mapping": ("['x']\n", lambda d: d.append({"k": "s"}), "['x', {k: s}]\n"),
    "insert a list": ('["x"]\n', lambda d: d.insert(0, ["s", "no"]), "[[s, 'no'], \"x\"]\n"),
    "the key of the entry": ("{'a': 1}\n", put("c", {"k": "s"}), "{'a': 1, 'c': {k: s}}\n"),
    "values beside quotes": ("{a: 'x'}\n", put("c", {"k": ["s"]}), "{a: 'x', c: {k: [s]}}\n"),
    "in block": ("- 'x'\n", lambda d: d.append({"k": "s"}), "- 'x'\n- k: s\n"),
}


@pytest.mark.parametrize("case", NESTED)
def test_strings_inside_a_new_collection_copy_no_quotes(api, case):
    source, edit, expected = NESTED[case]
    doc = oneyaml.parse(source)
    edit(doc)
    assert str(doc) == expected


# A key and its value are one entry of the sixteen.
@pytest.mark.parametrize(("entries", "written"), [(15, "'x'"), (16, "x")])
def test_a_mapping_entry_counts_once(api, entries, written):
    doc = oneyaml.parse("a: 'Kari'\n" + "".join(f"k{i}:\n" for i in range(entries)))
    doc["z"] = "x"
    assert str(doc).endswith(f"\nz: {written}\n")


@pytest.mark.parametrize(("entries", "written"), [(15, "'z'"), (16, "z")])
def test_a_new_key_looks_at_the_keys_of_sixteen_entries(api, entries, written):
    doc = oneyaml.parse("'Kari': 0\n" + "".join(f"{i}: a\n" for i in range(entries)))
    doc["z"] = 0
    assert str(doc).endswith(f"\n{written}: 0\n")


@pytest.mark.parametrize(("between", "written"), [(14, "'x'"), (15, "x")])
def test_entries_after_a_position_fill_up_the_sixteen(api, between, written):
    # One entry before the position, then those after it, nearest first.
    doc = oneyaml.parse("- 1\n" + "- 1\n" * between + "- 'Kari'\n")
    doc.insert(1, "x")
    assert str(doc).startswith(f"- 1\n- {written}\n")


@pytest.mark.parametrize(
    "filler", ["- 1", "- true", "- ~", "- *k", "- [a]", "- !t a", "- !t 'a'", "-", "- |-\n  a"]
)
@pytest.mark.parametrize(("count", "written"), [(15, "'x'"), (16, "x")])
def test_a_sibling_that_never_decides_counts_too(api, filler, count, written):
    doc = oneyaml.parse("- &k 'Kari'\n" + f"{filler}\n" * count)
    doc.append("x")
    assert str(doc).endswith(f"\n- {written}\n")


@pytest.mark.parametrize(("before", "written"), [(15, "'x'"), (16, "x")])
def test_the_siblings_before_a_position_are_looked_at_first(api, before, written):
    # What follows the position is reached only if fewer than sixteen precede it.
    doc = oneyaml.parse("- 1\n" * before + "- 'Kari'\n")
    doc.insert(before, "x")
    assert f"- {written}\n- 'Kari'\n" in str(doc)


def test_the_siblings_tested_are_bounded(monkeypatch):
    monkeypatch.setattr(_api, "_impl", importlib.import_module("oneyaml._pure"))
    tested = []
    misread = _write.misread
    monkeypatch.setattr(_write, "misread", lambda s: tested.append(s) or misread(s))
    doc = oneyaml.parse("- 'no'\n" * 1000)
    tested.clear()
    doc.append("x")
    assert str(doc).endswith("\n- x\n")
    assert len(tested) <= 20


def test_the_ruamel_module_follows_the_same_rule(api):
    yaml = YAML()
    data = yaml.load("a: yes\nb: se\nl: [x]\n")
    data["a"] = "no"
    data["b"] = "no"
    data["l"].append("on")
    data["l"][0:1] = ["off"]
    data["off"] = 1
    out = io.StringIO()
    yaml.dump(data, out)
    assert out.getvalue() == "a: no\nb: 'no'\nl: ['off', 'on']\n'off': 1\n"


@pytest.mark.parametrize("text", ["no", "12:30", "2024-05-01", "1_000", "+0x1f", "<<", "="])
def test_dumps_and_edits_quote_the_same_text(api, text):
    doc = oneyaml.parse("a: x\n")
    doc["a"] = text
    assert str(doc) == "a: " + oneyaml.dumps([text])[2:]
    assert pyyaml.safe_load(str(doc)) == {"a": text}

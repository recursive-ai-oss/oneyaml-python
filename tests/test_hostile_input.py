"""Hostile and unusual input gets the same clean answer from both backends."""

from __future__ import annotations

import io

import pytest

import oneyaml
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML, ConstructorError
from oneyaml.compat.ruamel import YAMLError as RuamelYAMLError

DEEP = "[" * 250 + "]" * 250
BLOCK = "? " + "- " * 250 + "a\n: v\n"

# The text, and where a load refuses it: at the start of the outermost key.
DEEP_KEYS = {
    "block": (BLOCK, 1, 3),
    "flow": (DEEP + ": v\n", 1, 1),
    "later": ("a: 1\nb:\n  ? " + DEEP + "\n  : v\n", 3, 5),
    "mapping-inside": ("x:\n- ? " + "{" * 250 + "}" * 250 + "\n  : v\n", 2, 5),
    "alias": ("- &a " + DEEP + "\n- ? *a\n  : v\n", 2, 5),
}
# Faults a load meets after the deep key. A lossless document reads the whole text first, so it
# reports those instead.
LATER_FAULTS = {
    "before-the-depth-limit": ("{" * 20000, 1, 2),
    "before-a-syntax-error": ("{" * 9000 + "\n" * 5, 1, 2),
    "before-a-duplicate": ("{? " + DEEP + ": 1, a: 1, a: 2}\n", 1, 4),
}
LOADS = {
    "loads": oneyaml.loads,
    "pyyaml": pyyaml.safe_load,
    "ruamel-safe": lambda d: YAML(typ="safe").load(d),
}
DOCUMENTS = {
    "ruamel-rt": lambda d: YAML().load(d),
    "parse": lambda d: oneyaml.parse(d).to_python(),
}


def refusal(load, data):
    with pytest.raises(Exception) as info:
        load(data)
    e = info.value
    return e.category, e.line, e.column


@pytest.mark.parametrize("route", [*LOADS, *DOCUMENTS])
@pytest.mark.parametrize("name", DEEP_KEYS)
def test_a_key_nested_too_deeply_is_refused_where_it_starts(api, name, route):
    text, line, column = DEEP_KEYS[name]
    load = LOADS.get(route) or DOCUMENTS[route]
    assert refusal(load, text) == ("limit", line, column)


@pytest.mark.parametrize("route", LOADS)
@pytest.mark.parametrize("name", LATER_FAULTS)
def test_a_deep_key_is_refused_before_a_later_fault(api, name, route):
    text, line, column = LATER_FAULTS[name]
    assert refusal(LOADS[route], text) == ("limit", line, column)


def test_an_anchored_deep_key(api):
    text = "? &a " + DEEP + "\n: v\n"
    # A load refuses the finished key at its collection; a document at the node, anchor and all.
    assert refusal(oneyaml.loads, text) == ("limit", 1, 6)
    assert refusal(lambda d: oneyaml.parse(d).to_python(), text) == ("limit", 1, 3)


def test_a_fault_before_the_deep_key_comes_first(api):
    text = "{a: 1, a: 2, " + DEEP + ": 3}\n"
    assert refusal(oneyaml.loads, text) == ("duplicate-key", 1, 8)


# The text before a code unit that is not one, and where the error is: a byte order mark that
# starts a line of a document prefix takes no column.
BEFORE_BAD_BYTES = [
    ("\n\ufeff?{", 2, 3),
    ("a: 1\n...\n\ufeff?{", 3, 3),
    ("a: 1\n... # c\r\n\ufeff# d\r\n\ufeffab", 4, 3),
    ("# c\r\ufeff\ufeffab", 2, 3),
    ("a: 1\n\ufeff", 2, 1),
    ("a: 1\n\ufeff# cd", 2, 5),
    ("a: 1\n\ufeff--- ", 2, 5),
    # A mark that cannot begin a prefix is a character like any other.
    ("a: 1\n\ufeffb", 2, 3),
]
BAD_UNIT = {
    "utf-8": b"\xff",
    "utf-16-le": b"\x00\xd8x\x00",
    "utf-16-be": b"\xd8\x00\x00x",
    "utf-32-le": b"\x00\x00\x11\x00",
    "utf-32-be": b"\x00\x11\x00\x00",
}


@pytest.mark.parametrize("mark", ["", "\ufeff"], ids=["unmarked", "marked"])
@pytest.mark.parametrize("codec", BAD_UNIT)
@pytest.mark.parametrize(
    ("text", "line", "column"), BEFORE_BAD_BYTES, ids=[ascii(t) for t, _, _ in BEFORE_BAD_BYTES]
)
def test_the_column_of_an_encoding_error_skips_prefix_marks(api, text, line, column, codec, mark):
    # Without a mark the encoding shows in the first character, which must then be ASCII.
    if not mark and codec != "utf-8" and text.startswith("\n\ufeff"):
        text = "#\n" + text[1:]
    data = (mark + text).encode(codec) + BAD_UNIT[codec]
    for load in (api.loads_all, oneyaml.parse):
        assert refusal(load, data) == ("encoding", line, column)


@pytest.mark.parametrize("codec", ["utf-8", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_unsafe_mode_sees_python_tags_in_every_encoding(api, codec):
    data = "a: !!python/name:os.system x\n".encode(codec)
    with pytest.raises(ConstructorError, match="Python"):
        YAML(typ="unsafe").load(data)


# A line that starts with a byte order mark and holds no content is not part of the document
# before it, marker or not (YAML 1.2.2 productions 202 and 211).
MARK_LINES = [
    ("a: 1\n\ufeff# c\n", [{"a": 1}]),
    ("a: 1\n\ufeff", [{"a": 1}]),
    ("a: 1\n\ufeff  \n", [{"a": 1}]),
    ("- a\n\ufeff  # c\n# d\n\ufeff\n", [["a"]]),
    ("- \n\ufeff# c\n", [[None]]),
    ("? a\n\ufeff# c\n", [{"a": None}]),
    ("?\r\ufeff#[*", [{None: None}]),
    ("a: |\n  x\n\ufeff# c\n", [{"a": "x\n"}]),
    ("--- \n\ufeff# c\n", [None]),
    ("a:\n\ufeff# c\n--- b\n", [{"a": None}, "b"]),
    ("a:\n\ufeff\n...\nb\n", [{"a": None}, "b"]),
    ("&x\n\ufeff# c\n", [None]),
]


@pytest.mark.parametrize(("text", "values"), MARK_LINES, ids=[ascii(t) for t, _ in MARK_LINES])
def test_a_marked_comment_line_may_end_the_stream(api, text, values):
    assert api.loads_all(text) == values
    assert str(oneyaml.parse(text)) == text
    assert bytes(oneyaml.parse(text.encode("utf-16"))) == text.encode("utf-16")


@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        ("a: 1\n\ufeff# c\nb: 2\n", 3, 1),
        ("a:\n\ufeff# c\n  b\n", 3, 3),
        ("- - a\n\ufeff# c\n  - b\n", 3, 3),
        ("---\n\ufeff# c\nfoo\n", 3, 1),
        ("a: 1\n\ufeff\n\ufeffb\n", 3, 1),
    ],
)
def test_content_after_a_marked_line_needs_a_marker(api, text, line, column):
    assert refusal(api.loads_all, text) == ("syntax", line, column)


# Block scalars and reserved directives hold printable characters only (section 5.1).
UNPRINTABLE_PLACES = [
    ("a: |\n  x{}y\n", 2, 4),
    ("a: >\n  x\n  {}\n", 3, 3),
    ("a: |+\n  x\n\n  {}\n", 4, 3),
    ("%FOO{}\n---\na\n", 1, 5),
    ("%F{}O x\n---\na\n", 1, 3),
    ("%FOO a{}b\n---\na\n", 1, 7),
    ("%FOO a # {}\n---\na\n", 1, 10),
]


@pytest.mark.parametrize("char", ["\x01", "\x7f", "\x9f", "\uffff"], ids=ascii)
def test_an_unprintable_character_is_refused_where_it_stands(api, char):
    for shape, line, column in UNPRINTABLE_PLACES:
        text = shape.format(char)
        for load in (lambda t: list(api.loads_all(t)), oneyaml.parse, api.events_text):
            assert refusal(load, text.encode()) == ("syntax", line, column), shape


# A `str` is already decoded: its characters are never looked at to guess an encoding, though
# its UTF-8 bytes would read as UTF-16 or UTF-32.
STR_LIKE_WIDE = [
    ("a\x00", 1, 2),
    ("a\x00\n", 1, 2),
    ("a\x00b\x00", 1, 2),
    ("\x00a\x00b", 1, 1),
    ("a\x00\x00\x00", 1, 2),
    ("\x00\x00\x00a", 1, 1),
    ("%\x00\n---\na\n", 1, 2),
    ("\ufeffa\x00", 1, 2),
]


@pytest.mark.parametrize(("text", "line", "column"), STR_LIKE_WIDE, ids=ascii)
def test_a_str_is_never_read_as_another_encoding(api, text, line, column):
    entries = [
        api.loads,
        lambda t: list(api.loads_all(t)),
        lambda t: api.load(io.StringIO(t)),
        lambda t: list(api.load_all(io.StringIO(t))),
        oneyaml.parse,
        api.events_text,
        pyyaml.safe_load,
        pyyaml.compose,
        lambda t: YAML().load(t),
        lambda t: YAML(typ="safe").load(io.StringIO(t)),
    ]
    for number, read in enumerate(entries):
        try:
            read(text)
        except (oneyaml.YAMLError, pyyaml.YAMLError, RuamelYAMLError) as exc:
            if isinstance(exc, oneyaml.YAMLError):
                assert (exc.category, exc.line, exc.column) == ("syntax", line, column), number
        else:
            raise AssertionError(f"entry {number} read {text!r}")
    doc = oneyaml.parse("a: 1\n")
    with pytest.raises(oneyaml.PatchError):
        doc.patch(text)
    assert str(doc) == "a: 1\n"


@pytest.mark.parametrize("text", ["\ufeffa: 1\n", "\ufeff# c\n", "\ufeff", ""], ids=ascii)
def test_a_str_that_opens_with_a_mark_keeps_it_in_the_document(api, text):
    doc = oneyaml.parse(text)
    assert (str(doc), bytes(doc), doc.encoding) == (text, text.encode(), "utf-8")

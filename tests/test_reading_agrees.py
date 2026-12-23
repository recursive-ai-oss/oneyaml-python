"""Documents that both backends must read the same way: what is accepted, and where and how the
rest is refused. Section numbers and productions are those of YAML 1.2.2."""

import pytest

import oneyaml

B = "\ufeff"


def refused(api, text, category, line, column, read=None):
    with pytest.raises(oneyaml.YAMLError) as raised:
        (read or api.loads_all)(text)
    error = raised.value
    assert (error.category, error.line, error.column) == (category, line, column), error
    return error


# Productions 142 and 150 want white space after "?", and 126 does not let it start a plain
# scalar before a flow indicator.
@pytest.mark.parametrize(
    ("text", "column"),
    [("{? a: b, ?}", 11), ("{?}", 3), ("[?]", 3), ("{?, a}", 3), ("[?[a]]", 3)],
)
def test_a_question_mark_needs_white_space_in_flow(api, text, column):
    refused(api, text, "syntax", 1, column)


# A quoted scalar may hold the mark anywhere (productions 2 and 107): it is content.
@pytest.mark.parametrize(
    ("text", "value"),
    [
        (f'"a\n{B}b"\n', f"a {B}b"),
        (f"'a\n{B}b'\n", f"a {B}b"),
        (f'["a\n{B}b"]\n', [f"a {B}b"]),
        (f'"a\\\n{B}b"\n', f"a{B}b"),
        (f'"{B}a\n{B}b"\n', f"{B}a {B}b"),
    ],
)
def test_a_mark_may_start_a_continuation_line_of_a_quoted_scalar(api, text, value):
    assert api.loads(text) == value


# A mark is no part of a plain or block scalar. A line it starts ends a root block scalar, and
# content after it on that line does not belong to the document that is over.
@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        (f"|\na\n{B}\nb\n", 4, 1),
        (f"a: 1\n{B} b\n", 2, 2),
        (f"a: 1\n{B}  b: 2\n", 2, 3),
        (f"|\n a\n{B} b\n", 3, 2),
        (f"[a,\n{B} b]\n", 2, 1),
        (f'"{B}"\n{B} b\n', 2, 2),
        (f'"a\n{B}b', 2, 3),
        (f'k: "a\n {B}b\nc"\n', 3, 1),
        (f"-{B} a\n", 1, 2),
        (f"-{B}\n", 1, 2),
    ],
)
def test_where_a_stray_mark_is_refused(api, text, line, column):
    refused(api, text, "syntax", line, column)


# The "*" is read as the start of an alias; the missing name is what is wrong (production 104).
@pytest.mark.parametrize(("text", "column"), [("*", 2), ("a: *\n", 5)])
def test_an_alias_without_a_name(api, text, column):
    refused(api, text, "syntax", 1, column)


@pytest.mark.parametrize(
    ("text", "column"),
    [
        ("\ta: 1\n", 4),
        ("- \ta: 1\n", 6),
        ('-\t"a": 1\n', 6),
        ("--- a: 1\n", 7),
        ("--- &x a: 1\n", 10),
        ('a: "b": c\n', 7),
        ("a: [b]: c\n", 7),
    ],
)
def test_where_a_block_mapping_cannot_start(api, text, column):
    refused(api, text, "syntax", 1, column)


# A tab may start a comment line, so it is what follows the tab that does not belong.
def test_where_a_tab_cannot_indent_a_block_scalar(api):
    refused(api, "a: >\n\tx\n", "syntax", 2, 2)


@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        ("? \n? \n", 2, 2),
        ("? \n? \nx: 1\n", 2, 2),
        ("a: 1\n? \n? \n", 3, 2),
        ("? \n: 1\n? \n: 2\n", 3, 2),
        ("{? , ? }", 1, 7),
        ("&a : 1\n&b : 2\n", 2, 3),
        ("a: 1\n&x a: 2\n", 2, 4),
        ("a: 1\n!!str a: 2\n", 2, 7),
    ],
)
def test_where_a_repeated_key_is(api, text, line, column):
    refused(api, text, "duplicate-key", line, column)
    refused(api, text, "duplicate-key", line, column, read=oneyaml.parse)


@pytest.mark.parametrize(("text", "column"), [("!x!y z", 1), ("a: !x!y z", 4)])
def test_an_undeclared_tag_handle_is_at_the_tag(api, text, column):
    refused(api, text, "syntax", 1, column)


@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        ("1e400: a\n", 1, 1),
        ("!!float 1e400: a\n", 1, 9),
        ("? &x 1e400\n: 1\n", 1, 6),
        ("{a: &x 1e400, *x : 1}", 1, 15),
        ("- 1e-400: 1\n", 1, 3),
    ],
)
def test_a_key_no_double_can_hold_is_a_limit(api, text, line, column):
    refused(api, text, "limit", line, column)


def test_a_number_no_double_can_hold_is_a_value_elsewhere(api):
    assert api.loads("[1e400, -1e400, 1e-400]") == [float("inf"), float("-inf"), 0.0]


# A document keeps what is written, so keys a double cannot tell apart are its keys; turning them
# into a dict is where that fails.
@pytest.mark.parametrize(
    "text",
    [
        "1e400: a\n2e400: b\n.inf: c\n",
        "-1e400: a\n1e400: b\n",
        "1e-400: a\n2e-400: b\n0.0: c\n",
        "1e400: a\nb: 1\n",
        "? &x 1e400\n: 1\ny: {*x : 2}\n",
        "o: {!!float 1e400: a, !!float 2e400: b}\n",
    ],
)
def test_a_document_keeps_keys_no_double_can_hold(api, text):
    doc = oneyaml.parse(text)
    assert str(doc) == text
    with pytest.raises(oneyaml.LimitError) as caught:
        doc.to_python()
    assert caught.value.category == "limit"


@pytest.mark.parametrize(
    "text",
    [
        "1e400: a\n1e400: b\n",
        "1e400: a\n10e399: b\n",
        "+1.0e400: a\n1e+400: b\n",
        "0.1e-399: a\n1e-400: b\n",
        ".inf: a\n.Inf: b\n",
    ],
)
def test_a_document_refuses_one_number_as_two_keys(api, text):
    with pytest.raises(oneyaml.ParseError) as caught:
        oneyaml.parse(text)
    assert caught.value.category == "duplicate-key"


@pytest.mark.parametrize(
    ("text", "depth", "message"),
    [
        ("[1", None, "flow collection is not closed"),
        ("{a: 1", None, "flow collection is not closed"),
        ("[[[1]]]", 2, "collections are nested too deeply"),
        ("- - - 1", 2, "collections are nested too deeply"),
    ],
)
def test_the_message_is_the_same(api, text, depth, message):
    options = {} if depth is None else {"limits": oneyaml.Limits(depth=depth)}
    with pytest.raises(oneyaml.YAMLError) as raised:
        api.loads(text, **options)
    assert raised.value.message == message


# In the order of reading: what is wrong first is what is reported.
@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        ('"\\:', 1, 3),
        (': "\\x\n"', 1, 6),
        ('"\n...', 2, 4),
        (': "\n~', 2, 1),
        ("a\n:", 2, 2),
        ("k: a\n :", 2, 3),
        ("a: |\n\t\nb: 1", 2, 1),
        ("a: &a 1\nb: [!t *a]", 2, 8),
        (f"[\n{B}\n]", 2, 1),
        ("!x!", 1, 4),
    ],
)
def test_where_malformed_text_is_refused(api, text, line, column):
    refused(api, text, "syntax", line, column)


def test_a_tab_before_a_marker_makes_it_text(api):
    assert api.loads("1\n\t--- b\n") == "1 --- b"


def test_a_mark_line_ends_an_empty_block_scalar(api):
    assert api.loads(f">\n \n{B}") == ""


@pytest.mark.parametrize("text", ["a\x00", "\x00a", "a\x00b", "\x00\x85"])
def test_a_str_with_a_nul_is_not_read_as_another_encoding(api, text):
    with pytest.raises(oneyaml.YAMLError) as raised:
        oneyaml.parse(text)
    assert raised.value.category == "syntax"


def test_a_document_reports_a_repeated_key_before_a_later_fault(api):
    refused(api, "a:\na: 1\nb", "duplicate-key", 2, 1, read=oneyaml.parse)


# A character that is not printable (production 1) has no place in a block scalar either.
@pytest.mark.parametrize("text", [">\n\x07\n"])
def test_a_control_character_in_a_block_scalar(api, text):
    refused(api, text, "syntax", 2, 1)


# Only spaces may come before the first comment line after a block scalar (productions 64 and
# 169), so a line with a tab there ends the document.
@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        ("a: |\n  x\n\t\nb: 1\n", 3, 1),
        ("- |\n x\n\t\n- 1\n", 3, 1),
        ("a: >-\n  x\n \t\n\nb: 1\n", 3, 2),
        ("k:\n  - |+\n    x\n  \t\n  - y\n", 4, 3),
        ("a:\n  b: >\n    x\n\t\n# c\nd: 1\n", 4, 1),
        ("a: |\r\n  x\r\n\t\r\nb: 1\r\n", 3, 1),
        ("a: |2\n\t\nb: 1\n", 2, 1),
    ],
)
def test_a_tab_line_after_a_block_scalar_ends_the_document(api, text, line, column):
    refused(api, text, "syntax", line, column)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("a: |\n\t\n", {"a": ""}),
        ("a: |\n\t", {"a": ""}),
        ("- |\n\t\n# c\n", [""]),
    ],
)
def test_a_tab_line_may_end_a_document_after_an_empty_block_scalar(api, text, value):
    assert api.loads(text) == value


@pytest.mark.parametrize(
    "text",
    ["a: |\n  x\n\t\n", "a: |+\n  x\n\t\n# c\n", "a: |\n  x\n\t\n...\n", "a: |\n  x\n\t\n---\n"],
)
def test_a_tab_line_may_follow_the_last_block_scalar(api, text):
    assert api.loads_all(text)[0] == {"a": "x\n"}


# Directives are followed by their document (productions 209 and 211): no mark comes between.
@pytest.mark.parametrize(
    ("text", "line"),
    [
        (f"%YAML 1.2\n{B}---\na\n", 2),
        (f"%YAML 1.2\n{B}\n---\na\n", 2),
        (f"%TAG !e! x:\n# c\n{B}# d\n---\na\n", 3),
        (f"a\n...\n%YAML 1.2\n{B}---\nb\n", 4),
    ],
)
def test_no_mark_between_a_directive_and_its_document(api, text, line):
    refused(api, text, "syntax", line, 1)


# The position is that of the first character that no continuation could make right: a `:`
# may be text of a plain scalar, and `...` may be text of a quoted one.
@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        ("a\n:\n", 2, 2),
        ("- a\n :\n", 2, 3),
        ("a\n# c\n:\n", 3, 1),
        ('"\n...\n', 2, 4),
        ("'\n--- \n", 2, 4),
    ],
)
def test_where_a_scalar_could_still_have_gone_on(api, text, line, column):
    refused(api, text, "syntax", line, column)


# A blank line with a tab before the indentation is no empty line of a scalar (productions 64
# and 70), so a flow scalar cannot go on past it.
@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        (': "\r\t\n "', 2, 1),
        (": 1\n\t\n c", 3, 2),
        ("k: [a\n\t\n b]", 3, 2),
        (f"[1\n{B}#]", 2, 1),
    ],
)
def test_where_a_flow_scalar_cannot_go_on(api, text, line, column):
    refused(api, text, "syntax", line, column)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('"\\\n\n"', "\n"),
        ('"a\\\n \n\n b"', "a\n\nb"),
        ('"a\\\r\n\r\nb"', "a\nb"),
        ("|\n \n...", ""),
        ("|+\n \n---\n", None),
        ("- >\n\t#", [""]),
        ("a: >\n\t#\n", {"a": ""}),
        ("[a\n\t\nb]", ["a\nb"]),
        ("k: [a\n\t\n ]", {"k": ["a"]}),
        ("k: a\n \t\n b", {"k": "a\nb"}),
    ],
)
def test_blank_lines_and_empty_block_scalars(api, text, value):
    documents = api.loads_all(text)
    assert list(documents) == (["\n", None] if value is None else [value])


# The limit of 1024 characters on an implicit key counts its tag and anchor (production 154).
@pytest.mark.parametrize("node", ["{}", "[{}]"])
@pytest.mark.parametrize("properties", ["!t ", "&a "])
def test_the_properties_of_a_key_count_toward_its_length(api, node, properties):
    key = properties + node.format("a" * (1022 - len(node.format(""))))
    refused(api, f"{key}: v\n", "syntax", 1, len(key) + 2)

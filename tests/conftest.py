import importlib
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import oneyaml
from oneyaml import _api

# ONEYAML_TEST_BACKENDS=pure restricts the run to the pure backend, for interpreters that
# have no native wheel. By default both run, and a missing native module is a failure.
BACKENDS = tuple(os.environ.get("ONEYAML_TEST_BACKENDS", "native,pure").split(","))
HAS_NATIVE = "native" in BACKENDS


@contextmanager
def traced_peak():
    """The most memory the block held, asked for by calling what is yielded inside it.

    PyPy has no tracemalloc: there the block runs and the peak reads as nothing.
    """
    try:
        import tracemalloc
    except ImportError:
        yield lambda: 0
        return
    tracemalloc.start()
    try:
        yield lambda: tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def pytest_configure(config):
    config.addinivalue_line("markers", "native_only: needs the native module")
    config.addinivalue_line("markers", "slow: stress and scaling tests, left out of the fast tier")


@pytest.fixture(params=BACKENDS)
def impl(request):
    """Each backend module in turn."""
    return importlib.import_module(f"oneyaml._{request.param}")


@pytest.fixture(params=BACKENDS)
def api(request, monkeypatch):
    """The public reading functions, running on each backend in turn."""
    mod = importlib.import_module(f"oneyaml._{request.param}")
    monkeypatch.setattr(_api, "_impl", mod)

    return SimpleNamespace(
        name=request.param,
        impl=mod,
        loads=oneyaml.loads,
        loads_all=oneyaml.loads_all,
        load=oneyaml.load,
        load_all=oneyaml.load_all,
        events_text=mod.events_text,
    )


def pytest_collection_modifyitems(items):
    if not HAS_NATIVE:
        items[:] = [i for i in items if "native_only" not in i.keywords]
    _mark_native_engine_deviations(items)


# ---- the native engine's known deviations ------------------------------------------------------
# Inputs on which the native backend differs from the expected answer because the parsing engine
# does. Each entry says why. The marks are strict: when a newer engine fixes one, the test
# passes, the run fails, and the entry is deleted here.
NATIVE_ENGINE_DEVIATIONS = {
    # (test, input): why
    # "?" followed by a flow indicator is read as an explicit key.
    (
        "test_a_question_mark_needs_white_space_in_flow",
        "{? a: b, ?}",
    ): "the native engine accepts it",
    ("test_a_question_mark_needs_white_space_in_flow", "{?}"): "the native engine accepts it",
    ("test_a_question_mark_needs_white_space_in_flow", "[?]"): "the native engine accepts it",
    ("test_a_question_mark_needs_white_space_in_flow", "{?, a}"): "the native engine accepts it",
    ("test_a_question_mark_needs_white_space_in_flow", "[?[a]]"): "the native engine accepts it",
    # A mark right after "-" keeps the engine from seeing the sequence entry.
    ("test_where_a_stray_mark_is_refused", "-\ufeff a\n"): "the native engine points at the dash",
    ("test_where_a_stray_mark_is_refused", "-\ufeff\n"): "the native engine points at the dash",
    # The engine counts a mark before content that may not follow a finished document.
    **{
        (
            "test_where_a_stray_mark_is_refused",
            text,
        ): "the native engine counts the mark as a column"
        for text in (
            "a: 1\n\ufeff b\n",
            "a: 1\n\ufeff  b: 2\n",
            "|\n a\n\ufeff b\n",
            '"\ufeff"\n\ufeff b\n',
        )
    },
    # A plain scalar may go on up to its ":", so the fault is past it; the engine points where
    # the mapping would begin.
    **{
        ("test_where_a_block_mapping_cannot_start", text): "the native engine points at the key"
        for text in ("\ta: 1\n", "- \ta: 1\n", "--- a: 1\n", "--- &x a: 1\n")
    },
    # The same for a ":" or a document marker that could still be text: the engine points at it.
    **{
        (test, text): "the native engine points at what could still be text"
        for test, texts in (
            ("test_where_malformed_text_is_refused", ('"\n...', "a\n:", "k: a\n :")),
            (
                "test_where_a_scalar_could_still_have_gone_on",
                ("a\n:\n", "- a\n :\n", '"\n...\n', "'\n--- \n"),
            ),
        )
        for text in texts
    },
    ("test_where_a_flow_scalar_cannot_go_on", ': "\r\t\n "'): (
        "the native engine points past the tab"
    ),
    # The engine points at the "*" of an alias with no name, though at the missing name for "&".
    ("test_an_alias_without_a_name", "*"): "the native engine points at the star",
    ("test_an_alias_without_a_name", "a: *\n"): "the native engine points at the star",
    # The engine refuses these, but on an earlier line than the tab.
    ("test_a_tab_line_after_a_block_scalar_ends_the_document", "a: |\n  x\n\t\nb: 1\n"): (
        "the native engine points before the tab"
    ),
    ("test_a_tab_line_after_a_block_scalar_ends_the_document", "- |\n x\n\t\n- 1\n"): (
        "the native engine points before the tab"
    ),
    ("test_a_tab_line_after_a_block_scalar_ends_the_document", "a: >-\n  x\n \t\n\nb: 1\n"): (
        "the native engine points before the tab"
    ),
    (
        "test_a_tab_line_after_a_block_scalar_ends_the_document",
        "k:\n  - |+\n    x\n  \t\n  - y\n",
    ): ("the native engine points before the tab"),
    (
        "test_a_tab_line_after_a_block_scalar_ends_the_document",
        "a:\n  b: >\n    x\n\t\n# c\nd: 1\n",
    ): ("the native engine points before the tab"),
    (
        "test_a_tab_line_after_a_block_scalar_ends_the_document",
        "a: |\r\n  x\r\n\t\r\nb: 1\r\n",
    ): ("the native engine points before the tab"),
    # One test over several inputs. `? a` / `? b` / `c`: the engine stops before the empty value
    # of the last key, the pure parser reports it first (the error is the same).
    ("test_backends_agree_on_hard_input", None): "own:diagnostics/mapping-key-without-a-colon",
}


_UNENDED_BLOCK = "the native engine gives a block scalar that the input ends a final line break"

# Document tests on which the native engine differs (the pure backend passes them), keyed by
# test name and parameter id.
NATIVE_DOCUMENT_DEVIATIONS = {
    # The engine writes "," or a closing bracket right after the "?" of an empty explicit key,
    # and reads that back.
    **{
        (test, "native-" + case): 'the native engine writes no white space after "?"'
        for tests, cases in (
            (
                (
                    "test_an_add_after_an_empty_explicit_key_keeps_its_white_space",
                    "test_a_ruamel_add_after_an_empty_explicit_key_keeps_its_white_space",
                ),
                (
                    "{a: 1, ? }",
                    "{? }",
                    "{?\\n}",
                    "{\\n? explicit: entry,\\nimplicit: entry,\\n?\\n}\\n",
                ),
            ),
            (
                ("test_no_edit_writes_against_an_empty_explicit_key",),
                (
                    "{? , b: 1}-path0-b-None",
                    "[? , a]-path1-1-None",
                    "[?\\n]-path2-None-N",
                    "[a, ? ]-path3-None-1",
                    "[? ]-path4-None-1",
                ),
            ),
            (
                ("test_a_member_inserted_before_an_empty_explicit_key_of_a_pair",),
                ("[? ]", "[a, ? ]"),
            ),
        )
        for test in tests
        for case in cases
    },
    # The engine refuses this edit as one that would not read back. Conformance case:
    # own:edit/set-value-of-a-flow-key-with-an-empty-value
    (
        "test_edit_writes_the_exact_bytes_pure_first",
        "native-set a flow key that has a colon, a space and no value",
    ): "the native engine refuses this edit",
    # The engine takes the block step for a new sequence even when its siblings' sequence is
    # indented otherwise.
    (
        "test_a_new_sequence_copies_an_indented_sibling_sequence",
        "native",
    ): "the native engine indents a new sequence by the block step",
    # The engine counts a byte order mark that starts a later prefix line as a column.
    (
        "test_a_byte_order_mark_that_begins_a_later_document_is_no_column",
        "native",
    ): "the native engine counts the mark as a column",
    (
        "test_a_mark_that_starts_a_prefix_line_is_zero_width_for_locate",
        "native",
    ): "the native engine counts the mark as a column",
    (
        "test_a_mark_that_starts_a_prefix_line_is_zero_width_for_errors",
        "native",
    ): "the native engine counts the mark as a column",
    # The engine writes a literal block where a flow collection stood.
    (
        "test_replacing_a_collection_takes_the_comments_it_owns",
        "native-over-a-flow-mapping",
    ): "the native engine writes a literal block over a flow collection",
    **{
        ("test_multi_line_text_over_a_flow_collection_stays_on_its_line", f"native-{name}"): (
            "the native engine writes a literal block over a flow collection"
        )
        for name in ("sequence", "mapping", "empty sequence", "empty mapping")
    },
    # A block scalar whose last line the input ends has no final line break (production 165).
    **{
        ("test_a_block_scalar_the_input_ends_has_no_final_break", f"native-{name}"): _UNENDED_BLOCK
        for name in (
            *("clip", "keep", "folded", "indicator", "root", "bare root", "tab", "lone CR"),
            *("CR LF", "blank inside", "after a mark"),
        )
    },
    **{
        ("test_an_edit_keeps_the_value_of_a_scalar_at_the_end", f"native-{name}"): _UNENDED_BLOCK
        for name in (
            *("add", "add keep", "add folded", "add header", "add outside", "append"),
            *("append literal", "merge", "copy", "move", "move keep", "literal at the end"),
            *("comment above", "remove what is before", "edit what is before", "insert before"),
        )
    },
    ("test_only_the_last_document_ends_with_the_input", "native"): _UNENDED_BLOCK,
    ("test_the_compat_modules_read_it_without_a_break", "native"): _UNENDED_BLOCK,
    ("test_a_ruamel_add_keeps_the_value_of_a_scalar_at_the_end", "native"): _UNENDED_BLOCK,
    **{
        (
            "test_an_edit_of_a_stream_without_a_final_break_changes_only_its_target",
            f"native-{start}",
        ): _UNENDED_BLOCK
        for start in (0, 500)
    },
    (
        "test_a_last_line_of_spaces_or_a_final_break_reads_as_before",
        "native-kept spaces",
    ): "the native engine refuses to add a key after a kept line of spaces",
    # The same, where a key is the block scalar.
    **{
        ("test_an_edit_keeps_a_key_that_the_end_cuts_off", f"native-{name}"): _UNENDED_BLOCK
        for name in (
            *("add", "folded", "properties", "insert at end", "in a mapping", "append", "nested"),
            *("copy", "copy the value", "move", "move the item", "set the empty value"),
            "in the middle of a patch",
        )
    },
    **{
        ("test_a_value_added_after_a_last_comment_keeps_its_break", f"native-{name}"): (
            "the native engine writes a literal block at the end with no final line break"
        )
        for name in ("value", "below a key")
    },
    (
        "test_an_edit_keeps_the_blank_lines_of_a_kept_key",
        "native-add",
    ): "the native engine refuses to add a key after a kept key and its blank lines",
}

# The engine still quotes what an edit writes by the Core schema alone.
NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        (test, "native-" + case): "the native engine leaves text a YAML 1.1 reader misreads plain"
        for test, cases in (
            (
                "test_an_edit_quotes_what_a_yaml_1_1_reader_would_misread",
                (
                    "set",
                    "set a time",
                    "set a date",
                    "set over an integer",
                    "set over a null",
                    "set an empty value",
                    "new key and value",
                    "new entry in flow",
                    "key at a position",
                    "append",
                    "append in flow",
                    "insert an item",
                    "extend",
                    "new collection",
                    "patch add",
                    "patch replace",
                    "merge patch",
                    "flow wrapper",
                    "plain wrapper in a new collection",
                    "plain wrapper in a patch",
                    "a YAML 1.1 directive",
                    "merge over such text",
                    "collection over such text",
                    "over a tagged one",
                    "rename",
                    "copy to a new key",
                    "copy double-quoted",
                    "copy single-quoted",
                    "copy a collection",
                    "a string tag stays",
                    "a custom tag stays",
                    "patch replace under a tag",
                    "patch add under a tag",
                    "over a double-quoted one, the other plain",
                    "a tagged sibling does not",
                    "copy an empty block scalar",
                    "rename of such text",
                    "move to another mapping",
                    "move a collection to a new key",
                    "a moved entry is no neighbour",
                    "a moved entry is no neighbour in flow",
                    "copy a tagged number",
                    "copy a string tag",
                    "copy an empty tagged value",
                    "copy a number as spelled",
                    "copy a null as spelled",
                    "copy a tagged block scalar",
                    "copy a block scalar over a value",
                    "a block scalar into flow",
                    "copy nested spellings",
                    "copy under a declared tag handle",
                    "nor one tagged as a string",
                ),
            ),
            (
                "test_dumps_and_edits_quote_the_same_text",
                ("no", "12:30", "2024-05-01", "1_000", "+0x1f", "<<", "="),
            ),
        )
        for case in cases
    }
)
NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        (test, "native"): "the native engine leaves text a YAML 1.1 reader misreads plain"
        for test in (
            "test_a_collection_written_as_a_key_is_quoted_inside",
            "test_the_ruamel_module_follows_the_same_rule",
        )
    }
)

NATIVE_DOCUMENT_DEVIATIONS[
    "test_a_plain_key_is_added_beside_a_locally_tagged_one", "native-yes"
] = "the native engine leaves text a YAML 1.1 reader misreads plain"

NATIVE_DOCUMENT_DEVIATIONS[
    "test_a_set_value_is_written_as_ruamel_writes_it_except_as_listed", "native"
] = "the native engine leaves text a YAML 1.1 reader misreads plain"

# Nor does it yet pass over the quotes a sibling needs.
NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        ("test_a_new_string_takes_no_quotes_that_a_sibling_needs", "native-" + case): (
            "the native engine copies quotes that a sibling needs"
        )
        for case in (
            "after a needed quote",
            "a quoted number",
            "the nearest before decides",
            "in flow",
            "keys",
            "a key at a position",
            "in a flow mapping",
        )
    }
)

NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        (test, "native-" + case): "the native engine copies quotes that a sibling needs"
        for test, case in (
            ("test_sixteen_siblings_are_looked_at", "16-x"),
            ("test_a_sibling_that_never_decides_counts_too", "16-x-- !t 'a'"),
            ("test_the_siblings_before_a_position_are_looked_at_first", "16-x"),
            ("test_a_mapping_entry_counts_once", "15-'x'"),
            ("test_a_new_key_looks_at_the_keys_of_sixteen_entries", "15-'z'"),
            ("test_entries_after_a_position_fill_up_the_sixteen", "15-x"),
        )
    }
)

NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        (test, "native-" + case): "the native engine refuses a collection where a tab stood"
        for test, cases in (
            (
                "test_a_collection_takes_the_tab_before_the_root_with_it",
                [
                    f"{place}-{change}"
                    for place in (
                        "alone",
                        "no final break",
                        "spaces around the tab",
                        "after a marker line",
                        "after a comment on the marker",
                        "after a comment",
                        "before a comment",
                        "after a byte order mark",
                        "in a second document",
                    )
                    for change in (
                        "replace with a list",
                        "replace with a mapping",
                        "add a list",
                        "merge a mapping",
                    )
                ],
            ),
            ("test_a_longer_scalar_goes_with_its_tab_too", ('"b"', "|\\n x", "b\\n c")),
        )
        for case in cases
    }
)

NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        ("test_strings_inside_a_new_collection_copy_no_quotes", "native-" + case): why
        for case, why in (
            ("insert a list", "the native engine leaves text a YAML 1.1 reader misreads plain"),
            ("the key of the entry", "the native engine leaves the key of a new collection plain"),
        )
    }
)

_DEVIATION_MODULES = (
    "test_pure_events",
    "test_load",
    "test_load_edges",
    "test_reading_agrees",
)


def _native_engine_deviation(item):
    spec = getattr(item, "callspec", None)
    if item.module.__name__.split(".")[-1] not in _DEVIATION_MODULES:
        return None
    if spec is not None and not spec.id.startswith("native"):
        return None
    if spec is None and not HAS_NATIVE:
        return None  # a test over both backends has nothing to deviate from
    text = spec.params.get("text") if spec is not None else None
    return NATIVE_ENGINE_DEVIATIONS.get((item.originalname, text))


# The engine writes a number that a copy or move takes along in its own spelling.
NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        (test, case): "the native engine writes a copied number in its own spelling"
        for test, case in (
            ("test_copy_and_move_keep_a_number_past_a_double", "native-short"),
            ("test_copy_and_move_keep_a_number_past_a_double", "native-signed"),
            ("test_copy_and_move_keep_a_number_past_a_double", "native-point first"),
            ("test_copy_and_move_keep_a_number_past_a_double", "native-leading zeros"),
            ("test_copy_and_move_keep_a_number_past_a_double", "native-tiny"),
            ("test_copy_and_move_keep_a_number_past_a_double", "native-tagged"),
            ("test_copy_keeps_three_keys_apart", "native"),
        )
    }
)


# Removals from flow collections, and merge patches that take an anchor with its aliases.
NATIVE_DOCUMENT_DEVIATIONS.update(
    {
        (test, "native-" + case): why
        for test, why, cases in (
            (
                "test_a_removed_flow_entry_takes_its_comments_only",
                "the native engine gives the comments around a flow entry to another one",
                (
                    "trailing comma",
                    "the one before keeps its own",
                    "indented below, last",
                    "shared line",
                ),
            ),
            (
                "test_a_merge_patch_may_take_an_anchor_with_its_aliases",
                "the native engine refuses to remove an anchor before its aliases are gone",
                (
                    "alias removed later",
                    "several aliases, all go",
                    "a chain of anchors",
                    "anchor inside a replaced value",
                ),
            ),
        )
        for case in cases
    }
)


def _mark_native_engine_deviations(items):
    for item in items:
        spec = getattr(item, "callspec", None)
        if spec is None or not spec.id.startswith("native"):
            why = None
        else:
            why = NATIVE_DOCUMENT_DEVIATIONS.get((item.originalname, spec.id))
        if why:
            item.add_marker(pytest.mark.xfail(strict=True, reason=why))
        case = _native_engine_deviation(item)
        if case is not None:
            item.add_marker(
                pytest.mark.xfail(
                    strict=True, reason=f"the native engine's known deviation: {case}"
                )
            )

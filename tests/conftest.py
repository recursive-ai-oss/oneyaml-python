import importlib
import os
from types import SimpleNamespace

import pytest

import oneyaml
from oneyaml import _api

# ONEYAML_TEST_BACKENDS=pure restricts the run to the pure backend, for interpreters that
# have no native wheel. By default both run, and a missing native module is a failure.
BACKENDS = tuple(os.environ.get("ONEYAML_TEST_BACKENDS", "native,pure").split(","))
HAS_NATIVE = "native" in BACKENDS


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
    # The engine reads a float key past the range of a double as infinity (or zero), so such
    # keys are duplicates of each other; the kit allows a limit error and forbids the duplicate
    # (its cases for this are patches, which match keys by text and pass; none loads the keys).
    ("test_float_keys_outside_a_double_are_a_limit", "1e400: a\n.inf: b\n"): (
        "own:schema/finite-float-key-and-infinity-are-not-duplicates"
    ),
    ("test_float_keys_outside_a_double_are_a_limit", "1e400: a\n2e400: b\n"): (
        "own:schema/keys-of-overflowing-floats-with-different-values-are-not-duplicates"
    ),
    ("test_float_keys_outside_a_double_are_a_limit", "1e-400: a\n2e-400: b\n"): (
        "own:schema/keys-of-underflowing-floats-with-different-values-are-not-duplicates"
    ),
    # One test over several inputs. `? a` / `? b` / `c`: the engine stops before the empty value
    # of the last key, the pure parser reports it first (the error is the same).
    ("test_backends_agree_on_hard_input", None): "own:diagnostics/mapping-key-without-a-colon",
}


# Document tests on which the native engine differs (the pure backend passes them), keyed by
# test name and parameter id.
NATIVE_DOCUMENT_DEVIATIONS = {
    # The engine refuses this edit as one that would not read back. Kit case:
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
}

_DEVIATION_MODULES = ("test_pure_events", "test_load", "test_load_edges")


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

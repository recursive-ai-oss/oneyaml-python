"""``merge_keys``, ``parse_float`` and ``tags`` on the native backend: built natively, and with
the same results, errors and calls as the pure backend."""

import importlib
import random

import pytest

import oneyaml
from oneyaml import Limits, Tagged, _api
from oneyaml._pure import _construct

pytestmark = pytest.mark.native_only


@pytest.fixture
def native(monkeypatch):
    mod = importlib.import_module("oneyaml._native")
    monkeypatch.setattr(_api, "_impl", mod)
    return mod


def _shape(value, seen):
    """A value with its types and its sharing, comparable with ``==``."""
    if isinstance(value, (list, tuple, dict)) or type(value) in (Tagged, oneyaml.FrozenMapping):
        if id(value) in seen:
            return ("same", seen[id(value)])
        seen[id(value)] = len(seen)
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, [_shape(v, seen) for v in value])
    if isinstance(value, dict):
        return ("dict", [(_shape(k, seen), _shape(v, seen)) for k, v in value.items()])
    if type(value) is oneyaml.FrozenMapping:
        return ("frozen", [(_shape(k, seen), _shape(v, seen)) for k, v in value.items()])
    if type(value) is Tagged:
        return ("tagged", value.tag, _shape(value.value, seen))
    return (type(value).__name__, repr(value))


def _outcome(backend, monkeypatch, text, options, multi):
    calls = []
    kw = dict(options)
    if "parse_float" in kw:
        make = kw["parse_float"]
        kw["parse_float"] = lambda t: calls.append(("float", t)) or make(t)
    if "tags" in kw:

        def wrap(tag, make):
            def call(v):
                calls.append((tag, repr(v)))
                return make(v)

            return call

        kw["tags"] = {t: wrap(t, f) for t, f in kw["tags"].items()}
    monkeypatch.setattr(_api, "_impl", importlib.import_module(f"oneyaml._{backend}"))
    read = oneyaml.loads_all if multi else oneyaml.loads
    try:
        return ("ok", _shape(read(text, **kw), {}), calls)
    except oneyaml.YAMLError as exc:
        return ("yaml", exc.category, exc.line, exc.column, exc.message)
    except (TypeError, ValueError, KeyError) as exc:
        return ("raise", type(exc).__name__, str(exc))


def _fail(value):
    raise KeyError("hook")


OPTIONS = [
    {"merge_keys": True},
    {"parse_float": str},
    {"parse_float": lambda t: [t, t]},
    {"parse_float": float},
    {"tags": {"!a": lambda v: ("a", v), "!b": lambda v: [v, v]}},
    {"tags": {"!a": lambda v: 1, "!b": lambda v: {"m": 2}}},
    {"tags": {"!a": str, "tag:yaml.org,2002:set": list, "tag:yaml.org,2002:str": _fail}},
    {"tags": {"!a": _fail}, "merge_keys": True},
    {"tags": {}},
    {"tags": {"!a": lambda v: v}, "parse_float": str, "merge_keys": True},
]

DOCUMENTS = [
    "",
    "a: 1.5\n",
    "[1.5, -.5e3, .inf, -.Inf, .NaN, 1e400, -1e400, 12, 0x1A, '1.5', !!float 2.5, ! 3.5]\n",
    "? 1.5\n: a\n1.50: b\n",
    "1.5: a\n2.5: b\n",
    "1e400: a\n",
    "1e400: a\nb: 2e400\n",
    "[!!float 1e400, 1e-400, {k: 1e400}]\n",
    "? !!float '1e400'\n: a\n",
    ".nan: a\n.NaN: b\n",
    "- !a x\n- !a [1, 2.5]\n- !a {k: !b 2}\n- !b\n- !c {k: 1}\n- !!set {a, b}\n- !!str 7\n",
    "!a {x: !a [!b 1, !a {}]}\n",
    "? !a k\n: v\n",
    "!a k: 1\n!a j: 2\n",
    "? [!a 1]\n: 2\n",
    "? [1, 2]\n: !a x\n",
    "b: &b {x: 1.5, y: 2}\nc:\n  <<: *b\n  y: 3\n",
    "b: &b {x: !a 1}\nc:\n  <<: *b\n",
    "b: &b !a [1]\nc: *b\nd: [*b, *b]\n",
    "b: &b [!b 1]\nc: *b\n",
    "a: &x 1.5\nb: *x\n",
    "a: &x [1]\nb: *x\nc: !a 2\nd: 2.5\n",
    "a: &x !a 1\nb: 2\n",
    "a: &x [&x 1.5, 2]\nb: *x\n",
    "a: &x [&x 1, !a 2]\nb: *x\n",
    "? &m <<\n: !a {a: 1}\n",
    "<<: {a: 1}\n<<: {b: 2}\n",
    "<<: 1\n<<: {b: 2}\n",
    "<<: {a: 1}\n<<: 2\n",
    "a: 1\na: 2\n<<: 5\n",
    "a: 1\na: 2\nb: !a x\n",
    "- {a: 1, a: 2}\n- !a x\n",
    "{a: 1, a: 2, b: *nope}\n",
    "{a: 1, a: 2, b: !a x}\n",
    "{<<: 1, b: !a x}\n",
    "a: !a x\nb: [1,\n",
    "a: !a x\nb: *nope\n",
    "- ? !a k\n  : 1\n- *nope\n",
    "- !a x\n- !!int y\n",
    "- !a x\n- !!int y\n- *nope\n",
    "[!a x, 1e400, *nope]",
    "{1e400: 1, a: *nope}\n",
    "[1, {1e400: {b: 1}, c: *nope}]\n",
    "- !a x\n- !x!y z\n",
    "a: !a x\nb: !!int y\n",
    "<<: [{a: 1, b: 2}, {a: 3, c: 4}]\nd: <<\n'<<': 5\n",
    "- <<\n- [<<]\n- &m <<\n- *m\n",
    "&k <<: {a: 1}\nb: *k\n",
    "k: &k <<\nb: *k\n",
    "!!merge <<: {a: 1}\n",
    "! <<: {a: 1}\n",
    "<<: !a {a: 1}\n",
    "<<: [!a {a: 1}]\n",
    "<<: {a: !a 1, b: 2.5}\n",
    "<<: 1.5\n",
    "<<: []\n",
    "<<: {}\nz: 1\n",
    "? {<<: {a: 1}, b: 2}\n: 3\n",
    "? &a [1]\n: x\ny: *a\n",
    "a: &a {p: [1]}\n? *a\n: 1\n<<: *a\n",
    "- &a {<<: {x: 1}}\n- *a\n",
    "a: !a 1\n---\nb: 2.5\n",
    "a: !a 1\n---\n[\n",
    "? " + "[" * 201 + "]" * 201 + "\n: 1\n",
]


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("options", range(len(OPTIONS)))
def test_native_and_pure_agree(monkeypatch, options, multi):
    for text in DOCUMENTS:
        got = [_outcome(b, monkeypatch, text, OPTIONS[options], multi) for b in ("native", "pure")]
        if got[0][0] == got[1][0] == "yaml":
            assert got[0][1:4] == got[1][1:4], text
        else:
            assert got[0] == got[1], text


def _document(rng, depth=0, anchors=()):
    scalars = ["1.5", "a", "<<", "7", "!a x", "!b 2.5", ".inf", "!a", "null", "'1.5'"]
    r = rng.random()
    if depth > 3 or r < 0.4:
        return rng.choice(scalars)
    if r < 0.45:
        return "*n" + str(rng.randrange(3))
    prefix = rng.choice(["", "", "", "!a ", "!b ", f"&n{rng.randrange(3)} "])
    if r < 0.7:
        items = [_document(rng, depth + 1) for _ in range(rng.randrange(4))]
        return prefix + "[" + ", ".join(items) + "]"
    entries = []
    for _ in range(rng.randrange(4)):
        key = rng.choice(["a", "b", "c", "<<", "<<", "1.5", "? !a k ", "? [1] "])
        entries.append(f"{key}: {_document(rng, depth + 1)}")
    return prefix + "{" + ", ".join(entries) + "}"


def test_native_and_pure_agree_on_generated_documents(monkeypatch):
    rng = random.Random(20240501)
    for _ in range(1500):
        text = "[" + ", ".join(_document(rng) for _ in range(3)) + "]"
        options = rng.choice(OPTIONS)
        got = [_outcome(b, monkeypatch, text, options, False) for b in ("native", "pure")]
        if got[0][0] == got[1][0] == "yaml":
            assert got[0][1:4] == got[1][1:4], (text, options)
        else:
            assert got[0] == got[1], (text, options)


@pytest.mark.parametrize("nodes", [(0, 4), (0, 12), (1, 0)])
def test_native_and_pure_refuse_the_same_expansions(monkeypatch, nodes):
    rng = random.Random(7)
    limits = Limits(alias_nodes=nodes)
    texts = DOCUMENTS + [
        "[" + ", ".join(_document(rng) for _ in range(3)) + "]" for _ in range(300)
    ]
    for text in texts:
        options = dict(rng.choice(OPTIONS), limits=limits)
        got = [_outcome(b, monkeypatch, text, options, False) for b in ("native", "pure")]
        if got[0][0] == got[1][0] == "yaml":
            assert got[0][1:4] == got[1][1:4], (text, options)
        else:
            assert got[0] == got[1], (text, options)


def test_the_hooks_decide_the_error_of_a_document_read_from_events(monkeypatch):
    # The float past a double is a key only until `parse_float` has replaced it, so the fault
    # to report is the one after it.
    text = "[{1e400: 1}, !!int y]"
    options = {"parse_float": str}
    got = [_outcome(b, monkeypatch, text, options, False) for b in ("native", "pure")]
    assert got[0][1:4] == got[1][1:4] == ("syntax", 1, 20)


def test_alias_budgets_apply(native):
    text = "a: &a [1, 2, 3]\nb: [*a, *a, *a]\nc: 1.5\n"
    limits = Limits(alias_nodes=(0, 8))
    for kw in ({"merge_keys": True}, {"tags": {"!a": str}}, {"parse_float": str}):
        with pytest.raises(oneyaml.LimitError):
            oneyaml.loads(text, limits=limits, **kw)


@pytest.mark.parametrize(
    "text,options",
    [
        ("b: &b {x: 1}\nc: {<<: *b, y: 2}\n", {"merge_keys": True}),
        ("a: [1.5, 2]\n", {"parse_float": str}),
        ("a: !a [1, !a x]\nb: &b 1\nc: *b\n", {"tags": {"!a": str}}),
        ("a: !a 1.5\n", {"tags": {"!a": str}, "parse_float": str, "merge_keys": True}),
    ],
)
def test_the_common_shapes_are_built_natively(native, monkeypatch, text, options):
    def unused(*args, **kwargs):
        raise AssertionError("the pure builder was used")

    monkeypatch.setattr(_construct, "load_with", unused)
    monkeypatch.setattr(_construct, "_build", unused)
    oneyaml.loads(text, **options)


def test_a_large_input_merges_natively(native):
    text = "base: &b {x: 1, y: 2}\nrows:\n" + "- {<<: *b, y: 3}\n" * 20000
    got = oneyaml.loads(text, merge_keys=True)
    assert len(text) > 128 * 1024 and got["rows"][-1] == {"x": 1, "y": 3}

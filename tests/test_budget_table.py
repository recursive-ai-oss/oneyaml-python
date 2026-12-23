"""Text can outgrow the input only where a tag is written out longer than it stands, or an alias
brings a node in again. Every call that hands out text, against every way to make the text long
and every way to repeat it, stays within the alias byte budget or is refused.

Not in the table, because they cannot hand out text more often than it is written: one item of a
view and the location of a node (one node a call), and the event listing (an alias is listed by
its name)."""

import builtins
import importlib
import io
import sys
import tracemalloc

import pytest

import oneyaml
from oneyaml import Limits, Tagged, YAMLError, _api, _pure
from oneyaml._types import WideFloat
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML

BUDGET = 5000
SMALL = Limits(alias_bytes=(0, BUDGET))
ROOMY = Limits(alias_bytes=(0, 10**8))
LONG = "v" * 1000
TIMES = 40

# The directives, and the node that every alias brings in again.
LONG_PART = {
    "value": ("", f"&a {LONG}"),
    "anchor": ("", "&a{long} v"),
    "prefix": (f"%TAG !e! tag:{LONG},\n---\n", "&a !e!t v"),
    "suffix": ("%TAG !e! tag:x,\n---\n", f"&a !e!{LONG} v"),
    "handle": (f"%TAG !{LONG}! tag:x,\n---\n", f"&a !{LONG}!t v"),
    "verbatim tag": ("", f"&a !<tag:{LONG}> v"),
    "local tag": ("", f"&a !{LONG} v"),
    "secondary tag": ("", f"&a !!{LONG} v"),
    "escaped tag": ("", "&a !" + "%41" * 333 + " v"),
    "collection tag": ("", f"&a !<tag:{LONG}> [v]"),
    "tag inside": ("", f"&a [!<tag:{LONG}> v]"),
    "wide number": ("", "&a 1" + "0" * 990 + ".0e+999"),
}


def document(part, repeat):
    head, node = LONG_PART[part]
    name = "a"
    if part == "anchor":
        name = "a" + LONG
        node = node.format(long=LONG)
    alias = f"*{name}"
    text = f"{head}a: {node}\n"
    if repeat == "direct":
        return text + "b:\n" + f"- {alias}\n" * TIMES
    if repeat == "nested":
        return text + f"m: &m [{alias}, {alias}, {alias}, {alias}, {alias}]\nb:\n" + "- *m\n" * 20
    return text + "b:\n" + f"- {{? {alias} : 1}}\n" * TIMES


def handed_out(x):
    """The bytes of text in a result, every appearance of a shared part counted."""
    total = 0
    work = [x]
    while work:
        x = work.pop()
        if isinstance(x, (str, bytes)):
            total += len(x)
        elif isinstance(x, Tagged):
            work += [x.tag, x.value]
        elif hasattr(x, "items"):
            for k, v in x.items():
                work += [k, v]
        elif isinstance(x, (list, tuple, set, frozenset)):
            work += x
        elif isinstance(x, pyyaml.Node):
            # The tags of the standard types are not text of the document.
            if not x.tag.startswith("tag:yaml.org,2002:") or len(x.tag) > 100:
                work.append(x.tag)
            if isinstance(x.value, str):
                work.append(x.value)
            elif isinstance(x, pyyaml.MappingNode):
                for pair in x.value:
                    work += pair
            else:
                work += x.value
    return total


class Loader(pyyaml.SafeLoader):
    pass


def constructed(loader, suffix, node):
    return (suffix, node.value) if isinstance(node, pyyaml.ScalarNode) else suffix


Loader.add_multi_constructor("", constructed)


def ruamel(typ, lim):
    y = YAML(typ=typ)
    y.limits = lim
    return y


def ruamel_dump(t, lim):
    y = ruamel("rt", lim)
    out = io.StringIO()
    y.dump(y.load(t), out)
    return out.getvalue()


def document_of(t, lim):
    return oneyaml.parse(t, limits=lim)


def edited(*ops):
    def call(t, lim):
        doc = document_of(t, lim)
        doc.patch(list(ops))
        # The text as it stands: reading the document again would be held to the budget itself,
        # and hide an edit that was not.
        return str(doc)

    return call


def assigned(t, lim):
    doc = document_of(t, lim)
    doc["c"] = doc["b"]
    return str(doc)


def merged(t, lim):
    doc = document_of(t, lim)
    doc.merge_patch({"c": doc["b"]})
    return str(doc)


CALLS = {
    "loads": lambda t, lim: oneyaml.loads(t, limits=lim),
    "loads bytes": lambda t, lim: oneyaml.loads(t.encode("utf-16"), limits=lim),
    "loads_all": lambda t, lim: oneyaml.loads_all(t, limits=lim),
    "load": lambda t, lim: oneyaml.load(io.StringIO(t), limits=lim),
    "merge_keys": lambda t, lim: oneyaml.loads(t, limits=lim, merge_keys=True),
    "parse_float": lambda t, lim: oneyaml.loads(t, limits=lim, parse_float=float),
    "tags unused": lambda t, lim: oneyaml.loads(t, limits=lim, tags={"!unused": str}),
    "tags used": lambda t, lim: oneyaml.loads(
        t, limits=lim, tags={f"!{LONG}": lambda v: [v], f"tag:{LONG}": lambda v: [v]}
    ),
    "dumps of loads": lambda t, lim: oneyaml.dumps(oneyaml.loads(t, limits=lim)),
    "document": lambda t, lim: document_of(t, lim).to_python(),
    "view": lambda t, lim: document_of(t, lim)["b"].to_python(),
    # A document by itself is written as its own text (see below); its root view, and a
    # document inside another value, are read.
    "dumps of the root": lambda t, lim: oneyaml.dumps(document_of(t, lim).root),
    "dumps of a held document": lambda t, lim: oneyaml.dumps([document_of(t, lim)]),
    "dumps of a view": lambda t, lim: oneyaml.dumps(document_of(t, lim)["b"]),
    "pyyaml load": lambda t, lim: pyyaml.load(t, Loader=Loader),
    "pyyaml load_all": lambda t, lim: list(pyyaml.load_all(t, Loader=Loader)),
    "pyyaml compose": lambda t, lim: pyyaml.compose(t),
    "pyyaml dump": lambda t, lim: pyyaml.dump(pyyaml.load(t, Loader=Loader)),
    "ruamel rt": lambda t, lim: ruamel("rt", lim).load(t),
    "ruamel safe": lambda t, lim: ruamel("safe", lim).load(t),
    "ruamel base": lambda t, lim: ruamel("base", lim).load(t),
    "ruamel dump": ruamel_dump,
    "copy": edited({"op": "copy", "from": "/b", "path": "/c"}),
    "copy one": edited(
        {"op": "copy", "from": "/b/0", "path": "/c"}, {"op": "copy", "from": "/b", "path": "/d"}
    ),
    "move": edited({"op": "move", "from": "/b", "path": "/c"}),
    "test": edited({"op": "test", "path": "/b", "value": None}),
    "assign a view": assigned,
    "merge a view": merged,
}
REPEATS = ("direct", "nested", "key")

# Where the engine's own patches count less than the rule does: an anchor name an alias brings in
# (nothing of it is written), and in a test the length of a tag as written with its handle.
ENGINE_SHORT = {
    ("copy", "anchor", "nested"),
    *(("move", "anchor", repeat) for repeat in REPEATS),
    *(("test", part, repeat) for part in ("anchor", "handle") for repeat in REPEATS),
}


def run(call, text, limits, monkeypatch):
    # The PyYAML module and the event listing take the default limits.
    monkeypatch.setattr(_api, "_DEFAULT_LIMITS", limits)
    try:
        return None, call(text, limits)
    except YAMLError as exc:
        return exc.category, None
    except pyyaml.YAMLError as exc:
        return exc.category, None
    except TypeError as exc:  # a tagged collection as a key cannot be written
        return str(exc), None


@pytest.mark.parametrize("repeat", REPEATS)
@pytest.mark.parametrize("part", LONG_PART)
@pytest.mark.parametrize("call", CALLS)
def test_within_the_budget_or_refused(api, monkeypatch, request, call, part, repeat):
    if api.name == "native" and (call, part, repeat) in ENGINE_SHORT:
        request.applymarker(pytest.mark.xfail(reason="the engine counts less", strict=True))
    # Every alias brings in about a thousand bytes, so each of these texts is over the budget
    # many times: each call has to refuse it.
    text = document(part, repeat)
    category, _ = run(CALLS[call], text, SMALL, monkeypatch)
    if category != "limit":
        # Unless the call cannot do this to this shape at all, however much room it has. A test
        # that compares and fails has read all of it.
        assert category not in (None, "patch-test")
        assert run(CALLS[call], text, ROOMY, monkeypatch)[0] == category


@pytest.mark.parametrize("repeat", REPEATS)
@pytest.mark.parametrize("part", LONG_PART)
def test_dumps_of_a_document_hands_out_only_its_text(api, part, repeat):
    text = document(part, repeat)
    assert oneyaml.dumps(oneyaml.parse(text, limits=SMALL)) == text


@pytest.mark.parametrize("repeat", REPEATS)
def test_the_table_has_text_to_refuse(api, monkeypatch, repeat):
    # With room to spare these calls do hand out far more than the budget.
    for part in ("value", "prefix", "verbatim tag", "tag inside"):
        for call in ("loads", "dumps of loads", "document"):
            text = document(part, repeat)
            category, result = run(CALLS[call], text, ROOMY, monkeypatch)
            assert category is None, (call, part)
            assert handed_out(result) > len(text) + 3 * BUDGET, (call, part)
            assert run(CALLS[call], text, SMALL, monkeypatch)[0] == "limit", (call, part)


def lines_run(read, text):
    """The lines of the parser run while reading ``text``: a count of its work."""
    count = 0

    def trace(frame, event, arg):
        nonlocal count
        if not frame.f_code.co_filename.endswith("_parser.py"):
            return None
        if event == "line" and frame.f_code.co_name in ("_resolve_tag", "charge", "_held_bytes"):
            count += 1
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        read(text)
    finally:
        sys.settrace(previous)
    return count


def handles(directives, tags):
    head = "".join(f"%TAG !h{i}! tag:x{i},\n" for i in range(directives))
    return head + "---\n" + f"- !h{directives - 1}!t v\n" * tags


def test_finding_a_handle_costs_the_same_among_many(monkeypatch):
    monkeypatch.setattr(_api, "_impl", _pure)
    per_tag = [
        lines_run(oneyaml.loads, handles(n, 200)) - lines_run(oneyaml.loads, handles(n, 100))
        for n in (1, 1000)
    ]
    assert per_tag[0] == per_tag[1] > 0


@pytest.mark.native_only
def test_a_prefix_is_read_once_however_many_tags_use_it(api):
    if api.name != "native":
        pytest.skip("the count is kept by the native module")
    from oneyaml import _native

    for read in (oneyaml.loads, oneyaml.parse):
        before = _native._test_prefixes_read()
        read(handles(1000, 200))
        assert _native._test_prefixes_read() - before == 1


class Refused(Exception):
    pass


def smallest(read, text):
    """The smallest byte budget under which ``read`` accepts ``text``."""
    low, high = 0, 1 << 16
    while low < high:
        middle = (low + high) // 2
        try:
            read(text, Limits(alias_bytes=(0, middle)))
        except Refused:
            low = middle + 1
        else:
            high = middle
    return low


# The directives, a tagged node of one byte of value, and what reading it and then following one
# alias to it cost: the tag written out as it is read, if a directive declares its handle, then
# the byte, the anchor name of one byte, and the tag written out or as written, whichever is
# longer.
COSTS = {
    "verbatim": ("", "!<tag:" + "x" * 96 + ">", 0 + 2 + 100),
    "local": ("", "!" + "x" * 99, 0 + 2 + 100),
    "secondary": ("", "!!" + "x" * 82, 0 + 2 + 100),
    "escaped": ("", "!x" + "%41" * 33, 0 + 2 + 101),
    "declared": ("%TAG !e! tag:" + "p" * 95 + "\n---\n", "!e!t", 100 + 2 + 100),
    "long handle": ("%TAG !" + "h" * 97 + "! x:\n---\n", "!" + "h" * 97 + "!t", 3 + 2 + 100),
    "non-ASCII value": ("", "!t", 0 + 7 + 2),
}
READERS = (
    "loads",
    "document",
    "merge_keys",
    "parse_float",
    "tags unused",
    "ruamel base",
    "pyyaml compose",
)


@pytest.mark.parametrize("form", COSTS)
def test_what_an_alias_to_a_tagged_node_costs(api, monkeypatch, form):
    head, tag, total = COSTS[form]
    value = "\u00e9\u00e9\u00e9" if form == "non-ASCII value" else "v"
    text = f"{head}- &a {tag} {value}\n- *a\n"

    for name in READERS:

        def read(t, lim, call=CALLS[name]):
            category = run(call, t, lim, monkeypatch)[0]
            if category == "limit":
                raise Refused
            assert category is None

        assert smallest(read, text) == total, name


def test_a_patch_copy_counts_the_anchor_name(api):
    # A name of 1000 bytes on a value of one. Both backends refuse to copy it where only the
    # value would fit, and copy it where there is room.
    for floor, fits in ((500, False), (4000, True)):
        doc = oneyaml.parse(f"a: &{LONG} v\n", limits=Limits(alias_bytes=(0, floor)))
        copy = [{"op": "copy", "from": "/a", "path": "/b"}]
        if fits:
            doc.patch(copy)
            assert doc["b"] == "v"
        else:
            with pytest.raises(YAMLError) as refused:
                doc.patch(copy)
            assert refused.value.category == "limit"


def test_a_shared_tagged_value_costs_its_tag_each_time(api):
    doc = oneyaml.parse("a: 1\n", limits=SMALL)
    with pytest.raises(oneyaml.LimitError):
        doc["b"] = [Tagged("!" + LONG, "v")] * TIMES


# Keys a new value may hold, each with 1000 bytes of text.
SHARED_KEYS = {
    "tagged": lambda: Tagged("!t", (LONG,)),
    "long tag": lambda: Tagged("!" + LONG, ("v",)),
    "nested": lambda: ((LONG,),),
    "bytes": lambda: LONG.encode(),
}
# A mapping with such a key, and the key itself, used again and again.
SHARING = {
    "mapping": lambda key, m: [m] * TIMES,
    "value first": lambda key, m: [key, m, key] * 10,
    "key first": lambda key, m: [m, key] * 20,
}
SHARED_COSTS = {
    "tagged": (39078, 29058, 39078),
    "long tag": (39078, 29058, 39078),
    "nested": (39000, 29000, 39000),
    "bytes": (53040, 12240, 25840),
}


@pytest.mark.parametrize("sharing", SHARING)
@pytest.mark.parametrize("shape", SHARED_KEYS)
def test_what_shared_keys_cost_in_a_new_value(api, shape, sharing):
    key = SHARED_KEYS[shape]()
    value = SHARING[sharing](key, {key: 1})

    def assign(text, lim):
        try:
            oneyaml.parse(text, limits=lim)["a"] = value
        except oneyaml.LimitError:
            raise Refused from None

    # The same figure on every backend.
    assert smallest(assign, "a: 0\n") == SHARED_COSTS[shape][list(SHARING).index(sharing)]


@pytest.mark.parametrize(
    "options",
    [
        {"tags": {"!x": lambda value: object()}},
        {"parse_float": lambda text: object()},
    ],
)
def test_what_a_hook_makes_costs_what_it_was_made_from(api, options):
    node = "1." + "0" * 1000 if "parse_float" in options else "!x " + LONG
    for text in (
        f"a: &a {node}\nb: [" + "*a, " * TIMES + "]\n",
        f"a: &a [{node}]\nb: [" + "*a, " * TIMES + "]\n",
    ):
        with pytest.raises(oneyaml.LimitError):
            oneyaml.loads(text, limits=SMALL, **options)


def test_a_bare_bang_takes_nothing_from_a_declared_prefix(api):
    text = f"%TAG ! tag:{LONG},\n---\n[! 12, ! v]\n"
    for call in ("loads", "document"):
        assert CALLS[call](text, SMALL) == ["12", "v"]


@pytest.mark.parametrize("copies", [1, 4, 40])
def test_a_patch_copy_is_charged_the_text_it_writes(api, copies):
    # Indentation is text too: nested block mappings are far longer than their keys and values.
    text = "a:\n" + "".join("  " * i + "  k:\n" for i in range(200)) + "  " * 200 + "  k: 1\n"
    doc = oneyaml.parse(text, limits=Limits(alias_bytes=(0, 65536)))
    with pytest.raises(oneyaml.PatchError) as refused:
        doc.patch([{"op": "copy", "from": "/a", "path": f"/c{i}"} for i in range(copies)])
    assert refused.value.category == "limit"
    assert str(doc) == text


COPIED = {
    "plain": "x" * 1000,
    "control": '"' + "\\x01" * 250 + '"',
    "escapes": '"' + "\\U00000041" * 100 + '"',
    "empties": "[" + "[], " * 250 + "1]",
    "ints": "[" + "1234567, " * 100 + "1]",
    "block": "\n" + "  - k: 1\n" * 100 + "  - 2",
    "deep": "[" * 50 + "1" + "]" * 50,
    "comments": "\n" + ("  - 1 # " + "c" * 90 + "\n") * 10 + "  - 2",
    "anchored": "&a " + "x" * 1000,
    "tagged": "!<tag:" + "x" * 990 + "> v",
    "nulls": "[" + "null, " * 166 + "1]",
    "bools": "[" + "false, " * 142 + "1]",
    "aliases": "[&s " + "v" * 100 + ", *s, *s, *s]",
}


BACKENDS = ("native", "pure")


def use(monkeypatch, backend):
    monkeypatch.setattr(_api, "_impl", importlib.import_module(f"oneyaml._{backend}"))


# Moving one of these writes a line of flow collection out as a block, which adds text that only
# one backend counts.
WRITTEN_AS_BLOCK = ("empties", "ints", "nulls", "bools")
BLOCK_GAP = "the engine's estimate counts neither the lines nor the indentation a move adds"
# Pure writes an escaped string as the source has it, which is longer than the string.
HANDLE_GAP = "the engine refuses to copy a node whose tag has a declared handle"
VALUE_GAP = "the engine counts the value of a copied scalar, not the text written for it"
ESCAPES_GAP = "the engine writes a copied string anew, not with the text it has"


@pytest.mark.parametrize("op", ["copy", "move"])
@pytest.mark.parametrize("shape", COPIED)
def test_both_backends_refuse_a_patch_at_the_same_size(monkeypatch, request, shape, op):
    if shape == "escapes" and op == "copy":
        request.applymarker(pytest.mark.xfail(strict=True, reason=ESCAPES_GAP))
    if op == "move" and shape in WRITTEN_AS_BLOCK:
        request.applymarker(pytest.mark.xfail(strict=True, reason=BLOCK_GAP))
    text = f"a: {COPIED[shape]}\nz: 1\n"
    for copies in (1, 5):
        ops = [{"op": op, "from": "/a", "path": "/c0"}]
        ops += [{"op": op, "from": f"/c{i}", "path": f"/c{i + 1}"} for i in range(copies - 1)]

        def read(t, lim, ops=ops):
            try:
                oneyaml.parse(t, limits=lim).patch(ops)
            except YAMLError as exc:
                assert exc.category == "limit"
                raise Refused from None

        needed = {}
        for backend in BACKENDS:
            use(monkeypatch, backend)
            needed[backend] = smallest(read, text)
        assert needed["native"] == needed["pure"], copies


@pytest.mark.parametrize(
    ("made", "node"),
    [
        (lambda value: ["v" * 1000], "!x f"),
        (lambda value: ("v" * 1000,), "!x [f]"),
        (lambda value: {"k": "v" * 1000}, "!x {k: f}"),
        (lambda value: (value.update(z="v" * 1000), value)[1], "!x {k: f}"),
        (lambda value: Tagged("!y", ["v" * 1000]), "!x f"),
        (None, "1.5"),
    ],
)
def test_what_a_hook_returns_costs_what_it_holds(api, made, node):
    options = {"tags": {"!x": made}} if made else {"parse_float": lambda text: ("v" * 1000,)}
    for anchored in (node, f"[{node}]", f"{{q: [{node}]}}"):
        text = f"a: &a {anchored}\nb: [" + "*a, " * TIMES + "]\n"
        with pytest.raises(oneyaml.LimitError):
            oneyaml.loads(text, limits=SMALL, **options)


def test_a_hook_may_return_what_holds_itself(api):
    def itself(value):
        out = [value]
        out.append(out)
        return out

    assert oneyaml.loads("a: &a [!x f]\nb: *a\n", tags={"!x": itself})["b"][0][0] == "f"


@pytest.mark.parametrize("part", ["value", "prefix", "verbatim tag"])
def test_a_slice_of_a_view_is_one_read(api, part):
    head, node = LONG_PART[part]
    text = f"{head}- {node}\n" + "- *a\n" * TIMES
    view = oneyaml.parse(text, limits=SMALL)
    for read in (lambda: view[0:], lambda: view[:], lambda: view[::-1]):
        with pytest.raises(oneyaml.LimitError):
            read()
    assert len(view[0:2]) == 2
    assert len(view[1:3]) == 2
    roomy = oneyaml.parse(text, limits=ROOMY)
    assert roomy[0:] == roomy.to_python()


def test_a_slice_keeps_views_of_collections(api):
    doc = oneyaml.parse("s: [&m {a: 1}, *m, 2, [3], null]\n")
    items = doc["s"][:]
    assert items == [{"a": 1}, {"a": 1}, 2, [3], None]
    items[3][0] = 4
    assert doc["s"][3] == [4]
    assert doc["s"][4:1:-2] == [None, 2]
    assert doc["s"][7:] == []


def test_a_patch_test_that_follows_aliases_is_held_to_the_budget(api):
    doc = oneyaml.parse(document("value", "direct"), limits=SMALL)
    with pytest.raises(YAMLError) as refused:
        doc.patch([{"op": "test", "path": "/b", "value": None}])
    assert refused.value.category == "limit"


@pytest.mark.parametrize("number", ["7", "-12", "1.5000000", "true", "null", "1" * 30])
def test_a_read_of_a_document_charges_a_number_as_a_load_does(api, number):
    text = f"- &a {number}\n- *a\n"

    def outcomes(read):
        def attempt(t, lim):
            try:
                read(t, lim)
            except YAMLError as exc:
                assert exc.category == "limit"
                raise Refused from None

        return smallest(attempt, text)

    assert outcomes(CALLS["document"]) == outcomes(CALLS["loads"])


NUMBERS = [
    *("7", "-12", "+5", "0", "0x1f", "0o17", "0x" + "f" * 40, "0o" + "7" * 60),
    *("1" * 19, "9" * 19, "-9223372036854775808", "9223372036854775807", "1" * 30),
    *("0" * 40 + "1", "1.5000000", ".inf", ".nan", "1e400", "1_000", "+", "0b11"),
    *("true", "~", "!!int 12", "!!int 0x1f", "!!float 1", "!!null ~", "!!str 0x1f"),
    *("!!binary aGVsbG8=", "!x 0x1f", "! 12", '"0x1f"'),
    *("-1.5e+999", "1e-400", "0e999", "1" + "0" * 400 + ".0", "!!float 1e400"),
    *("!!float 1" + "0" * 400,),
]


def plain(value):
    return value.to_python() if hasattr(value, "to_python") else value


READS = {
    "loads": lambda text, lim: oneyaml.loads(text, limits=lim),
    "merge_keys": lambda text, lim: oneyaml.loads(text, limits=lim, merge_keys=True),
    "parse_float": lambda text, lim: oneyaml.loads(text, limits=lim, parse_float=float),
    "document": lambda text, lim: oneyaml.parse(text, limits=lim).to_python(),
    "item": lambda text, lim: plain(oneyaml.parse(text, limits=lim)[len(oneyaml.parse(text)) - 1]),
}


@pytest.mark.parametrize("node", NUMBERS)
def test_an_alias_to_a_number_costs_the_same_in_every_reader(monkeypatch, node):
    texts = (
        f"- &a {node}\n- *a\n- [*a, x]\n",
        f"- &a [{node}]\n- [*a, x]\n",
        f"- &a {{k: [&b {node}, 2.5]}}\n- [*a, *b]\n",
    )
    for text in texts:
        for name, call in READS.items():

            def read(t, lim, call=call):
                try:
                    call(t, lim)
                except oneyaml.LimitError:
                    raise Refused from None

            needed = {}
            for backend in BACKENDS:
                use(monkeypatch, backend)
                needed[backend] = smallest(read, text)
            assert needed["native"] == needed["pure"], (text, name)


ENGINE_GAP = "the engine's estimate counts neither indentation nor the digits of a large integer"


def nested_mapping(depth):
    return "a: " + "{k: " * depth + "1" + "}" * depth + "\n"


def aliased_integers(times, digits=4300):
    return f"a: &a {'1' * digits}\nb: [" + ", ".join(["*a"] * times) + "]\nc: [0]\n"


GROWING = {
    "integers": (aliased_integers(10), 50_000, "/b", [f"/d{i}" for i in range(100)]),
    "integers into flow": (aliased_integers(10), 50_000, "/b", ["/c/-"] * 3),
    "indentation": (nested_mapping(800), 12_003, "/a", ["/b"]),
}


@pytest.mark.parametrize(
    ("op", "shape"), [("copy", shape) for shape in GROWING] + [("move", "indentation")]
)
def test_a_patch_is_charged_what_it_adds_to_the_document(api, request, op, shape):
    if api.name == "native":
        request.applymarker(pytest.mark.xfail(strict=True, reason=ENGINE_GAP))
    text, budget, source, targets = GROWING[shape]
    doc = oneyaml.parse(text, limits=Limits(alias_bytes=(0, budget)))
    ops = [{"op": op, "from": source, "path": target} for target in targets]
    with pytest.raises(oneyaml.PatchError) as refused:
        doc.patch(ops)
    assert refused.value.category == "limit"
    assert str(doc) == text


def test_a_refused_copy_never_builds_the_whole_text(monkeypatch):
    use(monkeypatch, "pure")
    # A short line that takes 4 MB written out in block style.
    limits = Limits(depth=10_000, alias_bytes=(0, 100_000))
    doc = oneyaml.parse(nested_mapping(2000), limits=limits)
    tracemalloc.start()
    try:
        with pytest.raises(oneyaml.PatchError):
            doc.patch([{"op": "copy", "from": "/a", "path": "/b"}])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 3 * 10**6


def deep_block(levels):
    return "d:\n" + "".join(" " * i + "k:\n" for i in range(1, levels)) + " " * levels + "n: 1\n"


# A new entry, and one that is there already: the two are written by different code.
@pytest.mark.parametrize("last", ["m", "n"])
def test_a_refused_copy_of_a_block_scalar_never_builds_it(monkeypatch, last):
    use(monkeypatch, "pure")
    # 20,000 short lines, each given an indentation of 500 where they are copied to.
    text = "s: |\n" + "  x\n" * 20_000 + deep_block(500)
    doc = oneyaml.parse(text, limits=Limits(alias_bytes=(0, 300_000)))
    path = "/d" + "/k" * 499 + "/" + last
    tracemalloc.start()
    try:
        with pytest.raises(oneyaml.PatchError) as refused:
            doc.patch([{"op": "copy", "from": "/s", "path": path}])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert refused.value.category == "limit"
    assert str(doc) == text
    assert peak < 6 * 10**6


# A copy writes a tag that a directive declares out in full, at every node that has it.
def test_a_copy_is_charged_the_tags_it_writes_in_full(api, request):
    if api.name == "native":
        request.applymarker(pytest.mark.xfail(strict=True, reason=HANDLE_GAP))
    prefix = "tag:" + "p" * 2000 + ",2000:"
    text = f"%TAG !e! {prefix}\n---\na: [" + "!e!x v, " * 100 + "v]\n"
    copy = [{"op": "copy", "from": "/a", "path": "/b"}]
    doc = oneyaml.parse(text, limits=Limits(alias_bytes=(0, 400_000)))
    with pytest.raises(oneyaml.PatchError) as refused:
        doc.patch(copy)
    assert refused.value.category == "limit"
    assert str(doc) == text
    doc = oneyaml.parse(text, limits=Limits(alias_bytes=(0, 1_000_000)))
    doc.patch(copy)
    assert str(doc).count(f"!<{prefix}x> v") == 100


# What an alias to a scalar stands for is written out by a copy, with the text the scalar has.
WRITTEN = {
    "plain": "w" * 301,
    "quoted": "'" + "1" * 301 + "'",
    "escaped": '"' + "\\x01" * 75 + '"',
    "long integer": "1" * 301,
    "short integer": "1" * 7,
    "tagged": "!t v",
    "null": "~",
}
COUNTS_THE_VALUE = ("quoted", "escaped", "long integer")


@pytest.mark.parametrize("shape", WRITTEN)
def test_both_backends_charge_a_copied_scalar_alike(monkeypatch, request, shape):
    if shape in COUNTS_THE_VALUE:
        request.applymarker(pytest.mark.xfail(strict=True, reason=VALUE_GAP))
    text = f"x: &x {WRITTEN[shape]}\na: [*x, *x, *x]\n"

    def read(t, lim):
        try:
            oneyaml.parse(t, limits=lim).patch([{"op": "copy", "from": "/a", "path": "/b"}])
        except YAMLError as exc:
            assert exc.category == "limit"
            raise Refused from None

    needed = {}
    for backend in BACKENDS:
        use(monkeypatch, backend)
        needed[backend] = smallest(read, text)
    assert needed["native"] == needed["pure"]


def test_ordinary_patches_are_accepted_on_default_limits(api):
    doc = oneyaml.parse(nested_mapping(40) + "n: &n 123456789012345678901\nm: [*n, *n]\n")
    doc.patch(
        [
            {"op": "copy", "from": "/a", "path": "/b"},
            {"op": "move", "from": "/b", "path": "/a/k/copy"},
            {"op": "copy", "from": "/m", "path": "/o"},
        ]
    )
    assert doc["o"].to_python() == [123456789012345678901] * 2


@pytest.mark.parametrize(
    ("text", "view"),
    [
        ("a: !x {k: 1}\n", Tagged("!x", {"k": 1})),
        ("a: !y [1, 2]\n", Tagged("!y", [1, 2])),
        ("a: !!set {p, q}\n", Tagged("tag:yaml.org,2002:set", {"p": None, "q": None})),
    ],
)
def test_a_view_of_a_tagged_collection_keeps_its_tag_inside_a_new_value(api, text, view):
    source = oneyaml.parse(text)
    edits = {
        "assign": (lambda d: d.__setitem__("q", [source["a"]]), [view]),
        "merge": (lambda d: d.merge_patch({"q": source["a"]}), view),
        "patch": (
            lambda d: d.patch([{"op": "add", "path": "/q", "value": [source["a"]]}]),
            [view],
        ),
    }
    for name, (edit, expected) in edits.items():
        doc = oneyaml.parse("q: 0\n")
        edit(doc)
        assert oneyaml.loads(str(doc)) == {"q": expected}, name


def test_a_value_of_many_containers_imports_nothing_for_each(monkeypatch):
    use(monkeypatch, "pure")
    real, calls = builtins.__import__, []

    def counting(*args, **kwargs):
        calls.append(args[0])
        return real(*args, **kwargs)

    counts = []
    for size in (10, 1000):
        doc = oneyaml.parse("q: 0\n")
        value = [[[i]] for i in range(size)]
        calls.clear()
        monkeypatch.setattr(builtins, "__import__", counting)
        doc["q"] = value
        monkeypatch.setattr(builtins, "__import__", real)
        counts.append(len(calls))
    assert counts[1] < counts[0] + 100


def test_a_plain_number_is_converted_once(monkeypatch):
    from oneyaml._pure import _tree

    use(monkeypatch, "pure")
    real, converted = _tree._number, []

    def counting(*args):
        converted.append(args[0])
        return real(*args)

    monkeypatch.setattr(_tree, "_number", counting)
    numbers = [str(n) for n in range(100, 200)]
    text = f"a: &a [{', '.join(numbers)}]\nb: *a\n"
    assert oneyaml.parse(text).to_python()["b"] == list(range(100, 200))
    assert sorted(converted) == numbers  # once each, though the list is read twice


@pytest.mark.parametrize(
    ("node", "made"),
    [
        ("!x v", lambda value: Tagged("!" + LONG, value)),
        ("!x [v]", lambda value: Tagged("!" + LONG, value)),
        ("!x [v]", lambda value: [Tagged("!" + LONG, 1)]),
        ("!x {k: v}", lambda value: {"k": Tagged("!" + LONG, [1])}),
        ("!x [v]", lambda value: (value.append(Tagged("!" + LONG, 1)), value)[1]),
    ],
)
def test_a_tag_that_a_hook_puts_there_is_counted(api, node, made):
    for anchored in (node, f"[{node}]", f"{{q: [{node}]}}"):
        text = f"a: &a {anchored}\nb: [" + "*a, " * TIMES + "]\n"
        with pytest.raises(oneyaml.LimitError):
            oneyaml.loads(text, limits=SMALL, tags={"!x": made})


@pytest.mark.parametrize("node", ["!u v", "!u [v]", "[!u v, !w {k: v}]", "!x v", "!x [!u v]"])
def test_a_tag_of_the_source_is_counted_once_with_hooks(api, node):
    text = f"a: &a {node}\nb: [*a, *a]\n"

    def plain(t, lim):
        try:
            oneyaml.loads(t, limits=lim)
        except oneyaml.LimitError:
            raise Refused from None

    def hooked(t, lim):
        # The hook hands the node back under the tag it has.
        hooks = {"!x": lambda value: Tagged("!x", value)}
        try:
            oneyaml.loads(t, limits=lim, tags=hooks)
        except oneyaml.LimitError:
            raise Refused from None

    assert smallest(hooked, text) == smallest(plain, text)


NESTED_SOURCES = [
    *("hello", '"5"', "5", "2.5", "true", "null", "", "!x s", "!!binary aGVsbG8="),
    *("[a, 1]", "{a: 1}", "!x [a]"),
]


@pytest.mark.parametrize("text", NESTED_SOURCES)
def test_a_document_inside_a_new_value_is_read_as_the_value_it_holds(api, text):
    source = oneyaml.parse(text)
    held = source.to_python()
    edits = [
        (lambda d: d.__setitem__("x", {"y": source}), {"y": held}),
        (lambda d: d.__setitem__("x", [source, source]), [held, held]),
        (lambda d: d.patch([{"op": "add", "path": "/x", "value": [source]}]), [held]),
    ]
    if held is not None:  # a merge patch takes a null member as a removal
        edits.append((lambda d: d.merge_patch({"x": {"y": source}}), {"y": held}))
    for edit, expected in edits:
        doc = oneyaml.parse("q: 0\n")
        edit(doc)
        assert oneyaml.loads(str(doc)) == {"q": 0, "x": expected}


class Number(int):
    pass


@pytest.mark.parametrize(
    "number", [10**2000, -(10**2000), Number(10**2000)], ids=["plain", "negative", "subclass"]
)
def test_a_long_integer_in_a_shared_value_costs_its_digits(api, number):
    for shared in ([number], ["a", number], {"k": number}, {"k": [number]}):
        doc = oneyaml.parse("q: 0\n", limits=SMALL)
        with pytest.raises(oneyaml.LimitError):
            doc["x"] = [shared] * 20
        assert str(doc) == "q: 0\n"


def test_the_length_of_a_long_integer_is_the_same_estimate_everywhere(api):
    # 13,301 bits is where a float and an integer form of the estimate first differ.
    value = [[(1 << 13301) - 1]] * 20
    least = 19 * 4005
    with pytest.raises(oneyaml.LimitError):
        oneyaml.parse("q: 0\n", limits=Limits(alias_bytes=(0, least - 1)))["x"] = value
    oneyaml.parse("q: 0\n", limits=Limits(alias_bytes=(0, least)))["x"] = value


def test_an_ordinary_integer_in_a_shared_value_costs_no_bytes(api):
    shared = [2**63 - 1, -(2**63), 0, Number(7)]
    doc = oneyaml.parse("q: 0\n", limits=Limits(alias_bytes=(0, 0)))
    doc["x"] = [shared] * 20
    assert len(doc["x"]) == 20


def test_a_read_made_again_is_counted_once(monkeypatch):
    from oneyaml._pure import _tree

    use(monkeypatch, "pure")
    text = "a: &a [1, 2]\nb: *a\n---\nc: 0\n"
    handle = oneyaml.parse(text)._core.h
    once = [0, 0, 0, 0]
    handle.value(0, [], once)
    assert all(once)
    real, edited = _tree.value_of, []

    def edit_while_reading(*args, **kwargs):
        value = real(*args, **kwargs)
        if not edited:
            edited.append(True)
            handle.set(1, ["c"], 1)  # as a finalizer might
        return value

    monkeypatch.setattr(_tree, "value_of", edit_while_reading)
    tally = [0, 0, 0, 0]
    assert handle.value(0, [], tally) == {"a": [1, 2], "b": [1, 2]}
    assert edited and tally == once


def test_a_slice_read_that_an_edit_ran_into_is_made_again(monkeypatch):
    from oneyaml._pure import _tree

    use(monkeypatch, "pure")
    handle = oneyaml.parse("s: [a, b]\n")._core.h
    real, edited = _tree.values_of, []

    def edit_while_reading(*args):
        values = real(*args)
        if not edited:
            edited.append(True)
            handle.set(0, ["s", 0], "z")
        return values

    monkeypatch.setattr(_tree, "values_of", edit_while_reading)
    assert handle.items(0, ["s"], [0, 1]) == (["z", "b"], [])


@pytest.mark.parametrize("number", ["1e400", "1e-400"])
def test_a_wide_float_in_a_shared_value_costs_its_text(api, number):
    wide = next(iter(oneyaml.parse(f"{number}: v\n")))
    # A key that long takes the explicit form.
    digits = next(iter(oneyaml.parse(f"? 1.{'3' * 2000}e400\n: v\n")))
    assert type(wide) is type(digits) is WideFloat
    doc = oneyaml.parse("q: 0\n", limits=SMALL)
    with pytest.raises(oneyaml.LimitError):
        doc["x"] = [[digits]] * 20
    assert str(doc) == "q: 0\n"

"""A ``%TAG`` prefix is repeated in every tag that uses its handle, so what it expands to is
held to the alias byte budget, together with what aliases copy."""

import io
import threading
import time
import tracemalloc

import pytest

import oneyaml
from oneyaml import LimitError, Limits, YAMLError, _api
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML

# 100 bytes. A tag is charged as it is written out, so ``!e!t0`` costs 102 and ``!e!t`` 101.
PREFIX = "tag:example.com,2000:" + "p" * 79
HEAD = f"%TAG !e! {PREFIX}\n---\n"


def budget(floor, factor=0):
    return Limits(alias_bytes=(factor, floor))


def items(n):
    return HEAD + "".join(f"- !e!t{i} v\n" for i in range(n))


def outcome(read, *args, **kwargs):
    """``None`` when ``read`` succeeds, else where and why it was refused."""
    try:
        read(*args, **kwargs)
    except YAMLError as exc:
        return exc.category, exc.line, exc.column
    return None


ROUTES = {
    "loads": lambda t, lim: oneyaml.loads(t, limits=lim),
    "loads_all": lambda t, lim: oneyaml.loads_all(t, limits=lim),
    "bytes": lambda t, lim: oneyaml.loads(t.encode(), limits=lim),
    "parse": lambda t, lim: oneyaml.parse(t, limits=lim),
    "parse utf-16": lambda t, lim: oneyaml.parse(t.encode("utf-16"), limits=lim),
    "read": lambda t, lim: oneyaml.parse(t, limits=lim).to_python(),
    "merge_keys": lambda t, lim: oneyaml.loads(t, limits=lim, merge_keys=True),
    "parse_float": lambda t, lim: oneyaml.loads(t, limits=lim, parse_float=float),
    "tags": lambda t, lim: oneyaml.loads(t, limits=lim, tags={"!unused": str}),
    "tags used": lambda t, lim: oneyaml.loads(t, limits=lim, tags={f"{PREFIX}t0": str}),
    "ruamel": lambda t, lim: ruamel("rt", lim).load(t),
    "ruamel safe": lambda t, lim: ruamel("safe", lim).load(t),
    "ruamel base": lambda t, lim: ruamel("base", lim).load(t),
}


def ruamel(typ, lim):
    y = YAML(typ=typ)
    y.limits = lim
    return y


@pytest.mark.parametrize("route", ROUTES)
def test_just_under_and_just_over_the_budget(api, route):
    read = ROUTES[route]
    # Ten tags of 100 bytes of prefix and 2 of suffix.
    assert outcome(read, items(10), budget(1020)) is None
    # The eleventh tag does not fit, and is where the refusal points.
    assert outcome(read, items(11), budget(1020)) == ("limit", 13, 3)
    assert outcome(read, items(10), budget(1019)) == ("limit", 12, 3)


def test_the_refusal_is_a_limit_error_and_says_why(api):
    with pytest.raises(LimitError, match="%TAG"):
        oneyaml.loads(items(2), limits=budget(100))


def test_tags_on_keys_and_collections_count(api):
    text = HEAD + "!e!m\n? !e!k a\n: !e!s [1]\n"
    for read in (ROUTES["loads"], ROUTES["parse"], ROUTES["read"], ROUTES["merge_keys"]):
        assert outcome(read, text, budget(303)) is None  # three tags of 101
        assert outcome(read, text, budget(302)) == ("limit", 5, 3)


def test_each_handle_is_charged_its_own_prefix(api):
    text = (
        "%TAG !a! tag:a," + "a" * 44 + "\n"  # 50 bytes
        "%TAG ! tag:b," + "b" * 64 + "\n"  # 70 bytes
        "%TAG !! tag:c," + "c" * 84 + "\n"  # 90 bytes
        "---\n- !a!x 1\n- !y 2\n- !!z 3\n"
    )
    for name in ("loads", "parse", "read"):
        assert outcome(ROUTES[name], text, budget(213)) is None  # 51 + 71 + 91
        assert outcome(ROUTES[name], text, budget(212)) == ("limit", 7, 3)


def test_a_prefix_counts_with_its_escapes_decoded(api):
    text = "%TAG !e! tag:x,%41%42\n---\n[!e!a 1, !e!b 2]\n"  # 8 bytes and 1
    for name in ("loads", "parse"):
        assert outcome(ROUTES[name], text, budget(18)) is None
        assert outcome(ROUTES[name], text, budget(17)) == ("limit", 3, 10)


# Every call that reads a stream returns, or holds, all of its documents.
STREAM = (
    "loads_all",
    "load_all",
    "parse",
    "merge_keys",
    "parse_float",
    "tags",
    "ruamel",
    "ruamel safe",
    "ruamel base",
)
STREAM_ROUTES = {
    "loads_all": lambda t, lim: oneyaml.loads_all(t, limits=lim),
    "load_all": lambda t, lim: oneyaml.load_all(io.StringIO(t), limits=lim),
    "parse": ROUTES["parse"],
    "merge_keys": lambda t, lim: oneyaml.loads_all(t, limits=lim, merge_keys=True),
    "parse_float": lambda t, lim: oneyaml.loads_all(t, limits=lim, parse_float=float),
    "tags": lambda t, lim: oneyaml.loads_all(t, limits=lim, tags={"!unused": str}),
    "ruamel": lambda t, lim: list(ruamel("rt", lim).load_all(t)),
    "ruamel safe": lambda t, lim: list(ruamel("safe", lim).load_all(t)),
    "ruamel base": lambda t, lim: list(ruamel("base", lim).load_all(t)),
}


def stream(*counts):
    return "...\n".join(items(n) for n in counts)


@pytest.mark.parametrize("route", STREAM)
def test_the_tags_of_a_whole_stream_share_one_budget(api, route):
    read = STREAM_ROUTES[route]
    assert outcome(read, stream(6, 4), budget(1020)) is None  # ten tags of 102
    # Each document fits its own budget; the eleventh tag of the stream does not fit.
    assert outcome(read, stream(6, 5), budget(1020)) == ("limit", 16, 3)
    assert outcome(read, stream(4, 4, 4), budget(1020)) == ("limit", 19, 3)


def test_the_tags_of_a_listed_stream_share_the_default_budget(api):
    head = "%TAG !e! tag:x," + "a" * 200_000 + "\n---\n"
    doc = head + "- !e!t v\n" * 200
    assert outcome(api.events_text, doc) is None
    assert outcome(api.events_text, doc + "...\n" + doc) == ("limit", 341, 3)


def test_compat_pyyaml_holds_a_whole_stream_to_one_budget(api, monkeypatch):
    monkeypatch.setattr(_api, "_DEFAULT_LIMITS", budget(1020))

    class Loader(pyyaml.SafeLoader):
        pass

    Loader.add_multi_constructor(PREFIX, lambda loader, suffix, node: suffix)
    reads = [
        lambda t: list(pyyaml.load_all(t, Loader=Loader)),
        lambda t: list(pyyaml.compose_all(t)),
        lambda t: list(pyyaml.load_all("\ufeff" + t, Loader=Loader)),
    ]
    for read in reads:
        assert outcome_of_pyyaml(read, stream(6, 4)) is None
        assert outcome_of_pyyaml(read, stream(6, 5)) == (15, 2)


def test_a_stream_is_counted_alike_as_the_budget_grows(api, request):
    # The stream has its floor and its ratio; both backends refuse at the same tag.
    text = "...\n".join(items(n) for n in (3, 7, 2, 9))
    seen = [
        outcome(STREAM_ROUTES[name], text, budget(floor, factor))
        for name in ("loads_all", "parse", "merge_keys")
        for factor in (1, 4, 9)
        for floor in range(0, 2400, 53)
    ]
    assert any(seen) and not all(seen)
    assert seen == request.config.stash.setdefault(STREAMS, seen)


STREAMS = pytest.StashKey()


def test_a_long_stream_of_tagged_documents_loads(api):
    # Far more tag text than the floor in all, and well under twice the text read.
    doc = "%TAG !e! tag:x,\n---\nname: &n service\nkind: !e!k web\nsame: *n\nports: [!e!p 80]\n"
    text = "...\n".join([doc] * 300)
    lim = budget(100, 2)
    for name in STREAM:
        assert outcome(STREAM_ROUTES[name], text, lim) is None, name
    assert len(oneyaml.loads_all(text, limits=lim)) == 300


LOADING = ("loads", "read", "merge_keys", "ruamel", "ruamel safe")


@pytest.mark.parametrize("route", LOADING)
def test_aliases_and_tags_share_one_budget(api, route):
    read = ROUTES[route]
    # Fifty bytes copied by the alias, then a tag.
    text = HEAD + f"- &a {'x' * 50}\n- *a\n- !e!t v\n"
    assert outcome(read, text, budget(152)) is None  # 50 and the anchor name, then 101
    assert outcome(read, text, budget(151)) == ("limit", 5, 3)
    # A tag (101), then an alias that copies the tagged node: its byte of text, its anchor name
    # and its tag.
    text = HEAD + "- &a !e!t v\n- *a\n"
    assert outcome(read, text, budget(204)) is None
    assert outcome(read, text, budget(203)) == ("limit", 4, 3)


@pytest.mark.parametrize("route", LOADING)
def test_an_alias_to_a_collection_copies_the_tags_in_it(api, route):
    read = ROUTES[route]
    # 303 for the three tags, then 2 bytes of text, 1 of anchor name and 303 of tags for each
    # copy.
    text = HEAD + "- &a !e!s [!e!x v, !e!y w]\n- *a\n- *a\n"
    assert outcome(read, text, budget(915)) is None
    assert outcome(read, text, budget(914)) == ("limit", 5, 3)


def test_the_budget_grows_with_the_document_read(api, request):
    text = "%TAG !e! tag:x," + "%C3%A9" * 40 + "\n---\n"
    text += "".join(f"- &a{i} !e!t {'ü' * 30}\n- *a{i}\n" for i in range(12))
    seen = {}
    for name in ("loads", "parse", "read"):
        seen[name] = [
            outcome(ROUTES[name], text, budget(floor, factor))
            for factor in (1, 3, 9)
            for floor in range(0, 3800, 97)
        ]
    assert any(seen["loads"]) and not all(seen["loads"])
    # The same on every backend: the second one compares with what the first one saw.
    first = request.config.stash.setdefault(SEEN, seen)
    assert seen == first


SEEN = pytest.StashKey()


@pytest.mark.parametrize(
    "text",
    [
        "- !!str x\n- !local y\n- !<tag:example.com,2000:z> z\n- ! 12\n",
        "%TAG !e! tag:x,\n---\n- !!str x\n- !local y\n- !<tag:example.com,2000:z> z\n- ! 12\n",
    ],
)
def test_tags_without_a_directive_prefix_are_not_charged(api, text):
    for name in ("loads", "parse", "read", "merge_keys"):
        assert outcome(ROUTES[name], text, budget(0)) is None


def test_compat_pyyaml_holds_to_the_budget(api, monkeypatch):
    monkeypatch.setattr(_api, "_DEFAULT_LIMITS", budget(1020))

    class Loader(pyyaml.SafeLoader):
        pass

    Loader.add_multi_constructor(PREFIX, lambda loader, suffix, node: suffix)
    reads = [
        lambda t: pyyaml.load(t, Loader=Loader),
        lambda t: list(pyyaml.load_all(t, Loader=Loader)),
        pyyaml.compose,
        lambda t: pyyaml.load("\ufeff" + t, Loader=Loader),
    ]
    for read in reads:
        assert outcome_of_pyyaml(read, items(10)) is None
        assert outcome_of_pyyaml(read, items(11)) == (12, 2)
        # aliases and tags together
        tail = f"- &a {'x' * 50}\n- *a\n"
        assert outcome_of_pyyaml(read, items(9) + tail) is None
        assert outcome_of_pyyaml(read, HEAD + tail + items(10)[len(HEAD) :]) == (13, 2)
        # a tagged node an alias copies: nine tags of 102 and one of 101 fit, 102 more do not
        assert outcome_of_pyyaml(read, items(9) + "- &a !e!t v\n- *a\n") == (12, 2)


def outcome_of_pyyaml(read, *args):
    try:
        read(*args)
    except pyyaml.YAMLError as exc:
        mark = exc.problem_mark
        return mark.line, mark.column
    return None


def test_a_refused_tag_is_never_built(api):
    # A thousand uses of 100 KB would be 100 MB; the budget stops them at ten.
    text = "%TAG !e! tag:x," + "a" * 100_000 + "\n---\n"
    text += "".join(f"- !e!t{i} v\n" for i in range(1000))
    lim = budget(1 << 20)
    for name in ("loads", "parse", "parse_float", "tags used"):
        tracemalloc.start()
        try:
            result = outcome(ROUTES[name], text, lim)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert result == ("limit", 13, 3)
        assert peak < 8 << 20, (name, peak)


@pytest.mark.parametrize(("limits", "fit"), [(Limits(), 335), (Limits.untrusted(), 41)])
def test_the_default_budgets(api, limits, fit):
    # A 200 KB prefix against the floor of 64 MiB, and of 8 MiB for untrusted input.
    head = "%TAG !e! tag:x," + "a" * 200_000 + "\n---\n"
    over = head + "".join(f"- !e!t{i} v\n" for i in range(fit + 1))
    for read in (ROUTES["loads"], ROUTES["parse"]):
        assert outcome(read, over, limits) == ("limit", fit + 3, 3)
    under = head + "".join(f"- !e!t{i} v\n" for i in range(fit))
    assert len(oneyaml.loads(under, limits=limits)) == fit


def test_a_large_input_shares_the_budget_the_same_way(api):
    # Long enough for the native backend to read it on more than one thread.
    pad = "#" * 200_000 + "\n"
    text = pad + HEAD + f"- &a {'x' * 50}\n- *a\n- !e!t v\n"
    for name in ("loads", "merge_keys", "tags used", "read"):
        assert outcome(ROUTES[name], text, budget(152)) is None  # 50 + 1 + 101
        assert outcome(ROUTES[name], text, budget(151)) == ("limit", 6, 3)


def test_the_event_listing_holds_to_the_default_budget(api):
    text = "%TAG !e! tag:x," + "a" * 200_000 + "\n---\n"
    over = text + "- !e!t v\n" * 336
    assert outcome(api.events_text, over) == ("limit", 338, 3)


def test_a_tag_is_paid_for_by_the_text_up_to_its_end(api):
    # The budget is one byte per byte read: what comes before the tag pays, what follows does not.
    for name in ("loads", "parse", "merge_keys"):
        paid = HEAD + "# " + "x" * 200 + "\n- !e!t x\n"
        assert outcome(ROUTES[name], paid, budget(0, 1)) is None
        late = HEAD + "- !e!t " + "x" * 200 + "\n"
        assert outcome(ROUTES[name], late, budget(0, 1)) == ("limit", 3, 3)
    # A tag that does not fit comes before a later fault; one that fits does not hide it.
    for name in ("loads", "parse"):
        text = HEAD + "- !e!t x\n- [\n"
        assert outcome(ROUTES[name], text, budget(0, 1)) == ("limit", 3, 3)
        assert (
            outcome(ROUTES[name], "%TAG !e! x:\n---\n- !e!t x\n- [\n", budget(0, 1))[0] == "syntax"
        )


def smallest(accepts):
    """The smallest floor for which ``accepts(floor)`` holds."""
    low, high = 0, 1 << 16
    assert accepts(high)
    while low < high:
        middle = (low + high) // 2
        low, high = (low, middle) if accepts(middle) else (middle + 1, high)
    return low


def called(text, limits):
    """A load that calls a function for the tag, which the native backend hands over."""
    return oneyaml.loads(text, limits=limits, tags={PREFIX + "t": str})


def floor_needed(read, text, factor):
    return smallest(lambda floor: outcome(read, text, budget(floor, factor)) is None)


NODES = {
    "plain": "- {t} some text\n",
    "quoted": '- {t} "some text"\n',
    "single": "- {t} 'some text'\n",
    "literal": "- {t} |\n    some text\n    more\n",
    "folded": "- {t} >-\n    some text\n    more\n",
    "flow sequence": "- {t} [a, {t} b]\n",
    "flow mapping": "- {t} {{a: b, c: {t} [d]}}\n",
    "block sequence": "- {t}\n  - a\n  - {t} b\n",
    "block mapping": "- {t} # why\n  a: b\n",
    "empty": "- {t}\n",
    "empty at a key": "- {t} : v\n",
    "key": "- {t} k: v\n",
    "long key": "- ? {t} |\n      k\n  : v\n",
    "value": "- k: {t} v\n",
    "anchored": "- &n {t} [x]\n",
    "anchor after": "- {t} &n [x]\n",
}
HANDLES = {
    "named": ("!e!", "!e!t"),
    "secondary": ("!!", "!!t"),
    "primary": ("!", "!t"),
}
# Each way the two backends come to count: their readers, lossless and not.
COUNTING = (
    "loads",
    "loads_all",
    "bytes",
    "merge_keys",
    "parse_float",
    "tags",
    "tags called",
    "parse",
    "parse utf-16",
    "ruamel base",
)


@pytest.mark.parametrize("handle", HANDLES)
@pytest.mark.parametrize("node", NODES)
def test_every_reader_charges_the_same_total(api, node, handle):
    name, tag = HANDLES[handle]
    head = f"%TAG {name} {PREFIX}\n---\n"
    body = NODES[node].format(t=tag) * 3
    uses = [i for i in range(len(body)) if body.startswith(tag, i)]
    total = 101 * len(uses)  # the prefix and one byte of suffix
    # From the start of the document to the end of its last tag.
    end = len("---\n") + uses[-1] + len(tag)
    # One byte of budget per byte read, and a comment before the nodes so that the text up to
    # the end of the last tag is one byte short of the total, or just enough for it. A reader
    # that counted any further than the tag would not see the difference.
    for short in (1, 0):
        pad = "#" + "x" * (total - short - end - 2) + "\n"
        text = head + pad + body
        unpaid = [101 * (n + 1) for n, at in enumerate(uses)]
        unpaid = [
            spent
            for spent, at in zip(unpaid, uses, strict=True)
            if spent > len("---\n") + len(pad) + at + len(tag)
        ]
        assert (total in unpaid) is bool(short)
        for route in COUNTING:
            read = ROUTES.get(route) or STREAM_ROUTES.get(route) or called
            assert floor_needed(read, text, 0) == total, route
            assert floor_needed(read, text, 1) == max(unpaid, default=0), (route, short)
        # A read of a parsed document sizes its budget from the whole document.
        assert floor_needed(ROUTES["read"], text, 0) == total


def test_a_loader_that_calls_a_function_on_a_key_counts_as_a_plain_one(api):
    text = "%TAG !e! tag:pppppp\n---\n!e!t [v, {!k x: 1}]\n"
    for floor in range(0, 40):
        limits = budget(floor, 1)
        plain = outcome(oneyaml.loads, text, limits=limits)
        assert outcome(oneyaml.loads, text, limits=limits, tags={"!k": str}) == plain


def nested(levels, pad):
    """Tagged collections ``levels`` deep around ``pad`` bytes, and an alias elsewhere."""
    inner = "!e!t [" * levels + "x" * pad + "]" * levels
    return f"%TAG !e! tag:x,\n---\nn: {inner}\na: &a 1\nb: *a\n"


@pytest.mark.native_only
def test_a_read_after_an_edit_does_not_put_together_every_nodes_text():
    from oneyaml import _native

    levels = 100
    doc = _native.parse(nested(levels, 20_000).encode(), Limits())
    doc.set(0, ["b"], 2)
    before = _native._test_tag_text()
    doc.value(0, [])
    doc.value(0, ["n"])
    # The edit is outside the tagged nodes: their text is as it was, and nothing is built.
    assert _native._test_tag_text() == before
    # An edit at the bottom of them: the outermost is put together once a read, not every one.
    doc.set(0, ["n"] + [0] * levels, "y")
    before = _native._test_tag_text()
    doc.value(0, ["n"])
    assert _native._test_tag_text() - before < len(doc.emit().decode())


@pytest.mark.native_only
def test_reading_a_scalar_after_an_edit_costs_nothing_of_the_stream():
    from oneyaml import _native

    text = "%TAG !e! tag:x,\n---\nn: 1\nk: !e!t 1\nl: [" + "v, " * 1000 + "v]\n"
    doc = _native.parse(text.encode(), Limits())
    before = _native._test_tag_text()
    for i in range(3):
        doc.set(0, ["n"], i)
        doc.value(0, ["n"])
        doc.value(0, ["k"])
    assert _native._test_tag_text() == before


@pytest.mark.parametrize("bom", ["", "\ufeff"])
def test_tags_are_found_in_an_edited_document(api, bom):
    text = bom + HEAD + "# café\nk: 1\nl:\n- &n !e!t cafes\n- !e!u [!e!v x]\n- *n\n"
    # Three tags of 101, and the copy of the first: its five bytes of text, its anchor name and
    # its tag.
    for edit in (
        lambda d: None,
        lambda d: d.__setitem__("k", 2),
        lambda d: d.set_comment("l", eol="c"),
    ):
        for floor, fits in ((410, True), (409, False)):
            doc = oneyaml.parse(text, limits=budget(3000))
            tight = oneyaml.parse(text, limits=budget(floor, 0))
            edit(doc)
            edit(tight)
            assert (outcome(tight.to_python) is None) is fits
            assert outcome(doc.to_python) is None


def test_a_budget_an_edit_leaves_behind_stays_refused(api):
    aliases = "[" + "*t, " * 14 + "*t]"
    text = HEAD + f"pad: {'x' * 1000}\nt: &t !e!t v\nl: {aliases}\nm: [" + "!e!u v, " * 4 + "w]\n"
    doc = oneyaml.parse(text, limits=budget(0, 1))
    assert outcome(doc.to_python)[0] == "limit"
    doc.patch([{"op": "remove", "path": "/pad"}])
    assert outcome(doc.to_python)[0] == "limit"
    doc.set_comment("l", eol="c")
    assert outcome(doc.to_python)[0] == "limit"
    doc["pad"] = "x" * 3000
    assert outcome(doc.to_python) is None


def test_tags_alone_over_the_budget_after_an_edit_are_refused(api):
    text = HEAD + f"pad: {'x' * 1000}\nm: [" + "!e!u v, " * 4 + "w]\n"
    doc = oneyaml.parse(text, limits=budget(0, 1))
    assert outcome(doc.to_python) is None
    doc.set_comment("m", eol="c")
    del doc["pad"]
    assert outcome(doc.to_python)[0] == "limit"
    assert outcome(lambda: doc["m"].to_python())[0] == "limit"
    doc["pad"] = "x" * 1000
    assert outcome(doc.to_python) is None


@pytest.mark.native_only
def test_a_parse_looks_over_tags_without_the_interpreter():
    from oneyaml import _native

    seen = threading.Event()
    done = threading.Event()

    def watch():
        while not done.is_set():
            if _native._test_hook_is(8):
                _native._test_hook(0)
                seen.set()
            time.sleep(0.0005)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        _native._test_hook(7)
        _native.parse(items(3), Limits())
    finally:
        done.set()
        watcher.join()
        _native._test_hook(0)
    assert seen.is_set()


def test_an_escaped_prefix_is_held_as_it_is_charged(api):
    text = "%TAG !e! tag:x," + "%41" * 10 + "\n---\n[!e!a 1, !e!b 2]\n"
    expected = ["tag:x," + "A" * 10 + c for c in "ab"]
    assert [v.tag for v in oneyaml.loads(text)] == expected
    assert [v.tag for v in oneyaml.parse(text).to_python()] == expected


def test_collections_are_counted_alike(api, request):
    row = "- !e!m # c\n  k: !e!s [" + "v" * 40 + "]\n  l: &bN !e!n\n    - w\n  m: *bN\n"
    text = HEAD + "".join(row.replace("bN", f"b{i}") for i in range(6))
    seen = [
        outcome(ROUTES[name], text, budget(floor, factor))
        for name in ("loads", "parse", "read")
        for factor in (1, 4)
        for floor in range(0, 4000, 13)
    ]
    assert any(seen) and not all(seen)
    assert seen == request.config.stash.setdefault(SHAPES, seen)


SHAPES = pytest.StashKey()


def test_a_bare_bang_is_no_use_of_the_primary_handle(api):
    text = f"%TAG ! {PREFIX}\n---\n- ! 12\n"
    for name in ("loads", "parse"):
        assert outcome(ROUTES[name], text, budget(0)) is None


def test_a_directive_is_found_wherever_a_line_may_start(api):
    head = "# 100% sure, and %TAG in a comment\n"
    for start in ("", head, "\ufeff", head.replace("\n", "\r"), head + "a: 1\n...\n"):
        text = start + items(11)
        name = "loads_all" if "..." in start else "loads"
        for read in (getattr(oneyaml, name), oneyaml.parse):
            assert outcome(read, text, limits=budget(1000))[0] == "limit", (start, read)


def test_a_tag_is_handed_out_written_out_never_under_its_handle(api):
    # A long handle for a short prefix: handing the tag out as written, once for each alias,
    # would give far more text than the prefix that is charged.
    handle = "!" + "h" * 60 + "!"
    text = f"%TAG {handle} t:\n---\n- &a {handle}x 1\n- *a\n- &b {handle}s [2]\n- *b\n"
    doc = oneyaml.parse(text)
    handed_out = [
        oneyaml.loads(text),
        api.events_text(text),
        doc.to_python(),
        [doc[i].tag for i in range(4)],
        oneyaml.dumps(oneyaml.loads(text)),
        [node.tag for node in pyyaml.compose(text).value],
        *(YAML(typ=typ).load(text) for typ in ("rt", "safe", "base")),
    ]
    assert "h" * 60 not in repr(handed_out)
    # A ruamel round trip writes the source again: each alias stays an alias.
    out = io.StringIO()
    y = YAML()
    y.dump(y.load(text), out)
    assert out.getvalue() == text


def test_a_view_is_charged_for_the_tag_of_a_node_outside_it(api):
    # The alias points straight at a tagged node: its two bytes, its name and its tag of 101.
    text = HEAD + "a: &a !e!t ab\nl: [*a, *a]\n"
    for floor, fits in ((205, True), (204, False)):
        # The view builds the node once, tag and all, and is charged for that too:
        # 101 and twice 104. One copy in a whole document is 101 and 104.
        view = oneyaml.parse(text, limits=budget(floor + 104))["l"]
        assert (outcome(view.to_python) is None) is fits
        for name in ("loads", "read", "ruamel", "ruamel safe"):
            one = HEAD + "- &a !e!t ab\n- *a\n"
            assert (outcome(ROUTES[name], one, budget(floor)) is None) is fits, name


# A scalar inside a copied collection that is also named on its own is charged where it is
# walked, not a second time at its alias: a view fits the budget the whole document does.
def test_a_view_charges_a_tag_in_a_copied_collection_once(api):
    text = "%TAG !e! tag:x," + "p" * 94 + "\n---\nx: &m {k: &s !e!t v}\nv: [*s, *m]\n"
    # The tag (101), the copy of the scalar (103, its name included) and of the mapping (its
    # name, its key and 103).
    for floor, fits in ((309, True), (308, False)):
        limits = budget(floor)
        view = outcome(lambda limits=limits: oneyaml.parse(text, limits=limits)["v"].to_python())
        assert (view is None) is fits
        assert (outcome(oneyaml.loads, text, limits=limits) is None) is fits


# An error report reads the text again to place an empty key. That reading must not build the
# tags the first one stopped short of.
def test_placing_an_error_builds_no_tag_text(api):
    head = "%TAG !e! tag:" + "p" * 100_000 + "\n---\n"
    text = "? \n? \n...\n" + head + "- !e!t v\n" * 1000
    tracemalloc.start()
    try:
        assert outcome(oneyaml.loads_all, text, limits=budget(1_000_000))[0] == "duplicate-key"
        assert tracemalloc.get_traced_memory()[1] < 20_000_000
    finally:
        tracemalloc.stop()

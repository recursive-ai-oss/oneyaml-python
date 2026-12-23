"""Under ``Limits.untrusted()``, a call that returns a whole stream holds all its documents to one
alias budget, beside the budget each document has."""

import copy
import pickle

import pytest

import oneyaml
from oneyaml import Limits, YAMLError, _api
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML


def shared(**budgets):
    return Limits.untrusted().replace(**budgets)


def ruamel(typ, text, limits):
    y = YAML(typ=typ)
    y.limits = limits
    return list(y.load_all(text))


ROUTES = {
    "loads_all": lambda t, lim: oneyaml.loads_all(t, limits=lim),
    "merge_keys": lambda t, lim: oneyaml.loads_all(t, limits=lim, merge_keys=True),
    "parse_float": lambda t, lim: oneyaml.loads_all(t, limits=lim, parse_float=float),
    "tags": lambda t, lim: oneyaml.loads_all(t, limits=lim, tags={"!unused": str}),
    "ruamel": lambda t, lim: ruamel("rt", t, lim),
    "ruamel safe": lambda t, lim: ruamel("safe", t, lim),
    # A leading zero makes the ruamel reader go through the document.
    "ruamel 1.1": lambda t, lim: ruamel("safe", t.replace("k: 1", "k: 010"), lim),
}


def outcome(read, *args):
    try:
        read(*args)
    except YAMLError as exc:
        return exc.category, exc.line, exc.column
    return None


def docs(*aliases, size=50):
    """Documents that copy a scalar of ``size`` bytes the given numbers of times."""
    return "...\n".join(f"k: 1\na: &a {'x' * size}\nb:\n" + "- *a\n" * n for n in aliases)


@pytest.mark.parametrize("route", ROUTES)
def test_alias_bytes_are_counted_over_the_stream(api, route):
    read, limits = ROUTES[route], shared(alias_bytes=(0, 204))
    assert outcome(read, docs(2, 2), limits) is None
    # Each document copies 150 bytes at most; the fifth copy of the stream does not fit.
    assert outcome(read, docs(2, 3), limits) == ("limit", 12, 3)
    assert outcome(read, docs(1, 1, 1, 2), limits) == ("limit", 20, 3)


@pytest.mark.parametrize("route", ROUTES)
def test_alias_nodes_are_counted_over_the_stream(api, route):
    read, limits = ROUTES[route], shared(alias_nodes=(0, 4))
    assert outcome(read, docs(2, 2, size=1), limits) is None
    assert outcome(read, docs(2, 3, size=1), limits) == ("limit", 12, 3)


def test_tags_and_aliases_share_the_stream_budget(api):
    # Each alias of docs() costs 51: its 50 bytes and the anchor name.
    tagged = "%TAG !e! tag:x," + "p" * 94 + "\n---\n- !e!t v\n"  # 101 bytes a tag
    text = docs(2) + "...\n" + tagged
    for name in ROUTES:
        assert outcome(ROUTES[name], text, shared(alias_bytes=(0, 203))) is None, name
        assert outcome(ROUTES[name], text, shared(alias_bytes=(0, 202))) == ("limit", 9, 3), name
    text = tagged + "...\n" + docs(2)
    for name in ROUTES:
        assert outcome(ROUTES[name], text, shared(alias_bytes=(0, 202))) == ("limit", 9, 3), name


def test_compat_pyyaml_counts_over_the_stream(api, monkeypatch):
    monkeypatch.setattr(_api, "_DEFAULT_LIMITS", shared(alias_bytes=(0, 204)))

    def refused(read, text):
        try:
            list(read(text))
        except pyyaml.YAMLError as exc:
            return exc.problem_mark.line, exc.problem_mark.column
        return None

    for read in (pyyaml.safe_load_all, pyyaml.compose_all):
        assert refused(read, docs(2, 2)) is None
        assert refused(read, docs(2, 3)) == (11, 2)


def test_a_stream_is_counted_alike_as_the_budget_grows(api, request):
    text = docs(3, 7, 2, 9, size=20)
    seen = [
        outcome(ROUTES[name], text, shared(alias_bytes=(factor, floor), alias_nodes=(factor, 9)))
        for name in ("loads_all", "merge_keys", "ruamel", "ruamel safe")
        for factor in (1, 2, 4)
        for floor in range(0, 500, 11)
    ]
    assert any(seen) and not all(seen)
    assert seen == request.config.stash.setdefault(SEEN, seen)


SEEN = pytest.StashKey()


def test_a_long_stream_that_uses_anchors_loads(api):
    # Far past both floors in all, and well under twice what has been read.
    doc = (
        "name: &name service-frontend\nlabels: &l {app: *name, tier: web}\n"
        "selector: *l\nports: [80, 443]\nprobe: {path: /health, host: *name}\n"
    )
    text = "...\n".join([doc] * 300)
    limits = shared(alias_bytes=(2, 100), alias_nodes=(2, 20))
    for name in ROUTES:
        assert outcome(ROUTES[name], text, limits) is None, name
    assert len(oneyaml.loads_all(text, limits=limits)) == 300


@pytest.mark.parametrize("route", ROUTES)
def test_other_limits_count_each_document_alone(api, route):
    limits = Limits(alias_bytes=(0, 204), alias_nodes=(0, 4))
    assert outcome(ROUTES[route], docs(2, 2, 2, 2), Limits(alias_bytes=(0, 204))) is None
    assert outcome(ROUTES[route], docs(4, 4, 4, size=1), limits) is None


def test_copies_of_the_untrusted_limits_still_count_the_stream():
    limits = shared(alias_bytes=(0, 204))
    for other in (limits.replace(depth=50), pickle.loads(pickle.dumps(limits)), copy.copy(limits)):
        assert outcome(ROUTES["loads_all"], docs(2, 3), other) == ("limit", 12, 3)
    assert Limits.untrusted() == Limits.untrusted() != Limits.untrusted().replace(depth=2)


def message_of(read, *args):
    with pytest.raises(YAMLError) as raised:
        read(*args)
    return raised.value.category, raised.value.message


def shared_message(field):
    return (
        "the documents of the stream share one alias budget and together go past it: raise "
        f"{field} with Limits.replace(...), or set alias_per_stream=False for a budget per document"
    )


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("field", "other"), [("alias_bytes", "alias_nodes"), ("alias_nodes", "alias_bytes")]
)
def test_the_refusal_names_what_lifts_it(api, route, field, other):
    read = ROUTES[route]
    limits = shared(**{field: (0, 204 if field == "alias_bytes" else 4), other: None})
    text = docs(2, 3, size=50 if field == "alias_bytes" else 1)
    category, message = message_of(read, text, limits)
    assert category == "limit"
    # ruamel wraps the message with where it happened.
    assert shared_message(field) in message
    assert outcome(read, text, limits.replace(**{field: (0, 10_000)})) is None
    assert outcome(read, text, limits.replace(alias_per_stream=False)) is None


def test_the_refusal_at_a_tag_after_aliases_says_the_same(api):
    tagged = "%TAG !e! tag:x," + "p" * 94 + "\n---\n- !e!t v\n"
    text = docs(2) + "...\n" + tagged
    for name in ROUTES:
        limits = shared(alias_bytes=(0, 202))
        assert shared_message("alias_bytes") in message_of(ROUTES[name], text, limits)[1], name
        assert outcome(ROUTES[name], text, limits.replace(alias_per_stream=False)) is None, name


@pytest.mark.parametrize("route", ROUTES)
def test_a_document_over_its_own_budget_is_not_told_about_the_stream(api, route):
    message = message_of(ROUTES[route], docs(5), shared(alias_bytes=(0, 204)))[1]
    assert "share" not in message and "alias_per_stream" not in message


def test_the_setting_can_be_turned_on_over_the_defaults(api):
    limits = Limits(alias_bytes=(0, 204), alias_per_stream=True)
    assert outcome(ROUTES["loads_all"], docs(2, 3), limits) == ("limit", 12, 3)
    assert outcome(ROUTES["loads_all"], docs(2, 3), Limits(alias_bytes=(0, 204))) is None


def test_the_setting_is_a_field_like_the_others():
    assert Limits().alias_per_stream is False
    assert Limits.none().alias_per_stream is False
    assert Limits.untrusted().alias_per_stream is True
    assert Limits().replace(alias_per_stream=True) == Limits(alias_per_stream=True) != Limits()
    assert "alias_per_stream=True" in repr(Limits.untrusted())
    assert eval(repr(Limits.untrusted()), {"Limits": Limits}) == Limits.untrusted()
    with pytest.raises(TypeError):
        Limits(alias_per_stream=1)

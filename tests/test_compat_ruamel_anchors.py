"""Anchors and aliases through the ruamel module: what a dump writes reads back as what the
loaded tree holds, whatever was assigned, shared or removed."""

import io
import random

import pytest

import oneyaml
from oneyaml.compat.ruamel import YAML, CommentedMap, CommentedSeq
from oneyaml.compat.ruamel.scalarstring import PlainScalarString


def dumped(data):
    out = io.StringIO()
    YAML().dump(data, out)
    return out.getvalue()


def plain(tree):
    if isinstance(tree, dict):
        return {k: plain(v) for k, v in tree.items()}
    if isinstance(tree, list):
        return [plain(v) for v in tree]
    return tree


def put(path, value):
    def edit(data):
        for step in path[:-1]:
            data = data[step]
        data[path[-1]] = value

    return edit


def drop(key):
    return lambda data: data.__delitem__(key)


# (source, edit, what is written)
CASES = [
    # The anchor moves to the first place that still holds the old value.
    ("n: &n 1\nk:\n- *n\n", put(["n"], 2), "n: 2\nk:\n- &n 1\n"),
    ("- &n s\n- *n\n- *n\n", put([0], "t"), "- t\n- &n s\n- *n\n"),
    ("n: &n 1\nk: *n\nm: *n\n", drop("n"), "k: &n 1\nm: *n\n"),
    ("n: &n [1, 2]\nk: *n\n", put(["n"], 3), "n: 3\nk: &n [1, 2]\n"),
    ("n: &n\n  a: 1\nk: *n\n", put(["n"], "s"), "n: s\nk: &n\n  a: 1\n"),
    # Another alias still reads the new value: the anchor stays, the old value is written out.
    ("n: &n 1\nk: *n\nm: *n\n", lambda d: (put(["n"], 2)(d), put(["m"], 2)(d)), None),
    # Only the alias changes: it is written out and the anchor stays.
    ("n: &n [1]\nk: *n\n", put(["k"], {"z": 1}), "n: &n [1]\nk:\n  z: 1\n"),
    ("n: &n {x: 1}\nk: *n\n", put(["k"], {"z": 1}), None),
    # A change inside a shared collection is read by every alias of it.
    ("n: &n {x: 1}\nk: *n\n", put(["k", "x"], 2), "n: &n {x: 2}\nk: *n\n"),
    # An alias used as a key keeps the key the tree has.
    ("x: &k a\nm: {*k : 2}\n", put(["x"], "q"), "x: q\nm: {&k a : 2}\n"),
    # One object put where another collection was.
    ("a: {x: 1}\nb: {y: 2}\n", lambda d: put(["b"], d["a"])(d), "a: {x: 1}\nb: {x: 1}\n"),
]


@pytest.mark.parametrize(("src", "edit", "text"), CASES)
def test_a_dump_writes_what_the_tree_holds(api, src, edit, text):
    data = YAML().load(src)
    edit(data)
    out = dumped(data)
    assert oneyaml.loads(out) == plain(data)
    if text is not None:
        assert out == text


# ---- generated ---------------------------------------------------------------------------------


def stream(rng):
    """A document with anchors, and aliases as values and as keys."""
    names = [0]
    done: list[tuple[str, bool]] = []  # (anchor, whether it names a scalar)

    def node(depth, flow):
        if done and rng.random() < 0.2:
            return "*" + rng.choice(done)[0], False
        anchor = None
        if depth and rng.random() < 0.25:
            names[0] += 1
            anchor = f"a{names[0]}"
        kinds = ["scalar"] * 3 + (["map", "seq"] if depth < 3 else [])
        kind = "map" if depth == 0 else rng.choice(kinds)
        block = not flow and kind != "scalar" and rng.random() < 0.7
        if kind == "scalar":
            body = rng.choice(["v", "w w", "12", "'q'", "true"])
        else:
            entries = []
            used = set()
            for i in range(rng.randint(1, 3)):
                if kind == "seq":
                    entries.append((None, node(depth + 1, flow or not block)))
                    continue
                # A key's alias is chosen first: it stands before the value in the text.
                scalars = [n for n, is_scalar in done if is_scalar and n not in used]
                key = f"k{i}"
                if scalars and rng.random() < 0.1:
                    name = rng.choice(scalars)
                    used.add(name)
                    key = f"*{name} "
                entries.append((key, node(depth + 1, flow or not block)))
            if block:
                lines = []
                for key, (text, nested) in entries:
                    lead = "-" if key is None else f"{key}:"
                    if nested:
                        head, _, rest = text.partition("\n")
                        if not head.startswith("&"):
                            head, rest = "", text
                        lines.append(f"{lead} {head}".rstrip())
                        lines.extend("  " + line for line in rest.split("\n"))
                    else:
                        lines.append(f"{lead} {text}")
                body = "\n".join(lines)
            else:
                parts = [t if k is None else f"{k}: {t}" for k, (t, _) in entries]
                body = (
                    "{" + ", ".join(parts) + "}" if kind == "map" else "[" + ", ".join(parts) + "]"
                )
        if anchor:
            done.append((anchor, kind == "scalar"))
            body = f"&{anchor}" + ("\n" if block else " ") + body
        return body, block

    return node(0, False)[0] + "\n"


def containers(data):
    found, work = [], [data]
    seen = set()
    while work:
        node = work.pop()
        if isinstance(node, (CommentedMap, CommentedSeq)) and id(node) not in seen:
            seen.add(id(node))
            found.append(node)
            work.extend(node.values() if isinstance(node, dict) else node)
    return found


def reaches(node, other):
    return any(found is other for found in containers(node))


def assign(rng, data):
    every = containers(data)
    node = rng.choice(every)
    keys = list(node) if isinstance(node, dict) else list(range(len(node)))
    what = rng.choice(["set", "set", "set", "share", "delete", "add"])
    new = rng.choice(["z", 7, False, None, "v", 12, [1], {"n": "v"}, []])
    if what == "add" or not keys:
        if isinstance(node, dict):
            node["new"] = new
        else:
            node.insert(rng.randint(0, len(node)), new)
        return (what, new)
    key = rng.choice(keys)
    if what == "delete":
        del node[key]
        return (what, key)
    if what == "share":
        other = rng.choice(every)
        if not reaches(other, node):
            new = other
    node[key] = new
    return (what, key, plain(new))


def check(seed):
    rng = random.Random(seed)
    text = stream(rng)
    try:
        data = YAML().load(text)
    except oneyaml.YAMLError as exc:  # an alias key may repeat a key
        assert "duplicate" in str(exc), (seed, text, exc)
        return None
    if not containers(data):
        return None
    done = [assign(rng, data) for _ in range(rng.randint(1, 3))]
    try:
        out = dumped(data)
    except oneyaml.YAMLError as exc:
        return (seed, text, done, str(exc))
    try:
        got = oneyaml.loads(out)
    except oneyaml.YAMLError as exc:
        raise AssertionError((seed, text, done, out, str(exc))) from None
    assert got == plain(data), (seed, text, done, out)
    return True


def run_seeds(start, count):
    results = [check(seed) for seed in range(start, start + count)]
    refused = [r for r in results if isinstance(r, tuple)]
    assert not refused, (len(refused), min(refused, key=lambda r: len(r[1])))
    assert results.count(True) > count // 2


def test_generated_assignments_read_back(api):
    run_seeds(0, 700)


@pytest.mark.slow
@pytest.mark.parametrize("start", range(10_000, 50_000, 5_000))
def test_generated_assignments_read_back_over_many_documents(api, start):
    run_seeds(start, 5_000)


# As ruamel.yaml 0.19.1: an anchor that was asked for is written when the object is held in more
# than one place, or always with always_dump.
ANCHORS = [
    ("a:\n  x: 1\nb: 2\n", "a", True, "a: &n\n  x: 1\nb: 2\n"),
    ("a:\n  x: 1\nb: 2\n", "a", False, "a:\n  x: 1\nb: 2\n"),
    ("a: [1]\nb: 2\n", "a", True, "a: &n [1]\nb: 2\n"),
    ("- a: 1\n- 2\n", 0, True, "- &n\n  a: 1\n- 2\n"),
    ("a: &o [1]\nb: *o\n", "a", False, "a: &n [1]\nb: *n\n"),
    ("a: &o [1]\nb: 2\n", "a", True, "a: &n [1]\nb: 2\n"),
    ("a: &o [1]\nb: 2\n", "a", False, "a: [1]\nb: 2\n"),
]


@pytest.mark.parametrize(("src", "key", "always", "text"), ANCHORS)
def test_an_anchor_set_on_a_loaded_collection_is_written(api, src, key, always, text):
    data = YAML().load(src)
    data[key].yaml_set_anchor("n", always_dump=always)
    assert dumped(data) == text


def test_an_anchor_on_the_root_and_on_data_built_by_the_program(api):
    data = YAML().load("a: 1\n")
    data.yaml_set_anchor("r", always_dump=True)
    assert dumped(data) == "&r\na: 1\n"
    built = CommentedMap(a=CommentedSeq([1]))
    built["a"].yaml_set_anchor("s", always_dump=True)
    built["b"] = PlainScalarString("v")
    built["b"].yaml_set_anchor("t", always_dump=True)
    out = dumped(built)
    assert "&s" in out and "&t v" in out
    assert oneyaml.loads(out) == {"a": [1], "b": "v"}


@pytest.mark.parametrize("name", ["a b", "a,b", "[x]", "", "a\n"])
def test_a_name_that_cannot_be_an_anchor_is_refused(api, name):
    with pytest.raises(ValueError):
        YAML().load("a: [1]\n")["a"].yaml_set_anchor(name)


def test_a_name_in_use_elsewhere_is_refused_rather_than_taking_its_aliases(api):
    data = YAML().load("a: &n 1\nb: [2]\nc: *n\n")
    data["b"].yaml_set_anchor("n", always_dump=True)
    with pytest.raises(oneyaml.YAMLError):
        dumped(data)


def test_each_document_of_a_stream_is_settled(api):
    data = list(YAML().load_all("n: &n 1\nk: *n\n---\nn: &n 2\nk: *n\n"))
    data[0]["n"] = 3
    data[1]["n"] = 4
    out = io.StringIO()
    YAML().dump_all(data, out)
    assert out.getvalue() == "n: 3\nk: &n 1\n---\nn: 4\nk: &n 2\n"

"""Helpers for the comparison of the ruamel compat module with ruamel.yaml on the conformance cases.

The functions give, for each case, what happened, so that the tests can pin the exact list of
differences (``ruamel_differences.json``) and of edits the engine cannot make
(``ruamel_edit_gaps.json``).
"""

from __future__ import annotations

import datetime
import math
import pathlib
import re
from typing import Any

import oneyaml
from oneyaml.compat.ruamel import YAML

# Inputs on which ruamel's own loader does work that doubles with every level of nesting, so
# loading them through ruamel never finishes. They are left out of the comparison of loads
# (``reference_load=True``) and nothing else; the compat module reads them in under a millisecond.
RUAMEL_NEVER_FINISHES = {"own/safety/duplicate-keys-nested-200-levels-deep"}


def conformance_cases(root: str, reference_load: bool = False):
    """(case id, path) of every yaml-test-suite input and every other conformance case input."""
    suites = pathlib.Path(root) / "suites"
    for p in sorted(suites.glob("yaml-test-suite/data-*/**/in.yaml")):
        rel = p.parent.relative_to(suites / "yaml-test-suite").as_posix().split("/", 1)[1]
        yield "yts/" + rel, p
    for p in sorted(suites.glob("own/cases/*/*/input.yaml")):
        cid = "own/" + p.parent.relative_to(suites / "own/cases").as_posix()
        if reference_load and cid in RUAMEL_NEVER_FINISHES:
            continue
        yield cid, p


def _kind(v: Any) -> Any:
    for base in (bool, int, float, str, dict, list):
        if isinstance(v, base):
            return base
    if isinstance(v, datetime.datetime):
        return datetime.datetime
    return type(v)


def same(a: Any, b: Any) -> bool:
    """Equal values of equal kinds (1 is not True; a wrapper type is its base), nan equals nan,
    mappings in the same order. No recursion."""
    work = [(a, b)]
    while work:
        x, y = work.pop()
        if isinstance(x, dict) and isinstance(y, dict):
            if len(x) != len(y):
                return False
            for (ka, va), (kb, vb) in zip(x.items(), y.items(), strict=True):
                work.append((ka, kb))
                work.append((va, vb))
        elif isinstance(x, (list, tuple)) and isinstance(y, (list, tuple)):
            if len(x) != len(y):
                return False
            work.extend(zip(x, y, strict=True))
        else:
            if _kind(x) is not _kind(y):
                return False
            if isinstance(x, float) and math.isnan(x) and math.isnan(y):
                continue
            try:
                if x != y:
                    return False
            except Exception:
                return False
    return True


def load_difference(theirs_cls: Any, text: str, typ: str) -> str | None:
    """None when ruamel and the compat module read ``text`` alike in mode ``typ``, else a short
    description of how they differ. ``None`` is also returned when ruamel itself runs out of
    stack, which says nothing about the compat module."""
    try:
        ref, ref_err = theirs_cls(typ=typ).load(text), None
    except RecursionError:
        return None
    except Exception as exc:
        ref, ref_err = None, exc
    try:
        got, got_err = YAML(typ=typ).load(text), None
    except oneyaml.YAMLError as exc:
        got, got_err = None, exc
    if ref_err is not None and got_err is not None:
        return None
    if ref_err is not None:
        return "ruamel rejects input that YAML 1.2 accepts"
    if got_err is not None:
        if re.search(r"refers to a node that contains it|a recursive alias", str(got_err)):
            return "ruamel builds a collection that contains itself; oneyaml refuses"
        return (
            "the limits refuse input that ruamel builds"
            if got_err.category == "limit"
            else "ruamel accepts input that YAML 1.2 forbids"
        )
    if same(ref, got):
        return None
    if typ == "rt" and "<<" in text:
        return "rt keeps a merge key as an ordinary key; ruamel merges it"
    if typ == "rt" and "!" in text:
        return "rt reads a tagged node as oneyaml.Tagged; ruamel wraps it in its own types"
    return "ruamel reads a different value"


# ---- edit scripts --------------------------------------------------------------------------------


def _paths(data: Any) -> list[tuple[tuple, Any]]:
    out = []
    stack = [((), data)]
    while stack:
        path, node = stack.pop()
        out.append((path, node))
        if isinstance(node, dict):
            # A round-trip tree does not have "<<" as a key, in either library.
            stack.extend(((*path, k), v) for k, v in node.items() if k != "<<")
        elif isinstance(node, list):
            stack.extend(((*path, i), v) for i, v in enumerate(node))
    return out


def _get(data: Any, path: tuple) -> Any:
    for k in path:
        data = data[k]
    return data


def edit_scripts(data: Any) -> list[tuple[str, Any]]:
    """Edits that make sense for ``data``: (name, function that applies it in place)."""
    nodes = sorted(_paths(data), key=lambda t: (len(t[0]), str(t[0])))
    scripts: list[tuple[str, Any]] = []
    leaves = [p for p, n in nodes if not isinstance(n, (dict, list)) and p]
    if leaves:
        first, last = leaves[0], leaves[-1]
        scripts.append(
            (
                "set-first-leaf",
                lambda x: _get(x, first[:-1]).__setitem__(first[-1], "changed value"),
            )
        )
        scripts.append(
            ("set-last-leaf-int", lambda x: _get(x, last[:-1]).__setitem__(last[-1], 12345))
        )
    if isinstance(data, dict) and data:
        scripts.append(("add-key", lambda x: x.__setitem__("zz_new", {"a": [1, 2], "b": "t"})))
        scripts.append(("del-first-key", lambda x: x.__delitem__(next(iter(x)))))
    if isinstance(data, list):
        scripts.append(("append", lambda x: x.append("zz_new")))
        if data:
            scripts.append(("del-first-item", lambda x: x.__delitem__(0)))
    seqs = [p for p, n in nodes if isinstance(n, list) and n]
    if seqs:
        scripts.append(("insert-seq", lambda x: _get(x, seqs[0]).insert(1, "ins")))
        scripts.append(("pop-seq", lambda x: _get(x, seqs[-1]).pop()))
    maps = [p for p, n in nodes if isinstance(n, dict) and n]
    if maps:
        scripts.append(("add-key-deep", lambda x: _get(x, maps[-1]).__setitem__("zz_k", "v")))
    return scripts


def edit_outcome(text: str, name: str) -> str:
    """What the edit script ``name`` does to ``text`` through the compat module: ``ok`` (the
    output reads back as the edited data), ``refused`` (the library says it cannot make the edit),
    ``wrong`` or ``unreadable`` (it made an edit that changes other data, or broke the document).
    Any other exception is a bug and propagates."""
    expected = oneyaml.loads(text)
    fn = dict(edit_scripts(expected))[name]
    fn(expected)
    y = YAML()
    data = y.load(text)
    fn(data)
    import io

    out = io.StringIO()
    try:
        y.dump(data, out)
    except oneyaml.YAMLError:
        return "refused"
    try:
        back = oneyaml.loads(out.getvalue())
    except oneyaml.YAMLError:
        return "unreadable"
    return "ok" if same(back, expected) else "wrong"


# ---- insert, style strings, comments and lc ------------------------------------------------------

FEATURES = ("insert", "literal", "quoted", "eol-comment", "above-comment", "start-comment")
_MARK = "added note"


def _first(data: Any, want: type) -> Any:
    """The path of the first non-empty collection of type ``want``, outermost first."""
    found = [p for p, n in _paths(data) if isinstance(n, want) and n]
    return min(found, key=lambda p: (len(p), str(p))) if found else None


def feature_edit(module: str, data: Any, name: str) -> Any:
    """The edit ``name`` as a function that applies it in place with the classes of ``module``,
    or None when ``data`` has no place for it."""
    import importlib

    strings = importlib.import_module(module + ".scalarstring")
    maps = _first(data, dict)
    if name in ("literal", "quoted"):
        leaves = sorted(
            (p for p, n in _paths(data) if p and not isinstance(n, (dict, list))),
            key=lambda p: (len(p), str(p)),
        )
        if not leaves:
            return None
        path = leaves[-1]
        value = (
            strings.LiteralScalarString("one\ntwo\n")
            if name == "literal"
            else strings.DoubleQuotedScalarString("in quotes")
        )
        return lambda x: _get(x, path[:-1]).__setitem__(path[-1], value)
    if maps is None:
        return None
    keys = list(_get(data, maps))
    if name == "insert":
        return lambda x: _get(x, maps).insert(len(keys) // 2, "zz_new", "v")
    if name == "eol-comment":
        return lambda x: _get(x, maps).yaml_add_eol_comment(_MARK, keys[0])
    if name == "above-comment":
        return lambda x: _get(x, maps).yaml_set_comment_before_after_key(keys[-1], before=_MARK)
    return lambda x: _get(x, maps).yaml_set_start_comment(_MARK)


def _plain_data(value: Any) -> Any:
    """``value`` with style strings as the text they hold."""
    if isinstance(value, dict):
        return {k: _plain_data(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain_data(v) for v in value]
    return str(value) if isinstance(value, str) else value


def _apply_feature(cls: Any, module: str, text: str, name: str) -> tuple[str, Any]:
    """``(outcome, expected data)``: "ok" when the output reads back as the edited data and holds
    the comment asked for."""
    import io

    y = cls()
    data = y.load(text)
    edit = feature_edit(module, data, name)
    assert edit is not None
    edit(data)
    expected = _plain_data(data)  # the tree is what the output has to read back as
    out = io.StringIO()
    try:
        y.dump(data, out)
    except oneyaml.YAMLError as exc:
        said = re.sub(r" \(line \d+.*\)$", "", str(exc))
        return f"refuses: {said}", expected
    except Exception:
        return "fails", expected
    try:
        back = _plain_data(YAML().load(out.getvalue()))
    except oneyaml.YAMLError:
        return "writes a document that does not read back", expected
    if not same(back, expected):
        return "writes different data", expected
    if name.endswith("comment") and _MARK not in out.getvalue():
        return "leaves the comment out", expected
    return "ok", expected


def _lc_table(data: Any) -> list:
    out = []
    for path, node in sorted(_paths(data), key=lambda t: str(t[0])):
        if not isinstance(node, (dict, list)):
            continue
        out.append((path, "start", (node.lc.line, node.lc.col)))
        for k in node if isinstance(node, dict) else range(len(node)):
            if isinstance(node, dict):
                try:
                    out.append((path, "key", tuple(node.lc.key(k))))
                    out.append((path, "value", tuple(node.lc.value(k))))
                except (KeyError, TypeError):  # a merged key has no place, in either library
                    out.append((path, "merged", k))
            else:
                out.append((path, "item", tuple(node.lc.item(k))))
    return out


def _is_empty_value(data: Any, path: tuple, kind: str, _at: tuple) -> bool:
    if kind not in ("value", "item"):
        return False
    node = _get(data, path)
    keys = node if isinstance(node, dict) else range(len(node))
    return any(node[k] is None for k in keys)


def lc_difference(theirs_cls: Any, text: str) -> str | None:
    ref = _lc_table(theirs_cls().load(text))
    got = _lc_table(YAML().load(text))
    if ref == got:
        return None
    data = oneyaml.loads(text)
    differ = [a for a, b in zip(ref, got, strict=False) if a != b]
    if len(ref) == len(got) and all(_is_empty_value(data, *row) for row in differ):
        return "lc: an empty value is just after its indicator; ruamel points at the next token"
    kinds = sorted({a[1] for a in differ})
    return "lc differs: " + ", ".join(kinds) if kinds else "lc differs: entries"


def feature_difference(theirs_cls: Any, text: str, name: str) -> tuple[str | None, str]:
    """``(difference, our outcome)``; a difference is None when both did alike."""
    try:
        theirs = _apply_feature(theirs_cls, "ruamel.yaml", text, name)[0]
    except Exception:
        theirs = "fails"
    ours = _apply_feature(YAML, "oneyaml.compat.ruamel", text, name)[0]
    if theirs == ours:
        return None, ours
    theirs = "does it" if theirs == "ok" else theirs
    ours_said = "does it" if ours == "ok" else ours
    return f"ruamel {theirs}; oneyaml {ours_said}", ours

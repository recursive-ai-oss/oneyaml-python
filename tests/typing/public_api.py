"""The public API as a caller's type checker sees it. Checked by mypy --strict, never run."""

from __future__ import annotations

import io
from typing import Any

from typing_extensions import assert_type

import oneyaml
from oneyaml import Document, Limits, Location, Tagged, YAMLError
from oneyaml.compat import pyyaml, ruamel


def values(text: str, data: bytes) -> None:
    assert_type(oneyaml.loads(text), Any)
    assert_type(oneyaml.loads(data, limits=Limits.untrusted(), merge_keys=True), Any)
    assert_type(oneyaml.loads_all(text, parse_float=str, tags={"!x": repr}), list[Any])
    assert_type(oneyaml.load(io.StringIO(text)), Any)
    assert_type(oneyaml.load_all(io.BytesIO(data)), list[Any])
    assert_type(oneyaml.dumps({"a": 1}, indent=4, sort_keys=True, default=str), str)
    assert_type(oneyaml.dumps_all([1, 2], flow=True, explicit_start=True), str)
    oneyaml.dump({"a": 1}, io.StringIO())
    oneyaml.dump_all([1], io.BytesIO())


def settings() -> None:
    limits = Limits(depth=10, alias_nodes=(2, 100), int_digits=None)
    assert_type(limits.replace(depth=None, documents=1), Limits)
    assert_type(Limits.none(), Limits)
    assert_type(limits.depth, int | None)
    assert_type(oneyaml.backend, str)
    assert_type(oneyaml.engine_version(), str | None)
    assert_type(oneyaml.__version__, str)
    assert_type(Tagged("!a", 1).tag, str)


def documents(text: str) -> None:
    doc = oneyaml.parse(text)
    assert_type(doc, Document)
    doc.patch([{"op": "remove", "path": "/a"}])
    doc.merge_patch({"a": None})
    doc["a"] = 1
    del doc["a"]
    assert_type(bytes(doc), bytes)
    assert_type(str(doc), str)
    assert_type(doc.locate(["a"]), Location)
    assert_type(doc.to_python(), Any)


def errors(text: str) -> None:
    try:
        oneyaml.loads(text)
    except YAMLError as exc:
        category: str = exc.category
        assert category
        assert_type(exc.line, int | None)
        assert_type(exc.column, int | None)
        assert_type(exc.message, str)


def compat(text: str) -> None:
    pyyaml.safe_load(text)
    pyyaml.load(text, Loader=pyyaml.SafeLoader)
    pyyaml.safe_load_all(text)
    pyyaml.safe_dump({"a": 1})
    pyyaml.dump({"a": 1}, Dumper=pyyaml.Dumper)

    class Loader(pyyaml.SafeLoader):
        pass

    Loader.add_constructor("!x", lambda loader, node: None)
    Loader.add_multi_constructor("!y:", lambda loader, suffix, node: suffix)
    Loader.add_implicit_resolver("!x", r"x", None)
    Loader.add_path_resolver("!x", ["a"])
    pyyaml.Dumper.add_representer(Loader, lambda dumper, value: None)
    pyyaml.add_constructor("!x", lambda loader, node: None)
    pyyaml.add_representer(Loader, lambda dumper, value: dumper.represent_str("x"))
    yaml = ruamel.YAML(typ="safe")
    yaml.load(text)
    yaml.dump({"a": 1}, io.StringIO())

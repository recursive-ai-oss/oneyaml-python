"""Directives and the tags they shape. Every test runs on both backends."""

from __future__ import annotations

import pytest

import oneyaml
from oneyaml import Tagged, YAMLError
from oneyaml.compat import pyyaml
from oneyaml.compat.ruamel import YAML


@pytest.mark.parametrize(
    "directive",
    [
        # Neither a break nor white space in YAML 1.2, so each is part of the version.
        "%YAML 1.2\x85",
        "%YAML 1.2 \x85",
        "%YAML 1.2\xa0",
        "%YAML 1.2\u2028",
        "%YAML 1.\u0662",
        "%TAG !e!\xa0tag:",
        "%TAG !e! tag:\xa0",
        # A prefix is URI characters, and does not start with a flow indicator.
        "%TAG !e! tag:\xe9,",
        "%TAG !e! tag:%4",
        "%TAG !e! tag:%zz",
        "%TAG !e! tag:<",
        "%TAG !e! a{",
        "%TAG !e! ,tag:",
        "%TAG !e! [tag:",
    ],
)
def test_a_malformed_directive_is_refused(api, directive):
    for read in (api.loads, api.events_text, oneyaml.parse):
        with pytest.raises(YAMLError) as info:
            read(f"{directive}\n--- 1\n")
        assert (info.value.category, info.value.line, info.value.column) == ("syntax", 1, 1)


@pytest.mark.parametrize("version", ["1." + "9" * 5000, "0" * 5000 + "1.2"])
def test_a_very_long_version_number_is_read(api, version):
    assert api.loads(f"%YAML {version}\n--- 1\n") == 1


def test_a_very_long_major_version_is_refused(api):
    with pytest.raises(YAMLError) as info:
        api.loads("%YAML " + "9" * 5000 + ".2\n--- 1\n")
    assert info.value.category == "syntax"


@pytest.mark.parametrize(
    ("prefix", "node", "tag"),
    [
        ("!e! tag:%41,", "!e!x", "tag:A,x"),
        ("!! tag:%41,", "!!x", "tag:A,x"),
        ("! tag:%41,", "!x", "tag:A,x"),
        ("! %21", "!x", "!x"),
        ("!e! tag:%25%C3%A9:", "!e!x", "tag:%25%C3%A9:x"),
    ],
)
def test_a_prefix_is_decoded_as_a_tag_is(api, prefix, node, tag):
    text = f"%TAG {prefix}\n--- {node} 1\n"
    expected = Tagged(tag, "1")
    assert api.loads(text) == expected
    assert api.loads_all(text) == [expected]
    assert oneyaml.parse(text).to_python() == expected
    assert f"<{tag}>" in " ".join(api.events_text(text))


@pytest.mark.parametrize(
    ("node", "value"),
    [("! 12", "12"), ("[! 12, ! [], ! {}]", ["12", [], {}]), ("! |-\n  12", "12")],
)
def test_the_non_specific_tag_does_not_use_the_primary_handle(api, node, value):
    text = f"%TAG ! p\n--- {node}\n"
    assert api.loads(text) == value
    assert api.loads_all(text) == [value]
    assert oneyaml.parse(text).to_python() == value
    assert "<p>" not in " ".join(api.events_text(text))
    assert pyyaml.safe_load(text) == value
    assert YAML(typ="safe").load(text) == value
    assert YAML().load(text) == value

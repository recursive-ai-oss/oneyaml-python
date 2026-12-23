"""Places where a program moved from ruamel.yaml could get another result without a word.
Each test compares with what ruamel.yaml itself does."""

import copy
import datetime
import io
import json
import pickle

import pytest
from ruamel.yaml import YAML as Ruamel

from oneyaml import EditError
from oneyaml.compat.ruamel import YAML

pytestmark = pytest.mark.usefixtures("api")


def dumped(yaml, data):
    out = io.StringIO()
    yaml.dump(data, out)
    return out.getvalue()


def dumped_all(yaml, docs):
    out = io.StringIO()
    yaml.dump_all(docs, out)
    return out.getvalue()


def reread(text):
    """What ruamel.yaml reads from ``text``."""
    return Ruamel(typ="safe").load(text)


def both(source, change):
    """The text each library writes after ``change`` to what it loaded from ``source``."""
    out = []
    for cls in (Ruamel, YAML):
        yaml = cls()
        data = yaml.load(source)
        change(data)
        out.append(dumped(yaml, data))
    return out


# -- dates and times


def copy_a_to_b(data):
    data["b"] = data["a"]


def copy_a_into_list(data):
    data["b"] = [data["a"]]


@pytest.mark.parametrize("target", ["b: 1\n", "b: [x]\n", 'b: "x"\n'])
@pytest.mark.parametrize(
    "stamp",
    [
        "2024-05-01",
        "2024-05-01 10:00:00",
        "2024-05-01T10:00:00Z",
        "2024-05-01t10:00:00-5",
        "2024-05-01 10:00:00.5 +05:30",
        "2024-05-01T10:00:00.25+00:00",
        "2024-5-1 1:00:00",
    ],
)
@pytest.mark.parametrize("change", [copy_a_to_b, copy_a_into_list])
def test_a_copied_date_is_written_as_ruamel_writes_it(stamp, target, change):
    source = f"a: {stamp}\n{target}"
    theirs, ours = both(source, change)
    loaded = reread(theirs)
    assert reread(ours) == loaded
    assert type(reread(ours)["b"]) is type(loaded["b"])
    # ruamel.yaml writes the shared object once and an alias; the value is spelled the same.
    spelled = theirs.split("\n")[0].removeprefix("a: &id001 ")
    assert ours.startswith(f"a: {stamp}\n")
    assert spelled in ours.removeprefix(f"a: {stamp}\n")


@pytest.mark.parametrize(
    "value",
    [
        datetime.date(2024, 1, 2),
        datetime.datetime(2024, 1, 2, 3, 4, 5),
        datetime.datetime(2024, 1, 2, 3, 4, 5, 120, tzinfo=datetime.timezone.utc),
        datetime.datetime(
            2024, 1, 2, tzinfo=datetime.timezone(datetime.timedelta(hours=-3, minutes=-30))
        ),
    ],
)
@pytest.mark.parametrize("source", ['b: "x"\n', "b: 1\n", "b: [1]\n"])
def test_a_date_set_by_the_program_is_not_quoted(value, source):
    theirs, ours = both(source, lambda d: d.__setitem__("b", value))
    assert ours == theirs
    # And in a document built by the program.
    assert dumped(YAML(), {"c": [value]}) == dumped(Ruamel(), {"c": [value]})


def test_the_time_loaded_has_ruamels_type_and_text():
    source = "a: 2024-05-01T10:00:00Z\n"
    theirs, ours = Ruamel().load(source)["a"], YAML().load(source)["a"]
    assert type(ours).__name__ == type(theirs).__name__ == "TimeStamp"
    assert isinstance(ours, datetime.datetime)
    assert ours == theirs and str(ours) == str(theirs) and ours.tzname() == theirs.tzname()
    for copied in (copy.deepcopy(ours), pickle.loads(pickle.dumps(ours))):
        assert copied == ours and str(copied) == str(ours)

    def later(data):
        data["b"] = data["a"] + datetime.timedelta(days=1)
        data["c"] = data["a"].replace(year=2000)

    theirs, ours = both(source + "b: 1\nc: 1\n", later)
    assert ours == theirs


def test_a_time_replaced_by_the_same_instant_in_another_zone_is_written():
    east = datetime.timezone(datetime.timedelta(hours=2))
    value = datetime.datetime(2024, 5, 1, 12, tzinfo=east)
    theirs, ours = both("a: 2024-05-01 10:00:00Z\n", lambda d: d.__setitem__("a", value))
    assert ours == theirs


def test_a_float_replaced_by_its_negative_zero_is_written():
    theirs, ours = both("a: 0.0\n", lambda d: d.__setitem__("a", -0.0))
    assert ours == theirs


# -- strings that would read back as something else


@pytest.mark.parametrize("text", ["2024-05-01", "1_000", "0b101", "+0x1F", "<<", "="])
@pytest.mark.parametrize("target", ["z: 1\n", "z: [q]\n"])
def test_a_copied_string_stays_a_string(text, target):
    theirs, ours = both(f'a: "{text}"\n{target}', lambda d: d.__setitem__("z", d["a"]))
    assert reread(theirs)["z"] == text
    assert reread(ours)["z"] == text
    assert YAML().load(ours)["z"] == text


# -- explicit_start, explicit_end, version


@pytest.mark.parametrize(
    "source",
    [
        "a: 1\n",
        "# head\n\na: 1\n",
        "a: 1\n\n# tail\n",
        "a: [1]\n---\nb: 2\n",
        "a: |\n  x",
        "a: |+\n  x\n\n",
        "a: 1\r\nb: 2\r\n",
        "\ufeffa: 1\n",
    ],
)
@pytest.mark.parametrize(
    "settings",
    [
        {"explicit_start": True},
        {"explicit_end": True},
        {"explicit_start": True, "explicit_end": True},
        {"version": (1, 2)},
    ],
)
def test_the_document_markers_asked_for_are_written(source, settings):
    yaml = YAML()
    for name, value in settings.items():
        setattr(yaml, name, value)
    docs = list(yaml.load_all(source))
    out = dumped_all(yaml, docs)
    body = out.removeprefix("\ufeff")
    if settings.get("explicit_start"):
        assert body.startswith("---")
    if settings.get("explicit_end"):
        assert sum(line == "..." for line in body.splitlines()) == len(docs)
    if "version" in settings:
        assert body.startswith("%YAML 1.2")
    assert list(YAML().load_all(out)) == docs
    theirs = Ruamel(typ="safe")
    # The native backend still reads a block scalar that ends with the input with a final
    # line break; there is nothing to compare with ruamel.yaml then.
    if docs == list(theirs.load_all(source)):
        assert list(theirs.load_all(out)) == docs
    # A second round adds nothing.
    assert dumped_all(yaml, list(yaml.load_all(out))) == out


@pytest.mark.parametrize("settings", [{"explicit_start": True}, {"explicit_end": True}])
def test_markers_are_placed_where_ruamel_places_them(settings):
    for source in ("a: 1\n", "# head\n\na: 1\n", "a: 1\n\n# tail\n"):
        out = []
        for cls in (Ruamel, YAML):
            yaml = cls()
            for name, value in settings.items():
                setattr(yaml, name, value)
            out.append(dumped(yaml, yaml.load(source)))
        assert out[1] == out[0]


def test_an_unchanged_file_stays_as_it_was_without_those_settings():
    source = "---\r\na:   1 # c\r\n...\r\n"
    assert dumped(YAML(), YAML().load(source)) == source


# -- merge keys

MERGED = "a: &a {x: 1, y: 2}\nb: &b {y: 3, z: 4}\np:\n  q: 0\n  <<: [*a, *b]\n  w: 9\n"


@pytest.mark.parametrize(
    "read",
    [
        list,
        len,
        dict,
        bool,
        lambda p: list(p.keys()),
        lambda p: list(p.values()),
        lambda p: list(p.items()),
        lambda p: list(reversed(p)),
        lambda p: {**p},
        lambda p: p["x"],
        lambda p: p["y"],
        lambda p: p["z"],
        lambda p: p.get("x"),
        lambda p: p.get("none", 7),
        lambda p: ("x" in p, "<<" in p, "none" in p),
        lambda p: p.setdefault("x", 7),
        lambda p: p == {"q": 0, "w": 9, "x": 1, "y": 2, "z": 4},
        lambda p: p != {"q": 0, "w": 9},
        lambda p: p | {"n": 1},
        lambda p: json.dumps(p),
        lambda p: repr(dict(p.copy())),
        lambda p: repr(dict(copy.deepcopy(p))),
    ],
)
def test_merged_keys_are_read_as_ruamel_reads_them(read):
    assert read(YAML().load(MERGED)["p"]) == read(Ruamel().load(MERGED)["p"])


@pytest.mark.parametrize("key", ["<<", "none"])
def test_a_key_that_is_not_there_raises(key):
    for cls in (Ruamel, YAML):
        with pytest.raises(KeyError):
            cls().load(MERGED)["p"][key]


@pytest.mark.parametrize(
    "source",
    [
        "a: &a {x: 1}\nm: &m {<<: *a, k: 2}\np: {<<: *m, q: 3}\n",
        "p:\n  <<: {x: 1}\n  q: 2\n",
        'p:\n  "<<": {x: 1}\n  q: 2\n',
        "o: \"<<\"\np:\n  '<<': {x: 1}\n  q: 2\n",
    ],
)
def test_nested_inline_and_quoted_merge_keys(source):
    theirs, ours = Ruamel().load(source)["p"], YAML().load(source)["p"]
    assert list(ours) == list(theirs)
    assert dict(ours) == dict(theirs)


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.__setitem__("x", 5),
        lambda p: p.__setitem__("x", 1),
        lambda p: p.__setitem__("q", 1),
        lambda p: p.__setitem__("m", 1),
        lambda p: p.__delitem__("q"),
        lambda p: p.pop("w"),
        lambda p: p.pop("none", None),
        lambda p: p.update({"x": 1}),
        lambda p: p.insert(1, "m", 1),
        lambda p: p.clear(),
    ],
)
def test_writes_leave_the_merge_as_the_file_wrote_it(change):
    theirs, ours = both(MERGED, lambda d: change(d["p"]))
    assert ours == theirs
    assert "<<: [*a, *b]" in ours


def test_a_merged_key_cannot_be_removed_silently():
    yaml = YAML()
    data = yaml.load(MERGED)
    p = data["p"]
    with pytest.raises(EditError, match="<<"):
        del p["x"]
    with pytest.raises(EditError, match="<<"):
        p.pop("x", None)
    with pytest.raises(EditError, match="<<"):
        p.popitem()
    assert dumped(yaml, data) == MERGED


def test_a_change_to_the_merged_mapping_shows_through():
    yaml = YAML()
    data = yaml.load(MERGED)
    data["a"]["x"] = 100
    data["a"]["n"] = 5
    assert data["p"]["x"] == 100 and data["p"]["n"] == 5
    assert reread(dumped(yaml, data))["p"] == data["p"]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.__setitem__("c", d["p"]),
        lambda d: d.__setitem__("z", d["p"]),
        lambda d: d["l"].append(d["p"]),
        lambda d: d.__setitem__("c", {"k": [d["p"]]}),
        lambda d: d.__setitem__("c", d["p"].copy()),
        lambda d: d.__setitem__("p", d.pop("p")),
    ],
)
def test_a_copy_of_a_merging_mapping_keeps_its_merge_key(change):
    source = "a: &a {x: 1}\np:\n  <<: *a\n  q: 0\nz: 1\nl: [1]\n"
    yaml = YAML()
    data = yaml.load(source)
    change(data)
    out = dumped(yaml, data)
    assert "<<: " in out or "<<:\n" in out
    assert "'<<'" not in out and '"<<"' not in out
    assert reread(out) == data


def test_a_merging_mapping_in_data_built_by_the_program():
    part = YAML().load("a: &a {x: 1}\np:\n  <<: *a\n  q: 0\n")["p"]
    for flow in (None, True):
        yaml = YAML()
        yaml.default_flow_style = flow
        out = dumped(yaml, {"w": part})
        assert "<<: " in out
        assert reread(out) == {"w": {"x": 1, "q": 0}}
    pickled = pickle.loads(pickle.dumps(part))
    assert pickled == part and list(pickled) == list(part)


def test_a_long_chain_of_merges_is_read():
    chain = "m0: &m0 {key0: 0}\n" + "".join(
        f"m{i}: &m{i} {{<<: *m{i - 1}, key{i}: {i}}}\n" for i in range(1, 300)
    )
    data = YAML().load(chain)
    assert data["m299"]["key0"] == 0 and len(data["m299"]) == 300


# -- sorting and settings


@pytest.mark.parametrize("typ", ["safe", "rt"])
def test_the_safe_dumper_orders_keys_as_ruamels_does(typ):
    data = {"b": {"d": 1, "c": [{"z": 1, "a": 2}]}, "a": 1}
    assert dumped(YAML(typ=typ), data) == dumped(Ruamel(typ=typ), data)


def test_key_order_can_be_kept():
    yaml = YAML(typ="safe")
    yaml.sort_base_mapping_type_on_output = False
    assert dumped(yaml, {"b": 1, "a": 2}) == "{b: 1, a: 2}\n"


def test_the_encoding_asked_for_is_used_on_a_loaded_document():
    yaml = YAML()
    data = yaml.load("a: 1\n")
    yaml.encoding = "utf-16"
    out = io.BytesIO()
    yaml.dump(data, out)
    assert out.getvalue() == "a: 1\n".encode("utf-16")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("version", (1, 1)),
        ("version", "1.1"),
        ("default_style", '"'),
        ("canonical", True),
        ("allow_unicode", False),
        ("top_level_colon_align", True),
        ("prefix_colon", " "),
        ("line_break", "\r\n"),
        ("boolean_representation", ["False", "True"]),
        ("tags", {"!e!": "tag:example.com,2000:"}),
        ("old_indent", 4),
        ("compact_seq_seq", False),
        ("compact_seq_map", False),
        ("brace_single_entry_mapping_in_flow_sequence", True),
        ("Representer", object),
        ("Constructor", object),
    ],
)
def test_a_setting_that_would_do_nothing_is_refused(name, value):
    with pytest.raises(NotImplementedError, match=name):
        setattr(YAML(), name, value)


def test_settings_that_ask_for_nothing_new_are_taken():
    yaml = YAML()
    yaml.version = (1, 2)
    yaml.allow_unicode = True
    yaml.default_style = None
    yaml.line_break = "\n"
    yaml.width = 4096
    yaml.preserve_quotes = True
    yaml.representer.ignore_aliases = lambda *args: True


def test_hooks_and_plug_ins_are_refused():
    with pytest.raises(NotImplementedError):
        YAML(plug_ins=["x"])
    with pytest.raises(NotImplementedError):
        YAML().constructor.flatten_mapping = None

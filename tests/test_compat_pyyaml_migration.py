"""What a program moved from PyYAML imports and calls, compared with PyYAML itself."""

import importlib

import pytest
import yaml

import oneyaml.compat.pyyaml as cy

pytestmark = pytest.mark.usefixtures("api")


@pytest.mark.parametrize(
    ("module", "names"),
    [
        ("reader", ["ReaderError"]),
        ("scanner", ["ScannerError"]),
        ("parser", ["ParserError"]),
        ("composer", ["ComposerError"]),
        ("constructor", ["ConstructorError", "SafeConstructor", "FullConstructor"]),
        ("error", ["Mark", "MarkedYAMLError", "YAMLError"]),
        ("events", []),
        ("tokens", []),
        ("cyaml", yaml.cyaml.__all__),
    ],
)
def test_the_modules_of_pyyaml_can_be_imported(module, names):
    theirs = importlib.import_module(f"yaml.{module}")
    ours = importlib.import_module(f"oneyaml.compat.pyyaml.{module}")
    assert getattr(cy, module) is ours
    for name in names:
        assert hasattr(theirs, name)
        assert getattr(ours, name) is getattr(cy, name)


def test_warnings_does_what_pyyamls_does():
    assert cy.warnings() == yaml.warnings() == {}
    assert cy.warnings({"x": 1}) is yaml.warnings({"x": 1}) is None


TUPLES = [
    (1, 2),
    (),
    [(1, [2, {"a": (3,)}])],
    {(1, 2): 3},
    {"a": (1,), "b": {(4, (5,)): []}},
]


@pytest.mark.parametrize("value", TUPLES, ids=repr)
@pytest.mark.parametrize(
    "loader", ["FullLoader", "UnsafeLoader", "Loader", "CFullLoader", "CUnsafeLoader", "CLoader"]
)
def test_a_dumped_tuple_is_read_back(value, loader):
    text = yaml.dump(value)
    assert cy.dump(value) == text
    theirs = yaml.load(text, Loader=getattr(yaml, loader))
    ours = cy.load(text, Loader=getattr(cy, loader))
    assert repr(ours) == repr(theirs) == repr(value)
    both = text + "---\n" + text
    assert list(cy.load_all(both, getattr(cy, loader))) == [value, value]


def test_full_load_and_unsafe_load_build_tuples():
    for load in ("full_load", "unsafe_load"):
        assert getattr(cy, load)("!!python/tuple [1]") == getattr(yaml, load)("!!python/tuple [1]")


def test_a_constructor_of_pyyamls_name_can_be_given_to_another_loader():
    class Mine(cy.SafeLoader):
        pass

    Mine.add_constructor("tag:yaml.org,2002:python/tuple", cy.FullLoader.construct_python_tuple)
    assert cy.load("a: !!python/tuple [1]", Mine) == {"a": (1,)}


@pytest.mark.parametrize(
    "text",
    [
        "!!python/tuple 1",
        "!!python/tuple {a: 1}",
        "!!python/tuple [!!python/tuple [[1]]]: 2",
    ],
)
def test_a_tuple_that_cannot_be_built_is_an_error(text):
    with pytest.raises(cy.ConstructorError):
        cy.full_load(text)


def test_deep_tuples_end_in_an_error():
    with pytest.raises(cy.ConstructorError) as info:
        cy.full_load("!!python/tuple [" * 20000 + "]" * 20000)
    assert info.value.category == "limit"


@pytest.mark.parametrize(
    "text",
    [
        "!!python/list [1]",
        "!!python/dict {}",
        "!!python/none ''",
        "!!python/name:os.system",
        "!!python/object/apply:os.system [ls]",
        "[!!python/tuple [1], !!python/module:os '']",
    ],
)
def test_no_other_python_tag_is_built(text):
    for loader in (cy.SafeLoader, cy.FullLoader, cy.UnsafeLoader, cy.Loader):
        with pytest.raises(cy.ConstructorError):
            cy.load(text, loader)


def test_the_safe_loader_refuses_a_tuple_without_saying_it_runs_code():
    with pytest.raises(cy.ConstructorError) as info:
        cy.safe_load("!!python/tuple [1]")
    assert "python/tuple" in str(info.value)
    assert "run" not in str(info.value)

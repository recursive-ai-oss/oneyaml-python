"""``Limits.key_collisions``: keys chosen to collide in Python's hash tables."""

import pickle
import sys

import pytest

import oneyaml
from oneyaml import LimitError, Limits
from oneyaml.compat.ruamel import YAML
from oneyaml.compat.ruamel.error import YAMLError as RuamelError

P = sys.hash_info.modulus
UNTRUSTED = Limits.untrusted()


def block(keys):
    return "".join(f"{k}: 1\n" for k in keys)


def same_hash(n):
    return block((i + 1) * P for i in range(n))


def tuple_keys(bits):
    # -1 and -2 hash alike, so every one of these tuples has one hash.
    return "".join(
        "? [" + ",".join("-1" if i >> b & 1 else "-2" for b in range(bits)) + "]\n: 1\n"
        for i in range(1 << bits)
    )


def entries(n):
    return "".join(f"  ? {(i + 1) * P}\n" for i in range(n))


HOSTILE = {
    "integers": same_hash(2_000),
    "tuples": tuple_keys(11),
    "a set": "!!set\n" + entries(2_000),
    "ordered pairs": "!!omap\n" + "".join(f"- {(i + 1) * P}: 1\n" for i in range(2_000)),
    "inside a key": "? {" + ", ".join(f"{(i + 1) * P}: 1" for i in range(2_000)) + "}\n: 1\n",
    "beside strings": block(f"s{i}" for i in range(100)) + same_hash(2_000),
}


# Where the refusal points: the key that goes past the bound, or the content of a tagged node.
WHERE = {
    "integers": (342, 1),
    "tuples": (683, 3),
    "a set": (343, 5),
    "ordered pairs": (2, 1),
    "inside a key": (1, 8823),
}
# A document points at the tag of a refused node, a load at its content.
WHERE_PARSED = {**WHERE, "ordered pairs": (1, 1)}


@pytest.mark.parametrize("name", HOSTILE)
def test_colliding_keys_are_a_limit(api, name):
    text = HOSTILE[name]
    for read, places in (
        (oneyaml.loads, WHERE),
        (lambda t, limits: oneyaml.parse(t, limits=limits).to_python(), WHERE_PARSED),
    ):
        with pytest.raises(LimitError) as caught:
            read(text, limits=UNTRUSTED)
        assert caught.value.category == "limit"
        assert "key_collisions" in caught.value.message
        where = (caught.value.line, caught.value.column)
        if name == "beside strings":
            # Strings hash differently in every process, so the key that goes past moves a little.
            assert 450 < where[0] < 550 and where[1] == 1, where
        else:
            assert where == places[name], where


def test_both_backends_draw_one_line(api):
    def refused(n):
        try:
            oneyaml.loads(same_hash(n), limits=UNTRUSTED)
        except LimitError:
            return True
        return False

    assert not refused(341)
    assert refused(342)


def test_merged_keys_are_counted_together(api):
    parts = [
        f"- &m{p} {{" + ", ".join(f"{(p * 300 + i + 1) * P}: 1" for i in range(300)) + "}\n"
        for p in range(4)
    ]
    text = "parts:\n" + "".join(parts) + "all:\n  <<: [*m0, *m1, *m2, *m3]\n"
    assert len(oneyaml.loads(text, limits=UNTRUSTED)["parts"]) == 4
    with pytest.raises(LimitError):
        oneyaml.loads(text, limits=UNTRUSTED, merge_keys=True)


def test_the_ruamel_compat_loader_is_bounded(api):
    for typ in ("safe", "rt"):
        y = YAML(typ=typ)
        y.limits = UNTRUSTED
        for name in ("integers", "a set", "ordered pairs"):
            with pytest.raises(RuamelError):
                y.load(HOSTILE[name])


@pytest.mark.parametrize(
    "keys",
    [
        range(20_000),
        [i << 8 for i in range(20_000)],
        [i << 32 for i in range(20_000)],
        [(1_700_000_000_000 + i) << 22 for i in range(20_000)],
        [i + 0.5 for i in range(20_000)],
        [f"key {i}" for i in range(20_000)],
    ],
    ids=["counting", "multiples of 256", "high ids", "time ids", "halves", "strings"],
)
def test_ordinary_keys_are_not_refused(api, keys):
    value = oneyaml.loads(block(keys), limits=UNTRUSTED)
    assert len(value) == 20_000
    assert len(oneyaml.loads("!!set\n" + block(keys), limits=UNTRUSTED).value) == 20_000


def test_the_bound_is_off_by_default_and_can_be_set(api):
    assert Limits().key_collisions is None
    assert Limits.none().key_collisions is None
    assert UNTRUSTED.key_collisions == 128
    assert len(oneyaml.loads(HOSTILE["integers"])) == 2_000
    loose = UNTRUSTED.replace(key_collisions=None)
    assert len(oneyaml.loads(HOSTILE["integers"], limits=loose)) == 2_000
    assert loose != UNTRUSTED
    assert pickle.loads(pickle.dumps(UNTRUSTED)) == UNTRUSTED
    assert "key_collisions=128" in repr(UNTRUSTED)
    with pytest.raises(TypeError):
        Limits(key_collisions="many")

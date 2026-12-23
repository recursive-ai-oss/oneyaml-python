"""A bound on keys that collide in Python's hash tables (``Limits.key_collisions``).

Strings hash differently in every process, so a document cannot be written to make them
collide. Numbers, and collections of numbers, hash the same every time: chosen to collide they
make building a ``dict`` or ``set`` take time that grows with the square of its size. The check
follows the slots CPython would probe, without comparing any keys, and stops at the bound, so it
costs no more than the work it allows. The native module does the same, so both backends refuse
the same input.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# A mapping with no more keys than this that are not strings cannot cost much.
FREE = 256
# The bound is an average over the keys, taken over at least this many.
OVER = 1024

_WORD = (1 << 64) - 1
_SET = "tag:yaml.org,2002:set"
_PAIR_TAGS = ("tag:yaml.org,2002:omap", "tag:yaml.org,2002:pairs")

MESSAGE = "a mapping has too many keys that collide in a hash table (Limits.key_collisions)"


def colliding_key(keys: Iterable[Any], cap: int) -> int | None:
    """The index in ``keys`` of the key whose insertion into a ``dict``, in this order, takes
    the probing past the bound; None when the dict is fine to build."""
    seen: dict[Any, None] = {}
    hashes: list[int] = []
    table = bytearray(8)
    usable = 5
    passed = others = 0
    for index, key in enumerate(keys):
        if key in seen:
            continue
        h = hash(key) & _WORD
        if type(key) is not str:
            others += 1
        count = len(hashes) + 1
        most = cap * max(count, OVER)
        new = [h]
        if count > usable:  # the dict grows, and every key is placed again
            usable = (len(table) << 2) // 3
            table = bytearray(len(table) << 1)
            new = [*hashes, h]
        mask = len(table) - 1
        for x in new:
            i = x & mask
            if table[i]:
                perturb = x
                while table[i]:
                    passed += 1
                    if passed > most and others > FREE:
                        return index
                    perturb >>= 5
                    i = (i * 5 + perturb + 1) & mask
            table[i] = 1
        hashes.append(h)
        seen[key] = None
    return None


def set_collides(keys: Iterable[Any], cap: int) -> bool:
    """The same for a ``set`` of the distinct ``keys``, which CPython sizes before filling and
    probes its own way: a run of neighbours, then a jump."""
    hashes = [hash(k) & _WORD for k in keys]
    if len(hashes) <= FREE:
        return False
    size = 8
    while size <= len(hashes) * 2:
        size <<= 1
    mask = size - 1
    table = bytearray(size)
    passed = 0
    for count, h in enumerate(hashes, 1):
        most = cap * max(count, OVER)
        i = perturb = h
        i &= mask
        while True:
            end = i + 9 if i + 9 <= mask else i
            j = i
            while j <= end and table[j]:
                j += 1
                passed += 1
            if j <= end:
                break
            if passed > most:
                return True
            perturb >>= 5
            i = (i * 5 + 1 + perturb) & mask
        table[j] = 1
        if passed > most:
            return True
    return False


def tagged_collides(tag: str, value: Any, cap: int) -> bool:
    """Whether a ``!!set``, ``!!omap`` or ``!!pairs`` node holds keys that would collide in the
    set or dict a reader may make of it."""
    if tag == _SET:
        return isinstance(value, dict) and set_collides(value, cap)
    if tag in _PAIR_TAGS and isinstance(value, list) and len(value) > FREE:
        keys = [k for item in value if type(item) is dict for k in item]
        return colliding_key(keys, cap) is not None
    return False

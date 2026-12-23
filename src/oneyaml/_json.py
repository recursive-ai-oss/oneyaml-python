"""The JSON text of a patch, read by ``json.loads``.

The document's own limits are applied to what the patch writes; only the size of the text is
checked here, and the digits of its integers.
"""

from __future__ import annotations

import json
from typing import Any, NoReturn

from ._errors import PatchError
from ._limits import Limits


def _refuse(message: str, category: str = "patch-invalid") -> NoReturn:
    raise PatchError(message, category=category)


def _constant(name: str) -> NoReturn:
    _refuse(f"the patch text is not JSON: {name} is not a JSON number")


def _members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):  # json.loads would keep the last one without a word
        _refuse("the patch text has a member name twice in one object")
    return found


def read_json(data: str | bytes | bytearray | memoryview, limits: Limits) -> Any:
    """The value ``data`` holds, or a :class:`PatchError`."""
    text = str.__str__(data) if isinstance(data, str) else memoryview(data).tobytes()
    most = limits.input_size
    if most is not None:
        raw = text.encode("utf-8", "surrogatepass") if isinstance(text, str) else text
        if len(raw) > most:
            _refuse(f"the patch text is longer than {most} bytes (input_size)", "limit")
    if isinstance(text, str):
        text = text.removeprefix("\ufeff")
    digits = limits.int_digits

    def integer(token: str) -> int:
        if digits is not None and len(token.lstrip("-")) > digits:
            _refuse(f"an integer in the patch text has more than {digits} digits", "limit")
        return int(token)

    try:
        return json.loads(
            text, parse_int=integer, parse_constant=_constant, object_pairs_hook=_members
        )
    except PatchError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _refuse(f"the patch text is not JSON: {exc}")
    except ValueError as exc:  # CPython's cap on the digits of an integer
        _refuse(f"an integer in the patch text has too many digits: {exc}", "limit")
    except RecursionError:
        _refuse("the patch text is nested too deeply", "limit")

"""A YAML 1.2 library with a native and a pure-Python backend.

The native backend is used when its module imports, the pure one otherwise.
Set ONEYAML_BACKEND to ``auto`` (default), ``native`` or ``pure`` to choose.

``loads``/``dumps`` read and write values, ``parse`` gives a ``Document`` that edits YAML and
keeps its comments and layout. For input you do not control, pass
``limits=Limits.untrusted()``. To move existing code over, ``oneyaml.compat.pyyaml`` and
``oneyaml.compat.ruamel`` follow the PyYAML and ruamel.yaml interfaces.
"""

from __future__ import annotations

import os as _os
from importlib import import_module as _import_module
from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _version
from types import ModuleType as _ModuleType

from . import _api
from ._api import dump, dump_all, dumps, dumps_all, load, load_all, loads, loads_all
from ._document import (
    Document,
    Location,
    MappingView,
    Position,
    SequenceView,
    StaleViewError,
    parse,
)
from ._errors import EditError, LimitError, ParseError, PatchError, YAMLError
from ._limits import Limits
from ._styles import Block, DoubleQuoted, Flow, Folded, Literal, Plain, SingleQuoted
from ._types import FrozenMapping, Tagged

try:
    __version__ = _version("oneyaml")
except _PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0+unknown"

__all__ = [
    "Block",
    "Document",
    "DoubleQuoted",
    "EditError",
    "Flow",
    "Folded",
    "Literal",
    "Plain",
    "SingleQuoted",
    "Location",
    "MappingView",
    "Position",
    "SequenceView",
    "StaleViewError",
    "FrozenMapping",
    "LimitError",
    "Limits",
    "ParseError",
    "PatchError",
    "Tagged",
    "YAMLError",
    "__version__",
    "backend",
    "dump",
    "dump_all",
    "dumps",
    "dumps_all",
    "engine_version",
    "load",
    "load_all",
    "loads",
    "loads_all",
    "parse",
]

_CHOICES = ("auto", "native", "pure")


def _select() -> _ModuleType:
    want = _os.environ.get("ONEYAML_BACKEND", "auto").strip().lower() or "auto"
    if want not in _CHOICES:
        raise ValueError(f"ONEYAML_BACKEND must be one of {', '.join(_CHOICES)}; got {want!r}")
    if want != "pure":
        try:
            return _import_module("oneyaml._native")
        except ImportError as exc:
            if want == "native":
                raise ImportError(
                    "ONEYAML_BACKEND=native, but the native module could not be imported "
                    f"({exc}). Install a oneyaml wheel built for this platform, "
                    "or unset ONEYAML_BACKEND to use the pure-Python backend."
                ) from exc
    return _import_module("oneyaml._pure")


_impl = _select()
_api._impl = _impl
if _impl.BACKEND == "native":
    # A load with the default limits then skips reading them out of the object.
    _impl._use_default_limits(_api._DEFAULT_LIMITS)
del annotations  # the name that `from __future__ import annotations` leaves behind

#: Name of the active backend: ``"native"`` or ``"pure"``.
backend: str = _impl.BACKEND


def engine_version() -> str | None:
    """Version of the parsing engine behind the native backend; None for the pure one."""
    return _impl.ENGINE_VERSION

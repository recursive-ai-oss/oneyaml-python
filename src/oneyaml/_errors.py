"""Exceptions raised by oneyaml.

Every failure on a YAML input is a :class:`YAMLError`, a ``ValueError`` subclass (as
``json.JSONDecodeError`` is), so ``except ValueError`` catches it too.
"""

from __future__ import annotations

from typing import Literal

__all__ = ["EditError", "LimitError", "ParseError", "PatchError", "YAMLError"]

Category = Literal[
    "syntax",
    "encoding",
    "limit",
    "duplicate-key",
    "unresolved-tag",
    "patch-path",
    "patch-test",
    "patch-invalid",
    "refused-alias",
    "refused-ambiguous",
    "refused-comment",
    "stale-view",
    "other",
]

# Categories that mean "the text is not acceptable YAML" and "a resource limit was hit".
_PARSE = frozenset({"syntax", "encoding", "duplicate-key", "unresolved-tag"})
# Categories of an edit or a pointer that was refused.
_EDIT = frozenset(
    {
        "patch-path",
        "patch-test",
        "patch-invalid",
        "refused-alias",
        "refused-ambiguous",
        "refused-comment",
        "stale-view",
    }
)


class YAMLError(ValueError):
    """A YAML input could not be read.

    Attributes:
        category: why it failed: ``syntax``, ``encoding``, ``limit``, ``duplicate-key``,
            ``unresolved-tag``, or ``other``; an :class:`EditError` has more.
        line: 1-based line of the problem, or None when it has no place in the text.
        column: 1-based column, counted in characters, or None.
        offset: 0-based character offset into the decoded text, or None.
        message: the description without the position.
        source: the name of the file the text was read from, when ``load`` knew it, else None.
    """

    # Set by make_error: the fault was met while building a value from a tag.
    _construct: bool

    def __init__(
        self,
        message: str = "",
        *,
        category: str = "other",
        line: int | None = None,
        column: int | None = None,
        offset: int | None = None,
    ) -> None:
        where = "" if line is None else f" (line {line}, column {column})"
        super().__init__(f"{message}{where}")
        self.source: str | None = None
        self.message = message
        self.category: Category = category  # type: ignore[assignment]
        self.line = line
        self.column = column
        self.offset = offset
        # Lines of the event stream read before the error, for debugging the parser.
        self._events: list[str] = []

    def _set_source(self, name: str) -> None:
        """Record the file the text came from; the message then names it."""
        if self.source is not None:
            return
        self.source = name
        where = (
            f"{name}" if self.line is None else f"{name}, line {self.line}, column {self.column}"
        )
        self.args = (f"{self.message} ({where})",)

    def __reduce__(self):
        return (_rebuild, (type(self), self.message, self.category, self.line, self.column,
                           self.offset, self._events))  # fmt: skip


class ParseError(YAMLError):
    """The input is not acceptable YAML: syntax, encoding, a duplicate key or a bad tag."""


class LimitError(YAMLError):
    """The input exceeds a configured limit (depth, size, alias expansion, digits)."""


class EditError(YAMLError):
    """An edit of a document, or a pointer into one, was refused; the document is unchanged.

    ``category`` is ``patch-path``, ``patch-invalid``, ``refused-alias``, ``refused-ambiguous``,
    ``refused-comment``, ``duplicate-key``, ``stale-view`` or ``other``, among others. An edit
    that goes past a limit is a :class:`LimitError` instead."""


class PatchError(EditError):
    """``patch`` or ``merge_patch`` could not be applied; the document is unchanged.

    ``index`` is the position of the failing operation in the patch (None for a merge patch);
    ``category`` is ``patch-path``, ``patch-test``, ``patch-invalid``, ``refused-alias``,
    ``refused-ambiguous``, ``limit`` or ``other``."""

    def __init__(self, message: str = "", *, index: int | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.index = index

    def __reduce__(self):
        return (_rebuild_patch, (self.message, self.index, self.category))


def _rebuild_patch(message, index, category):
    return PatchError(message, index=index, category=category)


def make_patch_error(message: str, category: str, index: int | None = None) -> PatchError:
    """Build a :class:`PatchError` (used by the native backend)."""
    return PatchError(message, index=index, category=category)


def _rebuild(cls, message, category, line, column, offset, events):
    err = cls(message, category=category, line=line, column=column, offset=offset)
    err._events = list(events) if events else []
    return err


def make_error(
    message: str,
    category: str = "other",
    line: int | None = None,
    column: int | None = None,
    offset: int | None = None,
    events: list[str] | None = None,
) -> YAMLError:
    """Build the exception class that fits the category (used by the native backend too)."""
    construct = category == "construct"
    if construct:
        # A value that does not fit its tag, met while building values: a syntax error to the
        # caller. The compat modules read the mark to call it a construction error.
        category = "syntax"
    cls: type[YAMLError]
    if category == "limit":
        cls = LimitError
    elif category in _PARSE:
        cls = ParseError
    elif category in _EDIT:
        cls = EditError
    else:
        cls = YAMLError
    err = cls(message, category=category, line=line, column=column, offset=offset)
    err._events = list(events) if events else []
    err._construct = construct
    return err

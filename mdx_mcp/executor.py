"""MDX execution — the ``MdxExecutor`` seam + a cross-platform XMLA executor.

``MdxExecutor`` is the open-core seam: swap the backend without touching the engine.
``safe_mdx`` is a read-only guard — only ``SELECT``/``WITH`` MDX is allowed to execute.
An optional ADOMD backend (Windows/.NET) can be added by implementing the same Protocol.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, runtime_checkable

from ._xmla import XMLAClient

# MDX/XMLA write/DDL/admin/script verbs that must never execute through this read-only tool.
# SCOPE is an MDX-script assignment verb (mutates cell values) — explicitly denied.
_FORBIDDEN = re.compile(
    r"\b(CREATE|ALTER|DROP|DELETE|UPDATE|INSERT|CALL|EXECUTE|GRANT|REVOKE|SCOPE)\b", re.IGNORECASE
)
# Comments (whitespace to the server) — stripped so a split keyword can't hide a verb.
_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*|--[^\n]*", re.DOTALL)
# Bracketed identifiers and string literals — masked so member NAMES that contain a keyword
# (e.g. [Drop-off Rate], [Update Log]) don't false-trip the denylist / statement split.
_BRACKET = re.compile(r"\[[^\]]*\]")
_STRING = re.compile(r"'[^']*'|\"[^\"]*\"")


class ScopeError(PermissionError):
    """Raised by a scope hook when MDX reaches outside what the caller may read."""


class UnsafeMdxError(ValueError):
    """Raised when an MDX statement is not a single read-only SELECT/WITH query."""


class NameCheckError(UnsafeMdxError):
    """The query names a measure/hierarchy the cube does not have, or the names could not be
    checked at all. A failed candidate for the verifier, never a crash."""


def safe_mdx(mdx: str) -> str:
    """Return the MDX if it is a SINGLE read-only query, else raise ``UnsafeMdxError``.

    Defense is structural: mask identifiers/strings + strip comments, require exactly one
    statement, require the head to be SELECT/WITH, and deny write/script verbs. Masking is
    validation-only — the ORIGINAL text is returned for execution.
    """
    text = (mdx or "").strip().rstrip(";").strip()
    if not text:
        raise UnsafeMdxError("empty MDX")
    # Build a masked view for inspection ONLY (never executed).
    masked = _COMMENTS.sub(" ", text)
    masked = _BRACKET.sub(" [ID] ", masked)
    masked = _STRING.sub(" '' ", masked)
    # A remaining ';' means statement batching — the SCOPE/write-injection vector. Reject.
    if ";" in masked:
        raise UnsafeMdxError("only a single MDX statement may run (read-only)")
    head = masked.lstrip("(").lstrip().upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        raise UnsafeMdxError("only SELECT/WITH MDX may run (read-only)")
    if _FORBIDDEN.search(masked):
        raise UnsafeMdxError("MDX contains a forbidden write/DDL/admin keyword")
    return text


@dataclass(frozen=True)
class Cell:
    """One cell of a full MDX cellset: its axis-member captions + numeric value.

    ``members`` is the tuple of member captions (Axis0 first, then Axis1, ...; the
    slicer/WHERE axis is never included) that this cell's coordinates resolve to.
    ``value`` mirrors the scalar ``run`` contract: ``None`` for an empty/non-numeric cell.
    ``unames`` holds the members' unique names in the same order, so a result can be fed
    into the next query (captions are not unique; unique names are). ``formatted`` is the
    cube's formatted value (e.g. "$1,234.50"), or the raw text of a non-numeric cell.
    """

    members: tuple[str, ...]
    value: Optional[float]
    unames: tuple[str, ...] = field(default=(), compare=False)
    formatted: Optional[str] = field(default=None, compare=False)


@runtime_checkable
class MdxExecutor(Protocol):
    """Execute a read-only MDX statement, returning the first cell as float | None."""

    def run(self, mdx: str) -> Optional[float]:  # pragma: no cover - protocol
        ...

    def run_cells(self, mdx: str) -> list[Cell]:  # pragma: no cover - protocol
        """Execute a read-only MDX statement, returning the FULL cellset (all cells)."""
        ...


class XMLAExecutor:
    """Cross-platform MDX executor over XMLA/SOAP. Guards every statement with ``safe_mdx``.

    ``scope`` is an optional hook ``scope(mdx) -> None`` that raises (e.g. ``ScopeError``)
    when the MDX reaches outside what this caller may read. It runs on EVERY statement,
    after ``safe_mdx`` and before the cube is contacted, so no caller can skip it. ``names`` is
    the same kind of hook for the name check (``names(mdx)`` raises :class:`NameCheckError`);
    it runs after ``scope``.
    Extra keyword options (``effective_user``, ``command_timeout``, ``max_concurrency``)
    pass through to :class:`XMLAClient`.
    """

    def __init__(self, endpoint: str, catalog: str, *, username: Optional[str] = None,
                 password: Optional[str] = None, timeout: float = 30.0,
                 scope: Optional[Callable[[str], None]] = None,
                 names: Optional[Callable[[str], None]] = None, **client_options) -> None:
        self._client = XMLAClient(endpoint, catalog, username=username, password=password,
                                  timeout=timeout, **client_options)
        self._scope = scope
        self._names = names

    def _guard(self, mdx: str) -> str:
        mdx = safe_mdx(mdx)
        if self._scope is not None:
            self._scope(mdx)
        if self._names is not None:     # last, so a scope refusal never costs a schema read
            self._names(mdx)
        return mdx

    def run(self, mdx: str, timeout_s: Optional[int] = None) -> Optional[float]:
        mdx = self._guard(mdx)
        return self._client.execute(mdx, timeout_s) if timeout_s else self._client.execute(mdx)

    def run_cells(self, mdx: str, timeout_s: Optional[int] = None) -> list[Cell]:
        mdx = self._guard(mdx)
        return self._client.execute_cells(mdx, timeout_s) if timeout_s else self._client.execute_cells(mdx)

    def run_axes(self, mdx: str, timeout_s: Optional[int] = None) -> list:
        """Member lists: non-slicer axes as (unique_name, caption) tuples."""
        mdx = self._guard(mdx)
        return self._client.execute_axes(mdx, timeout_s) if timeout_s else self._client.execute_axes(mdx)

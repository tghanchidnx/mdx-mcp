"""Minimal, dependency-free XMLA (SOAP) client — cross-platform.

Talks to any XMLA endpoint (SSAS multidimensional over HTTP/msmdpump, Mondrian, etc.)
using only the stdlib (urllib). Three operations:

* ``execute(mdx)``  — an ``Execute`` command; returns the first cell value (scalar answers).
* ``execute_cells(mdx)`` — the same ``Execute`` command, but decodes the FULL cellset (every
  axis-member tuple + value) — rankings/breakdowns, not just "one number".
* ``discover(rowset, restrictions)`` — a ``Discover`` request; returns a list of row dicts
  (used by the introspector to read cube schema rowsets).

Most NL→MDX questions target "one number", so ``execute`` parses only the first
``<Cell><Value>`` from the returned mddataset — cheap and sufficient for scalar answers.
``execute_cells`` is the full cellset reader for when the answer is a list, not a scalar.
"""
from __future__ import annotations

import base64
import re
import socket
import threading
import urllib.error
import urllib.request
from typing import Any, Optional
from xml.etree import ElementTree as ET

_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
_XMLA = "urn:schemas-microsoft-com:xml-analysis"
_MDD = "urn:schemas-microsoft-com:xml-analysis:mddataset"
_ROW = "urn:schemas-microsoft-com:xml-analysis:rowset"


class XMLAError(RuntimeError):
    """An XMLA transport/SOAP fault or unparneable response."""


class QueryTimeout(XMLAError):
    """The query did not finish within ``timeout_s`` seconds.

    ``confirmed=True``: the server itself reported the timeout/cancel, so the query is stopped.
    ``confirmed=False``: only the connection timed out. We sent a limit, but nothing came back
    to prove the server stopped, so the query may still be running; a retry is not proven safe.

    ``suggested_timeout_s`` (confirmed only) is a longer limit worth one retry (4x, never above
    ``max_timeout_s``); ``None`` means it is already the maximum, or the outcome is unknown.
    :meth:`to_reply` is the structured answer a tool returns.
    """

    def __init__(self, timeout_s: int, max_timeout_s: int, detail: str = "",
                 confirmed: bool = True) -> None:
        self.timeout_s = int(timeout_s)
        self.max_timeout_s = int(max_timeout_s)
        self.confirmed = bool(confirmed)
        self.suggested_timeout_s = (min(self.max_timeout_s, self.timeout_s * 4)
                                    if self.confirmed and self.timeout_s < self.max_timeout_s else None)
        self.detail = detail
        super().__init__(self.message())

    def message(self) -> str:
        if not self.confirmed:
            return (f"No answer came back within {self.timeout_s}s (the connection timed out). The "
                    f"server did not confirm the query ended, so it may still be running; do not "
                    f"assume a retry is safe or free. Narrow the query, or wait and ask again.")
        head = f"The query did not finish within {self.timeout_s}s and the server stopped it."
        if self.suggested_timeout_s:
            return (f"{head} If the question needs it, retry with timeout_s={self.suggested_timeout_s} "
                    f"(maximum {self.max_timeout_s}s); otherwise narrow the query.")
        return (f"{head} That is already the maximum ({self.max_timeout_s}s): narrow the query "
                f"(fewer members, a shorter period, fewer axes) or ask the user.")

    def to_reply(self) -> dict:
        return {"status": "timeout" if self.confirmed else "timeout_unconfirmed",
                "confirmed": self.confirmed, "timeout_s": self.timeout_s,
                "suggested_timeout_s": self.suggested_timeout_s,
                "max_timeout_s": self.max_timeout_s, "message": self.message()}


# How SSAS words a timeout/cancel in-band. Only read as a timeout because we always send one.
# Names in the error echo the query ([Measures].[Timeout Count]); only the prose may say 'timeout'.
_NAMES = re.compile(r"\[(?:[^\]]|\]\])*\]")
_TIMEOUT_TEXT = re.compile(r"time-?\s?out|timed out|time limit|cancell?ed", re.IGNORECASE)
# The socket waits this much longer than the server's limit, so the server stops first and
# its own error comes back (a client that hangs up first leaves the cube still running).
_SOCKET_GRACE_S = 15


# One semaphore per endpoint, shared by every client in THIS PROCESS: SSAS refuses (503)
# when too many XMLA requests overlap, so the cap belongs to the endpoint, not the client.
# One policy per endpoint: a client asking for a different limit is refused rather than
# silently given the first client's limit (the requested limit must never lie).
_GATES: dict[str, tuple[int, threading.BoundedSemaphore]] = {}
_GATES_LOCK = threading.Lock()


def _gate(endpoint: str, size: int) -> threading.BoundedSemaphore:
    size = max(1, int(size))
    with _GATES_LOCK:
        if endpoint not in _GATES:
            _GATES[endpoint] = (size, threading.BoundedSemaphore(size))
        existing, sem = _GATES[endpoint]
        if existing != size:
            raise ValueError(f"max_concurrency {size} conflicts with the limit {existing} already "
                             f"in force for {endpoint} in this process; use one limit per endpoint")
        return sem


class XMLAClient:
    """A tiny SOAP XMLA client. ``endpoint`` is the msmdpump/XMLA URL; ``catalog`` the DB.

    ``effective_user`` sends ``EffectiveUserName`` (the server applies that user's cube
    security; the connecting account must be allowed to impersonate). Every request sends
    the XMLA ``Timeout`` property — the SERVER stops the command, which a client-side socket
    timeout alone never does. ``command_timeout`` is the default (60s); each call may pass
    ``timeout_s`` to extend it, up to ``max_timeout`` (600s). A timeout raises
    :class:`QueryTimeout` with a suggested longer value. ``max_concurrency`` caps overlapping
    requests per endpoint across the process (extra requests wait, they are not dropped).
    """

    def __init__(self, endpoint: str, catalog: str, *, username: Optional[str] = None,
                 password: Optional[str] = None, timeout: float = 30.0,
                 effective_user: Optional[str] = None, command_timeout: Optional[int] = None,
                 max_concurrency: int = 4, max_timeout: int = 600) -> None:
        self.endpoint = endpoint
        self.catalog = catalog
        self.timeout = timeout
        self.effective_user = effective_user
        self.max_timeout = int(max_timeout)
        # Off by default: any <Error> anywhere raises. On, an <Error> INSIDE a cell's <FmtValue> (the cell's FORMAT_STRING
        # failed; its <Value> is intact) is skipped so the caller can read the value; every other error still raises.
        self.allow_fmt_errors = False
        self.command_timeout = min(int(command_timeout or 60), self.max_timeout)
        self._gate = _gate(endpoint, max_concurrency)
        self._auth = None
        if username is not None:
            raw = f"{username}:{password or ''}".encode("utf-8")
            self._auth = "Basic " + base64.b64encode(raw).decode("ascii")

    def _limit(self, timeout_s: Optional[int]) -> int:
        """The server-side limit for one request: the caller's, else the default; never
        above the maximum, never below 1."""
        return max(1, min(int(timeout_s) if timeout_s else self.command_timeout, self.max_timeout))

    # -- transport ---------------------------------------------------------
    def _post(self, soap_body: str, soap_action: str, limit: Optional[int] = None) -> ET.Element:
        envelope = (
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<Envelope xmlns="{_ENV}"><Body>{soap_body}</Body></Envelope>'
        ).encode("utf-8")
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{_XMLA}:{soap_action}"',
        }
        if self._auth:
            headers["Authorization"] = self._auth
        req = urllib.request.Request(self.endpoint, data=envelope, headers=headers, method="POST")
        limit = limit or self.command_timeout
        try:
            with self._gate:
                with urllib.request.urlopen(req, timeout=max(self.timeout, limit + _SOCKET_GRACE_S)) as resp:
                    body = resp.read()
        except Exception as exc:  # transport failure
            if _is_socket_timeout(exc):
                raise QueryTimeout(limit, self.max_timeout, str(exc), confirmed=False) from exc
            raise XMLAError(f"XMLA POST to {self.endpoint} failed: {exc}") from exc
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise XMLAError(f"unparseable XMLA response: {exc}") from exc
        fault = root.find(f".//{{{_ENV}}}Fault")
        if fault is not None:
            msg = "".join(fault.itertext()).strip()
            raise XMLAError(f"XMLA SOAP fault: {msg[:300]}")
        # SSAS reports query errors IN-BAND (HTTP 200) as <Messages><Error .../></Messages>,
        # not as a SOAP Fault — surface those instead of laundering them into a silent None.
        skip = set()
        if self.allow_fmt_errors:
            # ElementTree has no parent pointer: collect the Error ids under each FmtValue that has children (a healthy
            # FmtValue is text only, so a healthy reply costs nothing extra). Any depth, any form of the Error.
            for f in root.iter():
                if _local(f.tag) == "FmtValue" and len(f) > 0:
                    skip.update(id(e) for e in f.iter() if _local(e.tag) in ("Error", "Exception"))
        for el in root.iter():
            if id(el) in skip:
                continue
            if _local(el.tag) in ("Error", "Exception"):
                desc = el.get("Description") or "".join(el.itertext()).strip()
                if _TIMEOUT_TEXT.search(_NAMES.sub(" ", desc)):
                    raise QueryTimeout(limit, self.max_timeout, desc[:300])
                raise XMLAError(f"XMLA query error: {desc[:300]}")
        return root

    def _props(self, extra: str = "", limit: Optional[int] = None) -> str:
        if self.effective_user:
            extra += f"<EffectiveUserName>{_xml_escape(self.effective_user)}</EffectiveUserName>"
        extra += f"<Timeout>{int(limit or self.command_timeout)}</Timeout>"
        return (
            "<Properties><PropertyList>"
            f"<Catalog>{self.catalog}</Catalog>"
            "<Format>Multidimensional</Format>"
            f"{extra}</PropertyList></Properties>"
        )

    # -- operations --------------------------------------------------------
    def execute(self, mdx: str, timeout_s: Optional[int] = None) -> Optional[float]:
        """Run an MDX statement; return the first cell value as float (or None)."""
        body = (
            f'<Execute xmlns="{_XMLA}">'
            f"<Command><Statement>{_xml_escape(mdx)}</Statement></Command>"
            f"{self._props(limit=self._limit(timeout_s))}</Execute>"
        )
        root = self._post(body, "Execute", self._limit(timeout_s))
        return parse_first_cell(root)

    def execute_cells(self, mdx: str, timeout_s: Optional[int] = None) -> "list":
        """Run an MDX statement; return the FULL cellset as ordered ``Cell`` records.

        Companion to :meth:`execute` for multi-cell results (rankings/breakdowns) — same
        request, but every cell is decoded instead of only the first.
        """
        body = (
            f'<Execute xmlns="{_XMLA}">'
            f"<Command><Statement>{_xml_escape(mdx)}</Statement></Command>"
            f"{self._props(limit=self._limit(timeout_s))}</Execute>"
        )
        root = self._post(body, "Execute", self._limit(timeout_s))
        return parse_cells(root)

    def execute_axes(self, mdx: str, timeout_s: Optional[int] = None) -> "list":
        """Run an MDX statement; return its non-slicer axes as (unique_name, caption) tuples.

        For member lists (``SELECT {} ON 0, <set> ON 1``) — those return members but no cells.
        """
        body = (
            f'<Execute xmlns="{_XMLA}">'
            f"<Command><Statement>{_xml_escape(mdx)}</Statement></Command>"
            f"{self._props(limit=self._limit(timeout_s))}</Execute>"
        )
        return parse_axes(self._post(body, "Execute", self._limit(timeout_s)))

    def discover(self, rowset: str, restrictions: Optional[dict[str, str]] = None) -> list[dict[str, Any]]:
        """Run a Discover request for a schema rowset; return row dicts."""
        rlist = "".join(f"<{k}>{_xml_escape(v)}</{k}>" for k, v in (restrictions or {}).items())
        body = (
            f'<Discover xmlns="{_XMLA}">'
            f"<RequestType>{rowset}</RequestType>"
            f"<Restrictions><RestrictionList>{rlist}</RestrictionList></Restrictions>"
            f"{self._props()}</Discover>"
        )
        root = self._post(body, "Discover")
        return parse_rowset(root)


# -- pure parsers (unit-tested without a live server) ----------------------
def parse_first_cell(root: ET.Element) -> Optional[float]:
    """Return the sole ``<Cell><Value>`` in an mddataset as float, or None.

    A multi-cell result means the MDX was not the single-cell query we asked for — return
    None (a non-scalar must not silently 'vote' as if it were one value).
    """
    cells = [c for c in root.iter() if _local(c.tag) == "Cell"]
    if len(cells) > 1:
        return None
    for value in root.iter(f"{{{_MDD}}}Value"):
        text = (value.text or "").strip()
        if text == "":
            return None
        try:
            return float(text)
        except ValueError:
            return None
    # namespace-agnostic fallback (some servers vary the mddataset ns)
    for cell in root.iter():
        if cell.tag.endswith("}Value") or cell.tag == "Value":
            text = (cell.text or "").strip()
            try:
                return float(text)
            except ValueError:
                return None
    return None


def parse_cells(root: ET.Element) -> "list":
    """Return EVERY cell in an mddataset as ordered ``Cell`` records (full cellset).

    Companion to ``parse_first_cell``: that function deliberately parses only the sole
    cell of a scalar answer; this one decodes the whole result — the shape a
    ranking/breakdown query returns.

    XMLA reports axis member captions separately from cell values: ``<Axes>`` holds one
    ``<Axis>`` per query axis (``Axis0``, ``Axis1``, ... in order; ``SlicerAxis`` — the
    WHERE clause — is excluded, since it is constant across every cell and not part of any
    cell's identity), each with its ``<Tuple>``s of ``<Member><Caption>``. ``<CellData>``
    then holds one ``<Cell CellOrdinal="N">`` per cell. ``CellOrdinal`` is a mixed-radix
    index over the axis sizes with Axis0 varying fastest (the XMLA convention); this
    decodes that ordinal back into a per-axis tuple index and concatenates each axis's
    member captions (Axis0 first, then Axis1, ...) into the cell's ``members`` tuple.
    """
    from .executor import Cell  # deferred: executor.py imports this module at load time

    axes = parse_axes(root)
    sizes = [len(a) for a in axes]

    cells: list[Cell] = []
    for position, cell_el in enumerate(_iter_cell_elements(root)):
        ordinal_attr = cell_el.get("CellOrdinal")
        ordinal = int(ordinal_attr) if ordinal_attr is not None else position
        members: list[str] = []
        unames: list[str] = []
        remainder = ordinal
        for axis_tuples, size in zip(axes, sizes):
            if size == 0:
                continue
            idx = remainder % size
            remainder //= size
            for uname, caption in axis_tuples[idx]:
                unames.append(uname)
                members.append(caption)
        cells.append(Cell(members=tuple(members), value=_cell_value(cell_el),
                          unames=tuple(unames), formatted=_cell_formatted(cell_el)))
    return cells


def _iter_cell_elements(root: ET.Element) -> list[ET.Element]:
    """All ``<Cell>`` elements under ``<CellData>``, in document order."""
    return [el for el in root.iter() if _local(el.tag) == "Cell"]


def parse_axes(root: ET.Element) -> "list[list[tuple[tuple[str, str], ...]]]":
    """Non-slicer ``<Axis>``es; each axis is an ordered list of tuples, and each tuple holds
    one ``(unique_name, caption)`` pair per member."""
    axes_el = None
    for el in root.iter():
        if _local(el.tag) == "Axes":
            axes_el = el
            break
    if axes_el is None:
        return []
    axes: list = []
    for axis in axes_el:
        if _local(axis.tag) != "Axis" or axis.get("name") == "SlicerAxis":
            continue
        tuples: list = []
        for tuple_el in axis.iter():
            if _local(tuple_el.tag) != "Tuple":
                continue
            pairs = []
            for member in tuple_el:
                if _local(member.tag) != "Member":
                    continue
                pairs.append((_member_child(member, "UName"), _member_child(member, "Caption")))
            tuples.append(tuple(pairs))
        axes.append(tuples)
    return axes


def _member_child(member: ET.Element, name: str) -> str:
    for child in member:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _cell_value(cell_el: ET.Element) -> Optional[float]:
    for child in cell_el:
        if _local(child.tag) == "Value":
            text = (child.text or "").strip()
            if text == "":
                return None
            try:
                return float(text)
            except ValueError:
                return None
    return None


def _cell_formatted(cell_el: ET.Element) -> Optional[str]:
    """The cube's formatted value (FmtValue); for a non-numeric cell with no FmtValue, the
    raw text — so text cells are not lost as None."""
    fmt = raw = None
    for child in cell_el:
        tag = _local(child.tag)
        if tag == "FmtValue":
            fmt = (child.text or "").strip()
        elif tag == "Value":
            raw = (child.text or "").strip()
    if fmt:
        return fmt
    if raw:
        try:
            float(raw)
        except ValueError:
            return raw
    return None


def _is_socket_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(exc, urllib.error.URLError) and isinstance(reason, (socket.timeout, TimeoutError))


def parse_rowset(root: ET.Element) -> list[dict[str, Any]]:
    """Return the rows of a Discover rowset as a list of {col: text} dicts."""
    rows: list[dict[str, Any]] = []
    for row in root.iter(f"{{{_ROW}}}row"):
        rows.append({_local(child.tag): (child.text or "").strip() for child in row})
    if not rows:  # ns-agnostic fallback
        for el in root.iter():
            if _local(el.tag) == "row" and len(list(el)):
                rows.append({_local(c.tag): (c.text or "").strip() for c in el})
    return rows


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))

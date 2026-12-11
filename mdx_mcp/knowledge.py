"""The knowledge seam — business meaning in, checked MDX out.

mdx-mcp reads the cube's STRUCTURE itself (``CubeIntrospector.structure()``). What the cube
cannot say — what a term means, how a figure must be read, which statement line is which,
what to do when a choice is missing — comes from the deployment through a
:class:`KnowledgeSource`. mdx-mcp keeps no store of its own: a deployment plugs in whatever
already holds its knowledge (a KB, a file, a service).

Four kinds, kept apart so meaning is never mixed with instructions:

* ``glossary``  — what something means, aliases
* ``rule``      — how to interpret or apply knowledge
* ``statement`` — report sections, lines and calculations
* ``structure`` — business notes on cube objects the schema can't express

An item whose ``text`` is ``None`` is KNOWN TO BE MISSING. It is rendered as "unresolved —
ask the user", never dropped, so the model asks instead of inventing a default.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Optional, Protocol, runtime_checkable

KINDS = ("glossary", "rule", "statement", "structure")


@dataclass(frozen=True)
class KnowledgeItem:
    kind: str
    id: str
    text: Optional[str]
    source: Optional[str] = None  # where it came from (entry id + revision) — cited back

    def to_dict(self) -> dict:
        return asdict(self)


@runtime_checkable
class KnowledgeSource(Protocol):
    """Return the knowledge relevant to a question (the deployment decides relevance)."""

    def context(self, question: str) -> list[KnowledgeItem]:  # pragma: no cover - protocol
        ...


class StaticKnowledge:
    """A fixed list of items — for tests, demos and small deployments."""

    def __init__(self, items: list[KnowledgeItem]) -> None:
        self._items = list(items)

    def context(self, question: str) -> list[KnowledgeItem]:
        return list(self._items)


def render_knowledge(items: list[KnowledgeItem]) -> str:
    """Render items as a prompt block, grouped by kind, each with its source cited."""
    if not items:
        return ""
    out = ["Business knowledge (use it; cite the [id] you relied on; do not invent beyond it):"]
    order = {k: i for i, k in enumerate(KINDS)}
    for kind in sorted({i.kind for i in items}, key=lambda k: order.get(k, len(KINDS))):
        out.append(f"{kind}:")
        for it in (i for i in items if i.kind == kind):
            src = f"  (source: {it.source})" if it.source else ""
            if it.text is None:
                out.append(f"  - [{it.id}] UNRESOLVED — not known yet; ask the user, do not guess.{src}")
            else:
                out.append(f"  - [{it.id}] {it.text}{src}")
    return "\n".join(out)


# -- name check ---------------------------------------------------------------------

_BRACKET = r"\[(?:[^\]]|\]\])*\]"
# ONE left-to-right pass: a bracketed name is kept whole (an apostrophe or '//' inside a name is
# part of the name), a string becomes '' and a comment a space.
_MASK = re.compile(r"(" + _BRACKET + r")|'[^']*'|\"[^\"]*\"|/\*.*?\*/|//[^\n]*|--[^\n]*", re.DOTALL)


def _mask(mdx: str) -> str:
    def sub(m):
        if m.group(1) is not None:
            return m.group(1)
        return " " if m.group(0)[:2] in ("/*", "//", "--") else "''"
    return _MASK.sub(sub, mdx or "")
_CHAIN = re.compile(r"\[(?:[^\]]|\]\])*\](?:\.&?\[(?:[^\]]|\]\])*\])*")
_PART = re.compile(r"&?\[(?:[^\]]|\]\])*\]")
_NAME_PART = r"(?:\[(?:[^\]]|\]\])*\]|\w+)"
_WITH_MEMBER = re.compile(r"\b(?:MEMBER|SET)\s+(" + _NAME_PART + r"(?:\." + _NAME_PART + r")*)", re.IGNORECASE)


def _bracketed(name: str) -> str:
    """``Measures.X`` and ``[Measures].[X]`` are the same member: compare in bracketed form."""
    return ".".join(p if p.startswith("[") else f"[{p}]"
                    for p in re.findall(_NAME_PART, name)).lower()


def check_names(mdx: str, structure: dict, cube: Optional[str] = None) -> list[str]:
    """Names in ``mdx`` that the cube does not have — checked BEFORE the cube is asked.

    Checks measures and hierarchies (the names a model most often invents). Member keys
    (``&[...]``) and level/member names are left to the cube, which knows them. Calculated
    members defined in the query's own ``WITH`` are accepted. Callers decide
    first whether the structure is complete (:func:`structure_gaps`); this function compares
    against exactly what it is given.
    """
    text = _mask(mdx)
    cube = (cube or structure.get("cube") or "").lower()
    measures = {m["unique_name"].lower() for m in structure.get("measures", [])}
    hiers = {h["unique_name"].lower() for h in structure.get("hierarchies", [])}
    dims = {d["unique_name"].lower() for d in structure.get("dimensions", [])}
    defined = {_bracketed(m.group(1)) for m in _WITH_MEMBER.finditer(text)}
    problems: list[str] = []
    seen: set[str] = set()
    for chain in _CHAIN.findall(text):
        parts = _PART.findall(chain)
        if len(parts) > 2 and cube and parts[0].lower() == f"[{cube}]":
            parts = parts[1:]          # cube-qualified: [Cube].[Measures].[X]
        if len(parts) < 2:
            continue  # cube name, a named set, or a bare dimension
        head = ".".join(parts[:2]).lower()
        if parts[0].lower() == "[measures]":
            if head not in measures and head not in defined and head not in seen:
                problems.append(f"unknown measure {'.'.join(parts[:2])}")
                seen.add(head)
            continue
        if parts[1].startswith("&"):
            key = parts[0].lower()
            if key not in dims and key not in seen:
                problems.append(f"unknown dimension {parts[0]}")
                seen.add(key)
            continue
        if head not in hiers and head not in defined and head not in seen:
            problems.append(f"unknown hierarchy {'.'.join(parts[:2])}")
            seen.add(head)
    return problems


# -- evidence for a probe-proven fact -------------------------------------------------

HASH_VERSION = "mdx-mcp/result/v2"

# Parts of the structure a name check cannot do without. Measure-group links are not needed.
_REQUIRED_ROWSETS = ("MDSCHEMA_MEASURES", "MDSCHEMA_HIERARCHIES", "MDSCHEMA_DIMENSIONS")


def structure_gaps(structure: dict) -> list[str]:
    """Why a name check against ``structure`` cannot be trusted ([] = complete).

    A rowset the server would not report, or one that came back EMPTY with nothing marked
    unavailable (a wrong cube name or no access returns zero rows, not an error), means the
    check has nothing to compare with. Callers must say so, never report 'checked, ok'."""
    gone = set(structure.get("unavailable") or [])
    parts = (("MDSCHEMA_MEASURES", "measures"), ("MDSCHEMA_HIERARCHIES", "hierarchies"),
             ("MDSCHEMA_DIMENSIONS", "dimensions"))
    gaps = []
    for rowset, key in parts:
        if rowset in gone:
            gaps.append(f"{rowset} unavailable")
        elif not structure.get(key):
            gaps.append(f"{rowset} returned nothing")
    return gaps


def evidence_for(mdx: str, cells: list, *, who: str, when: Optional[str] = None) -> dict:
    """Evidence that a fact came from the cube: the exact MDX, a hash of its result,
    who ran it and when. Re-running the MDX and re-hashing proves (or disproves) it.

    The hash (``hash_version``) covers each cell's unique names, member captions, value and,
    for a non-numeric cell, its text. A numeric cell's display format is not part of it."""
    canon = json.dumps({"v": HASH_VERSION,
                        "cells": [[list(c.unames), list(c.members), c.value,
                                   getattr(c, "formatted", None) if c.value is None else None]
                                  for c in cells]},
                       separators=(",", ":"), sort_keys=True)
    return {"mdx": mdx, "hash_version": HASH_VERSION,
            "result_sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
            "cells": len(cells), "who": who,
            "when": when or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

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

_STRING = re.compile(r"'[^']*'|\"[^\"]*\"")
_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*|--[^\n]*", re.DOTALL)
_CHAIN = re.compile(r"\[(?:[^\]]|\]\])*\](?:\.&?\[(?:[^\]]|\]\])*\])*")
_PART = re.compile(r"&?\[(?:[^\]]|\]\])*\]")
_WITH_MEMBER = re.compile(r"\bMEMBER\s+(\[(?:[^\]]|\]\])*\](?:\.\[(?:[^\]]|\]\])*\])*)", re.IGNORECASE)


def check_names(mdx: str, structure: dict) -> list[str]:
    """Names in ``mdx`` that the cube does not have — checked BEFORE the cube is asked.

    Checks measures and hierarchies (the names a model most often invents). Member keys
    (``&[...]``) and level/member names are left to the cube, which knows them. Calculated
    members defined in the query's own ``WITH`` are accepted. A part of the structure the
    server would not report (empty list) is not checked rather than reported as wrong.
    """
    text = _COMMENT.sub(" ", _STRING.sub("''", mdx or ""))
    measures = {m["unique_name"].lower() for m in structure.get("measures", [])}
    hiers = {h["unique_name"].lower() for h in structure.get("hierarchies", [])}
    dims = {d["unique_name"].lower() for d in structure.get("dimensions", [])}
    defined = {m.group(1).lower() for m in _WITH_MEMBER.finditer(text)}
    problems: list[str] = []
    seen: set[str] = set()
    for chain in _CHAIN.findall(text):
        parts = _PART.findall(chain)
        if len(parts) < 2:
            continue  # cube name, a named set, or a bare dimension
        head = ".".join(parts[:2]).lower()
        if parts[0].lower() == "[measures]":
            if measures and head not in measures and head not in defined and head not in seen:
                problems.append(f"unknown measure {'.'.join(parts[:2])}")
                seen.add(head)
            continue
        if parts[1].startswith("&"):
            key = parts[0].lower()
            if dims and key not in dims and key not in seen:
                problems.append(f"unknown dimension {parts[0]}")
                seen.add(key)
            continue
        if hiers and head not in hiers and head not in defined and head not in seen:
            problems.append(f"unknown hierarchy {'.'.join(parts[:2])}")
            seen.add(head)
    return problems


# -- evidence for a probe-proven fact -------------------------------------------------

def evidence_for(mdx: str, cells: list, *, who: str, when: Optional[str] = None) -> dict:
    """Evidence that a fact came from the cube: the exact MDX, a hash of its result,
    who ran it and when. Re-running the MDX and re-hashing proves (or disproves) it."""
    canon = json.dumps([[list(c.unames), list(c.members), c.value] for c in cells],
                       separators=(",", ":"), sort_keys=True)
    return {"mdx": mdx, "result_sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
            "cells": len(cells), "who": who,
            "when": when or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

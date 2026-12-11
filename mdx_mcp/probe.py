"""Quick reads — small, bounded MDX used to learn about the cube while building a query.

A probe answers one narrow question ("which members are on this level?", "which member
matches this caption?", "what is the latest period with data?") so a query writer can use
exact unique names instead of guessing them from captions. Probes are bounded INSIDE the MDX
(``HEAD`` / ``TAIL ... 1``) because they are lookups, not answers; an answer read uses
``run_cells`` / ``run_many`` and is never cut.

Every probe runs through the executor, so ``safe_mdx`` and the executor's scope hook apply.
The executor must offer ``run_axes`` (member lists) and ``run_cells`` (cellsets).
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

MAX_TOP = 500
_PART = re.compile(r"\[(?:[^\]]|\]\])*\]")


def _check_name(name: str, what: str) -> str:
    name = (name or "").strip()
    if not (name.startswith("[") and name.endswith("]")) or ";" in name:
        raise ValueError(f"{what} must be a bracketed unique name, got {name!r}")
    return name


def _hierarchy_of(level: str) -> str:
    """``[Dim].[Hier].[Level]`` -> ``[Dim].[Hier]``."""
    parts = _PART.findall(_check_name(level, "level"))
    if len(parts) < 3:
        raise ValueError(f"level must look like [Dimension].[Hierarchy].[Level], got {level!r}")
    return ".".join(parts[:2])


def _cube(cube: str) -> str:
    return "[" + cube.replace("]", "]]") + "]"


def _mdx_string(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


class Probe:
    """Bounded quick reads against one cube."""

    def __init__(self, executor, cube: str) -> None:
        self._ex = executor
        self._cube = _cube(cube)

    def members(self, level: str, *, search: Optional[str] = None, top: int = 50) -> list[dict]:
        """Members of ``level`` (optionally only those whose caption contains ``search``,
        case-insensitive), at most ``top`` (capped at 500), as unique name + caption."""
        hier = _hierarchy_of(level)
        top = max(1, min(int(top), MAX_TOP))
        members_set = f"{level}.MEMBERS"
        if search:
            members_set = (f"FILTER({members_set}, INSTR(1, LCASE({hier}.CURRENTMEMBER.MEMBER_CAPTION), "
                           f"LCASE({_mdx_string(search)})) > 0)")
        mdx = f"SELECT {{}} ON 0, HEAD({members_set}, {top}) ON 1 FROM {self._cube}"
        axes = self._ex.run_axes(mdx)
        rows = axes[1] if len(axes) > 1 else []
        return [{"unique_name": t[0][0], "caption": t[0][1]} for t in rows if t]

    def latest_nonempty(self, level: str, measure: str, *,
                        where: Iterable[str] = ()) -> Optional[dict]:
        """The LAST member of ``level`` (in hierarchy order) with data for ``measure`` under
        the ``where`` members, with its value — or None when no member has data.

        Hierarchy order is the cube's own member order; for a date level that is usually
        chronological, but the cube decides, not this function.
        """
        _hierarchy_of(level)
        measure = _check_name(measure, "measure")
        slicers = [_check_name(w, "where member") for w in where]
        mdx = (f"SELECT {{{measure}}} ON 0, TAIL(NONEMPTY({level}.MEMBERS, {{{measure}}}), 1) ON 1 "
               f"FROM {self._cube}")
        if slicers:
            mdx += f" WHERE ({', '.join(slicers)})"
        cells = self._ex.run_cells(mdx)
        if not cells:
            return None
        c = cells[0]
        return {"unique_name": c.unames[-1] if c.unames else None,
                "caption": c.members[-1] if c.members else None, "value": c.value}

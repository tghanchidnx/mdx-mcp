"""Cube-schema introspection → a ``cube_skills`` grounding block.

Reads the cube's own metadata via XMLA ``Discover`` schema rowsets (measures, dimensions,
hierarchies) and renders a compact text block the producer uses to ground NL→MDX. This is
what makes the engine work on *any* cube with zero hand-authoring — no cube is hardcoded.
"""
from __future__ import annotations

from typing import Optional

from ._xmla import XMLAClient, XMLAError

# MDSCHEMA_HIERARCHIES.STRUCTURE codes. "unbalanced" is how parent-child hierarchies
# usually report; the code alone does not prove parent-child, so it is named as reported.
_STRUCTURE = {"0": "balanced", "1": "ragged", "2": "unbalanced", "3": "network"}


class CubeIntrospector:
    """Introspect a cube's measures/dimensions/hierarchies into a grounding block."""

    def __init__(self, endpoint: str, catalog: str, cube: str, *, username: Optional[str] = None,
                 password: Optional[str] = None, timeout: float = 30.0,
                 client=None, **client_options) -> None:
        self.cube = cube
        self._client = client or XMLAClient(endpoint, catalog, username=username,
                                            password=password, timeout=timeout,
                                            **client_options)

    def skills(self, max_per_section: int = 60) -> str:
        """Return a compact 'cube skills' text block describing this cube."""
        restr = {"CUBE_NAME": self.cube}
        measures = self._client.discover("MDSCHEMA_MEASURES", restr)
        dims = self._client.discover("MDSCHEMA_DIMENSIONS", restr)
        hiers = self._client.discover("MDSCHEMA_HIERARCHIES", restr)
        return render_skills(self.cube, measures, dims, hiers, max_per_section)

    def structure(self) -> dict:
        """The cube's full shape as data — nothing cut.

        measures (with measure group), dimensions, hierarchies (with structure and levels)
        and measure-group ↔ dimension links (``via`` names an intermediate path when the
        link is indirect, e.g. referenced or many-to-many). A rowset the server refuses is
        listed in ``unavailable`` instead of being silently treated as empty.
        """
        restr = {"CUBE_NAME": self.cube}
        unavailable: list[str] = []

        def read(rowset: str, extra: Optional[dict] = None) -> list[dict]:
            try:
                return self._client.discover(rowset, {**restr, **(extra or {})})
            except XMLAError:
                unavailable.append(rowset)
                return []

        # 3 = visible AND hidden: a query may legitimately name a hidden member, and the name check
        # must not refuse it (the schema reads return only visible items by default)
        measures = read("MDSCHEMA_MEASURES", {"MEASURE_VISIBILITY": "3"})
        dims = read("MDSCHEMA_DIMENSIONS", {"DIMENSION_VISIBILITY": "3"})
        hiers = read("MDSCHEMA_HIERARCHIES", {"HIERARCHY_VISIBILITY": "3"})
        levels = read("MDSCHEMA_LEVELS")
        links = read("MDSCHEMA_MEASUREGROUP_DIMENSIONS")
        return build_structure(self.cube, measures, dims, hiers, levels, links, unavailable)


def _int(v) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def build_structure(cube: str, measures: list[dict], dims: list[dict], hiers: list[dict],
                    levels: list[dict], links: list[dict],
                    unavailable: Optional[list[str]] = None) -> dict:
    """Shape discovered rowsets into one structure dict (pure — unit-tested)."""
    by_hier: dict[str, list[dict]] = {}
    for lv in levels:
        by_hier.setdefault(lv.get("HIERARCHY_UNIQUE_NAME", ""), []).append({
            "unique_name": lv.get("LEVEL_UNIQUE_NAME"),
            "caption": lv.get("LEVEL_CAPTION") or lv.get("LEVEL_NAME"),
            "number": _int(lv.get("LEVEL_NUMBER")),
            "cardinality": _int(lv.get("LEVEL_CARDINALITY")),
        })
    for lvs in by_hier.values():
        lvs.sort(key=lambda x: (x["number"] is None, x["number"] or 0))
    return {
        "cube": cube,
        "measures": [{
            "unique_name": m.get("MEASURE_UNIQUE_NAME") or f"[Measures].[{m.get('MEASURE_NAME')}]",
            "caption": m.get("MEASURE_CAPTION") or m.get("MEASURE_NAME"),
            "measure_group": m.get("MEASUREGROUP_NAME") or None,
            "format": m.get("DEFAULT_FORMAT_STRING") or None,
        } for m in measures],
        "dimensions": [{
            "unique_name": d.get("DIMENSION_UNIQUE_NAME") or f"[{d.get('DIMENSION_NAME')}]",
            "caption": d.get("DIMENSION_CAPTION") or d.get("DIMENSION_NAME"),
        } for d in dims if (d.get("DIMENSION_NAME") or "").lower() != "measures"
            and d.get("DIMENSION_UNIQUE_NAME") != "[Measures]"],
        "hierarchies": [{
            "unique_name": h.get("HIERARCHY_UNIQUE_NAME"),
            "dimension": h.get("DIMENSION_UNIQUE_NAME") or None,
            "caption": h.get("HIERARCHY_CAPTION") or h.get("HIERARCHY_NAME"),
            "structure": _STRUCTURE.get(str(h.get("STRUCTURE", "")).strip()),
            "visible": str(h.get("HIERARCHY_IS_VISIBLE", "true")).lower() != "false",
            "levels": by_hier.get(h.get("HIERARCHY_UNIQUE_NAME", ""), []),
        } for h in hiers if h.get("DIMENSION_UNIQUE_NAME") != "[Measures]"],
        "measure_group_dimensions": [{
            "measure_group": x.get("MEASUREGROUP_NAME"),
            "dimension": x.get("DIMENSION_UNIQUE_NAME"),
            "granularity": x.get("DIMENSION_GRANULARITY") or None,
            "via": x.get("DIMENSION_PATH") or None,
        } for x in links],
        "unavailable": list(unavailable or []),
    }


def render_structure(s: dict) -> str:
    """Render a ``structure()`` dict as a grounding block — every item, nothing cut."""
    out = [f"Cube: [{s['cube']}]", "", "Measures:"]
    for m in s["measures"]:
        grp = f"  (group {m['measure_group']})" if m["measure_group"] else ""
        out.append(f"  - {m['unique_name']}{grp}")
    out += ["", "Hierarchies and levels:"]
    for h in s["hierarchies"]:
        tags = [t for t in (h["structure"], None if h["visible"] else "hidden") if t]
        out.append(f"  - {h['unique_name']}" + (f"  [{', '.join(tags)}]" if tags else ""))
        for lv in h["levels"]:
            n = f"  ({lv['cardinality']} members)" if lv["cardinality"] is not None else ""
            out.append(f"      {lv['unique_name']}{n}")
    if s["measure_group_dimensions"]:
        out += ["", "Which dimensions each measure group can be sliced by:"]
        for x in s["measure_group_dimensions"]:
            via = f" via {x['via']}" if x["via"] else ""
            out.append(f"  - {x['measure_group']}: {x['dimension']}{via}")
    if s["unavailable"]:
        out += ["", "Not read (server refused): " + ", ".join(s["unavailable"])]
    return "\n".join(out).strip()


def render_skills(cube: str, measures: list[dict], dims: list[dict], hiers: list[dict],
                  cap: int = 60) -> str:
    """Render discovered rowsets into a compact grounding block (pure — unit-tested)."""
    lines = [f"Cube: [{cube}]", ""]

    def name(row: dict, *keys: str) -> Optional[str]:
        for k in keys:
            v = row.get(k)
            if v:
                return v
        return None

    def more(full: list) -> None:
        # a cut list must SAY it was cut — a silent cap reads as "the cube has only these"
        if len(full) > cap:
            lines.append(f"  ... {len(full) - cap} more not shown")

    ms_all = [m for m in (name(r, "MEASURE_NAME", "MEASURE_UNIQUE_NAME") for r in measures) if m]
    ms = ms_all[:cap]
    if ms:
        lines.append("Measures (put ONE on COLUMNS):")
        lines += [f"  - [Measures].[{m}]" if not str(m).startswith("[") else f"  - {m}" for m in ms]
        more(ms_all)
        lines.append("")

    ds_all = [d for d in (name(r, "DIMENSION_NAME", "DIMENSION_UNIQUE_NAME") for r in dims)
              if d and str(d).lower() != "measures"]
    ds = ds_all[:cap]
    if ds:
        lines.append("Dimensions:")
        lines += [f"  - {d}" for d in ds]
        more(ds_all)
        lines.append("")

    hs_all = [h for h in (name(r, "HIERARCHY_UNIQUE_NAME", "HIERARCHY_NAME") for r in hiers) if h]
    hs = hs_all[:cap]
    if hs:
        lines.append("Hierarchies (use for slicing in WHERE / on ROWS):")
        lines += [f"  - {h}" for h in hs]
        more(hs_all)
        lines.append("")

    lines.append("MDX rules: one measure on COLUMNS; slice context in WHERE; a bare query is "
                 "`SELECT [Measures].[X] ON COLUMNS FROM [" + cube + "]`.")
    return "\n".join(lines).strip()

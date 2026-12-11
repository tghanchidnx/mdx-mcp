"""The two-cube proof: one generic flow (read structure -> find members -> latest period with
data -> run several queries) over real HTTP, against two cubes that share NO names. The test
body never names a cube object; every name it uses comes from the cube's own structure."""
import pytest

from mdx_mcp.batch import run_many
from mdx_mcp.executor import XMLAExecutor
from mdx_mcp.introspect import CubeIntrospector, render_structure
from mdx_mcp.probe import Probe

from spec_xmla_server import SpecXMLAServer


def _spec(cube, measure, group, dim, hier, level, rows, search, total):
    m_uname, h_uname, l_uname = f"[Measures].[{measure}]", f"[{dim}].[{hier}]", f"[{dim}].[{hier}].[{level}]"
    return {
        "cube": cube, "search": search, "expect_latest": [r for r in rows if r[2] is not None][-1],
        "rowsets": {
            "MDSCHEMA_MEASURES": [{"MEASURE_NAME": measure, "MEASURE_UNIQUE_NAME": m_uname,
                                   "MEASUREGROUP_NAME": group}],
            "MDSCHEMA_DIMENSIONS": [{"DIMENSION_NAME": dim, "DIMENSION_UNIQUE_NAME": f"[{dim}]"}],
            "MDSCHEMA_HIERARCHIES": [{"HIERARCHY_UNIQUE_NAME": h_uname, "DIMENSION_UNIQUE_NAME": f"[{dim}]",
                                      "STRUCTURE": "0"}],
            "MDSCHEMA_LEVELS": [{"LEVEL_UNIQUE_NAME": l_uname, "HIERARCHY_UNIQUE_NAME": h_uname,
                                 "LEVEL_NUMBER": "1", "LEVEL_CAPTION": level,
                                 "LEVEL_CARDINALITY": str(len(rows))}],
            "MDSCHEMA_MEASUREGROUP_DIMENSIONS": [{"MEASUREGROUP_NAME": group,
                                                 "DIMENSION_UNIQUE_NAME": f"[{dim}]"}],
        },
        "data": {l_uname: rows},
        "totals": {m_uname: total},
    }


ADVENTURE = _spec("Adventure Works", "Internet Sales Amount", "Internet Sales", "Date", "Calendar",
                  "Month", [("[Date].[Calendar].&[201301]", "January 2013", 10.0),
                            ("[Date].[Calendar].&[201302]", "February 2013", 12.0),
                            ("[Date].[Calendar].&[201303]", "March 2013", None)],
                  "february", 22.0)
PLANT = _spec("Plant Ledger", "Hours Logged", "Shifts", "Work Week", "Fiscal Weeks", "Week",
              [("[Work Week].[Fiscal Weeks].&[W01]", "Wk 01 Spring", 5.0),
               ("[Work Week].[Fiscal Weeks].&[W02]", "Wk 02 Spring", None),
               ("[Work Week].[Fiscal Weeks].&[W03]", "Wk 03 Summer", 7.5)],
              "summer", 12.5)


@pytest.mark.parametrize("spec", [ADVENTURE, PLANT], ids=["adventure-works", "plant-ledger"])
def test_generic_flow_works_on_both_cubes(spec):
    with SpecXMLAServer(spec) as srv:
        # 1. structure — the only source of names below
        s = CubeIntrospector(srv.endpoint, "Cat", spec["cube"]).structure()
        measure = s["measures"][0]["unique_name"]
        level = s["hierarchies"][0]["levels"][0]["unique_name"]
        assert level in render_structure(s)

        ex = XMLAExecutor(srv.endpoint, "Cat")
        probe = Probe(ex, spec["cube"])

        # 2. find a member by part of its caption -> exact unique name
        hits = probe.members(level, search=spec["search"])
        assert len(hits) == 1 and spec["search"] in hits[0]["caption"].lower()

        # 3. latest member with data (skips the trailing empty one in each cube)
        latest = probe.latest_nonempty(level, measure)
        want_uname, want_caption, want_value = spec["expect_latest"]
        assert latest == {"unique_name": want_uname, "caption": want_caption, "value": want_value}

        # 4. several queries at once, built only from discovered names
        out = run_many(ex, [f"SELECT {{{measure}}} ON 0 FROM [{spec['cube']}]",
                            f"SELECT {{{measure}}} ON 0 FROM [{spec['cube']}] WHERE ({hits[0]['unique_name']})"])
        assert all("cells" in r for r in out)
        assert out[0]["cells"][0]["value"] == spec["totals"][measure]

"""Demo: how an agent (code mode) uses mdx-mcp end to end — offline, on a made-up cube.

    python examples/agent_flow_demo.py

Runs a fake XMLA server for an invented "Plant Ledger" cube (real HTTP + SOAP; canned data)
and walks one question through: knowledge -> structure -> quick reads -> draft MDX ->
name check -> fix -> several queries at once -> evidence for the fact it learned.
No LLM is used: the "agent" steps are written out so every call is visible.
"""
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_ROOT), str(_ROOT / "tests")]  # this checkout, not an installed copy
from spec_xmla_server import SpecXMLAServer  # noqa: E402

from mdx_mcp import (KnowledgeItem, Probe, StaticKnowledge, XMLAExecutor,  # noqa: E402
                     CubeIntrospector, check_names, evidence_for, render_knowledge,
                     render_structure, run_many)

CUBE = "Plant Ledger"
WEEKS = [(f"[Work Week].[Fiscal Weeks].&[W0{i}]", f"Wk 0{i}", v)
         for i, v in enumerate([41.0, 44.5, 39.0, 47.0, 52.5, None], start=1)]
SITES = [("[Site].[Plants].&[N1]", "North Mill", 1.0), ("[Site].[Plants].&[N2]", "Northgate Annex", 1.0),
         ("[Site].[Plants].&[S1]", "South Works", 1.0)]
SPEC = {
    "cube": CUBE,
    "rowsets": {
        "MDSCHEMA_MEASURES": [{"MEASURE_NAME": "Hours Logged", "MEASURE_UNIQUE_NAME": "[Measures].[Hours Logged]",
                               "MEASUREGROUP_NAME": "Shifts"}],
        "MDSCHEMA_DIMENSIONS": [{"DIMENSION_NAME": "Work Week", "DIMENSION_UNIQUE_NAME": "[Work Week]"},
                                {"DIMENSION_NAME": "Site", "DIMENSION_UNIQUE_NAME": "[Site]"}],
        "MDSCHEMA_HIERARCHIES": [
            {"HIERARCHY_UNIQUE_NAME": "[Work Week].[Fiscal Weeks]", "DIMENSION_UNIQUE_NAME": "[Work Week]", "STRUCTURE": "0"},
            {"HIERARCHY_UNIQUE_NAME": "[Site].[Plants]", "DIMENSION_UNIQUE_NAME": "[Site]", "STRUCTURE": "0"}],
        "MDSCHEMA_LEVELS": [
            {"LEVEL_UNIQUE_NAME": "[Work Week].[Fiscal Weeks].[Week]", "HIERARCHY_UNIQUE_NAME": "[Work Week].[Fiscal Weeks]",
             "LEVEL_NUMBER": "1", "LEVEL_CAPTION": "Week", "LEVEL_CARDINALITY": "6"},
            {"LEVEL_UNIQUE_NAME": "[Site].[Plants].[Plant]", "HIERARCHY_UNIQUE_NAME": "[Site].[Plants]",
             "LEVEL_NUMBER": "1", "LEVEL_CAPTION": "Plant", "LEVEL_CARDINALITY": "3"}],
        "MDSCHEMA_MEASUREGROUP_DIMENSIONS": [
            {"MEASUREGROUP_NAME": "Shifts", "DIMENSION_UNIQUE_NAME": "[Work Week]"},
            {"MEASUREGROUP_NAME": "Shifts", "DIMENSION_UNIQUE_NAME": "[Site]"}],
    },
    "data": {"[Work Week].[Fiscal Weeks].[Week]": WEEKS, "[Site].[Plants].[Plant]": SITES},
    "totals": {"[Measures].[Hours Logged]": 52.5, "[Measures].[Overtime]": 12.5},
    "slow": {"[Measures].[Hours Logged]} ON 0, [Work Week].[Fiscal Weeks].[Week].MEMBERS * ": 150},
}

KNOWLEDGE = StaticKnowledge([
    KnowledgeItem("glossary", "g-overtime", "Overtime = Hours Logged above 40 in a week.", "kb:17@rev3"),
    KnowledgeItem("rule", "r-latest", "'Latest week' = the last week that has Hours Logged.", "kb:22@rev2"),
    KnowledgeItem("rule", "r-parttime", None, "kb:31@rev1"),
])


def step(n, title, payload):
    print(f"\n=== {n}. {title}")
    print(payload if isinstance(payload, str) else json.dumps(payload, indent=2))


def main():
    q = "How much overtime did the North plant log in the latest week?"
    print("QUESTION:", q)
    with SpecXMLAServer(SPEC) as srv:
        ex = XMLAExecutor(srv.endpoint, "Demo")
        probe = Probe(ex, CUBE)

        step(1, "knowledge for the question (mdx_context)", render_knowledge(KNOWLEDGE.context(q)))

        s = CubeIntrospector(srv.endpoint, "Demo", CUBE).structure()
        step(2, "cube structure (mdx_structure)", render_structure(s))

        hits = probe.members("[Site].[Plants].[Plant]", search="north")
        step(3, "quick read: which plant is 'North'? (mdx_members)", hits)
        print("-> two matches: an agent states its choice or asks. Here: 'North Mill' (exact word match).")
        north = hits[0]["unique_name"]

        latest = probe.latest_nonempty("[Work Week].[Fiscal Weeks].[Week]", "[Measures].[Hours Logged]",
                                       where=[north])
        step(4, "quick read: latest week with data (mdx_latest)", latest)

        draft = (f"SELECT {{[Measures].[Overtime Hours]}} ON 0 FROM [{CUBE}] "
                 f"WHERE ({north}, {latest['unique_name']})")
        step(5, "draft MDX checked BEFORE the cube (mdx_check)",
             {"mdx": draft, "problems": check_names(draft, s)})

        fixed = (f"WITH MEMBER [Measures].[Overtime] AS [Measures].[Hours Logged] - 40 "
                 f"SELECT {{[Measures].[Overtime]}} ON 0 FROM [{CUBE}] WHERE ({north}, {latest['unique_name']})")
        hours = (f"SELECT {{[Measures].[Hours Logged]}} ON 0 FROM [{CUBE}] "
                 f"WHERE ({north}, {latest['unique_name']})")
        step(6, "fixed with the glossary definition, re-checked", {"mdx": fixed, "problems": check_names(fixed, s)})

        out = run_many(ex, [fixed, hours])
        step(7, "two queries at once (mdx_run_many)",
             [{"query": i + 1, "value": r["cells"][0]["value"]} if "cells" in r else r
              for i, r in enumerate(out)])

        probe_mdx = (f"SELECT {{[Measures].[Hours Logged]}} ON 0, "
                     f"TAIL(NONEMPTY([Work Week].[Fiscal Weeks].[Week].MEMBERS, "
                     f"{{[Measures].[Hours Logged]}}), 1) ON 1 FROM [{CUBE}] WHERE ({north})")
        step(8, "evidence for the learned fact 'latest week' (evidence_for)",
             evidence_for(probe_mdx, ex.run_cells(probe_mdx), who="demo-agent"))

        big = (f"SELECT {{[Measures].[Hours Logged]}} ON 0, [Work Week].[Fiscal Weeks].[Week].MEMBERS * "
               f"[Site].[Plants].[Plant].MEMBERS ON 1 FROM [{CUBE}]")
        first = run_many(ex, [big], timeout_s=60)[0]
        step(9, "a big query times out -> the reply says what to retry with",
             {k: first[k] for k in ("status", "timeout_s", "suggested_timeout_s", "message")})
        retry = run_many(ex, [big], timeout_s=first["suggested_timeout_s"])[0]
        print(f"-> retried with timeout_s={first['suggested_timeout_s']}: "
              f"{'cells returned' if 'cells' in retry else retry.get('status')}")

        print(f"\nANSWER: North Mill logged {out[0]['cells'][0]['value']} overtime hours in "
              f"{latest['caption']} ({out[1]['cells'][0]['value']} hours logged; overtime per [g-overtime]).")
        print("NOT ASSUMED: [r-parttime] is unresolved -> if the plant has part-time crews, ask first.")


if __name__ == "__main__":
    main()

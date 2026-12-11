"""P2 knowledge seam: business knowledge reaches the producer, unknowns are marked as
'ask, don't guess', generated MDX is checked against the real structure before it runs,
and a probe-proven fact comes with reproducible evidence."""
import asyncio
import json

from mdx_mcp.executor import Cell
from mdx_mcp.knowledge import (KnowledgeItem, StaticKnowledge, check_names, evidence_for,
                               render_knowledge)
from mdx_mcp.producer import MdxProducer
from mdx_mcp.server import build_server

STRUCTURE = {
    "cube": "Plant Ledger",
    "measures": [{"unique_name": "[Measures].[Hours Logged]", "measure_group": "Shifts"}],
    "dimensions": [{"unique_name": "[Work Week]"}],
    "hierarchies": [{"unique_name": "[Work Week].[Fiscal Weeks]", "dimension": "[Work Week]",
                     "levels": [{"unique_name": "[Work Week].[Fiscal Weeks].[Week]"}]}],
    "measure_group_dimensions": [{"measure_group": "Shifts", "dimension": "[Work Week]",
                                  "via": None, "granularity": None}],
    "unavailable": [],
}

ITEMS = [
    KnowledgeItem(kind="glossary", id="g-overtime", text="Overtime = hours beyond 40 a week.",
                  source="kb:entry/17@rev3"),
    KnowledgeItem(kind="rule", id="r-default-period", text=None, source="kb:entry/22@rev1"),
]


class _EchoLLM:
    def __init__(self):
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        return "SELECT [Measures].[Hours Logged] ON 0 FROM [Plant Ledger]"


# -- knowledge reaches the prompt ------------------------------------------------

def test_render_knowledge_groups_by_kind_and_cites_sources():
    text = render_knowledge(ITEMS)
    assert "Overtime = hours beyond 40 a week." in text and "kb:entry/17@rev3" in text
    assert "glossary" in text.lower()


def test_unknown_knowledge_says_ask_not_guess():
    text = render_knowledge(ITEMS)
    assert "r-default-period" in text
    assert "UNRESOLVED" in text and "ask the user" in text


def test_producer_puts_knowledge_in_every_candidate_prompt():
    llm = _EchoLLM()
    MdxProducer(llm).candidates("overtime last week", "Cube: [Plant Ledger]", k=2,
                                knowledge=render_knowledge(ITEMS))
    assert len(llm.prompts) == 2
    assert all("Overtime = hours beyond 40 a week." in p for p in llm.prompts)


def test_producer_without_knowledge_is_unchanged():
    llm = _EchoLLM()
    MdxProducer(llm).candidates("q", "Cube: [C]", k=1)
    assert "Business knowledge" not in llm.prompts[0]


def test_static_knowledge_returns_items_for_a_question():
    assert StaticKnowledge(ITEMS).context("anything") == ITEMS


# -- check names against the structure before running --------------------------

def test_check_names_accepts_real_names_and_member_keys():
    mdx = ("SELECT {[Measures].[Hours Logged]} ON 0, [Work Week].[Fiscal Weeks].[Week].MEMBERS ON 1 "
           "FROM [Plant Ledger] WHERE ([Work Week].[Fiscal Weeks].&[W03])")
    assert check_names(mdx, STRUCTURE) == []


def test_check_names_flags_an_invented_measure_and_hierarchy():
    mdx = "SELECT {[Measures].[Overtime Hours]} ON 0 FROM [Plant Ledger] WHERE ([Shift].[Crew].&[A])"
    problems = check_names(mdx, STRUCTURE)
    assert any("[Measures].[Overtime Hours]" in p for p in problems)
    assert any("[Shift].[Crew]" in p for p in problems)


def test_check_names_ignores_calculated_members_defined_in_with():
    mdx = ("WITH MEMBER [Measures].[Avg] AS [Measures].[Hours Logged] / 2 "
           "SELECT {[Measures].[Avg]} ON 0 FROM [Plant Ledger]")
    assert check_names(mdx, STRUCTURE) == []


# -- evidence for a probe-proven fact --------------------------------------------

def test_evidence_is_reproducible_and_names_who_and_when():
    cells = [Cell(members=("Wk 03",), value=7.5, unames=("[Work Week].[Fiscal Weeks].&[W03]",))]
    ev = evidence_for("SELECT 1 ON 0 FROM [C]", cells, who="agent-x", when="2026-12-11T19:40:00Z")
    assert ev["mdx"] == "SELECT 1 ON 0 FROM [C]"
    assert ev["who"] == "agent-x" and ev["when"] == "2026-12-11T19:40:00Z"
    assert len(ev["result_sha256"]) == 64
    again = evidence_for("SELECT 1 ON 0 FROM [C]", cells, who="agent-x", when="2026-12-11T19:40:00Z")
    assert again["result_sha256"] == ev["result_sha256"]
    changed = [Cell(members=("Wk 03",), value=8.0, unames=cells[0].unames)]
    assert evidence_for("SELECT 1 ON 0 FROM [C]", changed, who="a", when="t")["result_sha256"] != ev["result_sha256"]


# -- server wiring ------------------------------------------------------------------

def _call(srv, tool, args):
    res = asyncio.run(srv.call_tool(tool, args))
    blocks = res[0] if isinstance(res, tuple) else res
    return json.loads(blocks[0].text)


def test_server_context_tool_and_ask_use_the_injected_knowledge(monkeypatch):
    import mdx_mcp.server as s
    monkeypatch.setattr(s, "_cube_skills", lambda: "Cube: [Plant Ledger]")
    llm = _EchoLLM()

    class _Ex:
        def run(self, mdx):
            return 1.0

    srv = build_server(llm=llm, knowledge=StaticKnowledge(ITEMS), executor_factory=lambda: _Ex())
    got = _call(srv, "mdx_context", {"question": "overtime"})
    assert [i["id"] for i in got["items"]] == ["g-overtime", "r-default-period"]
    _call(srv, "mdx_ask", {"question": "overtime", "k": 1})
    assert "Overtime = hours beyond 40 a week." in llm.prompts[0]


def test_server_check_tool(monkeypatch):
    import mdx_mcp.server as s
    monkeypatch.setattr(s, "_cube_structure", lambda: STRUCTURE)
    srv = build_server(llm=object(), executor_factory=lambda: object())
    got = _call(srv, "mdx_check", {"mdx": "SELECT {[Measures].[Nope]} ON 0 FROM [Plant Ledger]"})
    assert got["ok"] is False and any("[Measures].[Nope]" in p for p in got["problems"])

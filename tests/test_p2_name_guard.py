"""The name check is an ENFORCED guard on the default executor (owner 2026-12-11: every query
is checked), not an opt-in tool. Fail-closed when the structure cannot be read."""
import asyncio
import json

import pytest

import mdx_mcp._xmla as xm
import mdx_mcp.server as srvmod
from mdx_mcp.executor import UnsafeMdxError, XMLAExecutor
from mdx_mcp.server import build_server

GOOD = {"measures": [{"unique_name": "[Measures].[Value]"}],
        "hierarchies": [{"unique_name": "[Date].[Month]"}],
        "dimensions": [{"unique_name": "[Date]"}], "unavailable": []}
EMPTY = {"measures": [], "hierarchies": [], "dimensions": [], "unavailable": ["MDSCHEMA_MEASURES"]}
OK_Q = "SELECT [Measures].[Value] ON 0 FROM [C]"
BAD_Q = "SELECT [Measures].[Invented] ON 0 FROM [C]"


class _Reached(Exception):
    pass


@pytest.fixture
def cube(monkeypatch):
    for k, v in {"MDX_MCP_ENDPOINT": "http://guard-test/x", "MDX_MCP_CATALOG": "Cat",
                 "MDX_MCP_CUBE": "C"}.items():
        monkeypatch.setenv(k, v)
    sent = []

    def urlopen(req, *a, **k):
        sent.append(1)
        raise _Reached("reached the cube")
    monkeypatch.setattr(xm.urllib.request, "urlopen", urlopen)
    return sent


def _run_many(srv, mdxs):
    res = asyncio.run(srv.call_tool("mdx_run_many", {"mdxs": mdxs}))
    blocks = res[0] if isinstance(res, tuple) else res
    return json.loads(blocks[0].text)["results"]


def test_an_invented_measure_is_refused_before_anything_is_sent(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: GOOD)
    srv = build_server(llm=object())
    with pytest.raises(Exception) as exc:
        asyncio.run(srv.call_tool("mdx_run", {"mdx": BAD_Q}))
    assert "Invented" in str(exc.value) and cube == []


def test_a_real_measure_reaches_the_cube(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: GOOD)
    out = _run_many(build_server(llm=object()), [OK_Q])
    assert "reached the cube" in out[0]["error"] and len(cube) == 1


def test_a_with_member_definition_is_accepted(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: GOOD)
    q = ("WITH MEMBER [Measures].[Twice] AS [Measures].[Value] * 2 "
         "SELECT [Measures].[Twice] ON 0 FROM [C]")
    out = _run_many(build_server(llm=object()), [q])
    assert "reached the cube" in out[0]["error"]


def test_an_unreadable_structure_refuses_instead_of_passing(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: EMPTY)
    out = _run_many(build_server(llm=object()), [OK_Q])
    assert "not checked" in out[0]["error"].lower() and cube == []


def test_a_later_call_re_reads_the_structure_after_a_failed_read(cube, monkeypatch):
    seq = [EMPTY, GOOD]
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: seq.pop(0) if len(seq) > 1 else seq[0])
    srv = build_server(llm=object())
    first = _run_many(srv, [OK_Q])[0]
    second = _run_many(srv, [OK_Q])[0]
    assert "not checked" in first["error"].lower() and "reached the cube" in second["error"]


def test_run_many_reports_the_bad_name_in_its_own_slot_only(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: GOOD)
    out = _run_many(build_server(llm=object()), [OK_Q, BAD_Q])
    assert "reached the cube" in out[0]["error"] and "Invented" in out[1]["error"]


def test_the_guard_can_be_switched_off_by_the_embedder_only(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: GOOD)
    out = _run_many(build_server(llm=object(), name_guard=False), [BAD_Q])
    assert "reached the cube" in out[0]["error"]


def test_scope_still_runs_before_the_name_check_so_a_refusal_never_costs_a_discover(cube, monkeypatch):
    def boom():
        raise AssertionError("structure must not be read when scope refuses")
    monkeypatch.setattr(srvmod, "_cube_structure", boom)

    def scope(mdx):
        from mdx_mcp.executor import ScopeError
        raise ScopeError("blocked")
    with pytest.raises(Exception) as exc:
        asyncio.run(build_server(scope=scope, llm=object()).call_tool("mdx_run", {"mdx": OK_Q}))
    assert "blocked" in str(exc.value)


def test_name_check_failures_are_failed_candidates_not_crashes(cube, monkeypatch):
    monkeypatch.setattr(srvmod, "_cube_structure", lambda: GOOD)
    monkeypatch.setattr(srvmod, "_cube_skills", lambda: "Cube: [C]")

    class P:
        def candidates(self, question, cube_skills="", k=3, shape="cell"):
            return [BAD_Q] * k
    out = asyncio.run(build_server(producer=P(), llm=object()).call_tool("mdx_ask", {"question": "q", "k": 2}))
    blocks = out[0] if isinstance(out, tuple) else out
    r = json.loads(blocks[0].text)
    assert r["status"] != "answer"


def test_direct_executor_names_hook_runs_after_safe_mdx():
    seen = []
    ex = XMLAExecutor("http://x/y", "Cat", names=lambda m: seen.append(m))
    with pytest.raises(UnsafeMdxError):
        ex.run("DROP CUBE [C]")
    assert seen == []


def test_unbracketed_with_member_definitions_are_accepted():
    from mdx_mcp.knowledge import check_names
    q = "WITH MEMBER Measures.Twice AS [Measures].[Value] * 2 SELECT [Measures].[Twice] ON 0 FROM [C]"
    assert check_names(q, GOOD) == []


# -- Opus review of 78e401e ------------------------------------------------------------
def test_structure_read_asks_for_hidden_items_too():
    from mdx_mcp.introspect import CubeIntrospector

    class FakeClient:
        calls = {}

        def discover(self, rowset, restr):
            self.calls[rowset] = dict(restr)
            return []
    c = FakeClient()
    CubeIntrospector("http://x/y", "Cat", "C", client=c).structure()
    assert c.calls["MDSCHEMA_MEASURES"]["MEASURE_VISIBILITY"] == "3"
    assert c.calls["MDSCHEMA_HIERARCHIES"]["HIERARCHY_VISIBILITY"] == "3"
    assert c.calls["MDSCHEMA_DIMENSIONS"]["DIMENSION_VISIBILITY"] == "3"


def test_apostrophes_inside_bracketed_names_do_not_break_the_check():
    from mdx_mcp.knowledge import check_names
    S = {"measures": [{"unique_name": "[Measures].[Owner's Net]"}],
         "hierarchies": [{"unique_name": "[Product].[Product]"}],
         "dimensions": [{"unique_name": "[Product]"}]}
    q = "SELECT {[Measures].[Owner's Net]} ON 0, [Product].[Product].[O'Brien Co].Children ON 1 FROM [C]"
    assert check_names(q, S) == []


def test_comment_markers_inside_a_bracketed_name_do_not_hide_the_rest():
    from mdx_mcp.knowledge import check_names
    S = {"measures": [{"unique_name": "[Measures].[V]"}], "hierarchies": [{"unique_name": "[A//B].[H]"}],
         "dimensions": [{"unique_name": "[A//B]"}]}
    q = "SELECT [Measures].[V] ON 0, {[A//B].[H].[x], [Bogus].[Hier].[X]} ON 1 FROM [C]"
    assert check_names(q, S) == ["unknown hierarchy [Bogus].[Hier]"]


def test_with_set_names_and_cube_qualified_measures_are_accepted():
    from mdx_mcp.knowledge import check_names
    q = "WITH SET [Date].[Recent] AS {[Date].[Month].Members} SELECT [Measures].[Value] ON 0, [Date].[Recent] ON 1 FROM [C]"
    assert check_names(q, GOOD) == []
    assert check_names("SELECT [C].[Measures].[Value] ON 0 FROM [C]", GOOD, cube="C") == []


def test_a_confirmed_timeout_with_apostrophes_in_the_prose_is_still_a_timeout():
    assert xm._TIMEOUT_TEXT.search(xm._NAMES.sub(
        " ", "The session's query was cancelled because of the server's settings"))

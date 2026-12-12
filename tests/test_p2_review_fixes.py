"""Codex review of PR #4 (201445Z): evidence completeness, honest validation, honest timeouts,
producer compatibility. Generic names only."""
import asyncio
import json
import socket

import pytest

from mdx_mcp._xmla import QueryTimeout, XMLAClient
from mdx_mcp.executor import Cell
from mdx_mcp.knowledge import StaticKnowledge, KnowledgeItem, evidence_for
from mdx_mcp.server import build_server


def _call(srv, tool, args):
    res = asyncio.run(srv.call_tool(tool, args))
    blocks = res[0] if isinstance(res, tuple) else res
    return json.loads(blocks[0].text)


# 1. evidence covers text values, and says which hash version it is
def test_text_cells_with_different_text_have_different_digests():
    a = [Cell(("State",), None, ("[S].&[1]",), formatted="Open")]
    b = [Cell(("State",), None, ("[S].&[1]",), formatted="Closed")]
    assert evidence_for("Q", a, who="t")["result_sha256"] != evidence_for("Q", b, who="t")["result_sha256"]


def test_a_numeric_cells_display_format_does_not_change_the_digest():
    a = [Cell(("M",), 5.0, ("[M].&[1]",), formatted="5.00")]
    b = [Cell(("M",), 5.0, ("[M].&[1]",), formatted="$5")]
    assert evidence_for("Q", a, who="t")["result_sha256"] == evidence_for("Q", b, who="t")["result_sha256"]


def test_evidence_names_its_hash_version():
    assert evidence_for("Q", [], who="t")["hash_version"] == "mdx-mcp/result/v2"


# 2. validation never claims "checked" when it could not read the structure
@pytest.mark.parametrize("struct", [
    {"measures": [], "hierarchies": [], "dimensions": [],
     "unavailable": ["MDSCHEMA_MEASURES", "MDSCHEMA_HIERARCHIES", "MDSCHEMA_DIMENSIONS"]},
    {"measures": [], "hierarchies": [], "dimensions": [], "unavailable": []},   # wrong cube / no access
    {"measures": [{"unique_name": "[Measures].[V]"}], "hierarchies": [], "dimensions": [{"unique_name": "[D]"}],
     "unavailable": ["MDSCHEMA_HIERARCHIES"]},
])
def test_incomplete_structure_is_reported_not_ok(monkeypatch, struct):
    monkeypatch.setattr("mdx_mcp.server._cube_structure", lambda: struct)
    out = _call(build_server(), "mdx_check", {"mdx": "SELECT [Measures].[Invented] ON 0 FROM [C]"})
    assert out["ok"] is False and out["status"] == "incomplete" and out["unavailable"]


def test_unavailable_measure_group_links_alone_still_count_as_checked(monkeypatch):
    s = {"measures": [{"unique_name": "[Measures].[V]"}], "hierarchies": [{"unique_name": "[D].[H]"}],
         "dimensions": [{"unique_name": "[D]"}], "unavailable": ["MDSCHEMA_MEASUREGROUP_DIMENSIONS"]}
    monkeypatch.setattr("mdx_mcp.server._cube_structure", lambda: s)
    out = _call(build_server(), "mdx_check", {"mdx": "SELECT [Measures].[V] ON 0 FROM [C]"})
    assert out["ok"] is True and out["status"] == "checked"


# 3. a transport timeout is not a confirmed server-side stop
def test_transport_timeout_is_unconfirmed(monkeypatch):
    def offline(*a, **k):
        raise socket.timeout("timed out before any response")
    monkeypatch.setattr("urllib.request.urlopen", offline)
    with pytest.raises(QueryTimeout) as exc:
        XMLAClient("http://t-unconfirmed/x", "C").execute_cells("SELECT {} ON 0 FROM [C]")
    r = exc.value.to_reply()
    assert r["confirmed"] is False and r["status"] == "timeout_unconfirmed"
    assert "stopped" not in r["message"].lower() and "may still be running" in r["message"].lower()
    assert r["suggested_timeout_s"] is None


def test_an_error_text_that_merely_contains_the_word_timeout_is_not_a_timeout(monkeypatch):
    import io

    class _R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    body = (b'<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body><x><Messages>'
            b'<Error Description="The [Measures].[Timeout Count] member was not found"/></Messages></x></Body></Envelope>')
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _R(body))
    from mdx_mcp._xmla import XMLAError
    with pytest.raises(XMLAError) as exc:
        XMLAClient("http://t-word/x", "C").execute_cells("SELECT {} ON 0 FROM [C]")
    assert not isinstance(exc.value, QueryTimeout)


# 4. an injected producer with the old signature keeps working; configured knowledge is never dropped
class _OldProducer:
    def candidates(self, question, cube_skills="", k=3, shape="cell"):
        return ["SELECT [Measures].[V] ON 0 FROM [C]"] * k


class _Ex:
    def run(self, mdx):
        return 1.0


def test_old_producer_works_when_no_knowledge_is_configured(monkeypatch):
    monkeypatch.setattr("mdx_mcp.server._cube_skills", lambda: "Cube: [C]")
    out = _call(build_server(producer=_OldProducer(), executor_factory=_Ex), "mdx_ask", {"question": "q", "k": 2})
    assert out["status"] == "answer"


def test_configured_knowledge_with_an_old_producer_is_refused_at_build():
    src = StaticKnowledge([KnowledgeItem("rule", "r1", "text", "src")])
    with pytest.raises(ValueError) as exc:
        build_server(producer=_OldProducer(), executor_factory=_Ex, knowledge=src)
    assert "knowledge" in str(exc.value)

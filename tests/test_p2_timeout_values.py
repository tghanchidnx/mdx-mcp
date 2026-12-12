"""Per-call timeout the caller can extend, a clear timeout reply with a suggestion, and
text / formatted cell values."""
import asyncio
import json
import socket
from xml.etree import ElementTree as ET

import pytest

import mdx_mcp._xmla as xm
from mdx_mcp._xmla import QueryTimeout, XMLAClient, XMLAError, parse_cells
from mdx_mcp.batch import run_many
from mdx_mcp.executor import Cell
from mdx_mcp.server import build_server

_OK = ('<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body><ExecuteResponse '
       'xmlns="urn:schemas-microsoft-com:xml-analysis"><return><root xmlns="urn:schemas-microsoft-com:'
       'xml-analysis:mddataset"><CellData><Cell CellOrdinal="0"><Value>1</Value></Cell></CellData>'
       '</root></return></ExecuteResponse></Body></Envelope>')


def _err(desc):
    return ('<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body><ExecuteResponse '
            'xmlns="urn:schemas-microsoft-com:xml-analysis"><return><root><Messages>'
            f'<Error ErrorCode="1" Description="{desc}"/></Messages></root></return>'
            '</ExecuteResponse></Body></Envelope>')


class _Rec:
    def __init__(self, payload=_OK, raise_exc=None):
        self.payload, self.raise_exc, self.bodies, self.timeouts = payload, raise_exc, [], []

    def __call__(self, req, timeout=None):
        self.bodies.append(req.data.decode("utf-8"))
        self.timeouts.append(timeout)
        if self.raise_exc:
            raise self.raise_exc
        rec = self

        class _R:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                pass

            def read(s):
                return rec.payload.encode("utf-8")

        return _R()


# -- per-call timeout -------------------------------------------------------------

def test_per_call_timeout_goes_to_the_server_and_the_socket_waits_a_little_longer(monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(xm.urllib.request, "urlopen", rec)
    XMLAClient("http://t1/x", "Cat").execute_cells("SELECT 1 ON 0 FROM [C]", timeout_s=90)
    assert "<Timeout>90</Timeout>" in rec.bodies[0]
    assert rec.timeouts[0] > 90  # the server stops first and can report it


def test_default_timeout_is_sent_even_when_the_caller_gives_none(monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(xm.urllib.request, "urlopen", rec)
    XMLAClient("http://t2/x", "Cat").execute_cells("SELECT 1 ON 0 FROM [C]")
    assert "<Timeout>60</Timeout>" in rec.bodies[0]


def test_requested_timeout_above_the_maximum_is_clamped(monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(xm.urllib.request, "urlopen", rec)
    XMLAClient("http://t3/x", "Cat", max_timeout=300).execute_cells("SELECT 1 ON 0 FROM [C]",
                                                                     timeout_s=5000)
    assert "<Timeout>300</Timeout>" in rec.bodies[0]


# -- timeout reported clearly -------------------------------------------------------

def test_socket_timeout_becomes_an_unconfirmed_query_timeout_without_a_suggestion(monkeypatch):
    # codex 201445Z: a connection timeout does not prove the server stopped the query, so it is
    # reported as unconfirmed and no retry is suggested (changed from the earlier 4x suggestion).
    monkeypatch.setattr(xm.urllib.request, "urlopen", _Rec(raise_exc=socket.timeout("timed out")))
    with pytest.raises(QueryTimeout) as exc:
        XMLAClient("http://t4/x", "Cat", max_timeout=600).execute_cells("SELECT 1 ON 0 FROM [C]",
                                                                         timeout_s=30)
    assert exc.value.timeout_s == 30 and exc.value.suggested_timeout_s is None
    assert exc.value.confirmed is False and exc.value.max_timeout_s == 600


def test_server_side_timeout_error_becomes_query_timeout(monkeypatch):
    monkeypatch.setattr(xm.urllib.request, "urlopen",
                        _Rec(payload=_err("The operation has been cancelled because the time-out period expired.")))
    with pytest.raises(QueryTimeout):
        XMLAClient("http://t5/x", "Cat").execute_cells("SELECT 1 ON 0 FROM [C]", timeout_s=30)


def test_other_errors_stay_plain_errors(monkeypatch):
    monkeypatch.setattr(xm.urllib.request, "urlopen", _Rec(payload=_err("The member [X] was not found.")))
    with pytest.raises(XMLAError) as exc:
        XMLAClient("http://t6/x", "Cat").execute_cells("SELECT 1 ON 0 FROM [C]")
    assert not isinstance(exc.value, QueryTimeout)


def test_suggestion_never_passes_the_maximum():
    e = QueryTimeout(timeout_s=200, max_timeout_s=600)
    assert e.suggested_timeout_s == 600
    at_max = QueryTimeout(timeout_s=600, max_timeout_s=600)
    assert at_max.suggested_timeout_s is None  # nothing longer to offer -> narrow the query


# -- what the AI sees ----------------------------------------------------------------

def _call(srv, tool, args):
    res = asyncio.run(srv.call_tool(tool, args))
    blocks = res[0] if isinstance(res, tuple) else res
    return json.loads(blocks[0].text)


class _SlowEx:
    def __init__(self):
        self.timeouts = []

    def run_cells(self, mdx, timeout_s=None):
        self.timeouts.append(timeout_s)
        if timeout_s is None or timeout_s < 100:
            raise QueryTimeout(timeout_s=timeout_s or 60, max_timeout_s=600)
        return [Cell(members=("M",), value=5.0, unames=("[Measures].[M]",))]


def test_timeout_reply_tells_the_ai_what_to_retry_with():
    ex = _SlowEx()
    srv = build_server(executor_factory=lambda: ex, llm=object())
    got = _call(srv, "mdx_run_cells", {"mdx": "SELECT 1 ON 0 FROM [C]", "timeout_s": 30})
    assert got["status"] == "timeout"
    assert got["timeout_s"] == 30 and got["suggested_timeout_s"] == 120
    assert "timeout_s=120" in got["message"]
    ok = _call(srv, "mdx_run_cells", {"mdx": "SELECT 1 ON 0 FROM [C]", "timeout_s": 120})
    assert ok["cells"][0]["value"] == 5.0 and ex.timeouts == [30, 120]


def test_run_many_reports_a_timeout_in_that_query_only():
    ex = _SlowEx()
    out = run_many(ex, ["SELECT 1 ON 0 FROM [C]"], timeout_s=30)
    assert out[0]["status"] == "timeout" and out[0]["suggested_timeout_s"] == 120


# -- text and formatted values ---------------------------------------------------------

_VALUES = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">
   <Axes><Axis name="Axis0"><Tuples>
    <Tuple><Member><UName>[Measures].[Cost]</UName><Caption>Cost</Caption></Member></Tuple>
    <Tuple><Member><UName>[Measures].[Status]</UName><Caption>Status</Caption></Member></Tuple>
   </Tuples></Axis></Axes>
   <CellData>
    <Cell CellOrdinal="0"><Value>1234.5</Value><FmtValue>$1,234.50</FmtValue></Cell>
    <Cell CellOrdinal="1"><Value>Active</Value></Cell>
   </CellData>
  </root></return></ExecuteResponse></Body></Envelope>"""


def test_cells_carry_formatted_and_text_values():
    cost, status = parse_cells(ET.fromstring(_VALUES))
    assert cost.value == 1234.5 and cost.formatted == "$1,234.50"
    assert status.value is None and status.formatted == "Active"

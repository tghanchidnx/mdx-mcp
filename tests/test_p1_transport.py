"""P1 transport: unique names on cells, member-list axes, identity, server-side timeout,
and a per-endpoint concurrency cap. Offline — urlopen is replaced by a recorder."""
import threading
import time
from xml.etree import ElementTree as ET

import mdx_mcp._xmla as xm
from mdx_mcp._xmla import XMLAClient, parse_axes, parse_cells

_TWO_AXIS = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">
   <Axes>
    <Axis name="Axis0"><Tuples>
     <Tuple><Member><UName>[Measures].[Cost]</UName><Caption>Cost</Caption></Member></Tuple>
    </Tuples></Axis>
    <Axis name="Axis1"><Tuples>
     <Tuple><Member><UName>[Site].[Site].&amp;[7]</UName><Caption>North</Caption></Member></Tuple>
     <Tuple><Member><UName>[Site].[Site].&amp;[9]</UName><Caption>South</Caption></Member></Tuple>
    </Tuples></Axis>
    <Axis name="SlicerAxis"><Tuples><Tuple><Member><UName>[X].[Y]</UName>
     <Caption>Y</Caption></Member></Tuple></Tuples></Axis>
   </Axes>
   <CellData>
    <Cell CellOrdinal="0"><Value>5</Value></Cell>
    <Cell CellOrdinal="1"><Value>6</Value></Cell>
   </CellData>
  </root></return></ExecuteResponse></Body></Envelope>"""

# A member list: rows only, empty COLUMNS -> no cells at all.
_ROWS_ONLY = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">
   <Axes>
    <Axis name="Axis0"><Tuples/></Axis>
    <Axis name="Axis1"><Tuples>
     <Tuple><Member><UName>[Site].[Site].&amp;[7]</UName><Caption>North</Caption></Member></Tuple>
    </Tuples></Axis>
   </Axes>
   <CellData/>
  </root></return></ExecuteResponse></Body></Envelope>"""


def test_cells_carry_unique_names_beside_captions():
    cells = parse_cells(ET.fromstring(_TWO_AXIS))
    assert cells[1].members == ("Cost", "South")
    assert cells[1].unames == ("[Measures].[Cost]", "[Site].[Site].&[9]")


def test_parse_axes_returns_members_even_with_no_cells():
    axes = parse_axes(ET.fromstring(_ROWS_ONLY))
    assert axes == [[], [(("[Site].[Site].&[7]", "North"),)]]


class _Recorder:
    """Stands in for urlopen: records request bodies, answers with a canned payload."""

    def __init__(self, payload, delay=0.0):
        self.payload, self.delay = payload, delay
        self.bodies, self.active, self.peak = [], 0, 0
        self._lock = threading.Lock()

    def __call__(self, req, timeout=None):
        rec = self

        class _Resp:
            def __enter__(self_inner):
                with rec._lock:
                    rec.active += 1
                    rec.peak = max(rec.peak, rec.active)
                rec.bodies.append(req.data.decode("utf-8"))
                time.sleep(rec.delay)
                return self_inner

            def __exit__(self_inner, *a):
                with rec._lock:
                    rec.active -= 1

            def read(self_inner):
                return rec.payload.encode("utf-8")

        return _Resp()


def test_effective_user_and_server_timeout_are_sent(monkeypatch):
    rec = _Recorder(_TWO_AXIS)
    monkeypatch.setattr(xm.urllib.request, "urlopen", rec)
    c = XMLAClient("http://h/x", "Cat", effective_user="DOM\\alice", command_timeout=120)
    c.execute_cells("SELECT 1 ON 0 FROM [C]")
    assert "<EffectiveUserName>DOM\\alice</EffectiveUserName>" in rec.bodies[0]
    assert "<Timeout>120</Timeout>" in rec.bodies[0]


def test_no_identity_and_the_default_server_timeout_by_default(monkeypatch):
    # a server-side Timeout is ALWAYS sent (default 60s) so the cube never runs unbounded
    rec = _Recorder(_TWO_AXIS)
    monkeypatch.setattr(xm.urllib.request, "urlopen", rec)
    XMLAClient("http://h/x", "Cat").execute_cells("SELECT 1 ON 0 FROM [C]")
    assert "EffectiveUserName" not in rec.bodies[0] and "<Timeout>60</Timeout>" in rec.bodies[0]


def test_concurrency_is_capped_per_endpoint(monkeypatch):
    rec = _Recorder(_TWO_AXIS, delay=0.05)
    monkeypatch.setattr(xm.urllib.request, "urlopen", rec)
    c = XMLAClient("http://cap-test/x", "Cat", max_concurrency=2)
    threads = [threading.Thread(target=c.execute_cells, args=("SELECT 1 ON 0 FROM [C]",))
               for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(rec.bodies) == 6
    assert rec.peak <= 2

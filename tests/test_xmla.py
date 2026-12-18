"""XMLA SOAP parsers — cell value + rowset (no live server)."""
import pytest
from xml.etree import ElementTree as ET

from mdx_mcp._xmla import parse_first_cell, parse_rowset

_EXECUTE = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">
   <CellData><Cell CellOrdinal="0"><Value>29358677.22</Value></Cell></CellData>
  </root>
 </return></ExecuteResponse>
</Body></Envelope>"""

_EXECUTE_EMPTY = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">
   <CellData><Cell CellOrdinal="0"><Value></Value></Cell></CellData>
  </root>
 </return></ExecuteResponse>
</Body></Envelope>"""

_DISCOVER = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <DiscoverResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:rowset">
   <row><MEASURE_NAME>Sales Amount</MEASURE_NAME><MEASURE_UNIQUE_NAME>[Measures].[Sales Amount]</MEASURE_UNIQUE_NAME></row>
   <row><MEASURE_NAME>Order Count</MEASURE_NAME></row>
  </root>
 </return></DiscoverResponse>
</Body></Envelope>"""


def test_parse_first_cell_value():
    assert parse_first_cell(ET.fromstring(_EXECUTE)) == 29358677.22


def test_parse_first_cell_empty_is_none():
    assert parse_first_cell(ET.fromstring(_EXECUTE_EMPTY)) is None


def test_parse_rowset_rows():
    rows = parse_rowset(ET.fromstring(_DISCOVER))
    assert len(rows) == 2
    assert rows[0]["MEASURE_NAME"] == "Sales Amount"
    assert rows[0]["MEASURE_UNIQUE_NAME"] == "[Measures].[Sales Amount]"
    assert rows[1]["MEASURE_NAME"] == "Order Count"


_MULTICELL = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>
 <ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
  <root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">
   <CellData><Cell CellOrdinal="0"><Value>1</Value></Cell>
   <Cell CellOrdinal="1"><Value>2</Value></Cell></CellData>
  </root>
 </return></ExecuteResponse></Body></Envelope>"""


def test_parse_first_cell_multicell_returns_none():
    # a non-scalar result must not silently vote as if it were one value
    assert parse_first_cell(ET.fromstring(_MULTICELL)) is None


def test_post_raises_on_inband_error(monkeypatch):
    # SSAS reports MDX errors as HTTP 200 <Messages><Error>, not a SOAP Fault
    from mdx_mcp._xmla import XMLAClient, XMLAError
    error_xml = (b'<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>'
                 b'<ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>'
                 b'<root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset"><Messages>'
                 b'<Error Description="Query (1,8) The member was not found."/></Messages>'
                 b'</root></return></ExecuteResponse></Body></Envelope>')

    class _Resp:
        def read(self): return error_xml
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    with pytest.raises(XMLAError) as exc:
        XMLAClient("http://x/olap", "DB").execute("SELECT [Measures].[Nope] ON 0 FROM [C]")
    assert "not found" in str(exc.value)


# ---- allow_fmt_errors: an <Error> INSIDE a cell's <FmtValue> (a format-string failure; the cell's <Value> is fine) ----
# Shaped like a real reply: namespace prefix on the cells, the <Error> a direct child of <FmtValue> after text, in
# child-element form. All values here are synthetic.
_FMT_ERR_REPLY = (
    b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"'
    b' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema">'
    b'<soap:Body><ns1:ExecuteResponse xmlns:ns1="urn:schemas-microsoft-com:xml-analysis"><ns1:return>'
    b'<ns2:root xmlns:ns2="urn:schemas-microsoft-com:xml-analysis:mddataset"><ns2:CellData>'
    b'<ns2:Cell CellOrdinal="0"><ns2:Value xsi:type="xsd:double">12.5</ns2:Value><ns2:FmtValue>12.50</ns2:FmtValue></ns2:Cell>'
    b'<ns2:Cell CellOrdinal="1"><ns2:Value xsi:type="xsd:double">1.23456789E16</ns2:Value>'
    b'<ns2:FmtValue>synthetic text<ns2:Error><ns2:ErrorCode>1</ns2:ErrorCode>'
    b"<ns2:Description>Input number 'n' is out of range for format string 'FORMAT_STRING = fmt'.</ns2:Description>"
    b'</ns2:Error></ns2:FmtValue></ns2:Cell>'
    b'</ns2:CellData></ns2:root></ns1:return></ns1:ExecuteResponse></soap:Body></soap:Envelope>')


def _client_replying(monkeypatch, body):
    from mdx_mcp._xmla import XMLAClient

    class _Resp:
        def read(self): return body
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    return XMLAClient("http://x/olap", "DB")


def test_fmt_error_is_skipped_only_when_allowed_and_default_still_raises(monkeypatch):
    from mdx_mcp._xmla import XMLAError
    c = _client_replying(monkeypatch, _FMT_ERR_REPLY)
    assert c.allow_fmt_errors is False                       # default OFF: every other consumer is unchanged
    with pytest.raises(XMLAError) as exc:
        c._post("<x/>", "Execute")
    assert "out of range for format string" in str(exc.value)
    c.allow_fmt_errors = True
    root = c._post("<x/>", "Execute")                       # the cell reply is returned, both cells present
    assert len(root.findall(".//{*}Cell")) == 2


def test_allowing_fmt_errors_still_raises_every_other_error(monkeypatch):
    from mdx_mcp._xmla import XMLAError
    # a Value-side error, a top-level Messages error and a root Exception are all still fatal when allowed
    for frag in (b'<ns2:Cell CellOrdinal="0"><ns2:Value><ns2:Error><ns2:ErrorCode>7</ns2:ErrorCode>'
                 b'<ns2:Description>value broke</ns2:Description></ns2:Error></ns2:Value></ns2:Cell>',
                 b'<ns2:Messages><ns2:Error Description="query broke"/></ns2:Messages>',
                 b'<ns2:Exception Description="server broke"/>'):
        body = _FMT_ERR_REPLY.replace(b'<ns2:CellData>', b'<ns2:CellData>' + frag, 1)
        c = _client_replying(monkeypatch, body)
        c.allow_fmt_errors = True
        with pytest.raises(XMLAError):
            c._post("<x/>", "Execute")

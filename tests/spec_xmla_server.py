"""An in-process XMLA server driven by a cube SPEC — so one generic test can run against
cubes with completely different names. Not an OLAP engine: it answers Discover rowsets from
the spec and recognises the two probe MDX shapes (member list, latest non-empty) plus plain
"one measure" queries. Real HTTP + SOAP, real parsing on the client side."""
from __future__ import annotations

import re
import threading
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer

_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
_MDD = "urn:schemas-microsoft-com:xml-analysis:mddataset"
_ROW = "urn:schemas-microsoft-com:xml-analysis:rowset"


def _wrap(kind: str, ns: str, inner: str) -> str:
    return (f'<Envelope xmlns="{_ENV}"><Body><{kind}Response xmlns="urn:schemas-microsoft-com:'
            f'xml-analysis"><return><root xmlns="{ns}">{inner}</root></return></{kind}Response>'
            f'</Body></Envelope>')


def _member(uname: str, caption: str) -> str:
    return (f"<Tuple><Member><UName>{escape(uname)}</UName><Caption>{escape(caption)}</Caption>"
            f"</Member></Tuple>")


def _respond(spec: dict, body: str) -> str:
    if "<Discover" in body:
        rt = re.search(r"<RequestType>(.*?)</RequestType>", body, re.S).group(1).strip()
        rows = "".join("<row>" + "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in r.items())
                       + "</row>" for r in spec["rowsets"].get(rt, []))
        return _wrap("Discover", _ROW, rows)

    mdx = re.search(r"<Statement>(.*?)</Statement>", body, re.S).group(1)
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&amp;", "&")):
        mdx = mdx.replace(a, b)

    # Like SSAS: a query that needs longer than the Timeout it was sent is stopped and the
    # server reports it in-band. A query "needs" spec["slow"][marker] seconds when it
    # contains that marker.
    sent = re.search(r"<Timeout>(\d+)</Timeout>", body)
    for marker, needs_s in spec.get("slow", {}).items():
        if marker in mdx and sent and int(sent.group(1)) < needs_s:
            return _wrap("Execute", _MDD, '<Messages><Error ErrorCode="-1055129598" Description='
                                          '"The operation has been cancelled because the time-out '
                                          'period expired."/></Messages>')

    m = re.search(r"TAIL\(NONEMPTY\((\[.*?\])\.MEMBERS, \{(\[.*?\])\}\), 1\)", mdx)
    if m:
        level, measure = m.groups()
        rows = [r for r in spec["data"].get(level, []) if r[2] is not None]
        if not rows:
            return _wrap("Execute", _MDD, "<Axes/><CellData/>")
        uname, caption, value = rows[-1]
        axes = (f'<Axes><Axis name="Axis0"><Tuples>{_member(measure, measure)}</Tuples></Axis>'
                f'<Axis name="Axis1"><Tuples>{_member(uname, caption)}</Tuples></Axis></Axes>')
        return _wrap("Execute", _MDD, axes + f'<CellData><Cell CellOrdinal="0"><Value>{value}'
                                             f'</Value></Cell></CellData>')

    m = re.search(r"HEAD\((?:FILTER\()?(\[.*?\])\.MEMBERS.*?, (\d+)\) ON 1", mdx)
    if m:
        level, top = m.group(1), int(m.group(2))
        rows = spec["data"].get(level, [])
        s = re.search(r'LCASE\("((?:[^"]|"")*)"\)', mdx)
        if s:
            needle = s.group(1).replace('""', '"').lower()
            rows = [r for r in rows if needle in r[1].lower()]
        tuples = "".join(_member(r[0], r[1]) for r in rows[:top])
        return _wrap("Execute", _MDD, f'<Axes><Axis name="Axis0"><Tuples/></Axis><Axis '
                                      f'name="Axis1"><Tuples>{tuples}</Tuples></Axis></Axes>'
                                      f'<CellData/>')

    on_cols = re.search(r"SELECT \{(\[Measures\]\.\[[^\]]+\])\} ON 0", mdx)
    for measure, value in spec["totals"].items():
        if (on_cols and on_cols.group(1) == measure) or (not on_cols and measure in mdx):
            return _wrap("Execute", _MDD, f'<Axes><Axis name="Axis0"><Tuples>{_member(measure, measure)}'
                                          f'</Tuples></Axis></Axes><CellData><Cell CellOrdinal="0">'
                                          f'<Value>{value}</Value></Cell></CellData>')
    return _wrap("Execute", _MDD, "<CellData/>")


class SpecXMLAServer:
    def __init__(self, spec: dict) -> None:
        spec_ref = spec

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
                data = _respond(spec_ref, body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", 'text/xml; charset="utf-8"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = HTTPServer(("127.0.0.1", 0), _H)
        self.endpoint = f"http://127.0.0.1:{self._httpd.server_address[1]}/xmla"
        self._t = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()

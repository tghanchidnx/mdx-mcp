"""P1 quick reads (probe), the scope hook, and multi-query runs."""
import threading
import time

import pytest

import mdx_mcp._xmla as xm
from mdx_mcp.batch import run_many
from mdx_mcp.executor import Cell, ScopeError, UnsafeMdxError, XMLAExecutor
from mdx_mcp.probe import Probe


class _FakeEx:
    """Records MDX; answers member lists and cellsets from canned data."""

    def __init__(self, axes=None, cells=None):
        self.axes, self.cells, self.seen = axes or [], cells or [], []

    def run_axes(self, mdx):
        self.seen.append(mdx)
        return self.axes

    def run_cells(self, mdx):
        self.seen.append(mdx)
        return self.cells


# -- probe: member lists ----------------------------------------------------

def test_members_lists_a_level_bounded_in_the_mdx():
    ex = _FakeEx(axes=[[], [(("[Site].[Region Tree].&[1]", "North"),)]])
    out = Probe(ex, "Plant Ledger").members("[Site].[Region Tree].[Region]", top=25)
    assert out == [{"unique_name": "[Site].[Region Tree].&[1]", "caption": "North"}]
    assert ex.seen == ["SELECT {} ON 0, HEAD([Site].[Region Tree].[Region].MEMBERS, 25) ON 1 "
                       "FROM [Plant Ledger]"]


def test_member_search_is_case_insensitive_and_quotes_are_escaped():
    ex = _FakeEx(axes=[[], []])
    Probe(ex, "Plant Ledger").members("[Site].[Region Tree].[Plant]", search='Big "A"')
    mdx = ex.seen[0]
    assert "FILTER([Site].[Region Tree].[Plant].MEMBERS, " in mdx
    assert "LCASE([Site].[Region Tree].CURRENTMEMBER.MEMBER_CAPTION)" in mdx
    assert 'LCASE("Big ""A""")' in mdx


def test_top_is_clamped_to_a_quick_read():
    ex = _FakeEx(axes=[[], []])
    Probe(ex, "C").members("[D].[H].[L]", top=10_000)
    assert "HEAD([D].[H].[L].MEMBERS, 500)" in ex.seen[0]


def test_level_must_be_a_three_part_unique_name():
    with pytest.raises(ValueError):
        Probe(_FakeEx(), "C").members("Region")


# -- probe: latest non-empty --------------------------------------------------

def test_latest_nonempty_returns_the_last_member_with_data():
    cell = Cell(members=("Cost", "2025-03"), value=12.5,
                unames=("[Measures].[Cost]", "[When].[Month].&[202503]"))
    ex = _FakeEx(cells=[cell])
    got = Probe(ex, "Plant Ledger").latest_nonempty(
        "[When].[Cal].[Month]", "[Measures].[Cost]", where=["[Site].[Region Tree].&[1]"])
    assert got == {"unique_name": "[When].[Month].&[202503]", "caption": "2025-03", "value": 12.5}
    assert ex.seen == ["SELECT {[Measures].[Cost]} ON 0, "
                       "TAIL(NONEMPTY([When].[Cal].[Month].MEMBERS, {[Measures].[Cost]}), 1) ON 1 "
                       "FROM [Plant Ledger] WHERE ([Site].[Region Tree].&[1])"]


def test_latest_nonempty_is_none_when_nothing_has_data():
    assert Probe(_FakeEx(cells=[]), "C").latest_nonempty("[D].[H].[L]", "[Measures].[M]") is None


# -- scope hook ---------------------------------------------------------------

class _NoCall:
    def __init__(self):
        self.called = False

    def __call__(self, *a, **k):
        self.called = True
        raise AssertionError("transport must not be reached")


def test_scope_hook_blocks_before_the_cube_is_touched(monkeypatch):
    spy = _NoCall()
    monkeypatch.setattr(xm.urllib.request, "urlopen", spy)

    def scope(mdx):
        if "[Secret]" in mdx:
            raise ScopeError("[Secret] is outside this user's scope")

    ex = XMLAExecutor("http://h/x", "Cat", scope=scope)
    for call in (ex.run, ex.run_cells, ex.run_axes):
        with pytest.raises(ScopeError):
            call("SELECT [Measures].[M] ON 0 FROM [C] WHERE ([Secret].[A].&[1])")
    assert spy.called is False


# -- run_many ---------------------------------------------------------------

class _SlowEx:
    def __init__(self):
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def run_cells(self, mdx):
        if "BOOM" in mdx:
            raise UnsafeMdxError("nope")
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.03)
        with self.lock:
            self.active -= 1
        return [Cell(members=(mdx[-1],), value=1.0, unames=("[U]",))]


def test_run_many_keeps_order_reports_errors_per_query_and_caps_parallelism():
    ex = _SlowEx()
    mdxs = [f"SELECT q{i}" for i in range(7)] + ["SELECT BOOM"]
    out = run_many(ex, mdxs, max_parallel=3)
    assert [r["mdx"] for r in out] == mdxs
    assert out[0]["cells"] == [{"members": ["0"], "unames": ["[U]"], "value": 1.0, "formatted": None}]
    assert out[-1] == {"mdx": "SELECT BOOM", "error": "UnsafeMdxError: nope"}
    assert ex.peak <= 3


def test_run_many_never_exceeds_four_at_once():
    ex = _SlowEx()
    run_many(ex, [f"SELECT q{i}" for i in range(10)], max_parallel=50)
    assert ex.peak <= 4

"""codex review 195355Z on 2e6b28f: (1) run_many workers must see the caller's ContextVars
(a scope hook reading the request's principal/tenant), each job in its own copy; (2) a
conflicting max_concurrency for an endpoint must not be silently ignored."""
import contextvars

import pytest

from mdx_mcp._xmla import XMLAClient
from mdx_mcp.batch import run_many
from mdx_mcp.executor import Cell

PRINCIPAL = contextvars.ContextVar("principal", default=None)


class _ScopedEx:
    """run_cells reads the caller's principal (as a scope hook would) and then sets it."""

    def run_cells(self, mdx):
        who = PRINCIPAL.get()
        PRINCIPAL.set(f"changed-by-{mdx}")  # must not leak to the caller or other jobs
        return [Cell(members=(str(who),), value=1.0)]


def test_run_many_workers_see_the_callers_context_each_in_its_own_copy():
    token = PRINCIPAL.set("alice")
    try:
        out = run_many(_ScopedEx(), [f"q{i}" for i in range(6)], max_parallel=3)
        assert [r["cells"][0]["members"] for r in out] == [["alice"]] * 6
        assert PRINCIPAL.get() == "alice"  # caller isolated from what workers set
    finally:
        PRINCIPAL.reset(token)


def test_conflicting_concurrency_for_one_endpoint_is_refused():
    XMLAClient("http://gate-conflict/x", "Cat", max_concurrency=4)
    XMLAClient("http://gate-conflict/x", "Cat", max_concurrency=4)  # same policy: fine
    with pytest.raises(ValueError) as exc:
        XMLAClient("http://gate-conflict/x", "Cat", max_concurrency=1)
    assert "4" in str(exc.value) and "1" in str(exc.value)

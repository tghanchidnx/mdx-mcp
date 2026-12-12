"""The mdx-mcp MCP server — wires introspect → produce → execute → verify into four tools.

Configuration (env):
  MDX_MCP_ENDPOINT   XMLA/msmdpump URL of the OLAP server        (required)
  MDX_MCP_CATALOG    catalog / database name                     (required)
  MDX_MCP_CUBE       cube name                                   (required)
  MDX_MCP_USER       basic-auth user                             (optional)
  MDX_MCP_PASSWORD   basic-auth password (or *_PASSWORD_FILE)    (optional)
  MDX_MCP_K          candidates per question (default 3)
  MDX_MCP_EFFECTIVE_USER   run as this user's cube security (EffectiveUserName)  (optional)
  MDX_MCP_COMMAND_TIMEOUT  default server-side timeout per query, seconds (default 60)
  MDX_MCP_MAX_TIMEOUT      most a caller may ask for with timeout_s (default 600)
  MDX_MCP_MAX_CONCURRENCY  overlapping XMLA requests per endpoint (default 4)
  ANTHROPIC_API_KEY  for the default Claude producer (only read when mdx_ask/mdx_explain run)
"""
from __future__ import annotations

import os
import threading
from functools import lru_cache
from typing import Optional

from ._xmla import QueryTimeout
from .batch import cells_to_dicts, run_many
from .executor import NameCheckError, XMLAExecutor, safe_mdx
from .introspect import CubeIntrospector, render_structure
from .knowledge import check_names, render_knowledge, structure_gaps
from .llm import ClaudeClient
from .probe import Probe
from .producer import MdxProducer
from .verify import SelfConsistencyVerifier


def _password() -> Optional[str]:
    # File-based secret takes precedence. If the FILE is configured but missing, FAIL — do
    # NOT silently degrade to MDX_MCP_PASSWORD / no-auth (file-based-secrets convention).
    path = os.environ.get("MDX_MCP_PASSWORD_FILE")
    if path:
        if not os.path.exists(path):
            raise RuntimeError(f"MDX_MCP_PASSWORD_FILE is set but not found: {path}")
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    return os.environ.get("MDX_MCP_PASSWORD")


def _conf() -> dict:
    ep, cat, cube = (os.environ.get("MDX_MCP_ENDPOINT"), os.environ.get("MDX_MCP_CATALOG"),
                     os.environ.get("MDX_MCP_CUBE"))
    missing = [n for n, v in (("MDX_MCP_ENDPOINT", ep), ("MDX_MCP_CATALOG", cat),
                              ("MDX_MCP_CUBE", cube)) if not v]
    if missing:
        raise RuntimeError(f"missing required config: {', '.join(missing)}")
    opts: dict = {}
    if os.environ.get("MDX_MCP_EFFECTIVE_USER"):
        opts["effective_user"] = os.environ["MDX_MCP_EFFECTIVE_USER"]
    if os.environ.get("MDX_MCP_COMMAND_TIMEOUT"):
        opts["command_timeout"] = int(os.environ["MDX_MCP_COMMAND_TIMEOUT"])
    if os.environ.get("MDX_MCP_MAX_TIMEOUT"):
        opts["max_timeout"] = int(os.environ["MDX_MCP_MAX_TIMEOUT"])
    if os.environ.get("MDX_MCP_MAX_CONCURRENCY"):
        opts["max_concurrency"] = int(os.environ["MDX_MCP_MAX_CONCURRENCY"])
    return {"endpoint": ep, "catalog": cat, "cube": cube,
            "username": os.environ.get("MDX_MCP_USER"), "password": _password(),
            "client_options": opts}


def _executor(scope=None, names=None) -> XMLAExecutor:
    c = _conf()
    return XMLAExecutor(c["endpoint"], c["catalog"], username=c["username"],
                        password=c["password"], scope=scope, names=names, **c["client_options"])


def _introspector() -> CubeIntrospector:
    c = _conf()
    return CubeIntrospector(c["endpoint"], c["catalog"], c["cube"],
                            username=c["username"], password=c["password"], **c["client_options"])


@lru_cache(maxsize=1)
def _cube_skills() -> str:
    return _introspector().skills()


_STRUCTURE: dict = {}
_STRUCTURE_LOCK = threading.Lock()


def _cube_structure() -> dict:
    """The cube's structure, read once and kept — but ONLY when complete. A read that came back
    short (a transient failure, a wrong cube name) is returned as is and NOT kept, so the next
    call reads again instead of refusing every query until restart. One reader at a time, so a
    batch does not start a burst of Discovers on the 4-slot gate."""
    with _STRUCTURE_LOCK:
        if "s" in _STRUCTURE:
            return _STRUCTURE["s"]
        s = _introspector().structure()
        if not structure_gaps(s):
            _STRUCTURE["s"] = s
        return s


def _name_guard(mdx: str) -> None:
    """The enforced name check: every statement the default executor sends passes it."""
    s = _cube_structure()          # looked up at call time (tests replace it)
    gaps = structure_gaps(s)
    if gaps:
        raise NameCheckError("names not checked: the cube structure could not be read in full ("
                             + "; ".join(gaps) + "). Nothing was sent to the cube.")
    problems = check_names(mdx, s)
    if problems:
        raise NameCheckError("not sent to the cube: " + "; ".join(problems)
                             + ". Use mdx_structure or mdx_members to find the real names.")


def _cube_name() -> str:
    name = os.environ.get("MDX_MCP_CUBE")
    if not name:
        raise RuntimeError("missing required config: MDX_MCP_CUBE")
    return name


def _accepts_knowledge(producer) -> bool:
    import inspect
    try:
        params = inspect.signature(producer.candidates).parameters
    except (TypeError, ValueError):
        return True
    return "knowledge" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def build_server(*, llm=None, producer=None, verifier=None, executor_factory=None, scope=None,
                 knowledge=None, name_guard: bool = True):
    """Construct the FastMCP server with the four read-only tools.

    The three open-core seams are injectable so a private trust layer plugs in WITHOUT
    forking: pass ``verifier=`` (e.g. a calibrated gate), ``llm=`` (any provider),
    ``producer=``, or ``executor_factory=`` (e.g. a Windows ADOMD backend). Each defaults to
    the OSS implementation. ``executor_factory() -> MdxExecutor`` is a callable so a fresh,
    correctly-configured executor is built per request. ``scope(mdx)`` is handed to the
    default executor and runs on every statement (a custom ``executor_factory`` owns its own).
    The LLM is built only when ``mdx_ask`` / ``mdx_explain`` first runs, so the read tools
    work with no LLM configured at all. ``knowledge`` is a ``KnowledgeSource``: its items go
    into every ``mdx_ask`` prompt and are returned by ``mdx_context``. ``name_guard`` (default
    True) makes the measure/hierarchy name check run on EVERY statement of the default executor
    (after ``scope``): an invented name, or a structure that cannot be read in full, is refused
    before the cube is contacted. It is a code switch for embedders, not an environment setting;
    a custom ``executor_factory`` owns its own guards.
    """
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("mdx-mcp")
    verifier = verifier or SelfConsistencyVerifier()
    make_executor = executor_factory or (lambda: _executor(scope, _name_guard if name_guard else None))
    lazy: dict = {"llm": llm, "producer": producer}
    if producer is not None and knowledge is not None and not _accepts_knowledge(producer):
        raise ValueError("knowledge is configured but the injected producer's candidates() takes no "
                         "'knowledge' argument; it would be silently dropped. Add the argument.")

    def _llm():
        if lazy["llm"] is None:
            lazy["llm"] = ClaudeClient()
        return lazy["llm"]

    def _producer():
        if lazy["producer"] is None:
            lazy["producer"] = MdxProducer(_llm())
        return lazy["producer"]

    @mcp.tool()
    def mdx_introspect() -> str:
        """Return the cube's 'skills' block: measures, dimensions, hierarchies for grounding."""
        return _cube_skills()

    @mcp.tool()
    def mdx_ask(question: str, k: Optional[int] = None) -> dict:
        """Answer a natural-language question with a verified MDX result.

        Introspects the cube, generates k candidate MDX queries, executes them read-only,
        and returns the self-consistency verdict: {status: answer|abstain|clarify, value, mdx,
        agreement, errors, ...}. Never guesses a number when candidates disagree or fail.
        """
        if k is None:
            k = int(os.environ.get("MDX_MCP_K", "3"))
        kb = render_knowledge(knowledge.context(question)) if knowledge is not None else ""
        extra = {"knowledge": kb} if kb else {}   # an old-signature producer is called as before
        candidates = _producer().candidates(question, _cube_skills(), k=k, **extra)
        answer = verifier.verify(candidates, make_executor())
        return answer.to_dict()

    def _timed(call, *, timeout_s):
        """Run ``call``; pass timeout_s only when given; a timeout becomes a clear reply."""
        try:
            return call(timeout_s=timeout_s) if timeout_s else call()
        except QueryTimeout as exc:
            return exc.to_reply()

    @mcp.tool()
    def mdx_run(mdx: str, timeout_s: Optional[int] = None) -> dict:
        """Execute a provided MDX query (read-only; SELECT/WITH only) and return the cell value.
        ``timeout_s`` (default 60) is enforced by the server; on timeout the reply has
        status "timeout" and a suggested_timeout_s to retry with; a connection timeout is
        "timeout_unconfirmed" (the query may still run) and suggests no retry."""
        guarded = safe_mdx(mdx)  # raises UnsafeMdxError on a write/batch — surfaced to the client
        ex = make_executor()
        out = _timed(lambda **kw: ex.run(guarded, **kw), timeout_s=timeout_s)
        return out if isinstance(out, dict) else {"mdx": guarded, "value": out}

    @mcp.tool()
    def mdx_explain(mdx: str) -> str:
        """Explain a given MDX query in plain language (what it measures, slices, and returns)."""
        prompt = ("Explain this MDX query in 3-4 plain sentences — the measure, the slice/context, "
                  "and what single value it returns:\n\n" + mdx)
        return _llm().complete(prompt)

    @mcp.tool()
    def mdx_context(question: str) -> dict:
        """The business knowledge the deployment holds for this question (glossary, rules,
        statements, structure notes), each with its source. Unresolved items say so."""
        items = knowledge.context(question) if knowledge is not None else []
        return {"items": [i.to_dict() for i in items], "text": render_knowledge(items)}

    @mcp.tool()
    def mdx_check(mdx: str) -> dict:
        """Check an MDX query's measure and hierarchy names against the cube's real structure
        BEFORE running it. Returns {ok, problems}."""
        s = _cube_structure()
        gaps = structure_gaps(s)
        if gaps:
            return {"ok": False, "status": "incomplete", "problems": [],
                    "unavailable": gaps,
                    "message": "Names were NOT checked: the cube structure could not be read in full."}
        problems = check_names(mdx, s)
        return {"ok": not problems, "status": "checked", "problems": problems}

    @mcp.tool()
    def mdx_structure() -> dict:
        """The cube's full structure: every measure (with group), hierarchy (shape, levels,
        member counts) and which dimensions each measure group can be sliced by. Also
        returns the same as a text block under ``text``. Nothing is cut."""
        s = _cube_structure()
        return {**s, "text": render_structure(s)}

    @mcp.tool()
    def mdx_members(level: str, search: Optional[str] = None, top: int = 50) -> dict:
        """Quick read: members of a level ([Dim].[Hier].[Level]), optionally only those whose
        caption contains ``search``. Bounded (top, max 500). Use it to find exact unique names."""
        try:
            return {"members": Probe(make_executor(), _cube_name()).members(level, search=search, top=top)}
        except QueryTimeout as exc:
            return exc.to_reply()

    @mcp.tool()
    def mdx_latest(level: str, measure: str, where: Optional[list[str]] = None) -> Optional[dict]:
        """Quick read: the last member of ``level`` (hierarchy order) with data for ``measure``
        under the ``where`` member unique names, with its value. None when nothing has data."""
        try:
            return Probe(make_executor(), _cube_name()).latest_nonempty(level, measure, where=where or [])
        except QueryTimeout as exc:
            return exc.to_reply()

    @mcp.tool()
    def mdx_run_cells(mdx: str, timeout_s: Optional[int] = None) -> dict:
        """Execute read-only MDX and return EVERY cell (captions, unique names, value,
        formatted value). Not cut. ``timeout_s`` (default 60) is enforced by the server; on
        timeout the reply has status "timeout" and a suggested_timeout_s to retry with; a connection timeout is
        "timeout_unconfirmed" (the query may still run) and suggests no retry."""
        ex = make_executor()
        out = _timed(lambda **kw: ex.run_cells(mdx, **kw), timeout_s=timeout_s)
        return out if isinstance(out, dict) else {"mdx": mdx, "cells": cells_to_dicts(out)}

    @mcp.tool()
    def mdx_run_many(mdxs: list[str], timeout_s: Optional[int] = None) -> dict:
        """Execute several read-only MDX queries (at most 4 at once); results in input order,
        each with its full cells, its own error, or status "timeout" with a suggested
        timeout_s. ``timeout_s`` applies to each query."""
        return {"results": run_many(make_executor(), mdxs, timeout_s=timeout_s)}

    return mcp


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()

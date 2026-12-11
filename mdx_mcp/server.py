"""The mdx-mcp MCP server — wires introspect → produce → execute → verify into four tools.

Configuration (env):
  MDX_MCP_ENDPOINT   XMLA/msmdpump URL of the OLAP server        (required)
  MDX_MCP_CATALOG    catalog / database name                     (required)
  MDX_MCP_CUBE       cube name                                   (required)
  MDX_MCP_USER       basic-auth user                             (optional)
  MDX_MCP_PASSWORD   basic-auth password (or *_PASSWORD_FILE)    (optional)
  MDX_MCP_K          candidates per question (default 3)
  MDX_MCP_EFFECTIVE_USER   run as this user's cube security (EffectiveUserName)  (optional)
  MDX_MCP_COMMAND_TIMEOUT  server-side command timeout, seconds                   (optional)
  MDX_MCP_MAX_CONCURRENCY  overlapping XMLA requests per endpoint (default 4)
  ANTHROPIC_API_KEY  for the default Claude producer (only read when mdx_ask/mdx_explain run)
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional

from .batch import run_many
from .executor import XMLAExecutor, safe_mdx
from .introspect import CubeIntrospector, render_structure
from .knowledge import check_names, render_knowledge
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
    if os.environ.get("MDX_MCP_MAX_CONCURRENCY"):
        opts["max_concurrency"] = int(os.environ["MDX_MCP_MAX_CONCURRENCY"])
    return {"endpoint": ep, "catalog": cat, "cube": cube,
            "username": os.environ.get("MDX_MCP_USER"), "password": _password(),
            "client_options": opts}


def _executor(scope=None) -> XMLAExecutor:
    c = _conf()
    return XMLAExecutor(c["endpoint"], c["catalog"], username=c["username"],
                        password=c["password"], scope=scope, **c["client_options"])


def _introspector() -> CubeIntrospector:
    c = _conf()
    return CubeIntrospector(c["endpoint"], c["catalog"], c["cube"],
                            username=c["username"], password=c["password"], **c["client_options"])


@lru_cache(maxsize=1)
def _cube_skills() -> str:
    return _introspector().skills()


@lru_cache(maxsize=1)
def _cube_structure() -> dict:
    return _introspector().structure()


def _cube_name() -> str:
    name = os.environ.get("MDX_MCP_CUBE")
    if not name:
        raise RuntimeError("missing required config: MDX_MCP_CUBE")
    return name


def build_server(*, llm=None, producer=None, verifier=None, executor_factory=None, scope=None,
                 knowledge=None):
    """Construct the FastMCP server with the four read-only tools.

    The three open-core seams are injectable so a private trust layer plugs in WITHOUT
    forking: pass ``verifier=`` (e.g. a calibrated gate), ``llm=`` (any provider),
    ``producer=``, or ``executor_factory=`` (e.g. a Windows ADOMD backend). Each defaults to
    the OSS implementation. ``executor_factory() -> MdxExecutor`` is a callable so a fresh,
    correctly-configured executor is built per request. ``scope(mdx)`` is handed to the
    default executor and runs on every statement (a custom ``executor_factory`` owns its own).
    The LLM is built only when ``mdx_ask`` / ``mdx_explain`` first runs, so the read tools
    work with no LLM configured at all. ``knowledge`` is a ``KnowledgeSource``: its items go
    into every ``mdx_ask`` prompt and are returned by ``mdx_context``.
    """
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("mdx-mcp")
    verifier = verifier or SelfConsistencyVerifier()
    make_executor = executor_factory or (lambda: _executor(scope))
    lazy: dict = {"llm": llm, "producer": producer}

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
        candidates = _producer().candidates(question, _cube_skills(), k=k, knowledge=kb)
        answer = verifier.verify(candidates, make_executor())
        return answer.to_dict()

    @mcp.tool()
    def mdx_run(mdx: str) -> dict:
        """Execute a provided MDX query (read-only; SELECT/WITH only) and return the cell value."""
        guarded = safe_mdx(mdx)  # raises UnsafeMdxError on a write/batch — surfaced to the client
        value = make_executor().run(guarded)
        return {"mdx": guarded, "value": value}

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
        problems = check_names(mdx, _cube_structure())
        return {"ok": not problems, "problems": problems}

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
        return {"members": Probe(make_executor(), _cube_name()).members(level, search=search, top=top)}

    @mcp.tool()
    def mdx_latest(level: str, measure: str, where: Optional[list[str]] = None) -> Optional[dict]:
        """Quick read: the last member of ``level`` (hierarchy order) with data for ``measure``
        under the ``where`` member unique names, with its value. None when nothing has data."""
        return Probe(make_executor(), _cube_name()).latest_nonempty(level, measure, where=where or [])

    @mcp.tool()
    def mdx_run_cells(mdx: str) -> dict:
        """Execute read-only MDX and return EVERY cell (captions, unique names, value). Not cut."""
        cells = make_executor().run_cells(mdx)
        return {"mdx": mdx, "cells": [{"members": list(c.members), "unames": list(c.unames),
                                       "value": c.value} for c in cells]}

    @mcp.tool()
    def mdx_run_many(mdxs: list[str]) -> dict:
        """Execute several read-only MDX queries (at most 4 at once); results in input order,
        each with its full cells or its own error."""
        return {"results": run_many(make_executor(), mdxs)}

    return mcp


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()

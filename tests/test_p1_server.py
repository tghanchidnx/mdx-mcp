"""P1 server: new read tools, LLM built only when an LLM tool is used, identity/timeout/
concurrency from env, and the scope hook reaching the default executor."""
import asyncio
import json

import pytest

import mdx_mcp._xmla as xm
import mdx_mcp.server as srvmod
from mdx_mcp.executor import Cell, ScopeError
from mdx_mcp.server import _conf, build_server


def _call(srv, tool, args):
    res = asyncio.run(srv.call_tool(tool, args))
    blocks = res[0] if isinstance(res, tuple) else res
    return json.loads(blocks[0].text)


class _Ex:
    def run_axes(self, mdx):
        return [[], [(("[D].[H].&[1]", "One"),)]]

    def run_cells(self, mdx):
        return [Cell(members=("M", "One"), value=3.0, unames=("[Measures].[M]", "[D].[H].&[1]"))]

    def run(self, mdx):
        return 3.0


def test_llm_is_not_built_until_an_llm_tool_runs(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("ClaudeClient must not be constructed")

    monkeypatch.setattr(srvmod, "ClaudeClient", boom)
    srv = build_server(executor_factory=lambda: _Ex())  # must not raise
    names = {t.name for t in asyncio.run(srv.list_tools())}
    assert {"mdx_structure", "mdx_members", "mdx_latest", "mdx_run_cells",
            "mdx_run_many"} <= names
    assert _call(srv, "mdx_run", {"mdx": "SELECT [Measures].[M] ON 0 FROM [C]"})["value"] == 3.0


def test_members_and_latest_tools_use_the_executor(monkeypatch):
    monkeypatch.setenv("MDX_MCP_CUBE", "C")
    srv = build_server(executor_factory=lambda: _Ex(), llm=object())
    got = _call(srv, "mdx_members", {"level": "[D].[H].[L]", "search": "on"})
    assert got == {"members": [{"unique_name": "[D].[H].&[1]", "caption": "One"}]}
    got = _call(srv, "mdx_latest", {"level": "[D].[H].[L]", "measure": "[Measures].[M]"})
    assert got == {"unique_name": "[D].[H].&[1]", "caption": "One", "value": 3.0}


def test_run_many_tool_returns_every_query(monkeypatch):
    srv = build_server(executor_factory=lambda: _Ex(), llm=object())
    got = _call(srv, "mdx_run_many", {"mdxs": ["SELECT 1 ON 0 FROM [C]", "SELECT 2 ON 0 FROM [C]"]})
    got = got["results"]
    assert [r["mdx"] for r in got] == ["SELECT 1 ON 0 FROM [C]", "SELECT 2 ON 0 FROM [C]"]
    assert got[0]["cells"][0]["unames"] == ["[Measures].[M]", "[D].[H].&[1]"]


def test_identity_timeout_and_concurrency_come_from_env(monkeypatch):
    for k, v in {"MDX_MCP_ENDPOINT": "http://h/x", "MDX_MCP_CATALOG": "Cat",
                 "MDX_MCP_CUBE": "C", "MDX_MCP_EFFECTIVE_USER": "DOM\\bob",
                 "MDX_MCP_COMMAND_TIMEOUT": "90", "MDX_MCP_MAX_CONCURRENCY": "2"}.items():
        monkeypatch.setenv(k, v)
    c = _conf()
    assert c["client_options"] == {"effective_user": "DOM\\bob", "command_timeout": 90,
                                   "max_concurrency": 2}


def test_scope_reaches_the_default_executor(monkeypatch):
    for k, v in {"MDX_MCP_ENDPOINT": "http://scope-test/x", "MDX_MCP_CATALOG": "Cat",
                 "MDX_MCP_CUBE": "C"}.items():
        monkeypatch.setenv(k, v)
    touched = []
    monkeypatch.setattr(xm.urllib.request, "urlopen", lambda *a, **k: touched.append(1))

    def scope(mdx):
        raise ScopeError("blocked")

    srv = build_server(scope=scope, llm=object())
    with pytest.raises(Exception) as exc:
        asyncio.run(srv.call_tool("mdx_run_cells", {"mdx": "SELECT [Measures].[M] ON 0 FROM [C]"}))
    assert "blocked" in str(exc.value)
    assert touched == []

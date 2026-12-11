# mdx-mcp

[![CI](https://github.com/tghanchidnx/mdx-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/tghanchidnx/mdx-mcp/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

**An open-source, verified natural-language → MDX MCP server for OLAP cubes.**

Ask an OLAP/SSAS multidimensional cube questions in plain English and get back a **verified**
answer — the number, the MDX that produced it, and an honest *abstain/clarify* when the query
is ambiguous. Cross-platform (XMLA), provider-agnostic (Claude by default), and MCP-native.

```
question ──▶ introspect the cube ──▶ generate k candidate MDX ──▶ execute (read-only)
         ──▶ self-consistency verify ──▶ { status, value, mdx, agreement }
```

## Why it's different
- **Verified, not vibes.** It runs *k* diverse candidate queries and only answers when they
  agree; on divergence it **abstains or asks to clarify** instead of guessing a number.
- **Works on any cube.** Cube-schema **introspection** auto-grounds generation — no per-cube
  hand-authoring.
- **Read-only by construction.** Only `SELECT`/`WITH` MDX ever executes.
- **Open-core.** Three clean seams (`LLMClient`, `MdxExecutor`, `Verifier`) let you plug in a
  private trust layer without forking. See [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Install
```bash
pip install mdx-mcp[claude]     # engine + Claude reference provider
```
The XMLA executor and cube introspection use only the Python standard library.

## Configure (env)
```bash
export MDX_MCP_ENDPOINT="http://your-ssas-host/olap/msmdpump.dll"   # XMLA endpoint
export MDX_MCP_CATALOG="YourDatabase"
export MDX_MCP_CUBE="Your Cube"
export MDX_MCP_USER="user"           # optional (basic auth)
export MDX_MCP_PASSWORD_FILE="/run/secrets/olap_pw"   # or MDX_MCP_PASSWORD
export MDX_MCP_EFFECTIVE_USER="DOMAIN\\user"  # optional: run as this user's cube security
export MDX_MCP_COMMAND_TIMEOUT=60     # optional: default server-side timeout per query (seconds)
export MDX_MCP_MAX_TIMEOUT=600        # optional: the most a caller may ask for with timeout_s
export MDX_MCP_MAX_CONCURRENCY=4      # optional: overlapping requests per endpoint (default 4)
export ANTHROPIC_API_KEY="sk-..."    # only for mdx_ask / mdx_explain (read tools need no LLM)
```

## Run
```bash
mdx-mcp        # starts the MCP server (stdio)
```

## Tools
| Tool | Purpose |
|------|---------|
| `mdx_introspect` | the cube's grounding block (measures / dimensions / hierarchies) |
| `mdx_ask` | NL question → `{ status: answer\|abstain\|clarify, value, mdx, agreement }` |
| `mdx_run` | execute a provided MDX query (read-only) |
| `mdx_explain` | explain an MDX query in plain language |
| `mdx_structure` | full cube structure: measures (with group), hierarchies (shape, levels, member counts), measure-group ↔ dimension links — nothing cut |
| `mdx_members` | quick read: members of a level, optional caption search (bounded, max 500) → exact unique names |
| `mdx_latest` | quick read: last member of a level with data for a measure, under given slicers |
| `mdx_run_cells` | execute read-only MDX, return every cell (captions + unique names + value) |
| `mdx_run_many` | execute several read-only queries, at most 4 at once, each with its own result or error |

**Quick reads vs answer reads.** `mdx_members` / `mdx_latest` are lookups and are bounded
inside the MDX. `mdx_run_cells` / `mdx_run_many` are answer reads and are never cut.

**Timeouts the caller can extend.** `mdx_run`, `mdx_run_cells` and `mdx_run_many` take
`timeout_s` (default 60). It is sent to the server as the XMLA `Timeout`, so the *server*
stops a slow query (the socket waits a little longer so the server's own answer comes back).
On a timeout the tool replies `{"status": "timeout", "timeout_s": 60, "suggested_timeout_s":
240, "message": ...}` — the calling AI can retry with the suggested value (4×, never above
`MDX_MCP_MAX_TIMEOUT`) or narrow the query. At the maximum, no longer value is offered.

**Values.** Each cell returns `value` (number or null) and `formatted` (the cube's formatted
value, e.g. `$1,234.50`, or the text of a non-numeric cell).

**Business knowledge.** `build_server(knowledge=src)` takes any `KnowledgeSource`
(`context(question) -> list[KnowledgeItem]`, kinds: glossary / rule / statement / structure).
mdx-mcp keeps no store — plug in whatever already holds your knowledge. Items go into every
`mdx_ask` prompt with their source cited; an item with no text is shown as *unresolved — ask
the user*, never guessed. `mdx_context` returns them; `mdx_check` checks a query's measure and
hierarchy names against the real cube before it runs; `evidence_for` records the MDX, a result
hash, who and when for any fact a probe proved.

**See it work:** `python examples/agent_flow_demo.py` — one question, offline, on a made-up cube:
knowledge → structure → quick reads → draft MDX → name check → fix → two queries at once → evidence.

**Scope hook.** `build_server(scope=fn)` (or `XMLAExecutor(scope=fn)`) runs `fn(mdx)` on every
statement after the read-only guard and before the cube is contacted; raise `ScopeError` to
refuse. Use it for per-user data limits.

Ships a **Cube-Analyst persona** ([`persona/`](persona/)) and **Claude skills**
([`skills/`](skills/)) that drive the flow.

## Bring your own provider / backend
Implement `LLMClient` (any model), `MdxExecutor` (e.g. a Windows ADOMD backend), or `Verifier`
(e.g. a calibrated trust gate) and inject it — the engine is unchanged.

## License
Apache-2.0. No vendor lock-in, no client data.

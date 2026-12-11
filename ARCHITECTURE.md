# Architecture

`mdx-mcp` is a small pipeline of single-purpose units connected by three **seams** (typed
Protocols). The seams are the open-core contract: swap any implementation without touching
the engine — that's how a private, proprietary trust layer plugs in.

```
                 ┌─────────────┐
 question ─────▶ │ MdxProducer │──┐   candidates (list[str])
                 └─────────────┘  │
        cube_skills ▲             ▼
   ┌──────────────────┐   ┌───────────────────┐   ┌──────────────┐
   │ CubeIntrospector │   │     Verifier      │──▶│    Answer    │
   └──────────────────┘   │ (SelfConsistency) │   └──────────────┘
        │ XMLA Discover        │ runs each via
        ▼                      ▼
   ┌──────────────────────────────────┐
   │           MdxExecutor            │  (XMLAExecutor, read-only safe_mdx)
   └──────────────────────────────────┘
```

## Units
| Unit | Does | Depends on |
|------|------|-----------|
| `CubeIntrospector` | cube metadata → `cube_skills` grounding block | XMLA `Discover` |
| `MdxProducer` | NL + `cube_skills` → *k* candidate MDX | `LLMClient` |
| `MdxExecutor` | run read-only MDX → cell value | XMLA `Execute` |
| `Verifier` | candidates → verified `Answer` | `MdxExecutor` |
| `server` | wires the MCP tools (ask/run/explain + structure, quick reads, batch) | all of the above |
| `CubeIntrospector.structure()` | full cube shape as data (levels, measure-group links) | XMLA `Discover` |
| `Probe` | bounded quick reads: member lists, caption search, latest non-empty | `MdxExecutor` (`run_axes`, `run_cells`) |
| `run_many` | several queries, ≤ 4 in flight, per-query errors, full results | `MdxExecutor.run_cells` |

## The three seams
- **`LLMClient`** — `complete(prompt) -> str`. Default `ClaudeClient`; bring any provider.
- **`MdxExecutor`** — `run(mdx) -> float | None`. Default `XMLAExecutor` (cross-platform);
  a Windows ADOMD backend is a drop-in.
- **`Verifier`** — `verify(candidates, executor) -> Answer`. Default `SelfConsistencyVerifier`
  (majority-agreement → answer, else abstain/clarify). A **calibrated trust gate**, cross-engine
  parity, or receipts belong *behind this seam*, in your private code — not in this repo.

## What this project deliberately does NOT do
No confidence **calibration**, no cross-engine (SQL↔MDX) parity, no audit receipts. Those are
higher-trust concerns intended to live behind the `Verifier` seam in a private layer. The OSS
goes exactly as deep as *"does the MDX run, and do the candidates agree?"*

## Scope hook
`XMLAExecutor(scope=fn)` calls `fn(mdx)` on every statement, after `safe_mdx` and before the
cube is contacted. A deployment's data-access limits live there, so no tool or caller can
skip them.

## Read-only guarantee
`safe_mdx()` rejects anything that is not a `SELECT`/`WITH` query (and any write/DDL/admin
keyword) before execution. Every executor path calls it.

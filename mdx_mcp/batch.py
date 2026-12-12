"""Run several read-only MDX queries at once and keep every result whole.

Order is preserved, one failing query does not sink the others (its error is reported in
its own slot), and no more than ``HARD_CAP`` queries are in flight — SSAS refuses (503)
when too many overlap. Results are full cellsets: nothing is truncated here.
"""
from __future__ import annotations

import contextvars
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from ._xmla import QueryTimeout

HARD_CAP = 4


def cells_to_dicts(cells) -> list[dict]:
    return [{"members": list(c.members), "unames": list(c.unames), "value": c.value,
             "formatted": getattr(c, "formatted", None)} for c in cells]


def _one(executor, mdx: str, timeout_s: Optional[int]) -> dict:
    try:
        # pass timeout_s only when given, so executors without that parameter keep working
        cells = executor.run_cells(mdx, timeout_s=timeout_s) if timeout_s else executor.run_cells(mdx)
    except QueryTimeout as exc:
        return {"mdx": mdx, **exc.to_reply()}
    except Exception as exc:  # reported per query, never raised for the batch
        return {"mdx": mdx, "error": f"{type(exc).__name__}: {exc}"}
    return {"mdx": mdx, "cells": cells_to_dicts(cells)}


def run_many(executor, mdxs: list[str], max_parallel: int = HARD_CAP,
             timeout_s: Optional[int] = None) -> list[dict]:
    """Run ``mdxs`` through ``executor.run_cells`` with at most ``max_parallel`` (≤ 4) at once.
    ``timeout_s`` applies to each query; a query that times out reports ``status: timeout``
    with a suggested longer value, and the others still return."""
    workers = max(1, min(int(max_parallel), HARD_CAP, len(mdxs) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # Each job runs in its OWN copy of the caller's context, taken here in the caller's
        # thread: a scope hook reading the request's principal/tenant (ContextVars) sees the
        # caller's values, and nothing a job sets leaks to the caller or another job.
        futures = [pool.submit(contextvars.copy_context().run, _one, executor, m, timeout_s)
                   for m in mdxs]
        return [f.result() for f in futures]

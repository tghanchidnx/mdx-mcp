"""Run several read-only MDX queries at once and keep every result whole.

Order is preserved, one failing query does not sink the others (its error is reported in
its own slot), and no more than ``HARD_CAP`` queries are in flight — SSAS refuses (503)
when too many overlap. Results are full cellsets: nothing is truncated here.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

HARD_CAP = 4


def _one(executor, mdx: str) -> dict:
    try:
        cells = executor.run_cells(mdx)
    except Exception as exc:  # reported per query, never raised for the batch
        return {"mdx": mdx, "error": f"{type(exc).__name__}: {exc}"}
    return {"mdx": mdx, "cells": [{"members": list(c.members), "unames": list(c.unames),
                                   "value": c.value} for c in cells]}


def run_many(executor, mdxs: list[str], max_parallel: int = HARD_CAP) -> list[dict]:
    """Run ``mdxs`` through ``executor.run_cells`` with at most ``max_parallel`` (≤ 4) at once."""
    workers = max(1, min(int(max_parallel), HARD_CAP, len(mdxs) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda m: _one(executor, m), mdxs))

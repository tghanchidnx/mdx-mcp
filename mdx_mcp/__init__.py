"""mdx-mcp — an open-source, verified NL→MDX MCP server for OLAP cubes.

Open-core: this package is the standalone engine (introspect → produce → execute → verify)
exposed over MCP. The three seams — :class:`LLMClient`, :class:`MdxExecutor`, :class:`Verifier`
— let a private trust layer plug in without forking. Apache-2.0.
"""
from ._xmla import QueryTimeout, XMLAError
from .batch import run_many
from .executor import Cell, MdxExecutor, ScopeError, UnsafeMdxError, XMLAExecutor, safe_mdx
from .introspect import CubeIntrospector, build_structure, render_skills, render_structure
from .knowledge import (KnowledgeItem, KnowledgeSource, StaticKnowledge, check_names,
                        evidence_for, render_knowledge)
from .llm import ClaudeClient, LLMClient
from .probe import Probe
from .producer import MdxProducer, extract_mdx
from .verify import Answer, SelfConsistencyVerifier, Verifier

__version__ = "0.2.0"

__all__ = [
    "MdxExecutor", "XMLAExecutor", "Cell", "safe_mdx", "UnsafeMdxError", "ScopeError",
    "CubeIntrospector", "render_skills", "build_structure", "render_structure",
    "Probe", "run_many", "QueryTimeout", "XMLAError",
    "KnowledgeItem", "KnowledgeSource", "StaticKnowledge", "render_knowledge", "check_names",
    "evidence_for",
    "LLMClient", "ClaudeClient",
    "MdxProducer", "extract_mdx",
    "Verifier", "SelfConsistencyVerifier", "Answer",
    "__version__",
]

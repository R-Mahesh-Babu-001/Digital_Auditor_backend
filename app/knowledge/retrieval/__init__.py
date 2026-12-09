"""Shared retriever routing requests across scoped collections with access enforcement."""
from app.knowledge.retrieval.context_builder import build_shared_context_block
from app.knowledge.retrieval.query_processor import normalize_retrieval_query, validate_retrieval_access

__all__ = [
    "build_shared_context_block",
    "normalize_retrieval_query",
    "validate_retrieval_access",
]

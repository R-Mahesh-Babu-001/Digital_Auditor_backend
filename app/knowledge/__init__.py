"""Project-wide Shared RAG Infrastructure package."""
from app.knowledge.schemas.knowledge_models import (
    KnowledgeDocument,
    KnowledgeScope,
    RetrievalRequest,
    RetrievalResult,
    RetrievedChunkItem,
)
from app.knowledge.services.rag_service import SharedRAGService, shared_rag_service

__all__ = [
    "KnowledgeDocument",
    "KnowledgeScope",
    "RetrievalRequest",
    "RetrievalResult",
    "RetrievedChunkItem",
    "SharedRAGService",
    "shared_rag_service",
]

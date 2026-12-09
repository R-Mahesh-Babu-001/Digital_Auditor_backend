"""Knowledge / RAG module for guideline ingestion, storage, and retrieval."""
from app.modules.knowledge.router import router as knowledge_router
from app.modules.knowledge.services.knowledge_service import knowledge_service

__all__ = ["knowledge_router", "knowledge_service"]

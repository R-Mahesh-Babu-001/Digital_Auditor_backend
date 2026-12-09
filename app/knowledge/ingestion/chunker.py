"""Shared chunker adapter reusing RecursiveCharacterTextSplitter with provenance preservation."""
from app.modules.knowledge.ingestion.chunker import TextChunk, chunk_segments

__all__ = ["TextChunk", "chunk_segments"]

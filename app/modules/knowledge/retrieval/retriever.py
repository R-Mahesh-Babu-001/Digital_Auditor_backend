"""Document-scoped and workspace-scoped RAG retrieval service."""
from typing import Optional

from app.modules.knowledge.config import normalize_workspace_id
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.schemas import (
    DocumentStatus,
    RetrieveResponse,
    RetrievedChunk,
)
from app.modules.knowledge.storage.catalogue import CatalogueRecord, DocumentCatalogue
from app.modules.knowledge.storage.chroma_store import ChromaVectorStore


class DocumentNotFoundError(LookupError):
    """Raised when the requested guideline document does not exist in the catalogue."""


class WorkspaceIsolationError(PermissionError):
    """Raised when the requested document does not belong to the requested workspace."""


class DocumentNotIndexedError(RuntimeError):
    """Raised when the requested document is not in INDEXED state."""


class KnowledgeRetriever:
    """Retrieves relevant chunks exclusively from a single validated, indexed guideline."""

    def __init__(
        self,
        *,
        catalogue: DocumentCatalogue,
        vector_store: ChromaVectorStore,
        embedder: GeminiEmbedder,
        default_top_k: int = 5,
    ):
        self.catalogue = catalogue
        self.vector_store = vector_store
        self.embedder = embedder
        self.default_top_k = default_top_k

    def validate_guideline(
        self,
        *,
        document_id: str,
        workspace_id: Optional[str] = None,
    ) -> CatalogueRecord:
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")

        if workspace_id is not None:
            req_ws = normalize_workspace_id(workspace_id)
            if record.workspace_key != req_ws:
                raise WorkspaceIsolationError(
                    f"Guideline document '{document_id}' does not belong to the active workspace."
                )

        if record.status != DocumentStatus.INDEXED:
            raise DocumentNotIndexedError(
                f"Guideline '{record.original_filename}' is not indexed (current status: {record.status.value})."
            )
        return record

    def retrieve(
        self,
        *,
        question: str,
        document_id: str,
        workspace_id: Optional[str] = None,
        top_k: Optional[int] = None,
    ) -> RetrieveResponse:
        record = self.validate_guideline(document_id=document_id, workspace_id=workspace_id)
        k = top_k if top_k is not None else self.default_top_k

        query_vec = self.embedder.embed_query(question)
        hits = self.vector_store.query_document(
            query_embedding=query_vec,
            workspace_id=record.workspace_key,
            document_id=record.document_id,
            top_k=k,
        )

        chunks = [
            RetrievedChunk(
                chunk_id=h.chunk_id,
                document_id=h.document_id,
                original_filename=h.original_filename or record.original_filename,
                text=h.text,
                page_number=h.page_number,
                section_title=h.section_title,
                section_path=h.section_path,
                source_location=h.source_location,
                chunk_index=h.chunk_index,
                distance=h.distance,
            )
            for h in hits
        ]

        return RetrieveResponse(
            document_id=record.document_id,
            original_filename=record.original_filename,
            workspace_id=None if record.workspace_key == "__default__" else record.workspace_key,
            chunks=chunks,
            total_chunks=len(chunks),
        )

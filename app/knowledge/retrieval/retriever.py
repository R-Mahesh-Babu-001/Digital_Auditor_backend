"""
SharedRetriever: executes access-controlled similarity retrieval across knowledge scopes.

Delegates GUIDELINE and CONVERSATION_ATTACHMENT queries to the existing validated
KnowledgeService and AttachmentService stores, and executes USER / WORKSPACE / PROJECT /
AGENT queries against SharedChromaStore on the same ChromaDB PersistentClient.
"""
from typing import Any, Optional

from app.knowledge.embeddings.embedding_service import SharedEmbeddingService
from app.knowledge.retrieval.context_builder import build_shared_context_block
from app.knowledge.retrieval.query_processor import (
    normalize_retrieval_query,
    validate_retrieval_access,
)
from app.knowledge.schemas.knowledge_models import (
    KnowledgeScope,
    RetrievalRequest,
    RetrievalResult,
    RetrievedChunkItem,
)
from app.knowledge.vectorstore.chroma_store import SharedChromaStore
from app.modules.knowledge.config import normalize_workspace_id


class SharedRetriever:
    """Scope-aware retriever shared across all agents and backend services."""

    def __init__(
        self,
        *,
        vector_store: SharedChromaStore,
        embedder: SharedEmbeddingService,
    ):
        self.vector_store = vector_store
        self.embedder = embedder

    def retrieve(
        self,
        request: RetrievalRequest,
        *,
        knowledge_service: Any = None,
        attachment_service: Any = None,
    ) -> RetrievalResult:
        validate_retrieval_access(request)
        cleaned_query = normalize_retrieval_query(request.query)

        # 1. Guideline scope -> reuse existing KnowledgeService (strict workspace + document isolation)
        if request.scope == KnowledgeScope.GUIDELINE:
            if knowledge_service is None:
                from app.modules.knowledge.services.knowledge_service import knowledge_service as default_ks

                knowledge_service = default_ks
            res = knowledge_service.retrieve(
                question=cleaned_query,
                document_id=request.document_id,
                workspace_id=request.workspace_id,
                top_k=request.top_k,
            )
            raw_chunks = res.get("chunks", []) if isinstance(res, dict) else getattr(res, "chunks", [])

            def _attr(obj: Any, key: str, default: Any = None) -> Any:
                return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)

            items = [
                RetrievedChunkItem(
                    chunk_id=_attr(c, "chunk_id", ""),
                    document_id=_attr(c, "document_id", request.document_id or ""),
                    original_filename=_attr(c, "original_filename", ""),
                    text=_attr(c, "text", ""),
                    scope=KnowledgeScope.GUIDELINE,
                    page_number=_attr(c, "page_number"),
                    section_title=_attr(c, "section_title"),
                    section_path=_attr(c, "section_path"),
                    source_location=_attr(c, "source_location"),
                    chunk_index=int(_attr(c, "chunk_index", 0) or 0),
                    distance=_attr(c, "distance"),
                )
                for c in raw_chunks
            ]
            ctx, cites = (
                build_shared_context_block(items, citation_prefix="G")
                if request.include_context_block
                else ("", [])
            )
            return RetrievalResult(
                query=cleaned_query,
                scope=KnowledgeScope.GUIDELINE,
                chunks=items,
                citations=cites,
                context_text=ctx,
                total_hits=len(items),
                namespace="guideline_chunks_v1",
            )

        # 2. Conversation attachment scope -> reuse existing AttachmentService
        if request.scope == KnowledgeScope.CONVERSATION_ATTACHMENT:
            if attachment_service is None:
                from app.modules.attachments.service import attachment_service as default_att

                attachment_service = default_att
            raw_hits, doc_cites = attachment_service.retrieve_for_conversation(
                question=cleaned_query,
                conversation_id=request.conversation_id,
                workspace_id=request.workspace_id,
                top_k=request.top_k,
            )
            items = [
                RetrievedChunkItem(
                    chunk_id=h["chunk_id"],
                    document_id=h["attachment_id"],
                    original_filename=h.get("original_filename", ""),
                    text=h.get("text", ""),
                    scope=KnowledgeScope.CONVERSATION_ATTACHMENT,
                    page_number=h.get("page_number"),
                    section_title=h.get("section_title"),
                    section_path=h.get("section_path"),
                    source_location=h.get("source_location"),
                    chunk_index=int(h.get("chunk_index", 0)),
                    distance=h.get("distance"),
                    metadata=h,
                )
                for h in raw_hits
            ]
            ctx, _ = (
                build_shared_context_block(items, citation_prefix="D")
                if request.include_context_block
                else ("", [])
            )
            return RetrievalResult(
                query=cleaned_query,
                scope=KnowledgeScope.CONVERSATION_ATTACHMENT,
                chunks=items,
                citations=[c if isinstance(c, dict) else c.model_dump() for c in doc_cites],
                context_text=ctx,
                total_hits=len(items),
                namespace="chat_attachments_v1",
            )

        # 3. General shared scopes (USER, WORKSPACE, PROJECT, AGENT) -> SharedChromaStore
        query_vec = self.embedder.embed_query(cleaned_query)
        ws_filter: Optional[str] = None
        if request.scope == KnowledgeScope.WORKSPACE or request.workspace_id is not None:
            ws_filter = normalize_workspace_id(request.workspace_id)

        items = self.vector_store.query(
            query_embedding=query_vec,
            scope=request.scope,
            user_id=request.user_id,
            workspace_id=ws_filter,
            conversation_id=request.conversation_id,
            document_id=request.document_id,
            document_ids=request.document_ids,
            agent_id=request.agent_id,
            top_k=request.top_k,
        )
        ctx, cites = (
            build_shared_context_block(items, citation_prefix="K")
            if request.include_context_block
            else ("", [])
        )
        return RetrievalResult(
            query=cleaned_query,
            scope=request.scope,
            chunks=items,
            citations=cites,
            context_text=ctx,
            total_hits=len(items),
            namespace=self.vector_store.collection_name,
        )

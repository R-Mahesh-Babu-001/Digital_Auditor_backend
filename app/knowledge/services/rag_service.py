"""
Project-wide Shared RAG Service (`app/knowledge/services/rag_service.py`).

ARCHITECTURAL PURPOSE:
RAG is an independent shared infrastructure capability—NOT owned by the Digital Audit
Agent or any single specialist. It can be consumed directly by:
1. The Main Orchestrator Agent (for general/workspace/user knowledge retrieval).
2. The Digital Audit Agent subgraph (for guideline & attachment RAG).
3. Any future specialist agent registered in AgentRegistry.
4. Any non-agent backend service or FastAPI endpoint.

It reuses the existing parsers, OCR pipeline, chunker, GeminiEmbedder, ChromaDB
PersistentClient, and ObjectStore without duplicating vector databases or models.
"""
from datetime import datetime, timezone
import hashlib
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any, Optional

from app.knowledge.embeddings.embedding_service import SharedEmbeddingService
from app.knowledge.ingestion.document_loader import load_and_chunk_document
from app.knowledge.retrieval.retriever import SharedRetriever
from app.knowledge.schemas.knowledge_models import (
    KnowledgeDocument,
    KnowledgeScope,
    RetrievalRequest,
    RetrievalResult,
)
from app.knowledge.vectorstore.chroma_store import SharedChromaStore
from app.modules.knowledge.config import KnowledgeConfig, normalize_workspace_id
from app.modules.knowledge.ingestion.validator import DocumentValidationError
from app.modules.knowledge.storage.file_store import sanitize_filename
from app.modules.knowledge.storage.object_store import (
    ObjectStore,
    create_object_store_from_env,
)
from app.observability import generate_uuid7

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SharedKnowledgeCatalogue:
    """SQLite metadata catalogue for shared-scope documents (USER, WORKSPACE, PROJECT, AGENT)."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shared_knowledge_docs (
                    document_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    user_id TEXT,
                    workspace_id TEXT NOT NULL,
                    conversation_id TEXT,
                    agent_id TEXT,
                    content_hash TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    object_key TEXT,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shared_docs_scope_ws ON shared_knowledge_docs(scope, workspace_id, user_id);"
            )
            conn.commit()

    def upsert_doc(self, doc: KnowledgeDocument, object_key: Optional[str]) -> None:
        now = _utc_now()
        ws_key = normalize_workspace_id(doc.workspace_id)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shared_knowledge_docs (
                    document_id, title, original_filename, scope, user_id, workspace_id,
                    conversation_id, agent_id, content_hash, mime_type, file_size,
                    object_key, chunk_count, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    chunk_count = excluded.chunk_count,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    doc.document_id,
                    doc.title,
                    doc.original_filename,
                    doc.scope.value,
                    doc.user_id,
                    ws_key,
                    doc.conversation_id,
                    doc.agent_id,
                    doc.content_hash,
                    doc.mime_type,
                    doc.file_size,
                    object_key,
                    doc.chunk_count,
                    doc.status,
                    now,
                    now,
                ),
            )
            conn.commit()

    def get_by_id(self, document_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM shared_knowledge_docs WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_by_hash(
        self,
        *,
        scope: KnowledgeScope,
        workspace_id: Optional[str],
        user_id: Optional[str],
        content_hash: str,
    ) -> Optional[dict[str, Any]]:
        ws_key = normalize_workspace_id(workspace_id)
        with self._lock, self._connect() as conn:
            if user_id:
                row = conn.execute(
                    """
                    SELECT * FROM shared_knowledge_docs
                    WHERE scope = ? AND workspace_id = ? AND user_id = ? AND content_hash = ?
                    """,
                    (scope.value, ws_key, user_id, content_hash),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM shared_knowledge_docs
                    WHERE scope = ? AND workspace_id = ? AND content_hash = ?
                    """,
                    (scope.value, ws_key, content_hash),
                ).fetchone()
        return dict(row) if row else None

    def delete_doc(self, document_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM shared_knowledge_docs WHERE document_id = ?", (document_id,))
            conn.commit()
            return cur.rowcount > 0


class SharedRAGService:
    """
    Centralized project-wide RAG service consumed by orchestrator, specialists, and backend APIs.
    """

    def __init__(
        self,
        *,
        config: Optional[KnowledgeConfig] = None,
        catalogue: Optional[SharedKnowledgeCatalogue] = None,
        vector_store: Optional[SharedChromaStore] = None,
        embedder: Optional[SharedEmbeddingService] = None,
        object_store: Optional[ObjectStore] = None,
        knowledge_service: Any = None,
        attachment_service: Any = None,
    ):
        self.config = config or KnowledgeConfig.from_env()
        self.catalogue = catalogue or SharedKnowledgeCatalogue(self.config.sqlite_path)
        self._vector_store = vector_store
        self._embedder = embedder
        self._object_store = object_store
        self._knowledge_service = knowledge_service
        self._attachment_service = attachment_service
        self._ingest_lock = threading.Lock()

    @property
    def vector_store(self) -> SharedChromaStore:
        if self._vector_store is None:
            self._vector_store = SharedChromaStore(
                persist_directory=self.config.chroma_persist_directory,
                collection_name="shared_knowledge_v1",
            )
        return self._vector_store

    @property
    def embedder(self) -> SharedEmbeddingService:
        if self._embedder is None:
            self._embedder = SharedEmbeddingService.from_config(self.config)
        return self._embedder

    @property
    def object_store(self) -> ObjectStore:
        if self._object_store is None:
            self._object_store = create_object_store_from_env(self.config.data_dir / "shared_knowledge")
        return self._object_store

    @property
    def retriever(self) -> SharedRetriever:
        return SharedRetriever(vector_store=self.vector_store, embedder=self.embedder)

    def ingest_document(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: Optional[str] = None,
        scope: KnowledgeScope = KnowledgeScope.WORKSPACE,
        user_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        title: Optional[str] = None,
        thread_id: Optional[str] = None,
    ) -> KnowledgeDocument:
        """
        Validate, deduplicate, store, parse (with OCR fallback), chunk, embed, and index
        a document into the requested knowledge scope.
        """
        if scope == KnowledgeScope.GUIDELINE:
            ks = self._knowledge_service
            if ks is None:
                from app.modules.knowledge.services.knowledge_service import knowledge_service as default_ks

                ks = default_ks
            res = ks.upload_document(
                filename=filename,
                content_type=content_type,
                content=content,
                workspace_id=workspace_id,
            )
            d = res.document
            return KnowledgeDocument(
                document_id=d.document_id,
                title=title or d.original_filename,
                original_filename=d.original_filename,
                scope=KnowledgeScope.GUIDELINE,
                user_id=user_id,
                workspace_id=d.workspace_id,
                content_hash=d.content_hash,
                mime_type=d.mime_type,
                file_size=d.file_size,
                chunk_count=d.chunk_count,
                status=d.status.value,
            )

        if scope == KnowledgeScope.CONVERSATION_ATTACHMENT:
            if not conversation_id:
                raise DocumentValidationError("conversation_id is required for CONVERSATION_ATTACHMENT scope.")
            atts = self._attachment_service
            if atts is None:
                from app.modules.attachments.service import attachment_service as default_att

                atts = default_att
            res = atts.upload_attachment(
                filename=filename,
                content_type=content_type,
                content=content,
                conversation_id=conversation_id,
                thread_id=thread_id or generate_uuid7(),
                workspace_id=workspace_id,
            )
            a = res.attachment
            return KnowledgeDocument(
                document_id=a.attachment_id,
                title=title or a.original_filename,
                original_filename=a.original_filename,
                scope=KnowledgeScope.CONVERSATION_ATTACHMENT,
                user_id=user_id,
                workspace_id=a.workspace_id,
                conversation_id=a.conversation_id,
                content_hash=a.content_hash,
                mime_type=a.mime_type,
                file_size=a.file_size,
                chunk_count=a.chunk_count,
                status=a.status.value,
            )

        if scope == KnowledgeScope.USER and not user_id:
            raise PermissionError("USER-scoped document ingestion requires user_id.")

        safe_name = sanitize_filename(filename)
        content_hash = hashlib.sha256(content).hexdigest()

        with self._ingest_lock:
            existing = self.catalogue.get_by_hash(
                scope=scope,
                workspace_id=workspace_id,
                user_id=user_id if scope == KnowledgeScope.USER else None,
                content_hash=content_hash,
            )
            if existing is not None and existing.get("status") == "INDEXED":
                return KnowledgeDocument(
                    document_id=existing["document_id"],
                    title=existing["title"],
                    original_filename=existing["original_filename"],
                    scope=KnowledgeScope(existing["scope"]),
                    user_id=existing.get("user_id"),
                    workspace_id=None if existing["workspace_id"] == "__default__" else existing["workspace_id"],
                    conversation_id=existing.get("conversation_id"),
                    agent_id=existing.get("agent_id"),
                    content_hash=existing["content_hash"],
                    mime_type=existing["mime_type"],
                    file_size=int(existing["file_size"]),
                    chunk_count=int(existing["chunk_count"]),
                    status=existing["status"],
                )

            doc_id = generate_uuid7()
            validated, _, chunks = load_and_chunk_document(
                document_id=doc_id,
                filename=safe_name,
                content=content,
                content_type=content_type,
                chunk_size_tokens=self.config.chunk_size_tokens,
                chunk_overlap_tokens=self.config.chunk_overlap_tokens,
            )
            if not chunks:
                raise DocumentValidationError(f"No readable chunks extracted from '{safe_name}'.")

            ws_seg = normalize_workspace_id(workspace_id)
            obj_key = f"shared/{scope.value}/{ws_seg}/{doc_id}/{safe_name}"
            self.object_store.put_bytes(
                object_key=obj_key,
                content=validated.content,
                content_type=validated.mime_type,
            )

            vectors = self.embedder.embed_documents([c.text for c in chunks])
            self.vector_store.upsert_document_chunks(
                document_id=doc_id,
                original_filename=safe_name,
                scope=scope,
                chunks=chunks,
                embeddings=vectors,
                user_id=user_id,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                content_hash=content_hash,
                embedding_model=self.embedder.model,
                embedding_dimensions=self.embedder.dimensions,
            )

            doc = KnowledgeDocument(
                document_id=doc_id,
                title=title or safe_name,
                original_filename=safe_name,
                scope=scope,
                user_id=user_id,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                content_hash=content_hash,
                mime_type=validated.mime_type,
                file_size=len(validated.content),
                chunk_count=len(chunks),
                status="INDEXED",
            )
            self.catalogue.upsert_doc(doc, object_key=obj_key)
            return doc

    def ingest_documents(self, items: list[dict[str, Any]]) -> list[KnowledgeDocument]:
        """Batch-ingest multiple documents using ingest_document()."""
        return [self.ingest_document(**item) for item in items]

    def retrieve(
        self,
        request: RetrievalRequest,
        *,
        knowledge_service: Any = None,
        attachment_service: Any = None,
    ) -> RetrievalResult:
        """Retrieve relevant chunks & assembled context enforcing scope & access filters."""
        return self.retriever.retrieve(
            request,
            knowledge_service=knowledge_service or self._knowledge_service,
            attachment_service=attachment_service or self._attachment_service,
        )

    def retrieve_for_workspace(
        self,
        *,
        query: str,
        workspace_id: Optional[str],
        user_id: Optional[str] = None,
        top_k: int = 5,
    ) -> RetrievalResult:
        return self.retrieve(
            RetrievalRequest(
                query=query,
                scope=KnowledgeScope.WORKSPACE,
                workspace_id=workspace_id,
                user_id=user_id,
                top_k=top_k,
            )
        )

    def retrieve_for_user(
        self,
        *,
        query: str,
        user_id: str,
        workspace_id: Optional[str] = None,
        top_k: int = 5,
    ) -> RetrievalResult:
        return self.retrieve(
            RetrievalRequest(
                query=query,
                scope=KnowledgeScope.USER,
                user_id=user_id,
                workspace_id=workspace_id,
                top_k=top_k,
            )
        )

    def retrieve_by_document(
        self,
        *,
        query: str,
        document_id: str,
        scope: KnowledgeScope = KnowledgeScope.GUIDELINE,
        workspace_id: Optional[str] = None,
        user_id: Optional[str] = None,
        top_k: int = 5,
        knowledge_service: Any = None,
    ) -> RetrievalResult:
        return self.retrieve(
            RetrievalRequest(
                query=query,
                scope=scope,
                document_id=document_id,
                workspace_id=workspace_id,
                user_id=user_id,
                top_k=top_k,
            ),
            knowledge_service=knowledge_service,
        )

    def delete_document(
        self,
        *,
        document_id: str,
        scope: KnowledgeScope = KnowledgeScope.WORKSPACE,
        workspace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> bool:
        """Delete a document from both its vector collection and object/SQLite store."""
        if scope == KnowledgeScope.GUIDELINE:
            ks = self._knowledge_service
            if ks is None:
                from app.modules.knowledge.services.knowledge_service import knowledge_service as default_ks

                ks = default_ks
            return ks.delete_document(document_id=document_id, workspace_id=workspace_id).deleted

        if scope == KnowledgeScope.CONVERSATION_ATTACHMENT:
            atts = self._attachment_service
            if atts is None:
                from app.modules.attachments.service import attachment_service as default_att

                atts = default_att
            return atts.delete_attachment(
                attachment_id=document_id,
                conversation_id=conversation_id,
                workspace_id=workspace_id,
            ).deleted

        rec = self.catalogue.get_by_id(document_id)
        if rec is None:
            return False
        if user_id and rec.get("user_id") and rec["user_id"] != user_id:
            raise PermissionError("Cannot delete a document owned by another user.")

        self.vector_store.delete_document_chunks(document_id)
        if rec.get("object_key"):
            try:
                self.object_store.delete_object(object_key=rec["object_key"])
            except Exception as exc:
                logger.warning("Object delete failed for shared doc %s: %s", document_id, exc)
        return self.catalogue.delete_doc(document_id)

    def reindex_document(
        self,
        *,
        document_id: str,
        user_id: Optional[str] = None,
    ) -> KnowledgeDocument:
        """Re-chunk, re-embed, and re-index a stored shared-knowledge document."""
        rec = self.catalogue.get_by_id(document_id)
        if rec is None:
            raise FileNotFoundError(f"Shared knowledge document '{document_id}' not found.")
        if user_id and rec.get("user_id") and rec["user_id"] != user_id:
            raise PermissionError("Cannot reindex a document owned by another user.")
        if not rec.get("object_key"):
            raise RuntimeError(f"Shared document '{document_id}' has no stored object_key.")

        raw_bytes = self.object_store.get_bytes(object_key=rec["object_key"])
        validated, _, chunks = load_and_chunk_document(
            document_id=document_id,
            filename=rec["original_filename"],
            content=raw_bytes,
            content_type=rec["mime_type"],
            chunk_size_tokens=self.config.chunk_size_tokens,
            chunk_overlap_tokens=self.config.chunk_overlap_tokens,
        )
        self.vector_store.delete_document_chunks(document_id)
        vectors = self.embedder.embed_documents([c.text for c in chunks])
        scope = KnowledgeScope(rec["scope"])
        ws = None if rec["workspace_id"] == "__default__" else rec["workspace_id"]
        self.vector_store.upsert_document_chunks(
            document_id=document_id,
            original_filename=rec["original_filename"],
            scope=scope,
            chunks=chunks,
            embeddings=vectors,
            user_id=rec.get("user_id"),
            workspace_id=ws,
            conversation_id=rec.get("conversation_id"),
            agent_id=rec.get("agent_id"),
            content_hash=rec["content_hash"],
            embedding_model=self.embedder.model,
            embedding_dimensions=self.embedder.dimensions,
        )
        doc = KnowledgeDocument(
            document_id=document_id,
            title=rec["title"],
            original_filename=rec["original_filename"],
            scope=scope,
            user_id=rec.get("user_id"),
            workspace_id=ws,
            conversation_id=rec.get("conversation_id"),
            agent_id=rec.get("agent_id"),
            content_hash=rec["content_hash"],
            mime_type=validated.mime_type,
            file_size=len(validated.content),
            chunk_count=len(chunks),
            status="INDEXED",
        )
        self.catalogue.upsert_doc(doc, object_key=rec["object_key"])
        return doc


shared_rag_service = SharedRAGService()

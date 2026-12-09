"""
Shared ChromaDB vector store adapter for project-wide scoped knowledge.

Uses the single embedded ChromaDB PersistentClient directory configured by
CHROMA_PERSIST_DIRECTORY—never creating a separate vector database per agent.
Access isolation is enforced at query time via explicit `$and` metadata filters.
"""
from pathlib import Path
from typing import Any, Optional
import chromadb
from chromadb.config import Settings

from app.knowledge.schemas.knowledge_models import KnowledgeScope, RetrievedChunkItem
from app.modules.knowledge.config import normalize_workspace_id
from app.modules.knowledge.storage.chroma_store import VectorStoreUnavailableError


class SharedChromaStore:
    """Persistent ChromaDB collection (`shared_knowledge_v1`) with multi-scope metadata isolation."""

    def __init__(self, persist_directory: Path, collection_name: str = "shared_knowledge_v1"):
        self.persist_directory = Path(persist_directory)
        self.persist_directory.mkdir(parents=True, exist_ok=True)
        self.collection_name = collection_name
        try:
            self._client = chromadb.PersistentClient(
                path=str(self.persist_directory),
                settings=Settings(anonymized_telemetry=False),
            )
            self._collection = self._client.get_or_create_collection(
                name=self.collection_name,
                metadata={"hnsw:space": "cosine"},
            )
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Failed to initialize shared ChromaDB: {exc}") from exc

    def upsert_document_chunks(
        self,
        *,
        document_id: str,
        original_filename: str,
        scope: KnowledgeScope,
        chunks: list[Any],
        embeddings: list[list[float]],
        user_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        content_hash: str = "",
        embedding_model: str = "gemini-embedding-2",
        embedding_dimensions: int = 768,
    ) -> None:
        if not chunks:
            return
        ws_key = normalize_workspace_id(workspace_id)
        ids = [c.chunk_id for c in chunks]
        docs = [c.text for c in chunks]
        metas: list[dict[str, Any]] = []
        for c in chunks:
            meta: dict[str, Any] = {
                "document_id": document_id,
                "original_filename": original_filename,
                "scope": scope.value,
                "workspace_id": ws_key,
                "chunk_id": c.chunk_id,
                "chunk_index": int(c.chunk_index),
                "content_hash": content_hash,
                "embedding_model": embedding_model,
                "embedding_dimensions": int(embedding_dimensions),
            }
            if user_id:
                meta["user_id"] = user_id
            if conversation_id:
                meta["conversation_id"] = conversation_id
            if agent_id:
                meta["agent_id"] = agent_id
            if c.page_number is not None:
                meta["page_number"] = int(c.page_number)
            if c.section_title:
                meta["section_title"] = c.section_title[:300]
            if getattr(c, "section_path", None):
                meta["section_path"] = c.section_path[:300]
            if getattr(c, "source_location", None):
                meta["source_location"] = c.source_location[:300]
            metas.append(meta)

        try:
            self._collection.upsert(ids=ids, embeddings=embeddings, documents=docs, metadatas=metas)
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Shared ChromaDB upsert failed: {exc}") from exc

    def query(
        self,
        *,
        query_embedding: list[float],
        scope: Optional[KnowledgeScope] = None,
        user_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        document_id: Optional[str] = None,
        document_ids: Optional[list[str]] = None,
        agent_id: Optional[str] = None,
        top_k: int = 5,
    ) -> list[RetrievedChunkItem]:
        """Execute a metadata-filtered similarity query enforcing user/workspace/document isolation."""
        conditions: list[dict[str, Any]] = []
        if scope is not None:
            conditions.append({"scope": {"$eq": scope.value}})
        if user_id:
            conditions.append({"user_id": {"$eq": user_id}})
        if workspace_id is not None:
            conditions.append({"workspace_id": {"$eq": normalize_workspace_id(workspace_id)}})
        if conversation_id:
            conditions.append({"conversation_id": {"$eq": conversation_id}})
        if document_id:
            conditions.append({"document_id": {"$eq": document_id}})
        elif document_ids:
            if len(document_ids) == 1:
                conditions.append({"document_id": {"$eq": document_ids[0]}})
            else:
                conditions.append({"document_id": {"$in": document_ids}})
        if agent_id:
            conditions.append({"agent_id": {"$eq": agent_id}})

        where_filter: Optional[dict[str, Any]] = None
        if len(conditions) == 1:
            where_filter = conditions[0]
        elif len(conditions) > 1:
            where_filter = {"$and": conditions}

        try:
            res = self._collection.query(
                query_embeddings=[query_embedding],
                n_results=top_k,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Shared ChromaDB query failed: {exc}") from exc

        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]

        items: list[RetrievedChunkItem] = []
        for idx, cid in enumerate(ids):
            meta = metas[idx] if idx < len(metas) and isinstance(metas[idx], dict) else {}
            raw_scope = str(meta.get("scope") or KnowledgeScope.WORKSPACE.value)
            try:
                item_scope = KnowledgeScope(raw_scope)
            except ValueError:
                item_scope = KnowledgeScope.WORKSPACE
            items.append(
                RetrievedChunkItem(
                    chunk_id=str(meta.get("chunk_id") or cid),
                    document_id=str(meta.get("document_id") or ""),
                    original_filename=str(meta.get("original_filename") or ""),
                    text=docs[idx] if idx < len(docs) else "",
                    scope=item_scope,
                    page_number=int(meta["page_number"]) if "page_number" in meta else None,
                    section_title=str(meta["section_title"]) if "section_title" in meta else None,
                    section_path=str(meta["section_path"]) if "section_path" in meta else None,
                    source_location=str(meta["source_location"]) if "source_location" in meta else None,
                    chunk_index=int(meta.get("chunk_index", idx)),
                    distance=float(dists[idx]) if idx < len(dists) and dists[idx] is not None else None,
                    metadata=meta,
                )
            )
        return items

    def delete_document_chunks(self, document_id: str) -> None:
        try:
            self._collection.delete(where={"document_id": {"$eq": document_id}})
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Shared ChromaDB delete failed: {exc}") from exc

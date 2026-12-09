"""ChromaDB persistent vector store adapter for guideline chunks."""
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
import chromadb
from chromadb.config import Settings

from app.modules.knowledge.config import normalize_workspace_id


class VectorStoreUnavailableError(RuntimeError):
    """Raised when ChromaDB cannot be reached or fails an operation."""


@dataclass
class ChunkRecord:
    chunk_id: str
    document_id: str
    workspace_id: str
    chunk_index: int
    original_filename: str
    text: str
    embedding: list[float]
    page_number: Optional[int]
    section_title: Optional[str]
    content_hash: str
    embedding_model: str
    embedding_dimensions: int
    section_path: Optional[str] = None
    source_location: Optional[str] = None


@dataclass
class QueryHit:
    chunk_id: str
    document_id: str
    original_filename: str
    text: str
    page_number: Optional[int]
    section_title: Optional[str]
    chunk_index: int
    distance: Optional[float]
    section_path: Optional[str] = None
    source_location: Optional[str] = None


class ChromaVectorStore:
    """Persistent embedded ChromaDB adapter with strict workspace + document isolation."""

    def __init__(self, persist_directory: Path, collection_name: str = "guideline_chunks_v1"):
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
            raise VectorStoreUnavailableError(f"Failed to initialize ChromaDB: {exc}") from exc

    @staticmethod
    def _build_metadata(chunk: ChunkRecord) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "document_id": chunk.document_id,
            "workspace_id": normalize_workspace_id(chunk.workspace_id),
            "chunk_id": chunk.chunk_id,
            "chunk_index": int(chunk.chunk_index),
            "original_filename": chunk.original_filename,
            "content_hash": chunk.content_hash,
            "embedding_model": chunk.embedding_model,
            "embedding_dimensions": int(chunk.embedding_dimensions),
        }
        if chunk.page_number is not None:
            meta["page_number"] = int(chunk.page_number)
        if chunk.section_title:
            meta["section_title"] = chunk.section_title[:300]
        if chunk.section_path:
            meta["section_path"] = chunk.section_path[:300]
        if chunk.source_location:
            meta["source_location"] = chunk.source_location[:300]
        return meta

    def add_chunks(self, chunks: list[ChunkRecord]) -> None:
        if not chunks:
            return
        try:
            self._collection.add(
                ids=[c.chunk_id for c in chunks],
                embeddings=[c.embedding for c in chunks],
                documents=[c.text for c in chunks],
                metadatas=[self._build_metadata(c) for c in chunks],
            )
        except Exception as exc:
            raise VectorStoreUnavailableError(f"ChromaDB add failed: {exc}") from exc

    def upsert_chunks(self, chunks: list[ChunkRecord]) -> None:
        if not chunks:
            return
        try:
            self._collection.upsert(
                ids=[c.chunk_id for c in chunks],
                embeddings=[c.embedding for c in chunks],
                documents=[c.text for c in chunks],
                metadatas=[self._build_metadata(c) for c in chunks],
            )
        except Exception as exc:
            raise VectorStoreUnavailableError(f"ChromaDB upsert failed: {exc}") from exc

    def query_document(
        self,
        *,
        query_embedding: list[float],
        workspace_id: Optional[str],
        document_id: str,
        top_k: int = 5,
    ) -> list[QueryHit]:
        """Query chunks strictly isolated by BOTH workspace_id and document_id."""
        ws_key = normalize_workspace_id(workspace_id)
        where_filter = {
            "$and": [
                {"workspace_id": {"$eq": ws_key}},
                {"document_id": {"$eq": document_id}},
            ]
        }
        try:
            res = self._collection.query(
                query_embeddings=[query_embedding],
                n_results=top_k,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as exc:
            raise VectorStoreUnavailableError(f"ChromaDB query failed: {exc}") from exc

        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]

        hits: list[QueryHit] = []
        for idx, cid in enumerate(ids):
            meta = metas[idx] if idx < len(metas) and isinstance(metas[idx], dict) else {}
            text = docs[idx] if idx < len(docs) else ""
            dist = float(dists[idx]) if idx < len(dists) and dists[idx] is not None else None
            hits.append(
                QueryHit(
                    chunk_id=str(meta.get("chunk_id") or cid),
                    document_id=str(meta.get("document_id") or document_id),
                    original_filename=str(meta.get("original_filename") or ""),
                    text=text,
                    page_number=int(meta["page_number"]) if "page_number" in meta else None,
                    section_title=str(meta["section_title"]) if "section_title" in meta else None,
                    section_path=str(meta["section_path"]) if "section_path" in meta else None,
                    source_location=str(meta["source_location"]) if "source_location" in meta else None,
                    chunk_index=int(meta.get("chunk_index", idx)),
                    distance=dist,
                )
            )
        return hits

    def get_document_chunks(self, document_id: str, workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
        where_filter: dict[str, Any]
        if workspace_id is not None:
            ws_key = normalize_workspace_id(workspace_id)
            where_filter = {
                "$and": [
                    {"workspace_id": {"$eq": ws_key}},
                    {"document_id": {"$eq": document_id}},
                ]
            }
        else:
            where_filter = {"document_id": {"$eq": document_id}}

        try:
            res = self._collection.get(where=where_filter, include=["documents", "metadatas"])
        except Exception as exc:
            raise VectorStoreUnavailableError(f"ChromaDB get failed: {exc}") from exc

        ids = res.get("ids") or []
        docs = res.get("documents") or []
        metas = res.get("metadatas") or []
        return [
            {
                "chunk_id": ids[i],
                "text": docs[i] if i < len(docs) else "",
                "metadata": metas[i] if i < len(metas) else {},
            }
            for i in range(len(ids))
        ]

    def count_document_chunks(self, document_id: str, workspace_id: Optional[str] = None) -> int:
        return len(self.get_document_chunks(document_id, workspace_id=workspace_id))

    def is_document_indexed(self, document_id: str, workspace_id: Optional[str] = None) -> bool:
        return self.count_document_chunks(document_id, workspace_id=workspace_id) > 0

    def delete_document_chunks(self, document_id: str) -> None:
        try:
            self._collection.delete(where={"document_id": {"$eq": document_id}})
        except Exception as exc:
            raise VectorStoreUnavailableError(f"ChromaDB delete failed: {exc}") from exc

"""SQLite catalogue and dedicated ChromaDB collection for chat attachments."""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Any, Optional

import chromadb
from chromadb.config import Settings

from app.modules.attachments.schemas import ChatAttachmentResponse
from app.modules.conversations.store import _default_conversations_db_path
from app.modules.knowledge.config import denormalize_workspace_id, normalize_workspace_id
from app.modules.knowledge.schemas import DocumentStatus, StorageState
from app.modules.knowledge.storage.chroma_store import VectorStoreUnavailableError


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class AttachmentRecord:
    attachment_id: str
    conversation_id: str
    thread_id: str
    workspace_key: str
    original_filename: str
    file_type: str
    mime_type: str
    file_size: int
    content_hash: str
    storage_path: str
    status: DocumentStatus
    chunk_count: int
    embedding_model: Optional[str]
    embedding_dimensions: Optional[int]
    created_at: str
    updated_at: str
    error_message: Optional[str]
    bucket: Optional[str] = None
    object_key: Optional[str] = None
    storage_state: Optional[StorageState] = None
    local_storage_path: Optional[str] = None
    local_error: Optional[str] = None
    s3_error: Optional[str] = None

    def to_response(self) -> ChatAttachmentResponse:
        return ChatAttachmentResponse(
            attachment_id=self.attachment_id,
            conversation_id=self.conversation_id,
            thread_id=self.thread_id,
            workspace_id=denormalize_workspace_id(self.workspace_key),
            document_type="chat_attachment",
            original_filename=self.original_filename,
            file_type=self.file_type,
            mime_type=self.mime_type,
            file_size=self.file_size,
            content_hash=self.content_hash,
            bucket=self.bucket,
            object_key=self.object_key,
            storage_state=self.storage_state,
            local_storage_path=self.local_storage_path,
            local_error=self.local_error,
            s3_error=self.s3_error,
            status=self.status,
            chunk_count=self.chunk_count,
            embedding_model=self.embedding_model,
            embedding_dimensions=self.embedding_dimensions,
            created_at=self.created_at,
            updated_at=self.updated_at,
            error_message=self.error_message,
        )


class AttachmentCatalogue:
    """Thread-safe SQLite catalogue for conversation-scoped chat attachments."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or _default_conversations_db_path())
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
                CREATE TABLE IF NOT EXISTS chat_attachments (
                    attachment_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    file_type TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    storage_path TEXT NOT NULL,
                    bucket TEXT,
                    object_key TEXT,
                    status TEXT NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    embedding_model TEXT,
                    embedding_dimensions INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_message TEXT,
                    UNIQUE(conversation_id, workspace_id, content_hash)
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_attachments);").fetchall()}
            if "bucket" not in cols:
                conn.execute("ALTER TABLE chat_attachments ADD COLUMN bucket TEXT;")
            if "object_key" not in cols:
                conn.execute("ALTER TABLE chat_attachments ADD COLUMN object_key TEXT;")
            if "storage_state" not in cols:
                conn.execute("ALTER TABLE chat_attachments ADD COLUMN storage_state TEXT;")
            if "local_storage_path" not in cols:
                conn.execute("ALTER TABLE chat_attachments ADD COLUMN local_storage_path TEXT;")
            if "local_error" not in cols:
                conn.execute("ALTER TABLE chat_attachments ADD COLUMN local_error TEXT;")
            if "s3_error" not in cols:
                conn.execute("ALTER TABLE chat_attachments ADD COLUMN s3_error TEXT;")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_att_conv_ws ON chat_attachments(conversation_id, workspace_id, status);"
            )
            conn.commit()

    @staticmethod
    def _row_to_record(r: sqlite3.Row) -> AttachmentRecord:
        return AttachmentRecord(
            attachment_id=r["attachment_id"],
            conversation_id=r["conversation_id"],
            thread_id=r["thread_id"],
            workspace_key=r["workspace_id"],
            original_filename=r["original_filename"],
            file_type=r["file_type"],
            mime_type=r["mime_type"],
            file_size=r["file_size"],
            content_hash=r["content_hash"],
            storage_path=r["storage_path"],
            status=DocumentStatus(r["status"]),
            chunk_count=r["chunk_count"],
            embedding_model=r["embedding_model"],
            embedding_dimensions=r["embedding_dimensions"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            error_message=r["error_message"],
            bucket=r["bucket"] if "bucket" in r.keys() else None,
            object_key=r["object_key"] if "object_key" in r.keys() else None,
            storage_state=(
                StorageState(r["storage_state"])
                if "storage_state" in r.keys() and r["storage_state"]
                else None
            ),
            local_storage_path=r["local_storage_path"] if "local_storage_path" in r.keys() else None,
            local_error=r["local_error"] if "local_error" in r.keys() else None,
            s3_error=r["s3_error"] if "s3_error" in r.keys() else None,
        )

    def get_by_hash(
        self,
        *,
        conversation_id: str,
        workspace_id: Optional[str],
        content_hash: str,
    ) -> Optional[AttachmentRecord]:
        ws_key = normalize_workspace_id(workspace_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE conversation_id = ? AND workspace_id = ? AND content_hash = ?",
                (conversation_id, ws_key, content_hash),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def get_by_id(self, attachment_id: str) -> Optional[AttachmentRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE attachment_id = ?",
                (attachment_id,),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def list_for_conversation(
        self,
        *,
        conversation_id: str,
        workspace_id: Optional[str] = None,
        status_filter: Optional[DocumentStatus] = None,
    ) -> list[AttachmentRecord]:
        ws_key = normalize_workspace_id(workspace_id)
        with self._lock, self._connect() as conn:
            if status_filter is not None:
                rows = conn.execute(
                    "SELECT * FROM chat_attachments WHERE conversation_id = ? AND workspace_id = ? AND status = ? ORDER BY created_at DESC",
                    (conversation_id, ws_key, status_filter.value),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM chat_attachments WHERE conversation_id = ? AND workspace_id = ? ORDER BY created_at DESC",
                    (conversation_id, ws_key),
                ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def create_or_get_existing(
        self,
        *,
        attachment_id: str,
        conversation_id: str,
        thread_id: str,
        workspace_id: Optional[str],
        original_filename: str,
        file_type: str,
        mime_type: str,
        file_size: int,
        content_hash: str,
        storage_path: str,
        bucket: Optional[str] = None,
        object_key: Optional[str] = None,
        storage_state: Optional[StorageState] = None,
        local_storage_path: Optional[str] = None,
        local_error: Optional[str] = None,
        s3_error: Optional[str] = None,
    ) -> tuple[AttachmentRecord, bool]:
        ws_key = normalize_workspace_id(workspace_id)
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM chat_attachments WHERE conversation_id = ? AND workspace_id = ? AND content_hash = ?",
                (conversation_id, ws_key, content_hash),
            ).fetchone()
            if existing is not None:
                rec = self._row_to_record(existing)
                if rec.status == DocumentStatus.FAILED:
                    conn.execute(
                        """
                        UPDATE chat_attachments
                        SET original_filename = ?, file_type = ?, mime_type = ?, file_size = ?,
                            storage_path = ?, bucket = ?, object_key = ?, storage_state = ?,
                            local_storage_path = ?, local_error = ?, s3_error = ?, status = ?, chunk_count = 0,
                            error_message = NULL, updated_at = ?
                        WHERE attachment_id = ?
                        """,
                        (
                            original_filename,
                            file_type,
                            mime_type,
                            file_size,
                            storage_path,
                            bucket,
                            object_key,
                            storage_state.value if storage_state else None,
                            local_storage_path,
                            local_error,
                            s3_error,
                            DocumentStatus.UPLOADED.value,
                            now,
                            rec.attachment_id,
                        ),
                    )
                    conn.commit()
                    row = conn.execute(
                        "SELECT * FROM chat_attachments WHERE attachment_id = ?",
                        (rec.attachment_id,),
                    ).fetchone()
                    return self._row_to_record(row), True
                return rec, False

            conn.execute(
                """
                INSERT INTO chat_attachments (
                    attachment_id, conversation_id, thread_id, workspace_id,
                    original_filename, file_type, mime_type, file_size, content_hash,
                    storage_path, bucket, object_key, storage_state, local_storage_path,
                    local_error, s3_error, status, chunk_count, embedding_model, embedding_dimensions,
                    created_at, updated_at, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?, ?, NULL)
                """,
                (
                    attachment_id,
                    conversation_id,
                    thread_id,
                    ws_key,
                    original_filename,
                    file_type,
                    mime_type,
                    file_size,
                    content_hash,
                    storage_path,
                    bucket,
                    object_key,
                    storage_state.value if storage_state else None,
                    local_storage_path,
                    local_error,
                    s3_error,
                    DocumentStatus.UPLOADED.value,
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE attachment_id = ?",
                (attachment_id,),
            ).fetchone()
            return self._row_to_record(row), True

    def mark_processing(self, attachment_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE chat_attachments SET status = ?, error_message = NULL, updated_at = ? WHERE attachment_id = ?",
                (DocumentStatus.PROCESSING.value, _utc_now(), attachment_id),
            )
            conn.commit()

    def update_storage_metadata(
        self,
        attachment_id: str,
        *,
        storage_state: StorageState,
        storage_path: Optional[str] = None,
        bucket: Optional[str] = None,
        local_storage_path: Optional[str] = None,
        local_error: Optional[str] = None,
        s3_error: Optional[str] = None,
    ) -> Optional[AttachmentRecord]:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE chat_attachments
                SET storage_state = ?,
                    storage_path = COALESCE(?, storage_path),
                    bucket = COALESCE(?, bucket),
                    local_storage_path = COALESCE(?, local_storage_path),
                    local_error = ?,
                    s3_error = ?,
                    updated_at = ?
                WHERE attachment_id = ?
                """,
                (
                    storage_state.value,
                    storage_path,
                    bucket,
                    local_storage_path,
                    local_error,
                    s3_error,
                    _utc_now(),
                    attachment_id,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE attachment_id = ?",
                (attachment_id,),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def mark_indexed(
        self,
        attachment_id: str,
        *,
        chunk_count: int,
        embedding_model: str,
        embedding_dimensions: int,
    ) -> AttachmentRecord:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE chat_attachments
                SET status = ?, chunk_count = ?, embedding_model = ?, embedding_dimensions = ?,
                    error_message = NULL, updated_at = ?
                WHERE attachment_id = ?
                """,
                (
                    DocumentStatus.INDEXED.value,
                    chunk_count,
                    embedding_model,
                    embedding_dimensions,
                    now,
                    attachment_id,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE attachment_id = ?",
                (attachment_id,),
            ).fetchone()
            return self._row_to_record(row)

    def mark_failed(self, attachment_id: str, error_message: str) -> AttachmentRecord:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE chat_attachments SET status = ?, error_message = ?, updated_at = ? WHERE attachment_id = ?",
                (DocumentStatus.FAILED.value, error_message[:500], now, attachment_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE attachment_id = ?",
                (attachment_id,),
            ).fetchone()
            return self._row_to_record(row)

    def delete_record(self, attachment_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM chat_attachments WHERE attachment_id = ?",
                (attachment_id,),
            )
            conn.commit()
            return cur.rowcount > 0


class AttachmentVectorStore:
    """Dedicated ChromaDB collection (`chat_attachments_v1`) isolated from guidelines."""

    def __init__(self, persist_directory: Path, collection_name: str = "chat_attachments_v1"):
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
            raise VectorStoreUnavailableError(f"Failed to initialize Attachment ChromaDB: {exc}") from exc

    def upsert_chunks(
        self,
        *,
        attachment_id: str,
        conversation_id: str,
        workspace_id: Optional[str],
        original_filename: str,
        file_type: str,
        content_hash: str,
        embedding_model: str,
        embedding_dimensions: int,
        chunks: list[Any],
        embeddings: list[list[float]],
    ) -> None:
        if not chunks:
            return
        ws_key = normalize_workspace_id(workspace_id)
        ids = [c.chunk_id for c in chunks]
        docs = [c.text for c in chunks]
        metas: list[dict[str, Any]] = []
        for c in chunks:
            m: dict[str, Any] = {
                "document_type": "chat_attachment",
                "attachment_id": attachment_id,
                "conversation_id": conversation_id,
                "workspace_id": ws_key,
                "chunk_id": c.chunk_id,
                "chunk_index": int(c.chunk_index),
                "original_filename": original_filename,
                "file_type": file_type,
                "content_hash": content_hash,
                "embedding_model": embedding_model,
                "embedding_dimensions": int(embedding_dimensions),
            }
            if c.page_number is not None:
                m["page_number"] = int(c.page_number)
            if c.section_title:
                m["section_title"] = c.section_title[:300]
            if getattr(c, "section_path", None):
                m["section_path"] = c.section_path[:300]
            if getattr(c, "source_location", None):
                m["source_location"] = c.source_location[:300]
            metas.append(m)

        try:
            self._collection.upsert(ids=ids, embeddings=embeddings, documents=docs, metadatas=metas)
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Attachment ChromaDB upsert failed: {exc}") from exc

    def query_conversation(
        self,
        *,
        query_embedding: list[float],
        conversation_id: str,
        workspace_id: Optional[str],
        attachment_ids: Optional[list[str]] = None,
        top_k: int = 6,
    ) -> list[dict[str, Any]]:
        ws_key = normalize_workspace_id(workspace_id)
        conditions: list[dict[str, Any]] = [
            {"document_type": {"$eq": "chat_attachment"}},
            {"conversation_id": {"$eq": conversation_id}},
            {"workspace_id": {"$eq": ws_key}},
        ]
        if attachment_ids and len(attachment_ids) == 1:
            conditions.append({"attachment_id": {"$eq": attachment_ids[0]}})
        elif attachment_ids and len(attachment_ids) > 1:
            conditions.append({"attachment_id": {"$in": attachment_ids}})

        where_filter = {"$and": conditions}
        try:
            res = self._collection.query(
                query_embeddings=[query_embedding],
                n_results=top_k,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Attachment ChromaDB query failed: {exc}") from exc

        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]

        hits: list[dict[str, Any]] = []
        for idx, cid in enumerate(ids):
            meta = metas[idx] if idx < len(metas) and isinstance(metas[idx], dict) else {}
            hits.append(
                {
                    "chunk_id": str(meta.get("chunk_id") or cid),
                    "attachment_id": str(meta.get("attachment_id") or ""),
                    "original_filename": str(meta.get("original_filename") or ""),
                    "text": docs[idx] if idx < len(docs) else "",
                    "page_number": int(meta["page_number"]) if "page_number" in meta else None,
                    "section_title": str(meta["section_title"]) if "section_title" in meta else None,
                    "section_path": str(meta["section_path"]) if "section_path" in meta else None,
                    "source_location": str(meta["source_location"]) if "source_location" in meta else None,
                    "chunk_index": int(meta.get("chunk_index", idx)),
                    "distance": float(dists[idx]) if idx < len(dists) and dists[idx] is not None else None,
                }
            )
        return hits

    def delete_attachment_chunks(self, attachment_id: str) -> None:
        try:
            self._collection.delete(where={"attachment_id": {"$eq": attachment_id}})
        except Exception as exc:
            raise VectorStoreUnavailableError(f"Attachment ChromaDB delete failed: {exc}") from exc

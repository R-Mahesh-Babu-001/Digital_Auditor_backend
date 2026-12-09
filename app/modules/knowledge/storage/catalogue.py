"""SQLite document catalogue for persistent guideline metadata and duplicate detection."""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Optional

from app.modules.knowledge.config import denormalize_workspace_id, normalize_workspace_id
from app.modules.knowledge.profiles.schema import GuidelineFormatProfile, ProfileStatus
from app.modules.knowledge.schemas import DocumentResponse, DocumentStatus, StorageState


@dataclass
class CatalogueRecord:
    document_id: str
    workspace_key: str
    original_filename: str
    content_hash: str
    mime_type: str
    file_size: int
    storage_path: str
    status: DocumentStatus
    embedding_model: Optional[str]
    embedding_dimensions: Optional[int]
    chunk_count: int
    created_at: str
    updated_at: str
    error_message: Optional[str]
    profile_status: Optional[str] = None
    bucket: Optional[str] = None
    object_key: Optional[str] = None
    storage_state: Optional[StorageState] = None
    local_storage_path: Optional[str] = None
    local_error: Optional[str] = None
    s3_error: Optional[str] = None

    def to_response(self) -> DocumentResponse:
        return DocumentResponse(
            document_id=self.document_id,
            workspace_id=denormalize_workspace_id(self.workspace_key),
            document_type="guideline",
            original_filename=self.original_filename,
            content_hash=self.content_hash,
            mime_type=self.mime_type,
            file_size=self.file_size,
            bucket=self.bucket,
            object_key=self.object_key,
            storage_state=self.storage_state,
            local_storage_path=self.local_storage_path,
            local_error=self.local_error,
            s3_error=self.s3_error,
            status=self.status,
            embedding_model=self.embedding_model,
            embedding_dimensions=self.embedding_dimensions,
            chunk_count=self.chunk_count,
            profile_status=self.profile_status,
            created_at=self.created_at,
            updated_at=self.updated_at,
            error_message=self.error_message,
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DocumentCatalogue:
    """Thread-safe SQLite catalogue with workspace-scoped SHA-256 uniqueness."""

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
                CREATE TABLE IF NOT EXISTS documents (
                    document_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    storage_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    embedding_model TEXT,
                    embedding_dimensions INTEGER,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    profile_status TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_message TEXT,
                    UNIQUE(workspace_id, content_hash)
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(documents);").fetchall()}
            if "profile_status" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN profile_status TEXT;")
            if "bucket" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN bucket TEXT;")
            if "object_key" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN object_key TEXT;")
            if "storage_state" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN storage_state TEXT;")
            if "local_storage_path" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN local_storage_path TEXT;")
            if "local_error" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN local_error TEXT;")
            if "s3_error" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN s3_error TEXT;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guideline_profiles (
                    document_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    profile_status TEXT NOT NULL,
                    profile_version TEXT NOT NULL,
                    profile_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_documents_workspace_status ON documents(workspace_id, status);"
            )
            conn.commit()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> CatalogueRecord:
        return CatalogueRecord(
            document_id=row["document_id"],
            workspace_key=row["workspace_id"],
            original_filename=row["original_filename"],
            content_hash=row["content_hash"],
            mime_type=row["mime_type"],
            file_size=row["file_size"],
            storage_path=row["storage_path"],
            status=DocumentStatus(row["status"]),
            embedding_model=row["embedding_model"],
            embedding_dimensions=row["embedding_dimensions"],
            chunk_count=row["chunk_count"],
            profile_status=row["profile_status"] if "profile_status" in row.keys() else None,
            bucket=row["bucket"] if "bucket" in row.keys() else None,
            object_key=row["object_key"] if "object_key" in row.keys() else None,
            storage_state=(
                StorageState(row["storage_state"])
                if "storage_state" in row.keys() and row["storage_state"]
                else None
            ),
            local_storage_path=row["local_storage_path"] if "local_storage_path" in row.keys() else None,
            local_error=row["local_error"] if "local_error" in row.keys() else None,
            s3_error=row["s3_error"] if "s3_error" in row.keys() else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            error_message=row["error_message"],
        )

    def get_by_id(self, document_id: str) -> Optional[CatalogueRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def get_by_hash(self, workspace_id: Optional[str], content_hash: str) -> Optional[CatalogueRecord]:
        ws_key = normalize_workspace_id(workspace_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE workspace_id = ? AND content_hash = ?",
                (ws_key, content_hash),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def list_documents(self, workspace_id: Optional[str] = None) -> list[CatalogueRecord]:
        with self._lock, self._connect() as conn:
            if workspace_id is not None:
                ws_key = normalize_workspace_id(workspace_id)
                rows = conn.execute(
                    "SELECT * FROM documents WHERE workspace_id = ? ORDER BY created_at DESC",
                    (ws_key,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM documents ORDER BY created_at DESC"
                ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def create_or_get_existing(
        self,
        *,
        document_id: str,
        workspace_id: Optional[str],
        original_filename: str,
        content_hash: str,
        mime_type: str,
        file_size: int,
        storage_path: str,
        bucket: Optional[str] = None,
        object_key: Optional[str] = None,
        storage_state: Optional[StorageState] = None,
        local_storage_path: Optional[str] = None,
        local_error: Optional[str] = None,
        s3_error: Optional[str] = None,
    ) -> tuple[CatalogueRecord, bool]:
        """Atomically insert a new UPLOADED record or return existing duplicate in the same workspace.

        Returns (record, created_new). If a prior record with the same hash exists and is
        not FAILED, returns (existing, False). If it was FAILED, resets it for retry and returns (record, True).
        """
        ws_key = normalize_workspace_id(workspace_id)
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM documents WHERE workspace_id = ? AND content_hash = ?",
                (ws_key, content_hash),
            ).fetchone()
            if existing is not None:
                rec = self._row_to_record(existing)
                if rec.status == DocumentStatus.FAILED:
                    conn.execute(
                        """
                        UPDATE documents
                        SET original_filename = ?, mime_type = ?, file_size = ?, storage_path = ?,
                            bucket = ?, object_key = ?, storage_state = ?, local_storage_path = ?,
                            local_error = ?, s3_error = ?, status = ?, chunk_count = 0,
                            error_message = NULL, updated_at = ?
                        WHERE document_id = ?
                        """,
                        (
                            original_filename,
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
                            rec.document_id,
                        ),
                    )
                    conn.commit()
                    updated = conn.execute(
                        "SELECT * FROM documents WHERE document_id = ?",
                        (rec.document_id,),
                    ).fetchone()
                    return self._row_to_record(updated), True
                return rec, False

            try:
                conn.execute(
                    """
                    INSERT INTO documents (
                        document_id, workspace_id, original_filename, content_hash,
                        mime_type, file_size, storage_path, bucket, object_key,
                        storage_state, local_storage_path, local_error, s3_error, status,
                        embedding_model, embedding_dimensions, chunk_count,
                        created_at, updated_at, error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, NULL)
                    """,
                    (
                        document_id,
                        ws_key,
                        original_filename,
                        content_hash,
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
                        now,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT * FROM documents WHERE workspace_id = ? AND content_hash = ?",
                    (ws_key, content_hash),
                ).fetchone()
                if row is None:
                    raise
                return self._row_to_record(row), False

            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            return self._row_to_record(row), True

    def update_storage_metadata(
        self,
        document_id: str,
        *,
        storage_state: StorageState,
        storage_path: Optional[str] = None,
        bucket: Optional[str] = None,
        local_storage_path: Optional[str] = None,
        local_error: Optional[str] = None,
        s3_error: Optional[str] = None,
    ) -> Optional[CatalogueRecord]:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE documents
                SET storage_state = ?,
                    storage_path = COALESCE(?, storage_path),
                    bucket = COALESCE(?, bucket),
                    local_storage_path = COALESCE(?, local_storage_path),
                    local_error = ?,
                    s3_error = ?,
                    updated_at = ?
                WHERE document_id = ?
                """,
                (
                    storage_state.value,
                    storage_path,
                    bucket,
                    local_storage_path,
                    local_error,
                    s3_error,
                    _utc_now(),
                    document_id,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def update_storage_ref(
        self,
        document_id: str,
        *,
        storage_path: str,
        bucket: Optional[str],
        object_key: str,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE documents SET storage_path = ?, bucket = ?, object_key = ?, updated_at = ? WHERE document_id = ?",
                (storage_path, bucket, object_key, _utc_now(), document_id),
            )
            conn.commit()

    def mark_processing(self, document_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE documents SET status = ?, error_message = NULL, updated_at = ? WHERE document_id = ?",
                (DocumentStatus.PROCESSING.value, _utc_now(), document_id),
            )
            conn.commit()

    def mark_indexed(
        self,
        document_id: str,
        *,
        embedding_model: str,
        embedding_dimensions: int,
        chunk_count: int,
    ) -> CatalogueRecord:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE documents
                SET status = ?, embedding_model = ?, embedding_dimensions = ?,
                    chunk_count = ?, error_message = NULL, updated_at = ?
                WHERE document_id = ?
                """,
                (
                    DocumentStatus.INDEXED.value,
                    embedding_model,
                    embedding_dimensions,
                    chunk_count,
                    now,
                    document_id,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            return self._row_to_record(row)

    def mark_failed(self, document_id: str, error_message: str) -> CatalogueRecord:
        now = _utc_now()
        safe_err = error_message[:500]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE documents
                SET status = ?, error_message = ?, updated_at = ?
                WHERE document_id = ?
                """,
                (DocumentStatus.FAILED.value, safe_err, now, document_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            return self._row_to_record(row)

    def mark_deleting(self, document_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE documents SET status = ?, updated_at = ? WHERE document_id = ?",
                (DocumentStatus.DELETING.value, _utc_now(), document_id),
            )
            conn.commit()

    def delete_record(self, document_id: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM guideline_profiles WHERE document_id = ?", (document_id,))
            cur = conn.execute(
                "DELETE FROM documents WHERE document_id = ?",
                (document_id,),
            )
            conn.commit()
            return cur.rowcount > 0

    def save_profile(self, profile: GuidelineFormatProfile) -> None:
        now = _utc_now()
        ws_key = normalize_workspace_id(profile.workspace_id)
        payload = profile.model_dump_json()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO guideline_profiles (
                    document_id, workspace_id, content_hash, profile_status,
                    profile_version, profile_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    workspace_id = excluded.workspace_id,
                    content_hash = excluded.content_hash,
                    profile_status = excluded.profile_status,
                    profile_version = excluded.profile_version,
                    profile_json = excluded.profile_json,
                    updated_at = excluded.updated_at
                """,
                (
                    profile.document_id,
                    ws_key,
                    profile.content_hash,
                    profile.profile_status.value,
                    profile.profile_version,
                    payload,
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE documents SET profile_status = ?, updated_at = ? WHERE document_id = ?",
                (profile.profile_status.value, now, profile.document_id),
            )
            conn.commit()

    def get_profile(self, document_id: str) -> Optional[GuidelineFormatProfile]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT profile_json FROM guideline_profiles WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            if row is None:
                return None
            return GuidelineFormatProfile.model_validate_json(row["profile_json"])

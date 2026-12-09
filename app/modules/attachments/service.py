"""Service layer for conversation-scoped general chat attachments."""
import hashlib
import logging
from pathlib import Path
import re
import threading
from typing import Optional

from app.modules.attachments.schemas import (
    AttachmentListResponse,
    DeleteAttachmentResponse,
    DocumentCitationReference,
    UploadAttachmentResult,
)
from app.modules.attachments.store import AttachmentCatalogue, AttachmentVectorStore
from app.modules.knowledge.config import KnowledgeConfig, normalize_workspace_id
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.ingestion.chunker import chunk_segments
from app.modules.knowledge.ingestion.parsers import parse_document
from app.modules.knowledge.ingestion.validator import (
    ATTACHMENT_ALLOWED_EXTENSIONS,
    DocumentValidationError,
    validate_upload,
)
from app.modules.knowledge.retrieval.retriever import DocumentNotFoundError, WorkspaceIsolationError
from app.modules.knowledge.schemas import DocumentStatus, StorageState
from app.modules.knowledge.storage.file_store import DocumentFileStore, sanitize_filename
from app.modules.knowledge.storage.object_store import (
    DualObjectStore,
    ObjectStorageError,
    ObjectStore,
    build_attachment_object_key,
    create_object_store_from_env,
)
from app.observability import generate_uuid7

logger = logging.getLogger(__name__)


class AttachmentService:
    """Handles upload, deduplication, indexing, and retrieval for chat attachments."""

    def __init__(
        self,
        config: Optional[KnowledgeConfig] = None,
        catalogue: Optional[AttachmentCatalogue] = None,
        file_store: Optional[DocumentFileStore] = None,
        vector_store: Optional[AttachmentVectorStore] = None,
        embedder: Optional[GeminiEmbedder] = None,
        object_store: Optional[ObjectStore] = None,
    ):
        self.config = config or KnowledgeConfig.from_env()
        self.catalogue = catalogue or AttachmentCatalogue()
        self.file_store = file_store or DocumentFileStore(self.config.data_dir / "attachments")
        self._object_store = object_store
        self._vector_store = vector_store
        self._embedder = embedder
        self._ingest_lock = threading.Lock()

    @property
    def object_store(self) -> ObjectStore:
        if self._object_store is None:
            self._object_store = create_object_store_from_env(self.config.data_dir / "attachments")
        return self._object_store

    @property
    def vector_store(self) -> AttachmentVectorStore:
        if self._vector_store is None:
            self._vector_store = AttachmentVectorStore(
                persist_directory=self.config.chroma_persist_directory,
                collection_name="chat_attachments_v1",
            )
        return self._vector_store

    @property
    def embedder(self) -> GeminiEmbedder:
        if self._embedder is None:
            self._embedder = GeminiEmbedder(
                model=self.config.gemini_embedding_model,
                dimensions=self.config.gemini_embedding_dimensions,
            )
        return self._embedder

    def upload_attachment(
        self,
        *,
        filename: str,
        content_type: Optional[str],
        content: bytes,
        conversation_id: str,
        thread_id: str,
        workspace_id: Optional[str] = None,
    ) -> UploadAttachmentResult:
        validated = validate_upload(
            filename=filename,
            content_type=content_type,
            content=content,
            max_upload_bytes=self.config.max_upload_bytes,
            allowed_extensions=ATTACHMENT_ALLOWED_EXTENSIONS,
        )
        safe_name = sanitize_filename(validated.original_filename)
        content_hash = hashlib.sha256(validated.content).hexdigest()
        candidate_id = generate_uuid7()

        with self._ingest_lock:
            existing = self.catalogue.get_by_hash(
                conversation_id=conversation_id,
                workspace_id=workspace_id,
                content_hash=content_hash,
            )
            if existing is not None and existing.status != DocumentStatus.FAILED:
                if (
                    isinstance(self.object_store, DualObjectStore)
                    and existing.object_key
                    and existing.storage_state in (StorageState.LOCAL_ONLY, StorageState.S3_ONLY)
                ):
                    missing = "s3" if existing.storage_state == StorageState.LOCAL_ONLY else "local"
                    try:
                        ref = self.object_store.put_missing_copy(
                            object_key=existing.object_key,
                            content=validated.content,
                            content_type=validated.mime_type,
                            target_backend=missing,
                        )
                        repaired = self.catalogue.update_storage_metadata(
                            existing.attachment_id,
                            storage_state=StorageState.BOTH_AVAILABLE,
                            storage_path=ref.storage_path if missing == "s3" else existing.storage_path,
                            bucket=ref.bucket if missing == "s3" else existing.bucket,
                            local_storage_path=ref.storage_path if missing == "local" else existing.local_storage_path,
                            local_error=None,
                            s3_error=None,
                        )
                        if repaired is not None:
                            existing = repaired
                    except Exception as exc:
                        err_msg = str(exc)
                        repaired = self.catalogue.update_storage_metadata(
                            existing.attachment_id,
                            storage_state=existing.storage_state,
                            local_error=err_msg if missing == "local" else existing.local_error,
                            s3_error=err_msg if missing == "s3" else existing.s3_error,
                        )
                        if repaired is not None:
                            existing = repaired
                return UploadAttachmentResult(
                    attachment=existing.to_response(),
                    duplicate=True,
                    message=f"'{existing.original_filename}' is already attached to this conversation.",
                )

            target_id = existing.attachment_id if existing is not None else candidate_id
            obj_key = build_attachment_object_key(workspace_id, conversation_id, target_id, safe_name)
            if isinstance(self.object_store, DualObjectStore):
                dual_res = self.object_store.put_bytes_dual(
                    object_key=obj_key,
                    content=validated.content,
                    content_type=validated.mime_type,
                )
                storage_path = dual_res.storage_path
                bucket = dual_res.bucket
                object_key = dual_res.object_key
                storage_state = dual_res.storage_state
                local_storage_path = dual_res.local_storage_path
                local_error = dual_res.local_error
                s3_error = dual_res.s3_error
            else:
                stored_ref = self.object_store.put_bytes(
                    object_key=obj_key,
                    content=validated.content,
                    content_type=validated.mime_type,
                )
                storage_path = stored_ref.storage_path
                bucket = stored_ref.bucket
                object_key = stored_ref.object_key
                storage_state = (
                    StorageState.LOCAL_ONLY
                    if getattr(self.object_store, "provider", "local") == "local"
                    else StorageState.S3_ONLY
                )
                local_storage_path = stored_ref.storage_path if storage_state == StorageState.LOCAL_ONLY else None
                local_error = None
                s3_error = None

            record, should_ingest = self.catalogue.create_or_get_existing(
                attachment_id=target_id,
                conversation_id=conversation_id,
                thread_id=thread_id,
                workspace_id=workspace_id,
                original_filename=safe_name,
                file_type=validated.extension,
                mime_type=validated.mime_type,
                file_size=len(validated.content),
                content_hash=content_hash,
                storage_path=storage_path,
                bucket=bucket,
                object_key=object_key,
                storage_state=storage_state,
                local_storage_path=local_storage_path,
                local_error=local_error,
                s3_error=s3_error,
            )
            if not should_ingest:
                if object_key != record.object_key:
                    self.object_store.delete_object(object_key=object_key, bucket=bucket)
                return UploadAttachmentResult(
                    attachment=record.to_response(),
                    duplicate=True,
                    message=f"'{record.original_filename}' is already attached to this conversation.",
                )

        self.catalogue.mark_processing(record.attachment_id)
        try:
            segments = parse_document(validated.extension, validated.content, safe_name)
            chunks = chunk_segments(
                document_id=record.attachment_id,
                segments=segments,
                chunk_size_tokens=self.config.chunk_size_tokens,
                chunk_overlap_tokens=self.config.chunk_overlap_tokens,
            )
            if not chunks:
                raise DocumentValidationError(f"No readable content extracted from '{safe_name}'.")

            vectors = self.embedder.embed_documents([c.text for c in chunks])
            self.vector_store.delete_attachment_chunks(record.attachment_id)
            self.vector_store.upsert_chunks(
                attachment_id=record.attachment_id,
                conversation_id=conversation_id,
                workspace_id=workspace_id,
                original_filename=safe_name,
                file_type=validated.extension,
                content_hash=content_hash,
                embedding_model=self.embedder.model,
                embedding_dimensions=self.embedder.dimensions,
                chunks=chunks,
                embeddings=vectors,
            )

            indexed = self.catalogue.mark_indexed(
                record.attachment_id,
                chunk_count=len(chunks),
                embedding_model=self.embedder.model,
                embedding_dimensions=self.embedder.dimensions,
            )
            msg = f"Attached '{safe_name}' ({len(chunks)} chunks)."
            if indexed.storage_state in (StorageState.LOCAL_ONLY, StorageState.S3_ONLY) and isinstance(
                self.object_store, DualObjectStore
            ):
                msg = (
                    f"Attached '{safe_name}' ({len(chunks)} chunks); "
                    f"dual storage partial ({indexed.storage_state.value})."
                )
            return UploadAttachmentResult(
                attachment=indexed.to_response(),
                duplicate=False,
                message=msg,
            )
        except Exception as exc:
            try:
                self.vector_store.delete_attachment_chunks(record.attachment_id)
            except Exception:
                pass
            if record.object_key:
                try:
                    self.object_store.delete_object(object_key=record.object_key, bucket=record.bucket)
                except Exception:
                    pass
            self.catalogue.mark_failed(record.attachment_id, str(exc))
            raise

    def list_attachments(
        self,
        *,
        conversation_id: str,
        workspace_id: Optional[str] = None,
    ) -> AttachmentListResponse:
        records = self.catalogue.list_for_conversation(
            conversation_id=conversation_id,
            workspace_id=workspace_id,
        )
        items = [r.to_response() for r in records]
        return AttachmentListResponse(attachments=items, total=len(items))

    def delete_attachment(
        self,
        *,
        attachment_id: str,
        conversation_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> DeleteAttachmentResponse:
        record = self.catalogue.get_by_id(attachment_id)
        if record is None:
            raise DocumentNotFoundError(f"Attachment '{attachment_id}' not found.")
        if conversation_id is not None and record.conversation_id != conversation_id:
            raise WorkspaceIsolationError("Attachment does not belong to this conversation.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError("Attachment does not belong to this workspace.")

        self.vector_store.delete_attachment_chunks(attachment_id)
        if record.object_key:
            if isinstance(self.object_store, DualObjectStore):
                del_res = self.object_store.delete_dual(object_key=record.object_key, bucket=record.bucket)
                if not del_res.fully_deleted:
                    self.catalogue.update_storage_metadata(
                        attachment_id,
                        storage_state=StorageState.DELETE_PENDING,
                        local_error=del_res.local_error,
                        s3_error=del_res.s3_error,
                    )
                    raise ObjectStorageError(
                        f"Partial deletion for attachment '{attachment_id}': "
                        f"local_deleted={del_res.local_deleted}, s3_deleted={del_res.s3_deleted}"
                    )
            else:
                self.object_store.delete_object(object_key=record.object_key, bucket=record.bucket)
        else:
            self.file_store.delete_file(record.storage_path)
        self.catalogue.delete_record(attachment_id)
        return DeleteAttachmentResponse(
            attachment_id=attachment_id,
            deleted=True,
            message=f"Removed attachment '{record.original_filename}'.",
        )

    def download_attachment(
        self,
        *,
        attachment_id: str,
        conversation_id: str,
        workspace_id: Optional[str] = None,
    ) -> tuple[bytes, str, str]:
        record = self.catalogue.get_by_id(attachment_id)
        if record is None:
            raise DocumentNotFoundError(f"Attachment '{attachment_id}' not found.")
        if record.conversation_id != conversation_id:
            raise WorkspaceIsolationError("Attachment does not belong to this conversation.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError("Attachment does not belong to this workspace.")
        if not record.object_key:
            raise ObjectStorageError(f"Attachment '{attachment_id}' has no stored object key.")
        if isinstance(self.object_store, DualObjectStore):
            data, _ = self.object_store.get_bytes_with_fallback(
                object_key=record.object_key,
                bucket=record.bucket,
                expected_hash=record.content_hash,
            )
        else:
            data = self.object_store.get_bytes(object_key=record.object_key, bucket=record.bucket)
        return data, record.original_filename, record.mime_type

    def recover_storage(
        self,
        *,
        attachment_id: str,
        conversation_id: str,
        workspace_id: Optional[str] = None,
    ):
        """Recover a partially stored dual-storage attachment by copying from the verified copy."""
        record = self.catalogue.get_by_id(attachment_id)
        if record is None:
            raise DocumentNotFoundError(f"Attachment '{attachment_id}' not found.")
        if record.conversation_id != conversation_id:
            raise WorkspaceIsolationError("Attachment does not belong to this conversation.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError("Attachment does not belong to this workspace.")
        if not isinstance(self.object_store, DualObjectStore):
            return record.to_response()
        if not record.object_key:
            raise ObjectStorageError(f"Attachment '{attachment_id}' has no stored object key.")
        if record.storage_state == StorageState.BOTH_AVAILABLE:
            return record.to_response()

        source_pref = "local" if record.storage_state == StorageState.LOCAL_ONLY else "s3"
        missing_target = "s3" if source_pref == "local" else "local"
        data, _ = self.object_store.get_bytes_with_fallback(
            object_key=record.object_key,
            bucket=record.bucket,
            expected_hash=record.content_hash,
            preferred_backend=source_pref,
        )
        ref = self.object_store.put_missing_copy(
            object_key=record.object_key,
            content=data,
            content_type=record.mime_type,
            target_backend=missing_target,
        )
        updated = self.catalogue.update_storage_metadata(
            attachment_id,
            storage_state=StorageState.BOTH_AVAILABLE,
            storage_path=ref.storage_path if missing_target == "s3" else record.storage_path,
            bucket=ref.bucket if missing_target == "s3" else record.bucket,
            local_storage_path=ref.storage_path if missing_target == "local" else record.local_storage_path,
            local_error=None,
            s3_error=None,
        )
        return (updated or record).to_response()

    def get_presigned_download_url(
        self,
        *,
        attachment_id: str,
        conversation_id: str,
        workspace_id: Optional[str] = None,
        expires_in: int = 300,
    ) -> dict[str, object]:
        record = self.catalogue.get_by_id(attachment_id)
        if record is None:
            raise DocumentNotFoundError(f"Attachment '{attachment_id}' not found.")
        if record.conversation_id != conversation_id:
            raise WorkspaceIsolationError("Attachment does not belong to this conversation.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError("Attachment does not belong to this workspace.")
        if not record.object_key:
            raise ObjectStorageError(f"Attachment '{attachment_id}' has no stored object key.")
        url = self.object_store.generate_presigned_url(
            object_key=record.object_key,
            bucket=record.bucket,
            expires_in=expires_in,
            filename=record.original_filename,
        )
        return {
            "attachment_id": attachment_id,
            "url": url,
            "expires_in": max(30, min(int(expires_in), 3600)),
        }

    def retrieve_for_conversation(
        self,
        *,
        question: str,
        conversation_id: str,
        workspace_id: Optional[str] = None,
        top_k: int = 6,
    ) -> tuple[list[dict], list[DocumentCitationReference]]:
        indexed = self.catalogue.list_for_conversation(
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            status_filter=DocumentStatus.INDEXED,
        )
        if not indexed:
            return [], []

        q_lower = question.lower()
        named_ids = [
            att.attachment_id
            for att in indexed
            if att.original_filename.lower() in q_lower
            or bool(
                re.search(
                    rf"(?<![a-z0-9]){re.escape(Path(att.original_filename).stem.lower())}(?![a-z0-9])",
                    q_lower,
                )
            )
        ]
        target_ids = named_ids if named_ids else [att.attachment_id for att in indexed]

        q_vec = self.embedder.embed_query(question)
        hits = self.vector_store.query_conversation(
            query_embedding=q_vec,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            attachment_ids=target_ids,
            top_k=top_k,
        )

        # If multiple attachments exist and user asked to compare / summarize all, ensure coverage across attachments
        if not named_ids and len(indexed) > 1 and len(hits) > 0:
            seen_att = {h["attachment_id"] for h in hits}
            for att in indexed:
                if att.attachment_id not in seen_att:
                    extra = self.vector_store.query_conversation(
                        query_embedding=q_vec,
                        conversation_id=conversation_id,
                        workspace_id=workspace_id,
                        attachment_ids=[att.attachment_id],
                        top_k=2,
                    )
                    hits.extend(extra)

        citations: list[DocumentCitationReference] = []
        for idx, h in enumerate(hits, start=1):
            loc = h.get("source_location") or (
                f"Page {h['page_number']}" if h.get("page_number") is not None else f"Chunk {h.get('chunk_index', 0) + 1}"
            )
            citations.append(
                DocumentCitationReference(
                    citation_id=f"D-{idx:02d}",
                    attachment_id=h["attachment_id"],
                    original_filename=h["original_filename"],
                    section=h.get("section_path") or h.get("section_title"),
                    location=loc,
                    chunk_id=h["chunk_id"],
                    excerpt=str(h.get("text") or "")[:360],
                )
            )
        return hits, citations


attachment_service = AttachmentService()

"""Service layer for guideline ingestion, lifecycle management, and retrieval."""
import hashlib
import logging
import threading
from typing import Optional

from app.modules.knowledge.config import KnowledgeConfig, normalize_workspace_id
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.ingestion.chunker import chunk_segments
from app.modules.knowledge.ingestion.parsers import parse_document
from app.modules.knowledge.ingestion.validator import DocumentValidationError, validate_upload
from app.modules.knowledge.profiles import GuidelineFormatProfile, extract_format_profile
from app.modules.knowledge.retrieval.retriever import (
    DocumentNotFoundError,
    KnowledgeRetriever,
    WorkspaceIsolationError,
)
from app.modules.knowledge.schemas import (
    DeleteDocumentResponse,
    DocumentListResponse,
    DocumentResponse,
    DocumentStatus,
    RetrieveResponse,
    StorageState,
    UploadDocumentResponse,
)
from app.modules.knowledge.storage.catalogue import DocumentCatalogue
from app.modules.knowledge.storage.chroma_store import ChunkRecord, ChromaVectorStore
from app.modules.knowledge.storage.file_store import DocumentFileStore, sanitize_filename
from app.modules.knowledge.storage.object_store import (
    DualObjectStore,
    ObjectStorageError,
    ObjectStore,
    build_guideline_object_key,
    create_object_store_from_env,
)
from app.observability import generate_uuid7

logger = logging.getLogger(__name__)


class KnowledgeService:
    """Orchestrates guideline upload, deduplication, indexing, deletion, and retrieval."""

    def __init__(
        self,
        config: Optional[KnowledgeConfig] = None,
        catalogue: Optional[DocumentCatalogue] = None,
        file_store: Optional[DocumentFileStore] = None,
        vector_store: Optional[ChromaVectorStore] = None,
        embedder: Optional[GeminiEmbedder] = None,
        object_store: Optional[ObjectStore] = None,
    ):
        self.config = config or KnowledgeConfig.from_env()
        self.catalogue = catalogue or DocumentCatalogue(self.config.sqlite_path)
        self.file_store = file_store or DocumentFileStore(self.config.documents_dir)
        self._object_store = object_store
        self._vector_store = vector_store
        self._embedder = embedder
        self._ingest_lock = threading.Lock()

    @property
    def object_store(self) -> ObjectStore:
        if self._object_store is None:
            self._object_store = create_object_store_from_env(self.config.documents_dir)
        return self._object_store

    @property
    def vector_store(self) -> ChromaVectorStore:
        if self._vector_store is None:
            self._vector_store = ChromaVectorStore(
                persist_directory=self.config.chroma_persist_directory,
                collection_name=self.config.chroma_collection_name,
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

    @property
    def retriever(self) -> KnowledgeRetriever:
        return KnowledgeRetriever(
            catalogue=self.catalogue,
            vector_store=self.vector_store,
            embedder=self.embedder,
            default_top_k=self.config.retrieval_top_k,
        )

    def upload_document(
        self,
        *,
        filename: str,
        content_type: Optional[str],
        content: bytes,
        workspace_id: Optional[str] = None,
    ) -> UploadDocumentResponse:
        validated = validate_upload(
            filename=filename,
            content_type=content_type,
            content=content,
            max_upload_bytes=self.config.max_upload_bytes,
        )
        safe_name = sanitize_filename(validated.original_filename)
        content_hash = hashlib.sha256(validated.content).hexdigest()
        candidate_id = generate_uuid7()

        with self._ingest_lock:
            existing = self.catalogue.get_by_hash(workspace_id, content_hash)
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
                            existing.document_id,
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
                            existing.document_id,
                            storage_state=existing.storage_state,
                            local_error=err_msg if missing == "local" else existing.local_error,
                            s3_error=err_msg if missing == "s3" else existing.s3_error,
                        )
                        if repaired is not None:
                            existing = repaired
                logger.info(
                    "Duplicate guideline detected (document_id=%s, status=%s)",
                    existing.document_id,
                    existing.status.value,
                )
                return UploadDocumentResponse(
                    document=existing.to_response(),
                    duplicate=True,
                    message=f"Duplicate document detected; returning existing guideline '{existing.original_filename}'.",
                )

            target_id = existing.document_id if existing is not None else candidate_id
            obj_key = build_guideline_object_key(workspace_id, target_id, safe_name)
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
                document_id=target_id,
                workspace_id=workspace_id,
                original_filename=safe_name,
                content_hash=content_hash,
                mime_type=validated.mime_type,
                file_size=len(validated.content),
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
                return UploadDocumentResponse(
                    document=record.to_response(),
                    duplicate=True,
                    message=f"Duplicate document detected; returning existing guideline '{record.original_filename}'.",
                )

        # Ingest outside the coarse lock while catalogue row is UPLOADED/PROCESSING
        self.catalogue.mark_processing(record.document_id)
        try:
            segments = parse_document(validated.extension, validated.content, safe_name)
            profile = extract_format_profile(
                segments=segments,
                original_filename=safe_name,
                document_id=record.document_id,
                workspace_id=workspace_id,
                content_hash=content_hash,
            )
            chunks = chunk_segments(
                document_id=record.document_id,
                segments=segments,
                chunk_size_tokens=self.config.chunk_size_tokens,
                chunk_overlap_tokens=self.config.chunk_overlap_tokens,
            )
            if not chunks:
                raise DocumentValidationError(f"No indexable chunks produced from '{safe_name}'.")

            vectors = self.embedder.embed_documents([c.text for c in chunks])
            chunk_records = [
                ChunkRecord(
                    chunk_id=c.chunk_id,
                    document_id=record.document_id,
                    workspace_id=record.workspace_key,
                    chunk_index=c.chunk_index,
                    original_filename=safe_name,
                    text=c.text,
                    embedding=vec,
                    page_number=c.page_number,
                    section_title=c.section_title,
                    section_path=c.section_path,
                    source_location=c.source_location,
                    content_hash=content_hash,
                    embedding_model=self.embedder.model,
                    embedding_dimensions=self.embedder.dimensions,
                )
                for c, vec in zip(chunks, vectors)
            ]

            # Clean any stale chunks before upserting (safe for retries)
            self.vector_store.delete_document_chunks(record.document_id)
            self.vector_store.upsert_chunks(chunk_records)

            self.catalogue.save_profile(profile)
            indexed_rec = self.catalogue.mark_indexed(
                record.document_id,
                embedding_model=self.embedder.model,
                embedding_dimensions=self.embedder.dimensions,
                chunk_count=len(chunk_records),
            )
            logger.info(
                "Indexed guideline document_id=%s chunks=%d model=%s dims=%d",
                indexed_rec.document_id,
                indexed_rec.chunk_count,
                indexed_rec.embedding_model,
                indexed_rec.embedding_dimensions or 0,
            )
            msg = f"Guideline '{safe_name}' indexed successfully ({len(chunk_records)} chunks)."
            if indexed_rec.storage_state in (StorageState.LOCAL_ONLY, StorageState.S3_ONLY) and isinstance(
                self.object_store, DualObjectStore
            ):
                msg = (
                    f"Guideline '{safe_name}' indexed ({len(chunk_records)} chunks); "
                    f"dual storage partial ({indexed_rec.storage_state.value})."
                )
            return UploadDocumentResponse(
                document=indexed_rec.to_response(),
                duplicate=False,
                message=msg,
            )
        except Exception as exc:
            logger.warning(
                "Guideline ingestion failed for document_id=%s: %s",
                record.document_id,
                type(exc).__name__,
            )
            try:
                self.vector_store.delete_document_chunks(record.document_id)
            except Exception:
                pass
            if record.object_key:
                try:
                    self.object_store.delete_object(object_key=record.object_key, bucket=record.bucket)
                except Exception:
                    pass
            self.catalogue.mark_failed(record.document_id, str(exc))
            raise

    def list_documents(self, workspace_id: Optional[str] = None) -> DocumentListResponse:
        records = self.catalogue.list_documents(workspace_id=workspace_id)
        docs = [r.to_response() for r in records]
        return DocumentListResponse(documents=docs, total=len(docs))

    def get_document(
        self,
        document_id: str,
        workspace_id: Optional[str] = None,
    ) -> DocumentResponse:
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError(
                f"Guideline document '{document_id}' does not belong to the active workspace."
            )
        return record.to_response()

    def delete_document(
        self,
        document_id: str,
        workspace_id: Optional[str] = None,
    ) -> DeleteDocumentResponse:
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError(
                f"Guideline document '{document_id}' does not belong to the active workspace."
            )

        self.catalogue.mark_deleting(document_id)
        try:
            self.vector_store.delete_document_chunks(document_id)
        except Exception as exc:
            self.catalogue.mark_failed(document_id, f"Vector cleanup failed: {exc}")
            raise

        if record.object_key:
            if isinstance(self.object_store, DualObjectStore):
                del_res = self.object_store.delete_dual(object_key=record.object_key, bucket=record.bucket)
                if not del_res.fully_deleted:
                    self.catalogue.update_storage_metadata(
                        document_id,
                        storage_state=StorageState.DELETE_PENDING,
                        local_error=del_res.local_error,
                        s3_error=del_res.s3_error,
                    )
                    raise ObjectStorageError(
                        f"Partial deletion for guideline '{document_id}': "
                        f"local_deleted={del_res.local_deleted}, s3_deleted={del_res.s3_deleted}"
                    )
            else:
                self.object_store.delete_object(object_key=record.object_key, bucket=record.bucket)
        else:
            self.file_store.delete_file(record.storage_path)
        self.catalogue.delete_record(document_id)
        return DeleteDocumentResponse(
            document_id=document_id,
            deleted=True,
            message=f"Guideline '{record.original_filename}' deleted.",
        )

    def download_document(
        self,
        document_id: str,
        workspace_id: Optional[str] = None,
    ) -> tuple[bytes, str, str]:
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError(
                f"Guideline document '{document_id}' does not belong to the active workspace."
            )
        if not record.object_key:
            raise ObjectStorageError(f"Guideline '{document_id}' has no stored object key.")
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
        document_id: str,
        workspace_id: Optional[str] = None,
    ) -> DocumentResponse:
        """Recover a partially stored dual-storage guideline by copying from the verified copy."""
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError(
                f"Guideline document '{document_id}' does not belong to the active workspace."
            )
        if not isinstance(self.object_store, DualObjectStore):
            return record.to_response()
        if not record.object_key:
            raise ObjectStorageError(f"Guideline '{document_id}' has no stored object key.")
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
            document_id,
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
        document_id: str,
        workspace_id: Optional[str] = None,
        expires_in: int = 300,
    ) -> dict[str, object]:
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError(
                f"Guideline document '{document_id}' does not belong to the active workspace."
            )
        if not record.object_key:
            raise ObjectStorageError(f"Guideline '{document_id}' has no stored object key.")
        url = self.object_store.generate_presigned_url(
            object_key=record.object_key,
            bucket=record.bucket,
            expires_in=expires_in,
            filename=record.original_filename,
        )
        return {
            "document_id": document_id,
            "url": url,
            "expires_in": max(30, min(int(expires_in), 3600)),
        }

    def get_document_profile(
        self,
        document_id: str,
        workspace_id: Optional[str] = None,
    ) -> GuidelineFormatProfile:
        record = self.catalogue.get_by_id(document_id)
        if record is None:
            raise DocumentNotFoundError(f"Guideline document '{document_id}' was not found.")
        if workspace_id is not None and record.workspace_key != normalize_workspace_id(workspace_id):
            raise WorkspaceIsolationError(
                f"Guideline document '{document_id}' does not belong to the active workspace."
            )
        profile = self.catalogue.get_profile(document_id)
        if profile is None:
            raise DocumentNotFoundError(f"Format profile for guideline '{document_id}' was not found.")
        return profile

    def retrieve(
        self,
        *,
        question: str,
        document_id: str,
        workspace_id: Optional[str] = None,
        top_k: Optional[int] = None,
    ) -> RetrieveResponse:
        return self.retriever.retrieve(
            question=question,
            document_id=document_id,
            workspace_id=workspace_id,
            top_k=top_k,
        )


knowledge_service = KnowledgeService()

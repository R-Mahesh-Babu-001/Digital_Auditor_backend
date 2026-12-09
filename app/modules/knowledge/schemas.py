"""Pydantic schemas for the Knowledge / RAG API."""
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field


class DocumentStatus(str, Enum):
    UPLOADED = "UPLOADED"
    PROCESSING = "PROCESSING"
    INDEXED = "INDEXED"
    FAILED = "FAILED"
    DELETING = "DELETING"


class StorageState(str, Enum):
    PENDING = "PENDING"
    LOCAL_ONLY = "LOCAL_ONLY"
    S3_ONLY = "S3_ONLY"
    BOTH_AVAILABLE = "BOTH_AVAILABLE"
    FAILED = "FAILED"
    DELETE_PENDING = "DELETE_PENDING"


class DocumentResponse(BaseModel):
    document_id: str
    workspace_id: Optional[str] = None
    document_type: str = "guideline"
    original_filename: str
    content_hash: str
    mime_type: str
    file_size: int
    bucket: Optional[str] = None
    object_key: Optional[str] = None
    storage_state: Optional[StorageState] = None
    local_storage_path: Optional[str] = None
    local_error: Optional[str] = None
    s3_error: Optional[str] = None
    status: DocumentStatus
    embedding_model: Optional[str] = None
    embedding_dimensions: Optional[int] = None
    chunk_count: int = 0
    profile_status: Optional[str] = None
    created_at: str
    updated_at: str
    error_message: Optional[str] = None


class UploadDocumentResponse(BaseModel):
    document: DocumentResponse
    duplicate: bool = False
    message: str


class DocumentListResponse(BaseModel):
    documents: list[DocumentResponse]
    total: int


class DeleteDocumentResponse(BaseModel):
    document_id: str
    deleted: bool
    message: str


class RetrieveRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    document_id: str = Field(..., min_length=1)
    workspace_id: Optional[str] = None
    top_k: Optional[int] = Field(default=None, ge=1, le=20)


class RetrievedChunk(BaseModel):
    chunk_id: str
    document_id: str
    original_filename: str
    text: str
    page_number: Optional[int] = None
    section_title: Optional[str] = None
    section_path: Optional[str] = None
    source_location: Optional[str] = None
    chunk_index: int
    distance: Optional[float] = None


class CitationReference(BaseModel):
    citation_id: str
    document_id: str
    original_filename: str
    section: Optional[str] = None
    location: str
    chunk_id: str
    excerpt: str


class EvidenceCitationReference(BaseModel):
    citation_id: str
    url: str
    page_title: Optional[str] = None
    finding_id: Optional[str] = None
    category: Optional[str] = None
    evidence_ref: str
    observed_value: str
    capture_context: str = "Playwright crawl & deterministic analyzer"


class RetrieveResponse(BaseModel):
    document_id: str
    original_filename: str
    workspace_id: Optional[str] = None
    chunks: list[RetrievedChunk]
    total_chunks: int

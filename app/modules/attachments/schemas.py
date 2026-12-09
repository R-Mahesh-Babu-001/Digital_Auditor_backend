"""Pydantic schemas for General Chat Attachments (distinct from Guidelines)."""
from typing import Optional
from pydantic import BaseModel

from app.modules.knowledge.schemas import DocumentStatus, StorageState


class ChatAttachmentResponse(BaseModel):
    attachment_id: str
    conversation_id: str
    thread_id: str
    workspace_id: Optional[str] = None
    document_type: str = "chat_attachment"
    original_filename: str
    file_type: str
    mime_type: str
    file_size: int
    content_hash: str
    bucket: Optional[str] = None
    object_key: Optional[str] = None
    storage_state: Optional[StorageState] = None
    local_storage_path: Optional[str] = None
    local_error: Optional[str] = None
    s3_error: Optional[str] = None
    status: DocumentStatus
    chunk_count: int = 0
    embedding_model: Optional[str] = None
    embedding_dimensions: Optional[int] = None
    created_at: str
    updated_at: str
    error_message: Optional[str] = None


class UploadAttachmentResult(BaseModel):
    attachment: ChatAttachmentResponse
    duplicate: bool = False
    message: str


class UploadAttachmentsResponse(BaseModel):
    results: list[UploadAttachmentResult]
    uploaded_count: int


class AttachmentListResponse(BaseModel):
    attachments: list[ChatAttachmentResponse]
    total: int


class DeleteAttachmentResponse(BaseModel):
    attachment_id: str
    deleted: bool
    message: str


class DocumentCitationReference(BaseModel):
    citation_id: str
    attachment_id: str
    original_filename: str
    section: Optional[str] = None
    location: str
    chunk_id: str
    excerpt: str

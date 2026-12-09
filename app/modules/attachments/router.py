"""Thin FastAPI router for General Chat Attachments."""
import asyncio
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response

from app.modules.attachments.schemas import (
    AttachmentListResponse,
    DeleteAttachmentResponse,
    UploadAttachmentsResponse,
)
from app.modules.attachments.service import attachment_service
from app.modules.auth import AuthenticatedUser, Role, get_current_user, require_roles
from app.modules.auth.dependencies import assert_workspace_access, rate_limit
from app.modules.conversations.store import conversation_store
from app.modules.knowledge.embeddings.gemini_embedder import EmbeddingServiceError
from app.modules.knowledge.ingestion.validator import DocumentValidationError
from app.modules.knowledge.retrieval.retriever import DocumentNotFoundError, WorkspaceIsolationError
from app.modules.knowledge.storage.chroma_store import VectorStoreUnavailableError
from app.modules.knowledge.storage.file_store import sanitize_filename
from app.modules.knowledge.storage.object_store import ObjectStorageError
from app.observability import ensure_thread_id

router = APIRouter(prefix="/api/attachments", tags=["attachments"])


def _check_conv(conversation_id: Optional[str], user: AuthenticatedUser) -> None:
    if not conversation_id:
        return
    try:
        conversation_store.check_conversation_access(
            conversation_id,
            user.user_id,
            is_admin=(user.role == Role.ADMIN),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post(
    "/upload",
    response_model=UploadAttachmentsResponse,
    dependencies=[Depends(rate_limit("attachments_upload", 25, 60))],
)
async def upload_chat_attachments(
    files: list[UploadFile] = File(...),
    conversation_id: str = Form(...),
    thread_id: Optional[str] = Form(default=None),
    workspace_id: Optional[str] = Form(default=None),
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR, Role.REVIEWER)),
):
    """Upload one or more general chat documents attached strictly to the current conversation (non-blocking)."""
    assert_workspace_access(user, workspace_id, auto_provision=user.role in (Role.ADMIN, Role.AUDITOR))
    _check_conv(conversation_id, user)
    tid = ensure_thread_id(thread_id)
    conversation_store.ensure_conversation(
        conversation_id=conversation_id,
        thread_id=tid,
        workspace_id=workspace_id,
        user_id=user.user_id,
    )
    results = []
    try:
        for f in files:
            content = await f.read()
            res = await asyncio.to_thread(
                attachment_service.upload_attachment,
                filename=f.filename or "document",
                content_type=f.content_type,
                content=content,
                conversation_id=conversation_id,
                thread_id=tid,
                workspace_id=workspace_id,
            )
            results.append(res)
        return UploadAttachmentsResponse(results=results, uploaded_count=len(results))
    except DocumentValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EmbeddingServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except VectorStoreUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("", response_model=AttachmentListResponse)
def list_chat_attachments(
    conversation_id: str = Query(...),
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List general chat attachments belonging to a conversation."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    _check_conv(conversation_id, user)
    return attachment_service.list_attachments(
        conversation_id=conversation_id,
        workspace_id=workspace_id,
    )


@router.get("/{attachment_id}/download")
async def download_chat_attachment(
    attachment_id: str,
    conversation_id: str = Query(...),
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Download an attached chat document after conversation and workspace validation."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    _check_conv(conversation_id, user)
    try:
        data, filename, mime = await asyncio.to_thread(
            attachment_service.download_attachment,
            attachment_id=attachment_id,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
        )
        safe_fn = sanitize_filename(filename).replace('"', "").replace("\r", "").replace("\n", "")
        return Response(
            content=data,
            media_type=mime or "application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{safe_fn}"'},
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/{attachment_id}/presigned-url")
def get_attachment_presigned_url(
    attachment_id: str,
    conversation_id: str = Query(...),
    workspace_id: Optional[str] = Query(default=None),
    expires_in: int = Query(default=300, ge=30, le=3600),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Generate a temporary S3 presigned download URL after conversation and workspace validation."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    _check_conv(conversation_id, user)
    try:
        return attachment_service.get_presigned_download_url(
            attachment_id=attachment_id,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            expires_in=expires_in,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=400 if "only available" in str(exc) else 502, detail=str(exc)) from exc


@router.delete("/{attachment_id}", response_model=DeleteAttachmentResponse)
async def delete_chat_attachment(
    attachment_id: str,
    conversation_id: Optional[str] = Query(default=None),
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Delete a chat attachment, its file, and its ChromaDB chunks."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    _check_conv(conversation_id, user)
    try:
        return await asyncio.to_thread(
            attachment_service.delete_attachment,
            attachment_id=attachment_id,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except VectorStoreUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

"""Thin FastAPI router for Knowledge / Guideline RAG endpoints."""
import asyncio
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response

from app.modules.auth import AuthenticatedUser, Role, get_current_user, require_roles
from app.modules.auth.dependencies import assert_workspace_access, rate_limit
from app.modules.auth.store import auth_store
from app.modules.knowledge.embeddings.gemini_embedder import EmbeddingServiceError
from app.modules.knowledge.ingestion.validator import DocumentValidationError
from app.modules.knowledge.profiles import GuidelineFormatProfile
from app.modules.knowledge.retrieval.retriever import (
    DocumentNotFoundError,
    DocumentNotIndexedError,
    WorkspaceIsolationError,
)
from app.modules.knowledge.schemas import (
    DeleteDocumentResponse,
    DocumentListResponse,
    DocumentResponse,
    RetrieveRequest,
    RetrieveResponse,
    UploadDocumentResponse,
)
from app.modules.knowledge.services.knowledge_service import knowledge_service
from app.modules.knowledge.storage.chroma_store import VectorStoreUnavailableError
from app.modules.knowledge.storage.file_store import sanitize_filename
from app.modules.knowledge.storage.object_store import ObjectStorageError

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


@router.post(
    "/upload",
    response_model=UploadDocumentResponse,
    dependencies=[Depends(rate_limit("knowledge_upload", 20, 60))],
)
async def upload_guideline(
    file: UploadFile = File(...),
    workspace_id: Optional[str] = Form(default=None),
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Upload, validate, deduplicate, embed, and index a guideline document (non-blocking)."""
    assert_workspace_access(user, workspace_id, auto_provision=True)
    try:
        content = await file.read()
        return await asyncio.to_thread(
            knowledge_service.upload_document,
            filename=file.filename or "document",
            content_type=file.content_type,
            content=content,
            workspace_id=workspace_id,
        )
    except DocumentValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EmbeddingServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except VectorStoreUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/documents", response_model=DocumentListResponse)
def list_guidelines(
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List guideline documents, scoped to an authorized workspace."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
        return knowledge_service.list_documents(workspace_id=workspace_id)

    res = knowledge_service.list_documents(workspace_id=None)
    if user.role == Role.ADMIN:
        return res
    owned_ws_ids = {ws["workspace_id"] for ws in auth_store.list_workspaces(user)}
    filtered = [
        d for d in res.documents
        if d.workspace_id is None or d.workspace_id in owned_ws_ids
    ]
    return DocumentListResponse(documents=filtered, total=len(filtered))


@router.get("/documents/{document_id}", response_model=DocumentResponse)
def get_guideline(
    document_id: str,
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get metadata and indexing status for a single guideline document."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    try:
        doc = knowledge_service.get_document(document_id=document_id, workspace_id=workspace_id)
        if doc.workspace_id:
            assert_workspace_access(user, doc.workspace_id, auto_provision=False)
        return doc
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/documents/{document_id}/profile", response_model=GuidelineFormatProfile)
def get_guideline_profile(
    document_id: str,
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get the structured Format Profile extracted for a guideline document."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    try:
        doc = knowledge_service.get_document(document_id=document_id, workspace_id=workspace_id)
        if doc.workspace_id:
            assert_workspace_access(user, doc.workspace_id, auto_provision=False)
        return knowledge_service.get_document_profile(document_id=document_id, workspace_id=workspace_id)
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/documents/{document_id}/download")
async def download_guideline(
    document_id: str,
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Download the original guideline document after workspace validation."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    try:
        doc = await asyncio.to_thread(
            knowledge_service.get_document, document_id=document_id, workspace_id=workspace_id
        )
        if doc.workspace_id:
            assert_workspace_access(user, doc.workspace_id, auto_provision=False)
        data, filename, mime = await asyncio.to_thread(
            knowledge_service.download_document,
            document_id=document_id,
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


@router.get("/documents/{document_id}/presigned-url")
def get_guideline_presigned_url(
    document_id: str,
    workspace_id: Optional[str] = Query(default=None),
    expires_in: int = Query(default=300, ge=30, le=3600),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Generate a temporary S3 presigned download URL after workspace validation."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    try:
        doc = knowledge_service.get_document(document_id=document_id, workspace_id=workspace_id)
        if doc.workspace_id:
            assert_workspace_access(user, doc.workspace_id, auto_provision=False)
        return knowledge_service.get_presigned_download_url(
            document_id=document_id,
            workspace_id=workspace_id,
            expires_in=expires_in,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=400 if "only available" in str(exc) else 502, detail=str(exc)) from exc


@router.delete("/documents/{document_id}", response_model=DeleteDocumentResponse)
async def delete_guideline(
    document_id: str,
    workspace_id: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Delete a guideline document, its file, and all its vector chunks."""
    if workspace_id is not None:
        assert_workspace_access(user, workspace_id, auto_provision=False)
    try:
        doc = await asyncio.to_thread(
            knowledge_service.get_document, document_id=document_id, workspace_id=workspace_id
        )
        if doc.workspace_id:
            assert_workspace_access(user, doc.workspace_id, auto_provision=False)
        return await asyncio.to_thread(
            knowledge_service.delete_document,
            document_id=document_id,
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


@router.post(
    "/retrieve",
    response_model=RetrieveResponse,
    dependencies=[Depends(rate_limit("knowledge_retrieve", 60, 60))],
)
def retrieve_guideline_chunks(
    request: RetrieveRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Retrieve relevant chunks exclusively from the selected guideline document."""
    if request.workspace_id is not None:
        assert_workspace_access(user, request.workspace_id, auto_provision=False)
    try:
        doc = knowledge_service.get_document(document_id=request.document_id, workspace_id=request.workspace_id)
        if doc.workspace_id:
            assert_workspace_access(user, doc.workspace_id, auto_provision=False)
        return knowledge_service.retrieve(
            question=request.question,
            document_id=request.document_id,
            workspace_id=request.workspace_id,
            top_k=request.top_k,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DocumentNotIndexedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EmbeddingServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except VectorStoreUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ObjectStorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

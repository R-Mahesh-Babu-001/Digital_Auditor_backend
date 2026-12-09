"""FastAPI router for persisted conversation history, management, and audit artifacts."""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.modules.auth import AuthenticatedUser, Role, get_current_user, require_roles
from app.modules.auth.dependencies import assert_workspace_access
from app.modules.conversations.store import conversation_store

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


class ConversationUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=160)
    workspace_id: Optional[str] = None


@router.get("")
def list_conversations(user: AuthenticatedUser = Depends(get_current_user)):
    """List conversations belonging to the authenticated user (or all for ADMIN)."""
    items = conversation_store.list_conversations(
        user_id=user.user_id,
        is_admin=(user.role == Role.ADMIN),
    )
    return {"conversations": items, "total": len(items)}


@router.get("/{conversation_id}/history")
def get_conversation_history(
    conversation_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Return persisted messages and audit artifacts for a conversation."""
    try:
        conversation_store.check_conversation_access(
            conversation_id,
            user.user_id,
            is_admin=(user.role == Role.ADMIN),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    messages = conversation_store.get_messages(conversation_id)
    audits = conversation_store.get_audit_artifacts(conversation_id)
    return {
        "conversation_id": conversation_id,
        "messages": messages,
        "audits": audits,
        "total_messages": len(messages),
        "total_audits": len(audits),
    }


@router.patch("/{conversation_id}")
def update_conversation(
    conversation_id: str,
    request: ConversationUpdateRequest,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR, Role.REVIEWER)),
):
    """Rename or move a conversation owned by the authenticated user."""
    try:
        conversation_store.check_conversation_access(
            conversation_id,
            user.user_id,
            is_admin=(user.role == Role.ADMIN),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    if request.workspace_id is not None:
        assert_workspace_access(user, request.workspace_id, auto_provision=False)
        conversation_store.move_conversation(conversation_id, request.workspace_id or None)
    if request.title is not None:
        conversation_store.rename_conversation(conversation_id, request.title)

    conv = conversation_store.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"conversation": conv}


@router.delete("/{conversation_id}")
def delete_conversation(
    conversation_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Delete a conversation and its messages/audits owned by the authenticated user."""
    try:
        conversation_store.check_conversation_access(
            conversation_id,
            user.user_id,
            is_admin=(user.role == Role.ADMIN),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    deleted = conversation_store.delete_conversation(conversation_id)
    return {"deleted": deleted, "conversation_id": conversation_id}

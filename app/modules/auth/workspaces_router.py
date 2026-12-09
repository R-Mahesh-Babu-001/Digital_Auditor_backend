"""FastAPI router for user-owned workspaces (/api/workspaces)."""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.modules.auth.dependencies import assert_workspace_access, get_current_user, require_roles
from app.modules.auth.models import AuthenticatedUser, Role
from app.modules.auth.store import auth_store

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


class WorkspaceCreateRequest(BaseModel):
    workspace_id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)


class WorkspaceUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)


@router.get("")
def list_workspaces(user: AuthenticatedUser = Depends(get_current_user)):
    """List workspaces owned by the authenticated user (or all for ADMIN)."""
    items = auth_store.list_workspaces(user)
    return {"workspaces": items, "total": len(items)}


@router.post("")
def create_workspace(
    request: WorkspaceCreateRequest,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Create a new workspace owned by the authenticated user."""
    if request.workspace_id and auth_store.get_workspace(request.workspace_id.strip()):
        raise HTTPException(status_code=409, detail="Workspace ID already exists.")
    ws = auth_store.create_workspace(
        owner_user_id=user.user_id,
        name=request.name,
        description=request.description,
        workspace_id=request.workspace_id,
    )
    return {"workspace": ws}


@router.patch("/{workspace_id}")
def update_workspace(
    workspace_id: str,
    request: WorkspaceUpdateRequest,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Rename or update a workspace owned by the user."""
    assert_workspace_access(user, workspace_id, auto_provision=False)
    updated = auth_store.update_workspace(
        workspace_id=workspace_id,
        name=request.name,
        description=request.description,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    return {"workspace": updated}


@router.delete("/{workspace_id}")
def delete_workspace(
    workspace_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Delete a workspace owned by the user."""
    assert_workspace_access(user, workspace_id, auto_provision=False)
    deleted = auth_store.delete_workspace(workspace_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    return {"deleted": True, "workspace_id": workspace_id}

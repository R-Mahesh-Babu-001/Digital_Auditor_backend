"""Pydantic schemas for authentication and workspace management."""
from typing import Optional
from pydantic import BaseModel, Field

from app.modules.auth.models import Role


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str = Field(default="Audit User", min_length=1, max_length=120)
    role: Optional[Role] = None


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=10)


class UserProfileResponse(BaseModel):
    user_id: str
    email: str
    full_name: str
    role: Role
    is_active: bool = True
    created_at: Optional[str] = None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserProfileResponse


class LogoutResponse(BaseModel):
    logged_out: bool
    message: str

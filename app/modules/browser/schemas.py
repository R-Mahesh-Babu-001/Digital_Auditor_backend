"""Schemas for browser module."""
from typing import Optional
from pydantic import BaseModel, Field


class BrowserOpenRequest(BaseModel):
    url: str = Field(..., description="Target website URL to open (HTTP or HTTPS)")


class BrowserOpenResponse(BaseModel):
    session_id: str
    requested_url: str
    final_url: str
    page_title: str
    status: str
    screenshot: str  # Base64 data URI (data:image/jpeg;base64,...)
    http_status: Optional[int] = None
    error: Optional[str] = None


class BrowserScreenshotResponse(BaseModel):
    session_id: str
    current_url: str
    page_title: str
    status: str
    screenshot: str
    captured_at: str


class BrowserCloseResponse(BaseModel):
    session_id: str
    status: str
    message: str


class BrowserSessionStatus(BaseModel):
    session_id: str
    current_url: str
    page_title: str
    status: str
    created_at: str
    last_active_at: str

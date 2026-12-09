"""
Typed schemas and contracts for the project-wide Shared RAG infrastructure.

These models are intentionally independent of any specific agent (Main Orchestrator,
Digital Audit Agent, or future specialist agents) so any agent or backend service
can ingest, query, and assemble context through a single stable contract.
"""
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class KnowledgeScope(str, Enum):
    """Access-control and logical namespace scope for shared RAG documents."""

    USER = "user"
    WORKSPACE = "workspace"
    CONVERSATION_ATTACHMENT = "conversation_attachment"
    PROJECT = "project"
    AGENT = "agent"
    GUIDELINE = "guideline"


class KnowledgeDocument(BaseModel):
    """Normalized representation of an ingested document across any knowledge scope."""

    document_id: str
    title: str
    original_filename: str
    scope: KnowledgeScope = KnowledgeScope.WORKSPACE
    user_id: Optional[str] = None
    workspace_id: Optional[str] = None
    conversation_id: Optional[str] = None
    agent_id: Optional[str] = None
    content_hash: str
    mime_type: str = "text/plain"
    file_size: int = 0
    chunk_count: int = 0
    status: str = "INDEXED"
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievedChunkItem(BaseModel):
    """A single retrieved vector chunk with provenance metadata and similarity distance."""

    chunk_id: str
    document_id: str
    original_filename: str
    text: str
    scope: KnowledgeScope = KnowledgeScope.WORKSPACE
    page_number: Optional[int] = None
    section_title: Optional[str] = None
    section_path: Optional[str] = None
    source_location: Optional[str] = None
    chunk_index: int = 0
    distance: Optional[float] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievalRequest(BaseModel):
    """
    Canonical retrieval request consumed by SharedRAGService.

    Every retrieval enforces explicit access-control filters (`user_id`, `workspace_id`,
    `conversation_id`, `document_id`, `scope`, `agent_id`) so user-private or
    workspace-isolated documents cannot leak across boundaries.
    """

    query: str = Field(..., min_length=1, max_length=4000)
    scope: KnowledgeScope = KnowledgeScope.WORKSPACE
    user_id: Optional[str] = None
    workspace_id: Optional[str] = None
    conversation_id: Optional[str] = None
    document_id: Optional[str] = None
    document_ids: Optional[list[str]] = None
    agent_id: Optional[str] = None
    top_k: int = Field(default=5, ge=1, le=50)
    include_context_block: bool = True


class RetrievalResult(BaseModel):
    """Structured retrieval output returned to agents and backend services."""

    query: str
    scope: KnowledgeScope
    chunks: list[RetrievedChunkItem] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    context_text: str = ""
    total_hits: int = 0
    namespace: str = "shared_knowledge_v1"

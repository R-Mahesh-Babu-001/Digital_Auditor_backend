"""
Typed multi-agent and shared-RAG contracts for Digital Audit Copilot.

Defines explicit parent-child delegation boundaries so the Main Orchestrator never
blindly passes its entire parent state to specialist subgraphs.
"""
from typing import Any, Optional
from pydantic import BaseModel, Field

from app.knowledge.schemas.knowledge_models import (
    KnowledgeDocument,
    KnowledgeScope,
    RetrievalRequest,
    RetrievalResult,
)


class AgentMetadata(BaseModel):
    """Descriptive and operational metadata for a registered specialist agent."""

    agent_id: str = Field(..., min_length=1)
    agent_name: str = Field(..., min_length=1)
    description: str
    capabilities: list[str] = Field(default_factory=list)
    input_schema: str = "AgentTask"
    output_schema: str = "AgentResult"
    enabled: bool = True
    version: str = "1.0.0"


class AgentTask(BaseModel):
    """Explicitly mapped task payload sent from Main Orchestrator to a specialist subgraph."""

    task_id: str
    agent_id: str
    user_id: Optional[str] = None
    workspace_id: Optional[str] = None
    conversation_id: str
    thread_id: str
    message_id: Optional[str] = None
    assistant_message_id: Optional[str] = None
    question: str
    guideline_id: Optional[str] = None
    audit_run_id: Optional[str] = None
    mode: str = "chat"
    validated_url: Optional[str] = None
    conversation_history: list[dict[str, Any]] = Field(default_factory=list)
    rolling_summary: Optional[str] = None
    audit_artifacts: list[dict[str, Any]] = Field(default_factory=list)
    retrieved_context: Optional[str] = None
    shared_citations: list[dict[str, Any]] = Field(default_factory=list)


class DelegationRequest(BaseModel):
    """Orchestrator delegation envelope wrapping target agent and mapped task."""

    target_agent_id: str
    detected_intent: str
    task: AgentTask


class AgentResult(BaseModel):
    """Structured output returned by any specialist subgraph to the Main Orchestrator."""

    agent_id: str
    status: str = "completed"  # "completed" | "failed"
    answer: str = ""
    intent: Optional[str] = None
    guideline_id: Optional[str] = None
    guideline_filename: Optional[str] = None
    sources: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    document_citations: list[dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None


__all__ = [
    "AgentMetadata",
    "AgentResult",
    "AgentTask",
    "DelegationRequest",
    "KnowledgeDocument",
    "KnowledgeScope",
    "RetrievalRequest",
    "RetrievalResult",
]

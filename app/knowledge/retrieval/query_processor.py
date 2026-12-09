"""Query normalization and access-policy validation for shared retrieval."""
from app.knowledge.schemas.knowledge_models import KnowledgeScope, RetrievalRequest


def normalize_retrieval_query(raw_query: str) -> str:
    """Normalize whitespace and validate that retrieval queries are non-empty."""
    cleaned = " ".join((raw_query or "").split()).strip()
    if not cleaned:
        raise ValueError("Retrieval query cannot be empty.")
    return cleaned


def validate_retrieval_access(request: RetrievalRequest) -> None:
    """
    Enforce scope-specific access boundaries before executing vector similarity search.

    - USER scope requires `user_id` so user-private documents never leak across users.
    - CONVERSATION_ATTACHMENT scope requires `conversation_id`.
    - GUIDELINE scope requires `document_id`.
    """
    if request.scope == KnowledgeScope.USER and not request.user_id:
        raise PermissionError("USER-scoped retrieval requires an authenticated user_id.")
    if request.scope == KnowledgeScope.CONVERSATION_ATTACHMENT and not request.conversation_id:
        raise PermissionError("CONVERSATION_ATTACHMENT retrieval requires a conversation_id.")
    if request.scope == KnowledgeScope.GUIDELINE and not request.document_id:
        raise ValueError("GUIDELINE retrieval requires a document_id.")

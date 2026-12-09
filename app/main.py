from contextlib import asynccontextmanager
import logging
import os
from typing import Literal, Optional
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.observability import configure_langsmith, ensure_thread_id

configure_langsmith()

from app.agents.orchestrator import run_orchestrator
from app.modules.attachments import attachments_router
from app.modules.attachments.schemas import DocumentCitationReference
from app.modules.audit import audit_router
from app.modules.auth import AuthenticatedUser, Role, auth_router, require_roles, workspaces_router
from app.modules.auth.dependencies import assert_workspace_access, rate_limit
from app.modules.browser import browser_router, browser_manager
from app.modules.conversations import conversations_router
from app.modules.conversations.store import conversation_store
from app.modules.crawler import crawler_router, crawl_manager
from app.modules.knowledge import knowledge_router
from app.modules.knowledge.embeddings.gemini_embedder import EmbeddingServiceError
from app.modules.knowledge.retrieval.retriever import (
    DocumentNotFoundError,
    DocumentNotIndexedError,
    WorkspaceIsolationError,
)
from app.modules.knowledge.schemas import CitationReference
from app.modules.knowledge.storage.chroma_store import VectorStoreUnavailableError

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    logger.info("Starting Digital Audit Copilot Backend...")
    interrupted_audits, interrupted_crawls = conversation_store.mark_interrupted_executions()
    if interrupted_audits or interrupted_crawls:
        logger.warning(
            "Marked %d audit_runs and %d crawl_sessions as interrupted after restart.",
            interrupted_audits,
            interrupted_crawls,
        )
    yield
    # Shutdown actions
    logger.info("Shutting down Digital Audit Copilot Backend...")
    await browser_manager.cleanup_all()
    await crawl_manager.cleanup_all()


app = FastAPI(
    title="Digital Audit Copilot",
    description="AI-powered Digital Audit Backend",
    version="1.0.0",
    lifespan=lifespan,
)

_cors_raw = os.getenv(
    "CORS_ALLOWED_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173,http://127.0.0.1:4173",
)
_cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip() and o.strip() != "*"]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
    )

# Register Auth, Workspaces, Browser, Crawler, Audit, Knowledge & Conversations Routers
app.include_router(auth_router)
app.include_router(workspaces_router)
app.include_router(browser_router)
app.include_router(crawler_router)
app.include_router(audit_router)
app.include_router(knowledge_router)
app.include_router(conversations_router)
app.include_router(attachments_router)


class ChatSourceReference(BaseModel):
    chunk_id: str
    document_id: str
    original_filename: str
    page_number: Optional[int] = None
    section_title: Optional[str] = None
    section_path: Optional[str] = None
    source_location: Optional[str] = None
    chunk_index: int
    distance: Optional[float] = None


# Request structure
class AuditRequest(BaseModel):
    question: str
    thread_id: Optional[str] = None
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    guideline_id: Optional[str] = None
    workspace_id: Optional[str] = None
    audit_run_id: Optional[str] = None
    mode: Literal["chat", "audit"] = "chat"


# Response structure
class AuditResponse(BaseModel):
    answer: str
    thread_id: str
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    guideline_id: Optional[str] = None
    intent: Optional[str] = None
    requires_url: bool = False
    validated_url: Optional[str] = None
    sources: list[ChatSourceReference] = []
    citations: list[CitationReference] = []
    document_citations: list[DocumentCitationReference] = []


@app.get("/")
def home():
    return {
        "message": "Welcome to Digital Audit Copilot Backend"
    }


@app.get("/health")
def health_check():
    return {
        "status": "running"
    }


@app.post(
    "/api/audit/chat",
    response_model=AuditResponse,
    dependencies=[Depends(rate_limit("audit_chat", 40, 60))],
)
def audit_chat(
    request: AuditRequest,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR, Role.REVIEWER)),
):
    assert_workspace_access(
        user,
        request.workspace_id,
        auto_provision=user.role in (Role.ADMIN, Role.AUDITOR),
    )
    if request.conversation_id:
        try:
            conversation_store.check_conversation_access(
                request.conversation_id,
                user.user_id,
                is_admin=(user.role == Role.ADMIN),
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    tid = ensure_thread_id(request.thread_id)
    try:
        result = run_orchestrator(
            request.question,
            thread_id=tid,
            guideline_id=request.guideline_id,
            workspace_id=request.workspace_id,
            conversation_id=request.conversation_id,
            message_id=request.message_id,
            audit_run_id=request.audit_run_id,
            user_id=user.user_id,
            mode=request.mode,
        )

        return {
            "answer": result["answer"],
            "thread_id": tid,
            "conversation_id": result.get("conversation_id"),
            "message_id": result.get("message_id"),
            "guideline_id": result.get("guideline_id"),
            "intent": result.get("intent"),
            "requires_url": bool(result.get("requires_url", False)),
            "validated_url": result.get("validated_url"),
            "sources": result.get("sources") or [],
            "citations": result.get("citations") or [],
            "document_citations": result.get("document_citations") or [],
        }

    except DocumentNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except WorkspaceIsolationError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except DocumentNotIndexedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except EmbeddingServiceError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except VectorStoreUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception:

        logger.exception("AI Agent execution failed")

        raise HTTPException(
            status_code=502,
            detail="AI agent execution failed. Check backend terminal logs."
        )

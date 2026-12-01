from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app.agents.audit_agent import run_audit_agent
from app.modules.audit import audit_router
from app.modules.browser import browser_router, browser_manager
from app.modules.crawler import crawler_router, crawl_manager

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    logger.info("Starting Digital Audit Copilot Backend...")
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

# Register Browser, Crawler & Audit Module Routers
app.include_router(browser_router)
app.include_router(crawler_router)
app.include_router(audit_router)


# Request structure
class AuditRequest(BaseModel):
    question: str


# Response structure
class AuditResponse(BaseModel):
    answer: str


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


@app.post("/api/audit/chat", response_model=AuditResponse)
def audit_chat(request: AuditRequest):

    try:
        answer = run_audit_agent(request.question)

        return {
            "answer": answer
        }

    except Exception as e:

        logger.exception("AI Agent execution failed")

        raise HTTPException(
            status_code=502,
            detail="AI agent execution failed. Check backend terminal logs."
        )

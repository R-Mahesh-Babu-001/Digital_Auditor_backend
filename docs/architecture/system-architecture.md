# System Architecture — Digital Audit Copilot

## 1. High-Level Overview

Digital Audit Copilot is split into two independent repositories:
- **Frontend (`digital-audit-frontend/`):** React 19 + TypeScript + Vite SPA with `localStorage` workspace/conversation state, live Split View browser stream viewer, and `/` slash-command guideline selector.
- **Backend (`digital-audit-backend/`):** Python 3.14 FastAPI application combining:
  - **LangGraph + Gemini (`app/agents/audit_agent.py`):** General digital audit Q&A and guideline-grounded RAG chat.
  - **Knowledge / RAG (`app/modules/knowledge/`):** Document ingestion, SQLite catalogue, Gemini Embedding 2, and ChromaDB persistent vector storage.
  - **Crawler (`app/modules/crawler/`):** Headed Playwright Chromium inside per-crawl Xvfb virtual displays with FFmpeg `x11grab` MJPEG live streaming and BFS page discovery.
  - **Browser (`app/modules/browser/`):** SSRF guard (`validate_url_security`, `is_ip_forbidden`) and fallback headless Chromium preview.
  - **Audit Engine (`app/modules/audit/`):** 12-category deterministic analyzers (`axe-core`, security headers, CWV, SEO, network observation) and 17-section Markdown report builder with Gemini Executive Summary.
  - **Observability (`app/observability/`):** Non-blocking LangSmith tracing, UUID v7 thread IDs, and provider-reported token usage accumulation.

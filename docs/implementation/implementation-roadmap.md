# Implementation Roadmap — Digital Audit Copilot (RAG & Docker)

## Completed Milestones

- **Phase 0 — Repository Inspection:** Inspected backend (`FastAPI`, `LangGraph`, `Playwright`, `Xvfb`, `FFmpeg`, `LangSmith`), frontend (`React 19`, `Vite`, `TypeScript`), and existing tests.
- **Phase 1 — Architecture & Packaging:** Added `pyproject.toml` and `uv.lock` for Python 3.14; structured `app/modules/knowledge/` (`router.py`, `schemas.py`, `config.py`, `services/`, `ingestion/`, `embeddings/`, `storage/`, `retrieval/`).
- **Phase 2 — Document Catalogue:** Implemented SQLite `DocumentCatalogue` with `UNIQUE(workspace_id, content_hash)` and explicit lifecycle states (`UPLOADED`, `PROCESSING`, `INDEXED`, `FAILED`, `DELETING`).
- **Phase 3 — Document Ingestion:** Implemented file validation (extension, MIME, signature, 10 MB limit, corrupt/empty/encrypted checks) and isolated parsers for PDF, DOCX, TXT, Markdown, CSV, and JSON, plus section-aware `RecursiveCharacterTextSplitter` chunking.
- **Phase 4 — Gemini Embeddings:** Integrated `gemini-embedding-2` (768 dimensions) via `google-genai` SDK with separate `RETRIEVAL_DOCUMENT` and `RETRIEVAL_QUERY` task types and dimension validation.
- **Phase 5 — ChromaDB Storage:** Implemented `ChromaVectorStore` (`guideline_chunks_v1`) with deterministic chunk IDs and strict `workspace_id` + `document_id` filtering.
- **Phase 6 — Retrieval Service:** Implemented `KnowledgeRetriever` with catalogue validation, status verification, and differentiated error handling.
- **Phase 7 — LangGraph Integration:** Extended `audit_agent.py` `StateGraph` with conditional `retrieve_guideline` node and prompt-injection-resistant RAG prompt; updated `POST /api/audit/chat` with optional `guideline_id` and `workspace_id` while preserving backward compatibility.
- **Phase 8 — Frontend Integration:** Created `src/modules/guidelines/`, connected `UploadGuidelinesModal` to `/api/knowledge/*`, added `/` slash-command dropdown with keyboard/mouse navigation and active guideline pill in `PromptDock`, and rendered source references in `ChatMessage`.
- **Phase 9 — Docker Files Created:** Created `digital-audit-backend/Dockerfile`, `digital-audit-backend/.dockerignore`, and root `compose.yaml`.
- **Phase 10 — Automated Tests:** Created `tests/test_knowledge_rag.py` (6/6 passing with mocked embeddings/LLM) and verified frontend `npm run lint` and `npm run build`.
- **Phase 11 — Documentation:** Created RAG architecture, Docker architecture, implementation roadmap, and root `README.md`.

---

## Known Limitations & Remaining Verification

1. **Docker Runtime Verification:** `docker compose build` could not be executed in this environment because `/var/run/docker.sock` returned `permission denied` for the current user. Building and verifying the live container (Playwright, Xvfb, FFmpeg, MJPEG, persistent volume survival) must be run on a host with Docker daemon access.
2. **Live Gemini Embedding 2 Verification:** Unit/integration tests used deterministic mock embeddings because outbound network calls to `generativelanguage.googleapis.com` are blocked by the sandbox policy. Live `gemini-embedding-2` calls should be verified with a valid `GOOGLE_API_KEY`.
3. **Authentication:** Workspace IDs are client-managed in `localStorage`; production multi-tenant deployments will require server-side user authentication and authorization.
4. **Conversational Memory:** Multi-turn conversation memory remains a separate future milestone.

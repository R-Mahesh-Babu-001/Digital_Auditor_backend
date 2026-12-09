# API Reference — Digital Audit Copilot Backend

## Core & Health
- `GET /` — Service welcome message.
- `GET /health` — Health check (`{"status": "running"}`).

## Chat & LangGraph
- `POST /api/audit/chat`
  - Request: `{ "question": str, "thread_id"?: str, "guideline_id"?: str, "workspace_id"?: str }`
  - Response: `{ "answer": str, "thread_id": str, "guideline_id"?: str, "intent"?: str, "sources": ChatSourceReference[], "citations": CitationReference[] }`
  - Errors: `404` (guideline not found), `403` (workspace mismatch), `409` (not indexed), `502` (Gemini/embedding error), `503` (ChromaDB unavailable).

## Knowledge / RAG (`/api/knowledge`)
- `POST /api/knowledge/upload` — `multipart/form-data` (`file`, optional `workspace_id`). Returns `{ document, duplicate, message }`.
- `GET /api/knowledge/documents` — Optional `?workspace_id=...`. Returns `{ documents, total }`.
- `GET /api/knowledge/documents/{document_id}` — Optional `?workspace_id=...`. Returns `DocumentResponse` (includes `profile_status`).
- `GET /api/knowledge/documents/{document_id}/profile` — Optional `?workspace_id=...`. Returns `GuidelineFormatProfile`.
- `DELETE /api/knowledge/documents/{document_id}` — Optional `?workspace_id=...`. Deletes ChromaDB chunks, file, and catalogue record.
- `POST /api/knowledge/retrieve` — `{ "question": str, "document_id": str, "workspace_id"?: str, "top_k"?: int }`. Returns `{ document_id, original_filename, workspace_id, chunks, total_chunks }`.

## Audit Runs (`/api/audit/runs`)
- `POST /api/audit/runs/start` — Start 12-category website audit.
- `GET /api/audit/runs/{audit_id}/status` — Poll audit progress and 17-section Markdown report.
- `POST /api/audit/runs/{audit_id}/cancel` — Cancel active audit.

## Crawler (`/api/crawler`) & Browser (`/api/browser`)
- `POST /api/crawler/start`, `GET /api/crawler/{crawl_id}/status`, `GET /api/crawler/{crawl_id}/stream` (MJPEG), `GET /api/crawler/{crawl_id}/events` (SSE), `POST /api/crawler/{crawl_id}/pause`, `POST /api/crawler/{crawl_id}/resume`, `POST /api/crawler/{crawl_id}/cancel`, `GET /api/crawler/{crawl_id}/pages/{page_id}`.
- `POST /api/browser/open`, `GET /api/browser/{session_id}/screenshot`, `POST /api/browser/{session_id}/close`.

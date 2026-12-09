# Proposed Database Architecture — Digital Audit Copilot

## 1. Entity Relationship Diagram

```mermaid
erDiagram
    AUTH_USERS ||--|| USER_PROFILES : "1:1 id"
    USER_PROFILES ||--o{ WORKSPACES : "owns"
    WORKSPACES ||--o{ WORKSPACE_MEMBERS : "has"
    USER_PROFILES ||--o{ WORKSPACE_MEMBERS : "member of"
    WORKSPACES ||--o{ DOCUMENTS : "contains guidelines"
    DOCUMENTS ||--o| GUIDELINE_PROFILES : "has profile"
    WORKSPACES ||--o{ CONVERSATIONS : "scopes"
    USER_PROFILES ||--o{ CONVERSATIONS : "owns"
    CONVERSATIONS ||--o{ CONVERSATION_MESSAGES : "contains"
    CONVERSATIONS ||--o{ CHAT_ATTACHMENTS : "has"
    CONVERSATIONS ||--o{ AUDIT_RUNS : "triggers"
    AUDIT_RUNS ||--o{ CRAWL_SESSIONS : "executes"
    AUDIT_RUNS ||--o{ AUDIT_FINDINGS : "produces"
    DOCUMENTS ||--o{ AUDIT_RUNS : "guides"
    USER_PROFILES ||--o{ SHARED_KNOWLEDGE_DOCS : "owns"
    WORKSPACES ||--o{ SHARED_KNOWLEDGE_DOCS : "scopes"
    CONVERSATIONS ||--o{ AGENT_EXECUTIONS : "logs"
    AGENT_EXECUTIONS ||--o{ AGENT_EXECUTIONS : "parent-child"
```

---

## 2. Table Responsibilities & Ownership Boundaries

| Table | Purpose | Ownership Boundary |
|---|---|---|
| `user_profiles` | Application user profile, RBAC role (`ADMIN`, `AUDITOR`, `REVIEWER`, `VIEWER`), status | `user_id = auth.uid()` |
| `workspaces` | Audit workspace containers | `owner_user_id` or `workspace_members` |
| `workspace_members` | Explicit workspace membership & per-workspace role | Workspace owner manages; members can read |
| `documents` | Guideline document metadata, Local+S3 `storage_state`, ChromaDB indexing status | `has_workspace_access(workspace_id)` |
| `guideline_profiles` | Extracted formatting/structure profile (`profile_json`) for a guideline | `has_workspace_access(workspace_id)` |
| `shared_knowledge_docs` | Orchestrator Shared RAG metadata (`user`, `workspace`, `project`, `conversation_attachment`) | Scoped by `scope`, `user_id`, `workspace_id` |
| `conversations` | Conversation threads (`thread_id`), titles, rolling summary state | `user_id = auth.uid()` or workspace member |
| `conversation_messages` | Ordered chat turns (`seq`), citations, and `audit_run_id` links | Inherited from owning `conversations` row |
| `chat_attachments` | Conversation-scoped attachment metadata, Local+S3 `storage_state`, indexing status | `user_id = auth.uid()` or workspace member |
| `audit_runs` | Authoritative audit execution status, coverage, findings count, report, usage | `user_id = auth.uid()` or workspace member |
| `crawl_sessions` | Playwright crawl progress, page counters, current URL/depth, pause/error state | `user_id = auth.uid()` or workspace member |
| `audit_findings` | Structured findings (`severity`, `confidence`, `affected_urls`, `evidence_ref`) | `user_id = auth.uid()` or workspace member |
| `agent_executions` | Minimal parent-child delegation log (`MainOrchestrator` -> `digital_audit`) | `user_id = auth.uid()` |

---

## 3. Subsystem Persistence Boundaries

### A. Document Storage (Local Filesystem + AWS S3)
- PostgreSQL stores **only metadata and synchronization state** (`bucket`, `object_key`, `local_storage_path`, `storage_state` enum: `PENDING`, `LOCAL_ONLY`, `S3_ONLY`, `BOTH_AVAILABLE`, `FAILED`, `DELETE_PENDING`, `local_error`, `s3_error`).
- Binary document bytes are **never** stored in PostgreSQL or migrated to Supabase Storage.

### B. RAG & Vector Storage (ChromaDB)
- Vector embeddings remain in **ChromaDB** across three logically isolated collections:
  1. Guideline RAG (`documents`)
  2. Conversation Attachment RAG (`chat_attachments`)
  3. Orchestrator Shared RAG (`shared_knowledge_docs`)
- PostgreSQL stores relational metadata, `content_hash` deduplication keys, `embedding_model`, `embedding_dimensions`, and `chunk_count`.

### C. Conversations, LangGraph & LangSmith
- LangGraph checkpoints (`langgraph_checkpoints`, `langgraph_writes`) and pending audit URL gate state remain managed by the LangGraph checkpointer.
- LLM traces, token latency, and run trees remain in **LangSmith**; `agent_executions` records only lightweight parent-child delegation metadata needed by the application.

### D. Browser & Playwright Execution
- Live browser contexts, Xvfb displays, and MJPEG live streams remain transient in-memory objects in `browser_manager` and `crawl_manager`.
- Only `crawl_sessions` metadata and `audit_runs` results are persisted.

---

## 4. Row Level Security (RLS) Model

1. **RLS enabled on all 13 application tables**; `anon` role has zero table or function privileges.
2. **Non-circular membership helpers**: `public.has_workspace_access(uuid)` and `public.can_write_workspace(uuid)` are `SECURITY DEFINER` SQL functions (`SET search_path = public`) that check workspace ownership, `workspace_members`, and active `ADMIN` status without triggering recursive RLS evaluation.
3. **No permissive `USING (true)` policies**: Every `SELECT`, `INSERT`, `UPDATE`, and `DELETE` policy binds explicitly to `auth.uid()` and/or `has_workspace_access(...)` / `can_write_workspace(...)`.

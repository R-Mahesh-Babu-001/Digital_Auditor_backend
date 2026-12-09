# Existing Schema Analysis — Digital Audit Copilot

**Target Supabase Project Reference:** `amguhydgkynjxlccekap`  
**Target Supabase URL:** `https://amguhydgkynjxlccekap.supabase.co`  
**Inspection Date:** 2026-12-07  

---

## 1. Supabase Project Verification & Access Status

- **Project Reference:** `amguhydgkynjxlccekap`
- **Supabase CLI (`supabase`):** Not installed in the current environment.
- **Supabase MCP Server:** Not configured.
- **PostgreSQL Direct / Pooler URI (`DATABASE_URL` / `SUPABASE_DB_URL`):** Not present in environment or `digital-audit-backend/.env`.
- **Publishable Key Check (Previously Verified in `SUPABASE_SCHEMA_ANALYSIS.md`):** `GET /rest/v1/` with the publishable key returns `401 Unauthorized` (`sb-error-code: UNAUTHORIZED_INVALID_API_KEY_TYPE` — *"Secret API key required"*).

> **Important:** Because no read-only PostgreSQL connection, authenticated Supabase CLI session, or secret key is available, **all live remote Supabase objects (`public.*` tables, indexes, constraints, RLS policies, functions, triggers, and migration history) are marked `NOT VERIFIED`** rather than assumed absent or assumed matching.

---

## 2. Existing Application Persistence Inventory (Verified in Codebase)

The application currently persists state across two SQLite databases, ChromaDB, Local Filesystem + AWS S3, and LangSmith:

1. **SQLite #1 — `data/conversations.sqlite3`**
   - `app/modules/auth/store.py`:
     - `users` (`user_id`, `email`, `full_name`, `password_hash`, `role`, `is_active`, `created_at`, `updated_at`)
     - `revoked_tokens` (`jti`, `user_id`, `expires_at`, `revoked_at`)
     - `workspaces` (`workspace_id`, `owner_user_id`, `name`, `description`, `created_at`, `updated_at`)
   - `app/modules/conversations/store.py`:
     - `conversations` (`conversation_id`, `thread_id`, `workspace_id`, `user_id`, `title`, `rolling_summary`, `last_summarized_seq`, `created_at`, `updated_at`)
     - `conversation_messages` (`message_id`, `conversation_id`, `seq`, `role`, `content`, `message_type`, `guideline_id`, `guideline_filename`, `audit_run_id`, `citations_json`, `evidence_citations_json`, `metadata_json`, `created_at`)
     - `conversation_audits` (`audit_run_id`, `conversation_id`, `thread_id`, `seq`, `target_url`, `audit_status`, `crawl_status`, `discovered_pages`, `audited_pages`, `failed_pages`, `coverage_percent`, `findings_count`, `findings_json`, `report_markdown`, `guideline_id`, `guideline_filename`, `citations_json`, `evidence_citations_json`, `created_at`, `completed_at`)
     - `audit_runs` (`audit_run_id`, `crawl_id`, `user_id`, `workspace_id`, `conversation_id`, `thread_id`, `target_url`, `status`, `progress`, `current_stage`, `discovered_pages`, `audited_pages`, `failed_pages`, `skipped_pages`, `unreached_pages`, `coverage_percent`, `findings_count`, `report_markdown`, `guideline_id`, `guideline_filename`, `citations_json`, `evidence_citations_json`, `usage_json`, `error_message`, `started_at`, `updated_at`, `completed_at`)
     - `crawl_sessions` (`crawl_id`, `audit_run_id`, `user_id`, `workspace_id`, `original_url`, `origin`, `config_json`, `status`, `pages_discovered`, `pages_queued`, `pages_visited`, `pages_succeeded`, `pages_failed`, `pages_skipped`, `current_url`, `current_action`, `current_depth`, `is_paused`, `error_message`, `started_at`, `updated_at`, `completed_at`)
     - `langgraph_checkpoints` & `langgraph_writes` (LangGraph `BaseCheckpointSaver` persistence, including pending audit URL state)

2. **SQLite #2 — `data/knowledge.sqlite3`**
   - `app/modules/knowledge/storage/catalogue.py`:
     - `documents` (`document_id`, `workspace_id`, `original_filename`, `content_hash`, `mime_type`, `file_size`, `storage_path`, `bucket`, `object_key`, `storage_state`, `local_storage_path`, `local_error`, `s3_error`, `status`, `embedding_model`, `embedding_dimensions`, `chunk_count`, `profile_status`, `created_at`, `updated_at`, `error_message`)
     - `guideline_profiles` (`document_id`, `workspace_id`, `content_hash`, `profile_status`, `profile_version`, `profile_json`, `created_at`, `updated_at`)
   - `app/modules/attachments/store.py`:
     - `chat_attachments` (`attachment_id`, `conversation_id`, `thread_id`, `workspace_id`, `original_filename`, `file_type`, `mime_type`, `file_size`, `content_hash`, `storage_path`, `bucket`, `object_key`, `storage_state`, `local_storage_path`, `local_error`, `s3_error`, `status`, `chunk_count`, `embedding_model`, `embedding_dimensions`, `created_at`, `updated_at`, `error_message`)
   - `app/knowledge/services/rag_service.py`:
     - `shared_knowledge_docs` (`document_id`, `title`, `original_filename`, `scope`, `user_id`, `workspace_id`, `conversation_id`, `agent_id`, `content_hash`, `mime_type`, `file_size`, `object_key`, `chunk_count`, `status`, `created_at`, `updated_at`)

3. **Non-Relational Stores (Preserved)**
   - **ChromaDB (`data/chroma/`)**: Vector embeddings across 3 isolated collections (`guidelines`, `chat_attachments_v1`, `shared_knowledge_v1`).
   - **Local FS + AWS S3**: Binary file storage (`data/documents/`, `data/attachments/`, S3 bucket/object_key).
   - **LangSmith**: LLM run traces and thread grouping.
   - **Playwright / Chromium**: Ephemeral live browser contexts and Xvfb/MJPEG streams.

---

## 3. Existing-Schema Reuse Matrix

| Application requirement | Existing Supabase object | Existing implementation | Reuse decision | Required changes |
|---|---|---|---|---|
| User authentication & identity | `auth.users` (Supabase-managed) | SQLite `users` + `revoked_tokens` (`auth/store.py`) | **REUSE** (`auth.users`) | Reference `auth.users(id)` from `public.user_profiles`; do not store custom `password_hash` in PostgreSQL |
| User profile & RBAC role | `public.user_profiles` (`NOT VERIFIED` remotely) | SQLite `users` (`user_id`, `email`, `full_name`, `role`, `is_active`) | **CREATE / EXTEND** | Store `user_id`, `email`, `full_name`, `role`, `avatar_url`, `is_active` linked to `auth.users(id)` |
| Workspaces & multi-user access | `public.workspaces` (`NOT VERIFIED` remotely) | SQLite `workspaces` (`owner_user_id` only) | **CREATE / EXTEND** | Add `public.workspace_members` so RLS validates explicit membership, not UUID possession |
| Guideline documents & dual storage | `public.documents` (`NOT VERIFIED` remotely) | SQLite `documents` (`knowledge/storage/catalogue.py`) | **CREATE** | Model metadata + `storage_state` (`PENDING`..`DELETE_PENDING`), `bucket`, `object_key`, `local_storage_path`; no binary blobs |
| Guideline format profiles | `public.guideline_profiles` (`NOT VERIFIED` remotely) | SQLite `guideline_profiles` | **CREATE** | Keep `profile_json` JSONB with FK to `documents(document_id)` |
| Shared RAG document metadata | `public.shared_knowledge_docs` (`NOT VERIFIED` remotely) | SQLite `shared_knowledge_docs` (`rag_service.py`) | **CREATE** | Preserve logical isolation from guideline/attachment tables; vectors stay in ChromaDB |
| Conversations & messages | `public.conversations`, `public.conversation_messages` (`NOT VERIFIED` remotely) | SQLite `conversations`, `conversation_messages` | **CREATE** | Add FKs to `user_profiles`, `workspaces`, `documents`, `audit_runs` |
| Chat attachment metadata | `public.chat_attachments` (`NOT VERIFIED` remotely) | SQLite `chat_attachments` (`attachments/store.py`) | **CREATE** | Preserve logical isolation from `documents`; vectors stay in ChromaDB |
| Audit execution & history | `public.audit_runs`, `public.crawl_sessions`, `public.audit_findings` (`NOT VERIFIED` remotely) | SQLite `audit_runs`, `conversation_audits`, `crawl_sessions` | **DO NOT DUPLICATE** (`conversation_audits`) | Consolidate `conversation_audits` into `audit_runs` (`conversation_id`, `seq`) + `audit_findings` |
| Vector embeddings | None (`pgvector` not used) | ChromaDB (`data/chroma/`) | **DO NOT DUPLICATE** | Keep vectors in ChromaDB; do not migrate vectors to pgvector |
| Binary file storage | `storage.objects` (Supabase-managed, unused) | Local FS + AWS S3 (`object_store.py`) | **DO NOT DUPLICATE** | Keep Local FS + AWS S3; store only metadata & sync state in PostgreSQL |
| LLM observability traces | None | LangSmith (`langsmith_tracer.py`) | **DO NOT DUPLICATE** | Keep traces in LangSmith; only store minimal `agent_executions` metadata |
| Live browser state | None | In-memory `browser_manager` & `crawl_manager` | **DO NOT DUPLICATE** | Persist only `crawl_sessions` metadata, never Playwright contexts |

---

## 4. Duplicate Structures Avoided & Compatibility Risks

1. **Avoided `conversation_audits` duplication**: In SQLite, `audit_runs` and `conversation_audits` both store `target_url`, coverage counts, `findings_count`, `report_markdown`, `guideline_id`, and citations. In PostgreSQL, `audit_runs` serves as the single authoritative table with `conversation_id` and `seq`.
2. **Avoided custom password/revocation tables**: Replaced custom `users.password_hash` and `revoked_tokens` with `auth.users(id)` + `public.user_profiles` when running on Supabase Auth.
3. **Avoided vector & binary duplication**: ChromaDB collections and Local FS + S3 object storage remain authoritative for embeddings and file bytes.
4. **Compatibility Risk (Pending Remote Inspection)**: Before running `schema.sql` against `amguhydgkynjxlccekap`, an authorized read-only inspection (`pg_tables`, `pg_policies`, `pg_constraint`) must confirm whether any identically named tables already exist in `public`.

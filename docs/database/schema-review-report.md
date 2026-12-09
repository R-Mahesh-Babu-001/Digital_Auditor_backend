# Phase 2: Deep Schema Review & Compatibility Audit Report

**Project:** Digital Audit Copilot  
**Reviewed Schema:** `digital-audit-backend/supabase/schema.sql` (13 tables, 33 RLS policies)  
**Target Supabase Project:** `amguhydgkynjxlccekap` (**Remote State: `NOT VERIFIED`**)  
**Review Date:** 2026-12-07  

---

## Executive Summary

A deep, code-grounded audit was performed against both `digital-audit-backend/` and `digital-audit-frontend/`, the live local SQLite databases (`data/conversations.sqlite3`, `data/knowledge.sqlite3`), and `supabase/schema.sql`.

- **14 Proposed Tables (after Phase 3 Remediation):** 12 directly map to existing SQLite tables or consolidated domain models; 1 (`workspace_members`) is a justified addition for multi-user RLS; `legacy_id_mappings` supports non-UUID legacy IDs (`ws-1`, `ws-beta`, etc.); `audit_findings` normalizes `conversation_audits.findings_json`; `agent_executions` adds lightweight relational correlation for LangGraph delegations.
- **Phase 3 Remediation Status:** All **3 CRITICAL** and **4 HIGH** findings (plus **MEDIUM-1**, **MEDIUM-2**, **MEDIUM-3**, and **LOW-1**) have been remediated in `supabase/schema.sql`.
- **Remote Supabase Status:** Remote inspection of `amguhydgkynjxlccekap` remains **BLOCKED** (`NOT VERIFIED`) due to missing read-only DB credentials / `supabase` CLI.

---

## Phase A — 13-Table Traceability Matrix

| # | Proposed Table | SQLite Origin | Backend Writer | API Reader | Frontend Consumer | Verdict |
|---|---|---|---|---|---|---|
| 1 | `user_profiles` | `users` (`auth/store.py`) + Supabase `auth.users` | `auth/router.py`, `auth/store.py` | `GET /api/auth/me`, `POST /api/auth/login` | `AuthContext.tsx`, `Sidebar.tsx`, `ProfileModal.tsx` | **NEEDED** (fix `role` self-update RLS) |
| 2 | `workspaces` | `workspaces` (`auth/store.py`) | `workspaces_router.py`, `auth/store.py` | `GET /api/workspaces` | `useWorkspaces.ts`, `Sidebar.tsx` | **NEEDED** |
| 3 | `workspace_members` | *None* (only `owner_user_id` in SQLite) | Future / Admin workspace sharing | `has_workspace_access()` | Future team sharing | **JUSTIFIED** (prevents UUID-guessing access) |
| 4 | `documents` | `documents` (`knowledge/storage/catalogue.py`) | `knowledge_service.py`, `catalogue.py` | `GET /api/knowledge/documents` | `useGuidelines.ts`, `UploadGuidelinesModal.tsx`, `PromptDock.tsx` | **NEEDED** (fix `__default__` UUID & `NULL` `storage_state`) |
| 5 | `guideline_profiles` | `guideline_profiles` (`catalogue.py`) | `knowledge/profiles/extractor.py` | `audit_agent.py` (`load_format_profile`) | Indirect via generated reports | **NEEDED** (fix `__default__` UUID) |
| 6 | `conversations` | `conversations` (`conversations/store.py`) | `conversations/store.py`, `orchestrator.py` | `GET /api/conversations` | `useWorkspaces.ts`, `Sidebar.tsx` | **NEEDED** (fix `WITH CHECK` in `UPDATE` RLS) |
| 7 | `conversation_messages` | `conversation_messages` (`conversations/store.py`) | `audit_agent.py`, `orchestrator.py` | `GET /api/conversations/{id}/history` | `ChatView.tsx`, `ChatMessage.tsx` | **NEEDED** |
| 8 | `chat_attachments` | `chat_attachments` (`attachments/store.py`) | `attachments/service.py`, `store.py` | `GET /api/attachments` | `useAttachments.ts`, `PromptDock.tsx` | **NEEDED** (fix `__default__` UUID & `WITH CHECK`) |
| 9 | `audit_runs` | `audit_runs` + `conversation_audits` (`conversations/store.py`) | `audit/service.py`, `store.py` | `GET /api/audit/runs/{id}/status`, `GET /api/conversations/{id}/history` | `useAudit.ts`, `SplitView.tsx`, `ChatView.tsx` | **NEEDED** (missing `crawl_status` & `findings_json`) |
| 10 | `crawl_sessions` | `crawl_sessions` (`conversations/store.py`) | `crawler/service.py`, `store.py` | `GET /api/crawler/{id}/status` | `useCrawler.ts`, `CrawlProgress.tsx`, `BrowserPreview.tsx` | **NEEDED** (fix `WITH CHECK` in `UPDATE` RLS) |
| 11 | `audit_findings` | `conversation_audits.findings_json` | `audit/service.py` (currently JSON) | `audit_agent.py`, `history` | `ChatMessage.tsx` | **OPTIONAL / DEFER** unless `AuditService` writes rows directly |
| 12 | `shared_knowledge_docs` | `shared_knowledge_docs` (`rag_service.py`) | `shared_rag_service.ingest()` | `orchestrator.py` (`retrieve_shared_context`) | Indirect via Orchestrator RAG | **NEEDED** (fix `project` scope RLS & `__default__`) |
| 13 | `agent_executions` | *None* (LangGraph + LangSmith only) | Future `orchestrator.py` hook | Admin / audit observability | None currently | **JUSTIFIED** (add `thread_id`, `task_id`, `message_id`) |

---

## Phase B — SQLite Database Audit (`conversations.sqlite3` & `knowledge.sqlite3`)

Direct inspection of `digital-audit-backend/data/conversations.sqlite3` and `digital-audit-backend/data/knowledge.sqlite3` revealed:
1. **`conversations.sqlite3` contains 11 tables:** `users`, `revoked_tokens`, `workspaces`, `conversations`, `conversation_messages`, `conversation_audits`, `audit_runs`, `crawl_sessions`, `chat_attachments` (note: `chat_attachments` also exists in `conversations.sqlite3`!), `langgraph_checkpoints`, `langgraph_writes`.
2. **`knowledge.sqlite3` contains 3 tables:** `documents`, `guideline_profiles`, `shared_knowledge_docs`.
3. **Observed Non-UUID Values:**
   - `documents.workspace_id` contains `'__default__'` (`DEFAULT_WORKSPACE_KEY` in `app/modules/knowledge/config.py:66`).
   - `conversations.workspace_id` contains `'ws-beta'`, `'ws-chat'`, `'ws-fmt'`, `'ws-qa'`, `'ws-dual'`, `'ws-att'`, `'ws-1'` alongside UUIDs.
   - `documents.storage_state` contains `NULL` for legacy rows.
   - `audit_runs.progress` ranges `0.0` to `100.0` (matches `schema.sql` `CHECK (progress >= 0.0 AND progress <= 100.0)`).

---

## Phase C — RLS Policy Audit & Access Scenarios

| Scenario | Expected | Actual `schema.sql` Behavior | Verdict |
|---|---|---|---|
| User A reads User B's workspace / documents | **FAIL** | Blocked by `has_workspace_access()` | **PASS** |
| User A knows User B's workspace UUID and queries it | **FAIL** | Blocked (`has_workspace_access` checks owner/member/admin) | **PASS** |
| User A updates own `user_profiles.role` to `'ADMIN'` | **FAIL** | **ALLOWED** by `user_profiles_update`! | **CRITICAL FAIL** |
| User A updates own `conversations.workspace_id` to User B's workspace UUID | **FAIL** | **ALLOWED** by `conversations_update` `WITH CHECK`! | **HIGH FAIL** |
| User A uploads & reads standalone guideline (`workspace_id IS NULL`) | **PASS** | **BLOCKED** by `has_workspace_access(NULL)`! | **HIGH FAIL** |
| `anon` queries any `public.*` table | **FAIL** | Blocked by `REVOKE ALL ... FROM anon` + RLS | **PASS** |

---

## Phase I — Detailed Issue Report

### [CRITICAL-1] Privilege Escalation via `user_profiles_update` RLS Policy
- **File & Object:** `digital-audit-backend/supabase/schema.sql` — `user_profiles_update` policy & `GRANT UPDATE ON ALL TABLES ... TO authenticated`
- **Problem:** Any authenticated user can update their own `user_profiles.role` column to `'ADMIN'`, which immediately grants them `ADMIN` bypass in `has_workspace_access()` and `can_write_workspace()` across all workspaces.
- **Evidence:** `has_workspace_access` (`schema.sql:148-153`) grants access if `up.role = 'ADMIN'`; `user_profiles_update` (`schema.sql:430-433`) only checks `WITH CHECK (user_id = auth.uid())`, and `GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES` (`schema.sql:617`) grants `UPDATE` on `role` and `is_active`.
- **Potential Impact:** Complete multi-tenant workspace isolation bypass.
- **Recommended Correction:** Revoke table-wide `UPDATE` on `user_profiles` from `authenticated` and grant column-level `UPDATE (full_name, avatar_url) ON public.user_profiles TO authenticated`, AND add a `WITH CHECK` guard ensuring `role` and `is_active` cannot be changed by non-admins.
- **Required Before Production:** **YES (Mandatory)**

### [CRITICAL-2] `uuid` Type & FK Mismatch for `'__default__'` and Non-UUID Workspace/Conversation IDs
- **File & Object:** `schema.sql` — `documents.workspace_id`, `guideline_profiles.workspace_id`, `chat_attachments.workspace_id`, `shared_knowledge_docs.workspace_id`, `conversations.workspace_id`
- **Problem:** Application code stores `'__default__'` (`knowledge/config.py:66`) in `documents.workspace_id` and non-UUID string IDs (`'ws-1'`, etc.) in `conversations.workspace_id`. PostgreSQL `uuid` columns with `REFERENCES workspaces(workspace_id)` will reject these values on insert/migration.
- **Evidence:** Observed `('__default__',)` in `knowledge.sqlite3` and `('ws-beta',)` etc. in `conversations.sqlite3`.
- **Potential Impact:** Runtime `22P02 invalid input syntax for type uuid` and `23503 foreign_key_violation` on standalone uploads and legacy data migration.
- **Recommended Correction:** Normalize `'__default__'` -> `NULL` in the backend persistence layer, make `documents.workspace_id`, `guideline_profiles.workspace_id`, and `shared_knowledge_docs.workspace_id` nullable (`NULL` = standalone/default), add partial unique indexes (`WHERE workspace_id IS NULL` vs `IS NOT NULL`), and convert/map non-UUID workspace IDs during SQLite-to-Postgres migration.
- **Required Before Production:** **YES (Mandatory)**

### [CRITICAL-3] Legacy `documents.storage_state` `NULL` Rows Violate `NOT NULL`
- **File & Object:** `schema.sql` — `documents.storage_state` and `chat_attachments.storage_state`
- **Problem:** `schema.sql` defines `storage_state public.storage_state NOT NULL DEFAULT 'PENDING'`, whereas existing SQLite rows in `knowledge.sqlite3` have `storage_state = NULL`.
- **Evidence:** Live SQLite query returned `documents distinct storage_state: [(None,)]`.
- **Potential Impact:** Migration of existing rows fails `23502 not_null_violation`.
- **Recommended Correction:** Backfill `COALESCE(storage_state, 'LOCAL_ONLY')` in the migration script before inserting into PostgreSQL.
- **Required Before Production:** **YES (Before Data Migration)**

### [HIGH-1] `WITH CHECK` Gap Allows Cross-Workspace Record Injection on `UPDATE`
- **File & Object:** `schema.sql` — `conversations_update`, `audit_runs_update`, `crawl_sessions_write`, `chat_attachments_write`, `shared_knowledge_docs_write`
- **Problem:** `WITH CHECK (user_id = auth.uid())` does not verify `has_workspace_access(workspace_id)` / `can_write_workspace(workspace_id)`, allowing a user to `UPDATE` their own row's `workspace_id` to any victim workspace UUID.
- **Evidence:** `schema.sql:498-501`, `543-546`, `558-561`, `588-591`, `604-607`.
- **Potential Impact:** Cross-workspace data injection and unauthorized visibility.
- **Recommended Correction:** Add `AND (workspace_id IS NULL OR public.can_write_workspace(workspace_id))` to `WITH CHECK` on all five policies.
- **Required Before Production:** **YES (Mandatory)**

### [HIGH-2] Standalone Documents Locked Out by RLS (`workspace_id IS NULL`)
- **File & Object:** `schema.sql` — `documents_select/insert/update/delete` & `guideline_profiles_select/write`
- **Problem:** `has_workspace_access(NULL)` returns `FALSE`. Standalone guidelines (currently stored with `'__default__'`) have no workspace, so users would be locked out if `workspace_id` is `NULL`, and SQLite `documents` lacks `uploaded_by_user_id`.
- **Evidence:** `catalogue.py:88-105` has no `user_id` column; `schema.sql:462-482` checks only `has_workspace_access(workspace_id)`.
- **Potential Impact:** Standalone guideline uploads/reads fail RLS.
- **Recommended Correction:** Enforce `uploaded_by_user_id` on `documents` and update RLS to `(workspace_id IS NULL AND uploaded_by_user_id = auth.uid()) OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))`.
- **Required Before Production:** **YES (Mandatory)**

### [HIGH-3] Consolidating `conversation_audits` into `audit_runs` Omits `crawl_status` and `findings_json`
- **File & Object:** `schema.sql` — `audit_runs`
- **Problem:** `conversation_store.get_conversation_context()` and `GET /api/conversations/{id}/history` read `crawl_status` and `findings` (`findings_json`) from `conversation_audits`, which were omitted from `audit_runs` in `schema.sql`.
- **Evidence:** `conversations/store.py:175-196` and `525-545`.
- **Potential Impact:** Breaking API contract for conversation history and `AuditAgent` follow-up context.
- **Recommended Correction:** Add `crawl_status text` and `findings_json jsonb NOT NULL DEFAULT '[]'::jsonb` to `audit_runs` (or populate `audit_findings` and aggregate in the service).
- **Required Before Production:** **YES (Mandatory)**

### [HIGH-4] `shared_knowledge_docs` RLS Blocks `scope = 'project'` When `workspace_id IS NULL`
- **File & Object:** `schema.sql` — `shared_knowledge_docs_select`
- **Problem:** `shared_knowledge_docs_select` requires `workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id)` for `scope = 'project'`, which fails if project-wide knowledge is not tied to a single workspace.
- **Evidence:** `schema.sql:596-601`.
- **Potential Impact:** Project-wide Shared RAG documents become inaccessible.
- **Recommended Correction:** Allow `(scope = 'project' AND (workspace_id IS NULL OR public.has_workspace_access(workspace_id)))` for active authenticated users.
- **Required Before Production:** **YES**

### [MEDIUM-1] `agent_executions` Missing `thread_id`, `task_id`, and `message_id`
- **File & Object:** `schema.sql` — `agent_executions`
- **Problem:** Lacks `thread_id`, `task_id`, and `message_id` used by `AgentTask` (`contracts.py`) and LangSmith thread grouping.
- **Recommended Correction:** Add `thread_id uuid`, `task_id uuid`, `message_id uuid` to `agent_executions`.
- **Required Before Production:** Recommended.

### [MEDIUM-2] `user_profiles` Missing `auth.users` Sync Trigger & `INSERT` Policy
- **File & Object:** `schema.sql` — `user_profiles`
- **Problem:** No `AFTER INSERT ON auth.users` trigger (`handle_new_user`) or `INSERT` RLS policy exists to provision `user_profiles` on Supabase Auth signup.
- **Recommended Correction:** Add `handle_new_user()` trigger on `auth.users` (assigning default `AUDITOR` role safely, ignoring client-supplied admin claims).
- **Required Before Production:** **YES (if using Supabase Auth client signups)**

### [MEDIUM-3] `audit_runs.crawl_id` Lacks Index and Foreign Key
- **File & Object:** `schema.sql` — `audit_runs.crawl_id`
- **Problem:** `audit_runs.crawl_id` is neither indexed nor constrained, while `crawl_sessions.audit_run_id` references `audit_runs`.
- **Recommended Correction:** Add `CREATE INDEX IF NOT EXISTS idx_audit_runs_crawl_id ON public.audit_runs(crawl_id);`.
- **Required Before Production:** Recommended.

### [LOW-1] Missing `DELETE` Policy on `audit_runs` & `conversation_messages`
- **File & Object:** `schema.sql` — `audit_runs`, `conversation_messages`
- **Problem:** Owners can delete `conversations` (cascading to `conversation_messages`), but cannot directly delete `audit_runs` rows.
- **Recommended Correction:** Add `audit_runs_delete` policy for `user_id = auth.uid()`.
- **Required Before Production:** Optional.

### [LOW-2] `audit_runs.findings_count` vs `audit_findings` Drift Risk
- **File & Object:** `schema.sql` — `audit_runs`, `audit_findings`
- **Problem:** Dual representation if both `findings_count` and `audit_findings` rows exist without atomic updates.
- **Recommended Correction:** Update `findings_count` atomically in the application service or via trigger.
- **Required Before Production:** Optional.

### [INFORMATIONAL-1] Remote Supabase Database (`amguhydgkynjxlccekap`) Not Verified
- **File & Object:** `docs/database/schema-verification.md`
- **Problem:** Remote `public.*` tables, indexes, and RLS policies remain `NOT VERIFIED`, and local PostgreSQL execution was `NOT RUN` (no running daemon on port 5432).
- **Required Before Production:** **YES (Mandatory before any `supabase db push` or SQL execution)**

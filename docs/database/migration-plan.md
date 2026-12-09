# Schema Change and Migration Plan — Digital Audit Copilot

**Target Project:** `amguhydgkynjxlccekap`  
**Status:** Draft — **NOT APPLIED TO PRODUCTION**

---

## 1. Pre-Migration Gate (Mandatory)

Before applying any DDL to `amguhydgkynjxlccekap`:
1. Establish an authorized **read-only PostgreSQL connection** or authenticated `supabase` CLI session (`supabase link --project-ref amguhydgkynjxlccekap`).
2. Run a read-only schema dump (`supabase db dump --linked -f /tmp/remote_schema.sql`) or inspect `information_schema.tables`, `pg_policies`, and `pg_constraint` via `psql`.
3. Reconcile any existing `public.*` tables against `digital-audit-backend/supabase/schema.sql` using additive `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` statements if any table already exists.

---

## 2. Object Classification

- **Reused (Supabase-managed):**
  - `auth.users` (identity & credentials — no custom password table created)
- **New / Additive Application Objects (`public.*`):**
  1. Enums: `user_role`, `storage_state`, `document_status`, `knowledge_scope`
  2. Helper functions: `set_updated_at()`, `protect_user_profile_fields()`, `handle_new_user()`, `is_active_admin()`, `admin_set_user_role(uuid, user_role)`, `has_workspace_access(uuid)`, `can_write_workspace(uuid)`
  3. Identity, Workspace & Legacy Mapping: `user_profiles`, `workspaces` (with `legacy_workspace_id`), `workspace_members`, `legacy_id_mappings`
  4. Knowledge & Dual Storage: `documents` (nullable `workspace_id` for standalone docs), `guideline_profiles`, `shared_knowledge_docs`
  5. Conversations & Attachments: `conversations`, `conversation_messages`, `chat_attachments`
  6. Audit & Crawl: `audit_runs` (preserving `crawl_status` & `findings_json`), `crawl_sessions`, `audit_findings`
  7. Agent Delegation: `agent_executions` (with `thread_id`, `task_id`, `message_id`)
- **Deliberately Not Migrated / Not Duplicated:**
  - `conversation_audits` (consolidated into `audit_runs`)
  - `revoked_tokens` (handled by Supabase Auth session lifecycle)
  - ChromaDB vectors, Local FS + S3 binaries, LangSmith traces, Playwright live contexts

---

## 3. Dependency-Safe Execution Sequence

1. Enable `pgcrypto` extension.
2. Create enum types (`user_role`, `storage_state`, `document_status`, `knowledge_scope`).
3. Create `set_updated_at()` trigger function.
4. Create `user_profiles`, `workspaces`, `workspace_members`.
5. Create `has_workspace_access(uuid)` and `can_write_workspace(uuid)` RLS helpers.
6. Create `documents` and `guideline_profiles`.
7. Create `conversations`.
8. Create `audit_runs`, `crawl_sessions`, `audit_findings`.
9. Create `conversation_messages` and `chat_attachments`.
10. Create `shared_knowledge_docs` and `agent_executions`.
11. Enable RLS and create policies on all 13 tables.
12. Revoke `anon` privileges and grant `authenticated` privileges.

---

## 4. Backward Compatibility & Data Migration Notes

- **SQLite Coexistence:** Existing SQLite stores (`conversations.sqlite3`, `knowledge.sqlite3`) remain authoritative until backend repositories are explicitly switched to PostgreSQL/Supabase.
- **ID Mapping:** Existing UUIDv4/UUIDv7 strings (`user_id`, `workspace_id`, `conversation_id`, `document_id`, `audit_run_id`) map directly to PostgreSQL `uuid` columns.
- **No Destructive Operations:** `schema.sql` contains zero `DROP TABLE`, `TRUNCATE`, or destructive `ALTER COLUMN TYPE` statements.

---

## 5. Rollback Plan

- Because all new objects are additive (`CREATE TABLE IF NOT EXISTS`), rollback on a clean or staging database consists of dropping only newly created tables in reverse dependency order (`agent_executions` -> `shared_knowledge_docs` -> `chat_attachments` -> `conversation_messages` -> `audit_findings` -> `crawl_sessions` -> `audit_runs` -> `conversations` -> `guideline_profiles` -> `documents` -> `workspace_members` -> `workspaces` -> `user_profiles`), never touching `auth.*` or `storage.*`.
- **Do not run `supabase db push` or apply to production without explicit approval.**

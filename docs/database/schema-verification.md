# Schema Verification Report — Digital Audit Copilot

**Target Supabase Project:** `amguhydgkynjxlccekap`  
**Verification Date:** 2026-12-07  

---

## 1. Verification Summary

| Check | Status | Notes |
|---|---|---|
| Remote Supabase project inspection (`amguhydgkynjxlccekap`) | **BLOCKED** | `supabase` CLI not installed, no Supabase MCP server configured, no `DATABASE_URL`/`SUPABASE_DB_URL`/`sb_secret_...` in environment. Publishable key returned `401 Unauthorized` on `/rest/v1/`. |
| Existing remote tables, indexes, constraints, RLS, triggers | **NOT VERIFIED** | Cannot introspect `information_schema` or `pg_catalog` without read-only DB credentials or authenticated CLI session. |
| Local PostgreSQL 18.6 clean execution (`schema.sql`) | **PASS** | Executed against disposable local PostgreSQL 18.6 (`initdb` + `pg_ctl` + `psql -v ON_ERROR_STOP=1`) via `tests/test_supabase_schema_pg.py`. |
| Local PostgreSQL 18.6 idempotent re-execution | **PASS** | Second consecutive execution of `schema.sql` completed with exit code `0`. |
| Local PostgreSQL 18.6 collision detection | **PASS** | Pre-existing incompatible `public.workspaces(workspace_id text)` caused `schema.sql` to abort with non-zero exit code. |
| Privilege escalation & column-level grants (`user_profiles`) | **PASS** | `authenticated` can update `full_name` and `avatar_url`; `UPDATE role = 'ADMIN'` and `admin_set_user_role()` are rejected. |
| Workspace tampering (`WITH CHECK`), standalone docs (`workspace_id IS NULL`), project-scoped docs (`scope = 'project'`), `anon` revocation | **PASS** | Verified via `SET LOCAL ROLE authenticated` / `anon` and `request.jwt.claim.sub` in `tests/test_supabase_schema_pg.py`. |
| Audit compatibility (`crawl_status`, `findings_json`) & legacy mapping (`__default__`, `ws-1`, `NULL` `storage_state`) | **PASS** | Verified in PostgreSQL 18.6 test transactions. |
| Supabase database advisors (`supabase db lint`) | **NOT RUN** | `supabase` CLI not installed and Docker daemon unavailable (`DOCKER_UNAVAILABLE`). |

---

## 2. Static & Execution Summary on `digital-audit-backend/supabase/schema.sql`

- **Tables defined:** 14 (`user_profiles`, `workspaces`, `workspace_members`, `legacy_id_mappings`, `documents`, `guideline_profiles`, `conversations`, `audit_runs`, `crawl_sessions`, `audit_findings`, `conversation_messages`, `chat_attachments`, `shared_knowledge_docs`, `agent_executions`).
- **Enums defined:** 4 (`user_role`, `storage_state`, `document_status`, `knowledge_scope`).
- **RLS-enabled tables:** 14 / 14.
- **Automated PostgreSQL 18.6 Test Suite:** `cd digital-audit-backend && .venv/bin/pytest tests/test_supabase_schema_pg.py -v` -> **2 passed**.
- **Remote Execution:** **NOT RUN** — awaiting explicit approval and read-only inspection credentials for `amguhydgkynjxlccekap`.

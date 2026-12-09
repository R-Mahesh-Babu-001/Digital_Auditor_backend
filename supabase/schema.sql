-- =============================================================================
-- Digital Audit Copilot — Canonical PostgreSQL / Supabase Schema (Remediated)
-- Target Supabase Project Ref: amguhydgkynjxlccekap
--
-- IMPORTANT:
--   1. Live remote schema inspection is currently BLOCKED (no read-only Postgres
--      URI, authenticated Supabase CLI session, or secret key in environment).
--   2. Do NOT execute against production until existing objects in
--      amguhydgkynjxlccekap are inspected and reconciled.
--   3. Preserves ChromaDB for vector embeddings, Local FS + AWS S3 for binary
--      document storage, LangGraph checkpoints, and LangSmith for LLM traces.
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. Extensions
-- -----------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- -----------------------------------------------------------------------------
-- 2. Application Enums (Idempotent)
-- -----------------------------------------------------------------------------
DO $$ BEGIN
    CREATE TYPE public.user_role AS ENUM ('ADMIN', 'AUDITOR', 'REVIEWER', 'VIEWER');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE public.storage_state AS ENUM (
        'PENDING',
        'LOCAL_ONLY',
        'S3_ONLY',
        'BOTH_AVAILABLE',
        'FAILED',
        'DELETE_PENDING'
    );
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE public.document_status AS ENUM (
        'UPLOADED',
        'PROCESSING',
        'INDEXED',
        'FAILED',
        'DELETING'
    );
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE public.knowledge_scope AS ENUM (
        'user',
        'workspace',
        'project',
        'conversation_attachment'
    );
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- -----------------------------------------------------------------------------
-- 3. Shared Trigger & Security Helper Functions
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;

-- -----------------------------------------------------------------------------
-- 4. Identity, Workspace & Legacy Compatibility Mapping
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.user_profiles (
    user_id     uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    email       text NOT NULL UNIQUE,
    full_name   text NOT NULL DEFAULT 'Audit User',
    role        public.user_role NOT NULL DEFAULT 'AUDITOR',
    avatar_url  text,
    is_active   boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Defense-in-depth trigger: prevents ordinary authenticated sessions from mutating
-- protected administrative/ownership columns even if column-level grants are bypassed.
CREATE OR REPLACE FUNCTION public.protect_user_profile_fields()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    jwt_role text := COALESCE(current_setting('request.jwt.claim.role', true), '');
BEGIN
    IF current_user = 'authenticated' OR (jwt_role = 'authenticated' AND auth.uid() IS NOT NULL) THEN
        IF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
            RAISE EXCEPTION 'user_id cannot be modified';
        END IF;
        IF NEW.email IS DISTINCT FROM OLD.email THEN
            RAISE EXCEPTION 'email cannot be modified directly';
        END IF;
        IF NEW.role IS DISTINCT FROM OLD.role THEN
            RAISE EXCEPTION 'role cannot be modified by non-administrative users';
        END IF;
        IF NEW.is_active IS DISTINCT FROM OLD.is_active THEN
            RAISE EXCEPTION 'is_active cannot be modified by non-administrative users';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_user_profiles_protect_fields ON public.user_profiles;
CREATE TRIGGER trg_user_profiles_protect_fields
    BEFORE UPDATE ON public.user_profiles
    FOR EACH ROW EXECUTE FUNCTION public.protect_user_profile_fields();

DROP TRIGGER IF EXISTS trg_user_profiles_updated_at ON public.user_profiles;
CREATE TRIGGER trg_user_profiles_updated_at
    BEFORE UPDATE ON public.user_profiles
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- Auto-provision user_profiles on Supabase Auth signup with default AUDITOR role
CREATE OR REPLACE FUNCTION public.handle_new_user()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    INSERT INTO public.user_profiles (user_id, email, full_name, role, is_active)
    VALUES (
        NEW.id,
        COALESCE(NEW.email, ''),
        COALESCE(NULLIF(trim(NEW.raw_user_meta_data ->> 'full_name'), ''), 'Audit User'),
        'AUDITOR',
        true
    )
    ON CONFLICT (user_id) DO NOTHING;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS on_auth_user_created ON auth.users;
CREATE TRIGGER on_auth_user_created
    AFTER INSERT ON auth.users
    FOR EACH ROW EXECUTE FUNCTION public.handle_new_user();

CREATE OR REPLACE FUNCTION public.is_active_admin()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM public.user_profiles up
        WHERE up.user_id = auth.uid()
          AND up.role = 'ADMIN'
          AND up.is_active = true
    );
$$;

-- Tightly controlled administrative role-management RPC
CREATE OR REPLACE FUNCTION public.admin_set_user_role(
    target_user_id uuid,
    new_role public.user_role
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    jwt_role text := COALESCE(current_setting('request.jwt.claim.role', true), '');
BEGIN
    IF NOT (
        current_user IN ('postgres', 'service_role')
        OR jwt_role = 'service_role'
        OR public.is_active_admin()
    ) THEN
        RAISE EXCEPTION 'Only active ADMIN or service_role may change user roles';
    END IF;

    UPDATE public.user_profiles
       SET role = new_role,
           updated_at = now()
     WHERE user_id = target_user_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Target user profile % not found', target_user_id;
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS public.workspaces (
    workspace_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_user_id        uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE RESTRICT,
    name                 text NOT NULL,
    description          text,
    legacy_workspace_id  text UNIQUE,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_workspaces_owner_user_id
    ON public.workspaces(owner_user_id);

DROP TRIGGER IF EXISTS trg_workspaces_updated_at ON public.workspaces;
CREATE TRIGGER trg_workspaces_updated_at
    BEFORE UPDATE ON public.workspaces
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TABLE IF NOT EXISTS public.workspace_members (
    workspace_id  uuid NOT NULL REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    user_id       uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    role          public.user_role NOT NULL DEFAULT 'AUDITOR',
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_workspace_members_user_id
    ON public.workspace_members(user_id);

-- Compatibility mapping table for legacy non-UUID SQLite IDs (e.g., ws-1, ws-beta)
CREATE TABLE IF NOT EXISTS public.legacy_id_mappings (
    entity_type     text NOT NULL,
    legacy_id       text NOT NULL,
    canonical_uuid  uuid NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entity_type, legacy_id)
);

-- Non-circular RLS helpers
CREATE OR REPLACE FUNCTION public.has_workspace_access(target_workspace_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT target_workspace_id IS NOT NULL
       AND EXISTS (
           SELECT 1
           FROM public.workspaces w
           WHERE w.workspace_id = target_workspace_id
             AND (
                 w.owner_user_id = auth.uid()
                 OR EXISTS (
                     SELECT 1
                     FROM public.workspace_members wm
                     WHERE wm.workspace_id = w.workspace_id
                       AND wm.user_id = auth.uid()
                 )
                 OR public.is_active_admin()
             )
       );
$$;

CREATE OR REPLACE FUNCTION public.can_write_workspace(target_workspace_id uuid)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT target_workspace_id IS NOT NULL
       AND EXISTS (
           SELECT 1
           FROM public.workspaces w
           WHERE w.workspace_id = target_workspace_id
             AND (
                 w.owner_user_id = auth.uid()
                 OR EXISTS (
                     SELECT 1
                     FROM public.workspace_members wm
                     WHERE wm.workspace_id = w.workspace_id
                       AND wm.user_id = auth.uid()
                       AND wm.role IN ('ADMIN', 'AUDITOR')
                 )
                 OR public.is_active_admin()
             )
       );
$$;

-- -----------------------------------------------------------------------------
-- 5. Guideline Documents & RAG Metadata (Vectors stay in ChromaDB; files in Local + S3)
--    NOTE: workspace_id IS NULL represents standalone/default-workspace documents
--    (replacing SQLite sentinel '__default__').
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.documents (
    document_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id          uuid REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    uploaded_by_user_id   uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE RESTRICT,
    original_filename     text NOT NULL,
    content_hash          text NOT NULL,
    mime_type             text NOT NULL,
    file_size             bigint NOT NULL CHECK (file_size >= 0),
    storage_path          text NOT NULL,
    bucket                text,
    object_key            text,
    storage_state         public.storage_state NOT NULL DEFAULT 'PENDING',
    local_storage_path    text,
    local_error           text,
    s3_error              text,
    status                public.document_status NOT NULL DEFAULT 'UPLOADED',
    embedding_model       text,
    embedding_dimensions  integer CHECK (embedding_dimensions IS NULL OR embedding_dimensions > 0),
    chunk_count           integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
    profile_status        text,
    error_message         text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_workspace_hash
    ON public.documents(workspace_id, content_hash)
    WHERE workspace_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_standalone_hash
    ON public.documents(uploaded_by_user_id, content_hash)
    WHERE workspace_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_documents_workspace_status
    ON public.documents(workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_documents_uploaded_by
    ON public.documents(uploaded_by_user_id);

DROP TRIGGER IF EXISTS trg_documents_updated_at ON public.documents;
CREATE TRIGGER trg_documents_updated_at
    BEFORE UPDATE ON public.documents
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TABLE IF NOT EXISTS public.guideline_profiles (
    document_id      uuid PRIMARY KEY REFERENCES public.documents(document_id) ON DELETE CASCADE,
    workspace_id     uuid REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    content_hash     text NOT NULL,
    profile_status   text NOT NULL,
    profile_version  text NOT NULL,
    profile_json     jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_guideline_profiles_workspace_id
    ON public.guideline_profiles(workspace_id);

DROP TRIGGER IF EXISTS trg_guideline_profiles_updated_at ON public.guideline_profiles;
CREATE TRIGGER trg_guideline_profiles_updated_at
    BEFORE UPDATE ON public.guideline_profiles
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 6. Conversations & Messages
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.conversations (
    conversation_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    thread_id            uuid NOT NULL,
    workspace_id         uuid REFERENCES public.workspaces(workspace_id) ON DELETE SET NULL,
    user_id              uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    title                text,
    rolling_summary      text,
    last_summarized_seq  integer NOT NULL DEFAULT 0 CHECK (last_summarized_seq >= 0),
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_conversations_user_workspace
    ON public.conversations(user_id, workspace_id);
CREATE INDEX IF NOT EXISTS idx_conversations_workspace_id
    ON public.conversations(workspace_id);
CREATE INDEX IF NOT EXISTS idx_conversations_thread_id
    ON public.conversations(thread_id);

DROP TRIGGER IF EXISTS trg_conversations_updated_at ON public.conversations;
CREATE TRIGGER trg_conversations_updated_at
    BEFORE UPDATE ON public.conversations
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 7. Audit Execution, Crawl Sessions & Findings (Preserves conversation_audits)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.audit_runs (
    audit_run_id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    crawl_id                 uuid,
    user_id                  uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    workspace_id             uuid REFERENCES public.workspaces(workspace_id) ON DELETE SET NULL,
    conversation_id          uuid REFERENCES public.conversations(conversation_id) ON DELETE SET NULL,
    thread_id                uuid,
    seq                      integer,
    target_url               text NOT NULL,
    status                   text NOT NULL,
    crawl_status             text,
    progress                 double precision NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 100.0),
    current_stage            text,
    discovered_pages         integer NOT NULL DEFAULT 0 CHECK (discovered_pages >= 0),
    audited_pages            integer NOT NULL DEFAULT 0 CHECK (audited_pages >= 0),
    failed_pages             integer NOT NULL DEFAULT 0 CHECK (failed_pages >= 0),
    skipped_pages            integer NOT NULL DEFAULT 0 CHECK (skipped_pages >= 0),
    unreached_pages          integer NOT NULL DEFAULT 0 CHECK (unreached_pages >= 0),
    coverage_percent         double precision NOT NULL DEFAULT 0.0 CHECK (coverage_percent >= 0.0 AND coverage_percent <= 100.0),
    findings_count           integer NOT NULL DEFAULT 0 CHECK (findings_count >= 0),
    findings_json            jsonb NOT NULL DEFAULT '[]'::jsonb,
    report_markdown          text,
    guideline_id             uuid REFERENCES public.documents(document_id) ON DELETE SET NULL,
    guideline_filename       text,
    citations_json           jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence_citations_json  jsonb NOT NULL DEFAULT '[]'::jsonb,
    usage_json               jsonb NOT NULL DEFAULT '{}'::jsonb,
    error_message            text,
    started_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now(),
    completed_at             timestamptz
);

CREATE INDEX IF NOT EXISTS idx_audit_runs_user_status
    ON public.audit_runs(user_id, status);
CREATE INDEX IF NOT EXISTS idx_audit_runs_workspace_id
    ON public.audit_runs(workspace_id);
CREATE INDEX IF NOT EXISTS idx_audit_runs_conversation_seq
    ON public.audit_runs(conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_runs_crawl_id
    ON public.audit_runs(crawl_id);

DROP TRIGGER IF EXISTS trg_audit_runs_updated_at ON public.audit_runs;
CREATE TRIGGER trg_audit_runs_updated_at
    BEFORE UPDATE ON public.audit_runs
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TABLE IF NOT EXISTS public.crawl_sessions (
    crawl_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    audit_run_id     uuid REFERENCES public.audit_runs(audit_run_id) ON DELETE CASCADE,
    user_id          uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    workspace_id     uuid REFERENCES public.workspaces(workspace_id) ON DELETE SET NULL,
    original_url     text NOT NULL,
    origin           text NOT NULL,
    config_json      jsonb NOT NULL DEFAULT '{}'::jsonb,
    status           text NOT NULL,
    pages_discovered integer NOT NULL DEFAULT 0 CHECK (pages_discovered >= 0),
    pages_queued     integer NOT NULL DEFAULT 0 CHECK (pages_queued >= 0),
    pages_visited    integer NOT NULL DEFAULT 0 CHECK (pages_visited >= 0),
    pages_succeeded  integer NOT NULL DEFAULT 0 CHECK (pages_succeeded >= 0),
    pages_failed     integer NOT NULL DEFAULT 0 CHECK (pages_failed >= 0),
    pages_skipped    integer NOT NULL DEFAULT 0 CHECK (pages_skipped >= 0),
    current_url      text,
    current_action   text,
    current_depth    integer NOT NULL DEFAULT 0 CHECK (current_depth >= 0),
    is_paused        boolean NOT NULL DEFAULT false,
    error_message    text,
    started_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    completed_at     timestamptz
);

CREATE INDEX IF NOT EXISTS idx_crawl_sessions_user_status
    ON public.crawl_sessions(user_id, status);
CREATE INDEX IF NOT EXISTS idx_crawl_sessions_audit_run_id
    ON public.crawl_sessions(audit_run_id);

DROP TRIGGER IF EXISTS trg_crawl_sessions_updated_at ON public.crawl_sessions;
CREATE TRIGGER trg_crawl_sessions_updated_at
    BEFORE UPDATE ON public.crawl_sessions
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TABLE IF NOT EXISTS public.audit_findings (
    finding_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    audit_run_id    uuid NOT NULL REFERENCES public.audit_runs(audit_run_id) ON DELETE CASCADE,
    workspace_id    uuid REFERENCES public.workspaces(workspace_id) ON DELETE SET NULL,
    user_id         uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    category        text NOT NULL,
    title           text NOT NULL,
    description     text NOT NULL,
    severity        text NOT NULL CHECK (severity IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO')),
    confidence      text NOT NULL CHECK (confidence IN ('HIGH', 'MEDIUM', 'LOW')),
    affected_urls   jsonb NOT NULL DEFAULT '[]'::jsonb,
    observed_value  text,
    evidence_ref    text,
    recommendation  text,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audit_findings_audit_run_id
    ON public.audit_findings(audit_run_id);
CREATE INDEX IF NOT EXISTS idx_audit_findings_workspace_severity
    ON public.audit_findings(workspace_id, severity);

-- -----------------------------------------------------------------------------
-- 8. Conversation Messages & Chat Attachments (Logically Isolated from Guidelines)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.conversation_messages (
    message_id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id          uuid NOT NULL REFERENCES public.conversations(conversation_id) ON DELETE CASCADE,
    seq                      integer NOT NULL CHECK (seq >= 0),
    role                     text NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content                  text NOT NULL,
    message_type             text NOT NULL DEFAULT 'chat',
    guideline_id             uuid REFERENCES public.documents(document_id) ON DELETE SET NULL,
    guideline_filename       text,
    audit_run_id             uuid REFERENCES public.audit_runs(audit_run_id) ON DELETE SET NULL,
    citations_json           jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence_citations_json  jsonb NOT NULL DEFAULT '[]'::jsonb,
    metadata_json            jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at               timestamptz NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_conversation_messages_conv_seq
    ON public.conversation_messages(conversation_id, seq);

CREATE TABLE IF NOT EXISTS public.chat_attachments (
    attachment_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id       uuid NOT NULL REFERENCES public.conversations(conversation_id) ON DELETE CASCADE,
    thread_id             uuid NOT NULL,
    workspace_id          uuid REFERENCES public.workspaces(workspace_id) ON DELETE SET NULL,
    user_id               uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    original_filename     text NOT NULL,
    file_type             text NOT NULL,
    mime_type             text NOT NULL,
    file_size             bigint NOT NULL CHECK (file_size >= 0),
    content_hash          text NOT NULL,
    storage_path          text NOT NULL,
    bucket                text,
    object_key            text,
    storage_state         public.storage_state NOT NULL DEFAULT 'PENDING',
    local_storage_path    text,
    local_error           text,
    s3_error              text,
    status                public.document_status NOT NULL DEFAULT 'UPLOADED',
    chunk_count           integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
    embedding_model       text,
    embedding_dimensions  integer CHECK (embedding_dimensions IS NULL OR embedding_dimensions > 0),
    error_message         text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_conv_ws_hash
    ON public.chat_attachments(conversation_id, workspace_id, content_hash)
    WHERE workspace_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_conv_standalone_hash
    ON public.chat_attachments(conversation_id, user_id, content_hash)
    WHERE workspace_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_chat_attachments_conv_ws_status
    ON public.chat_attachments(conversation_id, workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_chat_attachments_user_id
    ON public.chat_attachments(user_id);

DROP TRIGGER IF EXISTS trg_chat_attachments_updated_at ON public.chat_attachments;
CREATE TRIGGER trg_chat_attachments_updated_at
    BEFORE UPDATE ON public.chat_attachments
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 9. Shared Knowledge Metadata (Orchestrator Shared RAG; vectors stay in ChromaDB)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.shared_knowledge_docs (
    document_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    title              text NOT NULL,
    original_filename  text NOT NULL,
    scope              public.knowledge_scope NOT NULL,
    user_id            uuid REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    workspace_id       uuid REFERENCES public.workspaces(workspace_id) ON DELETE CASCADE,
    conversation_id    uuid REFERENCES public.conversations(conversation_id) ON DELETE CASCADE,
    agent_id           text,
    content_hash       text NOT NULL,
    mime_type          text NOT NULL,
    file_size          bigint NOT NULL CHECK (file_size >= 0),
    object_key         text,
    chunk_count        integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
    status             public.document_status NOT NULL DEFAULT 'INDEXED',
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_shared_knowledge_scope_ws_user
    ON public.shared_knowledge_docs(scope, workspace_id, user_id);

DROP TRIGGER IF EXISTS trg_shared_knowledge_docs_updated_at ON public.shared_knowledge_docs;
CREATE TRIGGER trg_shared_knowledge_docs_updated_at
    BEFORE UPDATE ON public.shared_knowledge_docs
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 10. Minimal Agent Delegation Log (Complements LangGraph + LangSmith)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.agent_executions (
    execution_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    parent_execution_id   uuid REFERENCES public.agent_executions(execution_id) ON DELETE SET NULL,
    conversation_id       uuid REFERENCES public.conversations(conversation_id) ON DELETE CASCADE,
    thread_id             uuid,
    task_id               uuid,
    message_id            uuid,
    audit_run_id          uuid REFERENCES public.audit_runs(audit_run_id) ON DELETE SET NULL,
    user_id               uuid NOT NULL REFERENCES public.user_profiles(user_id) ON DELETE CASCADE,
    workspace_id          uuid REFERENCES public.workspaces(workspace_id) ON DELETE SET NULL,
    agent_id              text NOT NULL,
    mode                  text NOT NULL DEFAULT 'chat' CHECK (mode IN ('chat', 'audit')),
    detected_intent       text,
    status                text NOT NULL CHECK (status IN ('routing', 'completed', 'failed')),
    error_message         text,
    started_at            timestamptz NOT NULL DEFAULT now(),
    completed_at          timestamptz
);

CREATE INDEX IF NOT EXISTS idx_agent_executions_conv_started
    ON public.agent_executions(conversation_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_executions_user_id
    ON public.agent_executions(user_id);
CREATE INDEX IF NOT EXISTS idx_agent_executions_thread_id
    ON public.agent_executions(thread_id);

-- -----------------------------------------------------------------------------
-- 11. Pre-flight Schema Compatibility Verification (Collision Detection)
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    bad_col text;
BEGIN
    SELECT table_name || '.' || column_name || ' (' || data_type || ')'
      INTO bad_col
      FROM information_schema.columns
     WHERE table_schema = 'public'
       AND (
           (table_name IN ('workspaces', 'documents', 'guideline_profiles', 'conversations', 'audit_runs', 'crawl_sessions', 'chat_attachments', 'shared_knowledge_docs', 'agent_executions')
            AND column_name = 'workspace_id' AND data_type <> 'uuid')
           OR (table_name = 'audit_runs' AND column_name IN ('crawl_status', 'findings_json') AND false)
       )
     LIMIT 1;

    IF bad_col IS NOT NULL THEN
        RAISE EXCEPTION 'Incompatible existing column detected: %', bad_col;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'audit_runs' AND column_name = 'crawl_status'
    ) THEN
        RAISE EXCEPTION 'audit_runs.crawl_status is missing from existing table definition';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'audit_runs' AND column_name = 'findings_json'
    ) THEN
        RAISE EXCEPTION 'audit_runs.findings_json is missing from existing table definition';
    END IF;
END $$;

-- -----------------------------------------------------------------------------
-- 12. Row Level Security (RLS) Enablement & Policies
-- -----------------------------------------------------------------------------
ALTER TABLE public.user_profiles         ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workspaces            ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workspace_members     ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.legacy_id_mappings    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.documents             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.guideline_profiles    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.conversations         ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_runs            ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.crawl_sessions        ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_findings        ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.conversation_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chat_attachments      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.shared_knowledge_docs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_executions      ENABLE ROW LEVEL SECURITY;

-- user_profiles (column-level UPDATE granted only on full_name, avatar_url)
DROP POLICY IF EXISTS user_profiles_select ON public.user_profiles;
CREATE POLICY user_profiles_select ON public.user_profiles
    FOR SELECT TO authenticated
    USING (user_id = auth.uid() OR public.is_active_admin());

DROP POLICY IF EXISTS user_profiles_update ON public.user_profiles;
CREATE POLICY user_profiles_update ON public.user_profiles
    FOR UPDATE TO authenticated
    USING (user_id = auth.uid())
    WITH CHECK (user_id = auth.uid());

-- workspaces
DROP POLICY IF EXISTS workspaces_select ON public.workspaces;
CREATE POLICY workspaces_select ON public.workspaces
    FOR SELECT TO authenticated
    USING (public.has_workspace_access(workspace_id));

DROP POLICY IF EXISTS workspaces_insert ON public.workspaces;
CREATE POLICY workspaces_insert ON public.workspaces
    FOR INSERT TO authenticated
    WITH CHECK (owner_user_id = auth.uid());

DROP POLICY IF EXISTS workspaces_update ON public.workspaces;
CREATE POLICY workspaces_update ON public.workspaces
    FOR UPDATE TO authenticated
    USING (owner_user_id = auth.uid() OR public.is_active_admin())
    WITH CHECK (owner_user_id = auth.uid() OR public.is_active_admin());

DROP POLICY IF EXISTS workspaces_delete ON public.workspaces;
CREATE POLICY workspaces_delete ON public.workspaces
    FOR DELETE TO authenticated
    USING (owner_user_id = auth.uid() OR public.is_active_admin());

-- workspace_members
DROP POLICY IF EXISTS workspace_members_select ON public.workspace_members;
CREATE POLICY workspace_members_select ON public.workspace_members
    FOR SELECT TO authenticated
    USING (public.has_workspace_access(workspace_id));

DROP POLICY IF EXISTS workspace_members_manage ON public.workspace_members;
CREATE POLICY workspace_members_manage ON public.workspace_members
    FOR ALL TO authenticated
    USING (
        EXISTS (
            SELECT 1 FROM public.workspaces w
            WHERE w.workspace_id = workspace_members.workspace_id
              AND (w.owner_user_id = auth.uid() OR public.is_active_admin())
        )
    )
    WITH CHECK (
        EXISTS (
            SELECT 1 FROM public.workspaces w
            WHERE w.workspace_id = workspace_members.workspace_id
              AND (w.owner_user_id = auth.uid() OR public.is_active_admin())
        )
    );

-- legacy_id_mappings (admin/service-only)
DROP POLICY IF EXISTS legacy_id_mappings_admin_select ON public.legacy_id_mappings;
CREATE POLICY legacy_id_mappings_admin_select ON public.legacy_id_mappings
    FOR SELECT TO authenticated
    USING (public.is_active_admin());

-- documents (supports workspace-scoped AND standalone workspace_id IS NULL owned by uploader)
DROP POLICY IF EXISTS documents_select ON public.documents;
CREATE POLICY documents_select ON public.documents
    FOR SELECT TO authenticated
    USING (
        (workspace_id IS NULL AND uploaded_by_user_id = auth.uid())
        OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS documents_insert ON public.documents;
CREATE POLICY documents_insert ON public.documents
    FOR INSERT TO authenticated
    WITH CHECK (
        (workspace_id IS NULL AND uploaded_by_user_id = auth.uid())
        OR (workspace_id IS NOT NULL AND uploaded_by_user_id = auth.uid() AND public.can_write_workspace(workspace_id))
    );

DROP POLICY IF EXISTS documents_update ON public.documents;
CREATE POLICY documents_update ON public.documents
    FOR UPDATE TO authenticated
    USING (
        (workspace_id IS NULL AND uploaded_by_user_id = auth.uid())
        OR (workspace_id IS NOT NULL AND public.can_write_workspace(workspace_id))
    )
    WITH CHECK (
        (workspace_id IS NULL AND uploaded_by_user_id = auth.uid())
        OR (workspace_id IS NOT NULL AND public.can_write_workspace(workspace_id))
    );

DROP POLICY IF EXISTS documents_delete ON public.documents;
CREATE POLICY documents_delete ON public.documents
    FOR DELETE TO authenticated
    USING (
        (workspace_id IS NULL AND uploaded_by_user_id = auth.uid())
        OR (workspace_id IS NOT NULL AND public.can_write_workspace(workspace_id))
    );

-- guideline_profiles
DROP POLICY IF EXISTS guideline_profiles_select ON public.guideline_profiles;
CREATE POLICY guideline_profiles_select ON public.guideline_profiles
    FOR SELECT TO authenticated
    USING (
        (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
        OR EXISTS (
            SELECT 1 FROM public.documents d
            WHERE d.document_id = guideline_profiles.document_id
              AND d.workspace_id IS NULL
              AND d.uploaded_by_user_id = auth.uid()
        )
    );

DROP POLICY IF EXISTS guideline_profiles_write ON public.guideline_profiles;
CREATE POLICY guideline_profiles_write ON public.guideline_profiles
    FOR ALL TO authenticated
    USING (
        (workspace_id IS NOT NULL AND public.can_write_workspace(workspace_id))
        OR EXISTS (
            SELECT 1 FROM public.documents d
            WHERE d.document_id = guideline_profiles.document_id
              AND d.workspace_id IS NULL
              AND d.uploaded_by_user_id = auth.uid()
        )
    )
    WITH CHECK (
        (workspace_id IS NOT NULL AND public.can_write_workspace(workspace_id))
        OR EXISTS (
            SELECT 1 FROM public.documents d
            WHERE d.document_id = guideline_profiles.document_id
              AND d.workspace_id IS NULL
              AND d.uploaded_by_user_id = auth.uid()
        )
    );

-- conversations (WITH CHECK prevents workspace_id tampering)
DROP POLICY IF EXISTS conversations_select ON public.conversations;
CREATE POLICY conversations_select ON public.conversations
    FOR SELECT TO authenticated
    USING (
        user_id = auth.uid()
        OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS conversations_insert ON public.conversations;
CREATE POLICY conversations_insert ON public.conversations
    FOR INSERT TO authenticated
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS conversations_update ON public.conversations;
CREATE POLICY conversations_update ON public.conversations
    FOR UPDATE TO authenticated
    USING (user_id = auth.uid())
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS conversations_delete ON public.conversations;
CREATE POLICY conversations_delete ON public.conversations
    FOR DELETE TO authenticated
    USING (user_id = auth.uid());

-- conversation_messages
DROP POLICY IF EXISTS conversation_messages_select ON public.conversation_messages;
CREATE POLICY conversation_messages_select ON public.conversation_messages
    FOR SELECT TO authenticated
    USING (
        EXISTS (
            SELECT 1 FROM public.conversations c
            WHERE c.conversation_id = conversation_messages.conversation_id
              AND (c.user_id = auth.uid() OR (c.workspace_id IS NOT NULL AND public.has_workspace_access(c.workspace_id)))
        )
    );

DROP POLICY IF EXISTS conversation_messages_insert ON public.conversation_messages;
CREATE POLICY conversation_messages_insert ON public.conversation_messages
    FOR INSERT TO authenticated
    WITH CHECK (
        EXISTS (
            SELECT 1 FROM public.conversations c
            WHERE c.conversation_id = conversation_messages.conversation_id
              AND c.user_id = auth.uid()
              AND (c.workspace_id IS NULL OR public.has_workspace_access(c.workspace_id))
        )
    );

-- audit_runs (WITH CHECK prevents workspace_id tampering)
DROP POLICY IF EXISTS audit_runs_select ON public.audit_runs;
CREATE POLICY audit_runs_select ON public.audit_runs
    FOR SELECT TO authenticated
    USING (
        user_id = auth.uid()
        OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS audit_runs_insert ON public.audit_runs;
CREATE POLICY audit_runs_insert ON public.audit_runs
    FOR INSERT TO authenticated
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.can_write_workspace(workspace_id))
    );

DROP POLICY IF EXISTS audit_runs_update ON public.audit_runs;
CREATE POLICY audit_runs_update ON public.audit_runs
    FOR UPDATE TO authenticated
    USING (user_id = auth.uid())
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.can_write_workspace(workspace_id))
    );

DROP POLICY IF EXISTS audit_runs_delete ON public.audit_runs;
CREATE POLICY audit_runs_delete ON public.audit_runs
    FOR DELETE TO authenticated
    USING (user_id = auth.uid());

-- crawl_sessions (WITH CHECK prevents workspace_id tampering)
DROP POLICY IF EXISTS crawl_sessions_select ON public.crawl_sessions;
CREATE POLICY crawl_sessions_select ON public.crawl_sessions
    FOR SELECT TO authenticated
    USING (
        user_id = auth.uid()
        OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS crawl_sessions_write ON public.crawl_sessions;
CREATE POLICY crawl_sessions_write ON public.crawl_sessions
    FOR ALL TO authenticated
    USING (user_id = auth.uid())
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.can_write_workspace(workspace_id))
    );

-- audit_findings
DROP POLICY IF EXISTS audit_findings_select ON public.audit_findings;
CREATE POLICY audit_findings_select ON public.audit_findings
    FOR SELECT TO authenticated
    USING (
        user_id = auth.uid()
        OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS audit_findings_insert ON public.audit_findings;
CREATE POLICY audit_findings_insert ON public.audit_findings
    FOR INSERT TO authenticated
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.can_write_workspace(workspace_id))
    );

-- chat_attachments (WITH CHECK prevents workspace_id tampering)
DROP POLICY IF EXISTS chat_attachments_select ON public.chat_attachments;
CREATE POLICY chat_attachments_select ON public.chat_attachments
    FOR SELECT TO authenticated
    USING (
        user_id = auth.uid()
        OR (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
    );

DROP POLICY IF EXISTS chat_attachments_write ON public.chat_attachments;
CREATE POLICY chat_attachments_write ON public.chat_attachments
    FOR ALL TO authenticated
    USING (user_id = auth.uid())
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.has_workspace_access(workspace_id))
    );

-- shared_knowledge_docs (explicitly handles project scope when workspace_id IS NULL)
DROP POLICY IF EXISTS shared_knowledge_docs_select ON public.shared_knowledge_docs;
CREATE POLICY shared_knowledge_docs_select ON public.shared_knowledge_docs
    FOR SELECT TO authenticated
    USING (
        (scope = 'user' AND user_id = auth.uid())
        OR (scope = 'workspace' AND workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
        OR (scope = 'project' AND (
            (workspace_id IS NOT NULL AND public.has_workspace_access(workspace_id))
            OR (workspace_id IS NULL AND (user_id = auth.uid() OR public.is_active_admin()))
        ))
        OR (scope = 'conversation_attachment' AND user_id = auth.uid())
    );

DROP POLICY IF EXISTS shared_knowledge_docs_write ON public.shared_knowledge_docs;
CREATE POLICY shared_knowledge_docs_write ON public.shared_knowledge_docs
    FOR ALL TO authenticated
    USING (user_id = auth.uid())
    WITH CHECK (
        user_id = auth.uid()
        AND (workspace_id IS NULL OR public.can_write_workspace(workspace_id))
    );

-- agent_executions
DROP POLICY IF EXISTS agent_executions_select ON public.agent_executions;
CREATE POLICY agent_executions_select ON public.agent_executions
    FOR SELECT TO authenticated
    USING (user_id = auth.uid() OR public.is_active_admin());

DROP POLICY IF EXISTS agent_executions_insert ON public.agent_executions;
CREATE POLICY agent_executions_insert ON public.agent_executions
    FOR INSERT TO authenticated
    WITH CHECK (user_id = auth.uid());

-- -----------------------------------------------------------------------------
-- 13. Privileges & Grants (Strict Least-Privilege)
-- -----------------------------------------------------------------------------
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM anon;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM authenticated;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM authenticated;

GRANT USAGE ON SCHEMA public TO authenticated;

-- Column-restricted UPDATE on user_profiles (blocks role/is_active/email mutation)
GRANT SELECT ON public.user_profiles TO authenticated;
GRANT UPDATE (full_name, avatar_url) ON public.user_profiles TO authenticated;

GRANT SELECT, INSERT, UPDATE, DELETE ON public.workspaces TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.workspace_members TO authenticated;
GRANT SELECT ON public.legacy_id_mappings TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.documents TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.guideline_profiles TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.conversations TO authenticated;
GRANT SELECT, INSERT ON public.conversation_messages TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.audit_runs TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.crawl_sessions TO authenticated;
GRANT SELECT, INSERT ON public.audit_findings TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.chat_attachments TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.shared_knowledge_docs TO authenticated;
GRANT SELECT, INSERT ON public.agent_executions TO authenticated;

GRANT EXECUTE ON FUNCTION public.has_workspace_access(uuid) TO authenticated;
GRANT EXECUTE ON FUNCTION public.can_write_workspace(uuid) TO authenticated;
GRANT EXECUTE ON FUNCTION public.is_active_admin() TO authenticated;
GRANT EXECUTE ON FUNCTION public.admin_set_user_role(uuid, public.user_role) TO authenticated;

COMMIT;

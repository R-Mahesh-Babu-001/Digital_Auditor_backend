"""Automated PostgreSQL 18 execution tests for supabase/schema.sql."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

import pytest

PG_BIN = Path("/usr/lib/postgresql/18/bin")
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "supabase" / "schema.sql"

SKIP_REASON = None
if not (PG_BIN / "initdb").exists() or not (PG_BIN / "pg_ctl").exists():
    SKIP_REASON = "PostgreSQL 18 binaries not found in /usr/lib/postgresql/18/bin"


def _run_psql(sock_dir: Path, dbname: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(PG_BIN / "psql"),
            "-h",
            str(sock_dir),
            "-d",
            dbname,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-t",
            "-A",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
    )


def _run_psql_file(sock_dir: Path, dbname: str, file_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(PG_BIN / "psql"),
            "-h",
            str(sock_dir),
            "-d",
            dbname,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-f",
            str(file_path),
        ],
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def pg_instance():
    if SKIP_REASON:
        pytest.skip(SKIP_REASON)

    tmp_root = Path(tempfile.mkdtemp(prefix="pg18_audit_test_"))
    data_dir = tmp_root / "data"
    sock_dir = tmp_root / "sock"
    sock_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_root / "postgres.log"

    subprocess.run(
        [str(PG_BIN / "initdb"), "-D", str(data_dir), "-U", "postgres", "--auth=trust", "-E", "UTF8"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            str(PG_BIN / "pg_ctl"),
            "-D",
            str(data_dir),
            "-l",
            str(log_file),
            "-o",
            f"-k {sock_dir} -h ''",
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    try:
        yield sock_dir
    finally:
        subprocess.run(
            [str(PG_BIN / "pg_ctl"), "-D", str(data_dir), "stop", "-m", "immediate"],
            capture_output=True,
            text=True,
        )
        shutil.rmtree(tmp_root, ignore_errors=True)


def _init_supabase_shim(sock_dir: Path, dbname: str) -> None:
    res = subprocess.run(
        [str(PG_BIN / "createdb"), "-h", str(sock_dir), "-U", "postgres", dbname],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr

    shim_sql = """
    DO $$ BEGIN CREATE ROLE anon NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$;
    DO $$ BEGIN CREATE ROLE authenticated NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$;
    DO $$ BEGIN CREATE ROLE service_role NOLOGIN BYPASSRLS; EXCEPTION WHEN duplicate_object THEN NULL; END $$;
    CREATE SCHEMA IF NOT EXISTS auth;
    CREATE TABLE IF NOT EXISTS auth.users (
        id uuid PRIMARY KEY,
        email text UNIQUE,
        raw_user_meta_data jsonb DEFAULT '{}'::jsonb
    );
    CREATE OR REPLACE FUNCTION auth.uid()
    RETURNS uuid
    LANGUAGE sql
    STABLE
    AS $$
        SELECT NULLIF(current_setting('request.jwt.claim.sub', true), '')::uuid;
    $$;
    """
    r = subprocess.run(
        [str(PG_BIN / "psql"), "-h", str(sock_dir), "-U", "postgres", "-d", dbname, "-v", "ON_ERROR_STOP=1", "-c", shim_sql],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr


def _psql_as_postgres(sock_dir: Path, dbname: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PG_BIN / "psql"), "-h", str(sock_dir), "-U", "postgres", "-d", dbname, "-v", "ON_ERROR_STOP=1", "-q", "-t", "-A", "-c", sql],
        capture_output=True,
        text=True,
    )


def test_schema_execution_idempotency_and_collision_detection(pg_instance):
    db = "audit_clean"
    _init_supabase_shim(pg_instance, db)

    # 1. Clean execution
    r1 = subprocess.run(
        [str(PG_BIN / "psql"), "-h", str(pg_instance), "-U", "postgres", "-d", db, "-v", "ON_ERROR_STOP=1", "-f", str(SCHEMA_PATH)],
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Clean schema failed:\n{r1.stderr}"

    # 2. Idempotent re-execution
    r2 = subprocess.run(
        [str(PG_BIN / "psql"), "-h", str(pg_instance), "-U", "postgres", "-d", db, "-v", "ON_ERROR_STOP=1", "-f", str(SCHEMA_PATH)],
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Idempotent re-run failed:\n{r2.stderr}"

    # 3. Collision detection on incompatible existing table
    bad_db = "audit_collision"
    _init_supabase_shim(pg_instance, bad_db)
    prep = _psql_as_postgres(pg_instance, bad_db, "CREATE TABLE public.workspaces (workspace_id text PRIMARY KEY);")
    assert prep.returncode == 0, prep.stderr

    r_bad = subprocess.run(
        [str(PG_BIN / "psql"), "-h", str(pg_instance), "-U", "postgres", "-d", bad_db, "-v", "ON_ERROR_STOP=1", "-f", str(SCHEMA_PATH)],
        capture_output=True,
        text=True,
    )
    assert r_bad.returncode != 0
    err_low = r_bad.stderr.lower()
    assert (
        "incompatible existing column" in err_low
        or "cannot be implemented" in err_low
        or "does not exist" in err_low
    )


def test_rls_privilege_escalation_workspace_tampering_and_legacy_migration(pg_instance):
    db = "audit_security"
    _init_supabase_shim(pg_instance, db)

    res = subprocess.run(
        [str(PG_BIN / "psql"), "-h", str(pg_instance), "-U", "postgres", "-d", db, "-v", "ON_ERROR_STOP=1", "-f", str(SCHEMA_PATH)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr

    user_a = str(uuid.uuid4())
    user_b = str(uuid.uuid4())
    admin_u = str(uuid.uuid4())
    ws_a = str(uuid.uuid4())
    ws_b = str(uuid.uuid4())
    conv_a = str(uuid.uuid4())
    doc_standalone = str(uuid.uuid4())
    proj_doc_a = str(uuid.uuid4())
    audit_a = str(uuid.uuid4())
    crawl_a = str(uuid.uuid4())

    # Seed users via auth.users (triggers on_auth_user_created -> user_profiles with AUDITOR)
    seed_sql = f"""
    INSERT INTO auth.users (id, email, raw_user_meta_data) VALUES
        ('{user_a}', 'usera@example.com', '{{"full_name": "User A"}}'::jsonb),
        ('{user_b}', 'userb@example.com', '{{"full_name": "User B"}}'::jsonb),
        ('{admin_u}', 'admin@example.com', '{{"full_name": "Admin User"}}'::jsonb);

    SELECT public.admin_set_user_role('{admin_u}', 'ADMIN');

    -- Legacy workspace mapping (ws-1 -> ws_a, ws-beta -> ws_b)
    INSERT INTO public.workspaces (workspace_id, owner_user_id, name, legacy_workspace_id) VALUES
        ('{ws_a}', '{user_a}', 'Workspace A', 'ws-1'),
        ('{ws_b}', '{user_b}', 'Workspace B', 'ws-beta');

    INSERT INTO public.legacy_id_mappings (entity_type, legacy_id, canonical_uuid) VALUES
        ('workspace', 'ws-1', '{ws_a}'),
        ('workspace', 'ws-beta', '{ws_b}');

    -- Standalone document (legacy __default__ -> NULL) & legacy NULL storage_state normalized conservatively
    INSERT INTO public.documents (
        document_id, workspace_id, uploaded_by_user_id, original_filename,
        content_hash, mime_type, file_size, storage_path, storage_state, local_storage_path
    ) VALUES (
        '{doc_standalone}', NULL, '{user_a}', 'standalone.pdf',
        'hash-1', 'application/pdf', 1024, '/tmp/standalone.pdf',
        COALESCE(NULL::public.storage_state, 'LOCAL_ONLY'), '/tmp/standalone.pdf'
    );

    -- Conversation + Audit run preserving crawl_status & findings_json
    INSERT INTO public.conversations (conversation_id, thread_id, workspace_id, user_id, title)
    VALUES ('{conv_a}', '{uuid.uuid4()}', '{ws_a}', '{user_a}', 'Audit Conv A');

    INSERT INTO public.audit_runs (
        audit_run_id, crawl_id, user_id, workspace_id, conversation_id,
        target_url, status, crawl_status, findings_count, findings_json
    ) VALUES (
        '{audit_a}', '{crawl_a}', '{user_a}', '{ws_a}', '{conv_a}',
        'https://example.com', 'completed', 'completed', 1,
        '[{{"finding_id":"f1","severity":"HIGH","title":"Missing CSP"}}]'::jsonb
    );

    -- Project-scoped shared knowledge with workspace_id IS NULL owned by user_a
    INSERT INTO public.shared_knowledge_docs (
        document_id, title, original_filename, scope, user_id, workspace_id,
        content_hash, mime_type, file_size
    ) VALUES (
        '{proj_doc_a}', 'Project Policy', 'policy.md', 'project', '{user_a}', NULL,
        'hash-proj-1', 'text/markdown', 512
    );
    """
    r_seed = _psql_as_postgres(pg_instance, db, seed_sql)
    assert r_seed.returncode == 0, r_seed.stderr

    # 1. User A updates own full_name & avatar_url -> PASS
    r_ok = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_a}';
    UPDATE public.user_profiles SET full_name = 'User A Updated', avatar_url = 'https://img.test/a.png' WHERE user_id = '{user_a}';
    """)
    assert r_ok.returncode == 0, r_ok.stderr

    # 2. User A attempts to escalate own role to ADMIN -> MUST FAIL
    r_esc = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_a}';
    UPDATE public.user_profiles SET role = 'ADMIN' WHERE user_id = '{user_a}';
    """)
    assert r_esc.returncode != 0

    # 3. User A attempts to call admin_set_user_role -> MUST FAIL
    r_rpc = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_a}';
    SELECT public.admin_set_user_role('{user_a}', 'ADMIN');
    """)
    assert r_rpc.returncode != 0

    # 4. User A attempts to tamper conversations.workspace_id to ws_b -> MUST FAIL
    r_tamper = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_a}';
    UPDATE public.conversations SET workspace_id = '{ws_b}' WHERE conversation_id = '{conv_a}';
    """)
    assert r_tamper.returncode != 0

    # 5. User A reads own standalone document & project-scoped doc -> PASS (1 row each)
    r_a_docs = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_a}';
    SELECT count(*) FROM public.documents WHERE document_id = '{doc_standalone}';
    """)
    assert r_a_docs.returncode == 0 and r_a_docs.stdout.strip().splitlines()[-1] == "1"

    # 6. User B cannot read User A's standalone document or project-scoped doc -> 0 rows
    r_b_docs = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_b}';
    SELECT count(*) FROM public.documents WHERE document_id = '{doc_standalone}';
    """)
    assert r_b_docs.returncode == 0 and r_b_docs.stdout.strip().splitlines()[-1] == "0"

    r_b_proj = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_b}';
    SELECT count(*) FROM public.shared_knowledge_docs WHERE document_id = '{proj_doc_a}';
    """)
    assert r_b_proj.returncode == 0 and r_b_proj.stdout.strip().splitlines()[-1] == "0"

    # 7. Active ADMIN can read project-scoped doc -> 1 row
    r_adm_proj = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{admin_u}';
    SELECT count(*) FROM public.shared_knowledge_docs WHERE document_id = '{proj_doc_a}';
    """)
    assert r_adm_proj.returncode == 0 and r_adm_proj.stdout.strip().splitlines()[-1] == "1"

    # 8. Anon cannot query any private table -> MUST FAIL
    r_anon = _psql_as_postgres(pg_instance, db, """
    SET LOCAL ROLE anon;
    SELECT count(*) FROM public.user_profiles;
    """)
    assert r_anon.returncode != 0

    # 9. Audit compatibility: crawl_status & findings_json readable
    r_audit = _psql_as_postgres(pg_instance, db, f"""
    SET LOCAL ROLE authenticated;
    SET LOCAL "request.jwt.claim.role" = 'authenticated';
    SET LOCAL "request.jwt.claim.sub" = '{user_a}';
    SELECT crawl_status || '|' || (findings_json -> 0 ->> 'title') FROM public.audit_runs WHERE audit_run_id = '{audit_a}';
    """)
    assert r_audit.returncode == 0 and "completed|Missing CSP" in r_audit.stdout

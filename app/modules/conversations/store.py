"""Persistent SQLite conversation, audit-artifact, and LangGraph checkpoint store."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Optional, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
)

from app.modules.knowledge.config import BACKEND_DIR


def _default_conversations_db_path() -> Path:
    env_path = os.getenv("CONVERSATIONS_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    data_dir = os.getenv("DATA_DIR", "").strip()
    base = Path(data_dir) if data_dir else (BACKEND_DIR / "data")
    return base / "conversations.sqlite3"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ConversationContextBundle:
    conversation_id: str
    thread_id: str
    rolling_summary: Optional[str]
    last_summarized_seq: int
    recent_messages: list[dict[str, Any]]
    older_messages_for_summary: list[dict[str, Any]]
    audits: list[dict[str, Any]]
    total_messages: int


class ConversationStore:
    """Thread-safe SQLite persistence for conversations, messages, and audit artifacts."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or _default_conversations_db_path())
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conversation_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    workspace_id TEXT,
                    user_id TEXT,
                    title TEXT,
                    rolling_summary TEXT,
                    last_summarized_seq INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(conversations);").fetchall()}
            if "user_id" not in conv_cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN user_id TEXT;")
            if "title" not in conv_cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN title TEXT;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_user_ws ON conversations(user_id, workspace_id);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_runs (
                    audit_run_id TEXT PRIMARY KEY,
                    crawl_id TEXT NOT NULL,
                    user_id TEXT,
                    workspace_id TEXT,
                    conversation_id TEXT,
                    thread_id TEXT,
                    target_url TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0.0,
                    current_stage TEXT,
                    discovered_pages INTEGER NOT NULL DEFAULT 0,
                    audited_pages INTEGER NOT NULL DEFAULT 0,
                    failed_pages INTEGER NOT NULL DEFAULT 0,
                    skipped_pages INTEGER NOT NULL DEFAULT 0,
                    unreached_pages INTEGER NOT NULL DEFAULT 0,
                    coverage_percent REAL NOT NULL DEFAULT 0.0,
                    findings_count INTEGER NOT NULL DEFAULT 0,
                    report_markdown TEXT,
                    guideline_id TEXT,
                    guideline_filename TEXT,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    evidence_citations_json TEXT NOT NULL DEFAULT '[]',
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    error_message TEXT,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_runs_user ON audit_runs(user_id, status);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crawl_sessions (
                    crawl_id TEXT PRIMARY KEY,
                    audit_run_id TEXT,
                    user_id TEXT,
                    workspace_id TEXT,
                    original_url TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL,
                    pages_discovered INTEGER NOT NULL DEFAULT 0,
                    pages_queued INTEGER NOT NULL DEFAULT 0,
                    pages_visited INTEGER NOT NULL DEFAULT 0,
                    pages_succeeded INTEGER NOT NULL DEFAULT 0,
                    pages_failed INTEGER NOT NULL DEFAULT 0,
                    pages_skipped INTEGER NOT NULL DEFAULT 0,
                    current_url TEXT,
                    current_action TEXT,
                    current_depth INTEGER NOT NULL DEFAULT 0,
                    is_paused INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_sessions_user ON crawl_sessions(user_id, status);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    message_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    message_type TEXT NOT NULL DEFAULT 'chat',
                    guideline_id TEXT,
                    guideline_filename TEXT,
                    audit_run_id TEXT,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    evidence_citations_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conv_msgs_conv_seq ON conversation_messages(conversation_id, seq);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_audits (
                    audit_run_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    target_url TEXT NOT NULL,
                    audit_status TEXT NOT NULL,
                    crawl_status TEXT NOT NULL,
                    discovered_pages INTEGER NOT NULL DEFAULT 0,
                    audited_pages INTEGER NOT NULL DEFAULT 0,
                    failed_pages INTEGER NOT NULL DEFAULT 0,
                    coverage_percent REAL NOT NULL DEFAULT 0.0,
                    findings_count INTEGER NOT NULL DEFAULT 0,
                    findings_json TEXT NOT NULL DEFAULT '[]',
                    report_markdown TEXT,
                    guideline_id TEXT,
                    guideline_filename TEXT,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    evidence_citations_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conv_audits_conv_seq ON conversation_audits(conversation_id, seq);"
            )
            conn.commit()

    def ensure_conversation(
        self,
        *,
        conversation_id: str,
        thread_id: str,
        workspace_id: Optional[str] = None,
        user_id: Optional[str] = None,
        title: Optional[str] = None,
    ) -> None:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations (
                    conversation_id, thread_id, workspace_id, user_id, title, rolling_summary,
                    last_summarized_seq, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 0, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    thread_id = excluded.thread_id,
                    workspace_id = COALESCE(excluded.workspace_id, conversations.workspace_id),
                    user_id = COALESCE(conversations.user_id, excluded.user_id),
                    title = COALESCE(excluded.title, conversations.title),
                    updated_at = excluded.updated_at
                """,
                (conversation_id, thread_id, workspace_id, user_id, title, now, now),
            )
            conn.commit()

    def get_conversation(self, conversation_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_conversations(self, user_id: Optional[str] = None, is_admin: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if is_admin:
                rows = conn.execute("SELECT * FROM conversations ORDER BY updated_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM conversations WHERE user_id = ? OR user_id IS NULL ORDER BY updated_at DESC",
                    (user_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def rename_conversation(self, conversation_id: str, title: str) -> bool:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE conversations SET title = ?, updated_at = ? WHERE conversation_id = ?",
                (title.strip(), now, conversation_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def move_conversation(self, conversation_id: str, workspace_id: Optional[str]) -> bool:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE conversations SET workspace_id = ?, updated_at = ? WHERE conversation_id = ?",
                (workspace_id, now, conversation_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM conversation_messages WHERE conversation_id = ?", (conversation_id,))
            conn.execute("DELETE FROM conversation_audits WHERE conversation_id = ?", (conversation_id,))
            cur = conn.execute("DELETE FROM conversations WHERE conversation_id = ?", (conversation_id,))
            conn.commit()
            return cur.rowcount > 0

    def check_conversation_access(self, conversation_id: str, user_id: str, is_admin: bool = False) -> None:
        if is_admin:
            return
        conv = self.get_conversation(conversation_id)
        if conv is not None and conv.get("user_id") and conv["user_id"] != user_id:
            raise PermissionError(f"You do not have access to conversation '{conversation_id}'.")

    def append_message(
        self,
        *,
        message_id: str,
        conversation_id: str,
        thread_id: str,
        role: str,
        content: str,
        message_type: str = "chat",
        workspace_id: Optional[str] = None,
        user_id: Optional[str] = None,
        guideline_id: Optional[str] = None,
        guideline_filename: Optional[str] = None,
        audit_run_id: Optional[str] = None,
        citations: Optional[list[dict[str, Any]]] = None,
        evidence_citations: Optional[list[dict[str, Any]]] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Persist a message idempotently (no duplicate if message_id already exists). Returns True if inserted."""
        now = _utc_now()
        with self._lock, self._connect() as conn:
            self.ensure_conversation(
                conversation_id=conversation_id,
                thread_id=thread_id,
                workspace_id=workspace_id,
                user_id=user_id,
            )
            existing = conn.execute(
                "SELECT 1 FROM conversation_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if existing is not None:
                return False

            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM conversation_messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            next_seq = int(row["max_seq"]) + 1

            conn.execute(
                """
                INSERT INTO conversation_messages (
                    message_id, conversation_id, seq, role, content, message_type,
                    guideline_id, guideline_filename, audit_run_id,
                    citations_json, evidence_citations_json, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    conversation_id,
                    next_seq,
                    role,
                    content,
                    message_type,
                    guideline_id,
                    guideline_filename,
                    audit_run_id,
                    json.dumps(citations or []),
                    json.dumps(evidence_citations or []),
                    json.dumps(metadata or {}),
                    now,
                ),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, conversation_id),
            )
            conn.commit()
            return True

    def save_audit_artifact(
        self,
        *,
        audit_run_id: str,
        conversation_id: str,
        thread_id: str,
        target_url: str,
        audit_status: str,
        crawl_status: str,
        discovered_pages: int,
        audited_pages: int,
        failed_pages: int,
        coverage_percent: float,
        findings: list[dict[str, Any]],
        report_markdown: Optional[str],
        guideline_id: Optional[str],
        guideline_filename: Optional[str],
        citations: list[dict[str, Any]],
        evidence_citations: list[dict[str, Any]],
        created_at: str,
        completed_at: Optional[str],
    ) -> None:
        with self._lock, self._connect() as conn:
            self.ensure_conversation(conversation_id=conversation_id, thread_id=thread_id)
            existing = conn.execute(
                "SELECT seq FROM conversation_audits WHERE audit_run_id = ?",
                (audit_run_id,),
            ).fetchone()
            if existing is not None:
                seq = int(existing["seq"])
            else:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM conversation_audits WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                seq = int(row["max_seq"]) + 1

            conn.execute(
                """
                INSERT INTO conversation_audits (
                    audit_run_id, conversation_id, thread_id, seq, target_url,
                    audit_status, crawl_status, discovered_pages, audited_pages,
                    failed_pages, coverage_percent, findings_count, findings_json,
                    report_markdown, guideline_id, guideline_filename,
                    citations_json, evidence_citations_json, created_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(audit_run_id) DO UPDATE SET
                    audit_status = excluded.audit_status,
                    crawl_status = excluded.crawl_status,
                    discovered_pages = excluded.discovered_pages,
                    audited_pages = excluded.audited_pages,
                    failed_pages = excluded.failed_pages,
                    coverage_percent = excluded.coverage_percent,
                    findings_count = excluded.findings_count,
                    findings_json = excluded.findings_json,
                    report_markdown = excluded.report_markdown,
                    guideline_id = excluded.guideline_id,
                    guideline_filename = excluded.guideline_filename,
                    citations_json = excluded.citations_json,
                    evidence_citations_json = excluded.evidence_citations_json,
                    completed_at = excluded.completed_at
                """,
                (
                    audit_run_id,
                    conversation_id,
                    thread_id,
                    seq,
                    target_url,
                    audit_status,
                    crawl_status,
                    discovered_pages,
                    audited_pages,
                    failed_pages,
                    coverage_percent,
                    len(findings),
                    json.dumps(findings),
                    report_markdown,
                    guideline_id,
                    guideline_filename,
                    json.dumps(citations),
                    json.dumps(evidence_citations),
                    created_at,
                    completed_at,
                ),
            )
            conn.commit()

    def get_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM conversation_messages WHERE conversation_id = ? ORDER BY seq ASC",
                (conversation_id,),
            ).fetchall()
            return [self._row_to_msg(r) for r in rows]

    def get_audit_artifacts(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM conversation_audits WHERE conversation_id = ? ORDER BY seq ASC",
                (conversation_id,),
            ).fetchall()
            return [self._row_to_audit(r) for r in rows]

    def update_rolling_summary(self, conversation_id: str, summary: str, last_summarized_seq: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET rolling_summary = ?, last_summarized_seq = ?, updated_at = ? WHERE conversation_id = ?",
                (summary, last_summarized_seq, _utc_now(), conversation_id),
            )
            conn.commit()

    def get_context_bundle(
        self,
        *,
        conversation_id: str,
        thread_id: str,
        recent_limit: int = 14,
    ) -> ConversationContextBundle:
        with self._lock, self._connect() as conn:
            self.ensure_conversation(conversation_id=conversation_id, thread_id=thread_id)
            conv_row = conn.execute(
                "SELECT rolling_summary, last_summarized_seq FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            rolling_summary = conv_row["rolling_summary"] if conv_row else None
            last_seq = int(conv_row["last_summarized_seq"]) if conv_row else 0

            all_msgs = self.get_messages(conversation_id)
            total = len(all_msgs)
            if total > recent_limit:
                cutoff = total - recent_limit
                recent = all_msgs[cutoff:]
                older = [m for m in all_msgs[:cutoff] if m["seq"] > last_seq]
            else:
                recent = all_msgs
                older = []

            audits = self.get_audit_artifacts(conversation_id)
            return ConversationContextBundle(
                conversation_id=conversation_id,
                thread_id=thread_id,
                rolling_summary=rolling_summary,
                last_summarized_seq=last_seq,
                recent_messages=recent,
                older_messages_for_summary=older,
                audits=audits,
                total_messages=total,
            )

    @staticmethod
    def _row_to_msg(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "message_id": r["message_id"],
            "conversation_id": r["conversation_id"],
            "seq": r["seq"],
            "role": r["role"],
            "content": r["content"],
            "message_type": r["message_type"],
            "guideline_id": r["guideline_id"],
            "guideline_filename": r["guideline_filename"],
            "audit_run_id": r["audit_run_id"],
            "citations": json.loads(r["citations_json"] or "[]"),
            "evidence_citations": json.loads(r["evidence_citations_json"] or "[]"),
            "metadata": json.loads(r["metadata_json"] or "{}"),
            "created_at": r["created_at"],
        }

    @staticmethod
    def _row_to_audit(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "audit_run_id": r["audit_run_id"],
            "conversation_id": r["conversation_id"],
            "thread_id": r["thread_id"],
            "seq": r["seq"],
            "target_url": r["target_url"],
            "audit_status": r["audit_status"],
            "crawl_status": r["crawl_status"],
            "discovered_pages": r["discovered_pages"],
            "audited_pages": r["audited_pages"],
            "failed_pages": r["failed_pages"],
            "coverage_percent": r["coverage_percent"],
            "findings_count": r["findings_count"],
            "findings": json.loads(r["findings_json"] or "[]"),
            "report_markdown": r["report_markdown"],
            "guideline_id": r["guideline_id"],
            "guideline_filename": r["guideline_filename"],
            "citations": json.loads(r["citations_json"] or "[]"),
            "evidence_citations": json.loads(r["evidence_citations_json"] or "[]"),
            "created_at": r["created_at"],
            "completed_at": r["completed_at"],
        }


    # --- Persistent Audit Runs & Crawl Sessions (Phase 2) ---
    def upsert_audit_run(
        self,
        *,
        audit_run_id: str,
        crawl_id: str,
        target_url: str,
        status: str,
        user_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        progress: float = 0.0,
        current_stage: Optional[str] = None,
        discovered_pages: int = 0,
        audited_pages: int = 0,
        failed_pages: int = 0,
        skipped_pages: int = 0,
        unreached_pages: int = 0,
        coverage_percent: float = 0.0,
        findings_count: int = 0,
        report_markdown: Optional[str] = None,
        guideline_id: Optional[str] = None,
        guideline_filename: Optional[str] = None,
        citations: Optional[list[dict[str, Any]]] = None,
        evidence_citations: Optional[list[dict[str, Any]]] = None,
        usage: Optional[dict[str, Any]] = None,
        error_message: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
    ) -> None:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_runs (
                    audit_run_id, crawl_id, user_id, workspace_id, conversation_id, thread_id,
                    target_url, status, progress, current_stage,
                    discovered_pages, audited_pages, failed_pages, skipped_pages, unreached_pages,
                    coverage_percent, findings_count, report_markdown,
                    guideline_id, guideline_filename, citations_json, evidence_citations_json,
                    usage_json, error_message, started_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(audit_run_id) DO UPDATE SET
                    status = excluded.status,
                    progress = excluded.progress,
                    current_stage = excluded.current_stage,
                    discovered_pages = excluded.discovered_pages,
                    audited_pages = excluded.audited_pages,
                    failed_pages = excluded.failed_pages,
                    skipped_pages = excluded.skipped_pages,
                    unreached_pages = excluded.unreached_pages,
                    coverage_percent = excluded.coverage_percent,
                    findings_count = excluded.findings_count,
                    report_markdown = COALESCE(excluded.report_markdown, audit_runs.report_markdown),
                    guideline_filename = COALESCE(excluded.guideline_filename, audit_runs.guideline_filename),
                    citations_json = CASE WHEN excluded.citations_json != '[]' THEN excluded.citations_json ELSE audit_runs.citations_json END,
                    evidence_citations_json = CASE WHEN excluded.evidence_citations_json != '[]' THEN excluded.evidence_citations_json ELSE audit_runs.evidence_citations_json END,
                    usage_json = CASE WHEN excluded.usage_json != '{}' THEN excluded.usage_json ELSE audit_runs.usage_json END,
                    error_message = COALESCE(excluded.error_message, audit_runs.error_message),
                    updated_at = excluded.updated_at,
                    completed_at = COALESCE(excluded.completed_at, audit_runs.completed_at)
                """,
                (
                    audit_run_id,
                    crawl_id,
                    user_id,
                    workspace_id,
                    conversation_id,
                    thread_id,
                    target_url,
                    status,
                    progress,
                    current_stage,
                    discovered_pages,
                    audited_pages,
                    failed_pages,
                    skipped_pages,
                    unreached_pages,
                    coverage_percent,
                    findings_count,
                    report_markdown,
                    guideline_id,
                    guideline_filename,
                    json.dumps(citations or []),
                    json.dumps(evidence_citations or []),
                    json.dumps(usage or {}),
                    error_message,
                    started_at or now,
                    now,
                    completed_at,
                ),
            )
            conn.commit()

    def get_audit_run(self, audit_run_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audit_runs WHERE audit_run_id = ?",
                (audit_run_id,),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["citations"] = json.loads(d.pop("citations_json", "[]") or "[]")
        d["evidence_citations"] = json.loads(d.pop("evidence_citations_json", "[]") or "[]")
        d["usage"] = json.loads(d.pop("usage_json", "{}") or "{}")
        return d

    def upsert_crawl_session(
        self,
        *,
        crawl_id: str,
        original_url: str,
        origin: str,
        status: str,
        audit_run_id: Optional[str] = None,
        user_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        config: Optional[dict[str, Any]] = None,
        pages_discovered: int = 0,
        pages_queued: int = 0,
        pages_visited: int = 0,
        pages_succeeded: int = 0,
        pages_failed: int = 0,
        pages_skipped: int = 0,
        current_url: Optional[str] = None,
        current_action: Optional[str] = None,
        current_depth: int = 0,
        is_paused: bool = False,
        error_message: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
    ) -> None:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO crawl_sessions (
                    crawl_id, audit_run_id, user_id, workspace_id, original_url, origin,
                    config_json, status, pages_discovered, pages_queued, pages_visited,
                    pages_succeeded, pages_failed, pages_skipped, current_url, current_action,
                    current_depth, is_paused, error_message, started_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(crawl_id) DO UPDATE SET
                    audit_run_id = COALESCE(excluded.audit_run_id, crawl_sessions.audit_run_id),
                    status = excluded.status,
                    pages_discovered = excluded.pages_discovered,
                    pages_queued = excluded.pages_queued,
                    pages_visited = excluded.pages_visited,
                    pages_succeeded = excluded.pages_succeeded,
                    pages_failed = excluded.pages_failed,
                    pages_skipped = excluded.pages_skipped,
                    current_url = excluded.current_url,
                    current_action = excluded.current_action,
                    current_depth = excluded.current_depth,
                    is_paused = excluded.is_paused,
                    error_message = COALESCE(excluded.error_message, crawl_sessions.error_message),
                    updated_at = excluded.updated_at,
                    completed_at = COALESCE(excluded.completed_at, crawl_sessions.completed_at)
                """,
                (
                    crawl_id,
                    audit_run_id,
                    user_id,
                    workspace_id,
                    original_url,
                    origin,
                    json.dumps(config or {}),
                    status,
                    pages_discovered,
                    pages_queued,
                    pages_visited,
                    pages_succeeded,
                    pages_failed,
                    pages_skipped,
                    current_url,
                    current_action,
                    current_depth,
                    1 if is_paused else 0,
                    error_message,
                    started_at or now,
                    now,
                    completed_at,
                ),
            )
            conn.commit()

    def get_crawl_session(self, crawl_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawl_sessions WHERE crawl_id = ?",
                (crawl_id,),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["config"] = json.loads(d.pop("config_json", "{}") or "{}")
        d["is_paused"] = bool(d.get("is_paused", 0))
        return d

    def mark_interrupted_executions(self) -> tuple[int, int]:
        """On backend startup, mark any in-flight audit_runs/crawl_sessions from a prior process as interrupted."""
        now = _utc_now()
        msg = "Execution interrupted by backend restart before completion."
        with self._lock, self._connect() as conn:
            c1 = conn.execute(
                """
                UPDATE audit_runs
                SET status = 'interrupted', error_message = COALESCE(error_message, ?),
                    updated_at = ?, completed_at = COALESCE(completed_at, ?)
                WHERE status IN ('queued', 'crawling', 'analyzing', 'synthesizing', 'running', 'paused')
                """,
                (msg, now, now),
            ).rowcount
            c2 = conn.execute(
                """
                UPDATE crawl_sessions
                SET status = 'interrupted', current_action = 'Interrupted by server restart',
                    error_message = COALESCE(error_message, ?), is_paused = 0,
                    updated_at = ?, completed_at = COALESCE(completed_at, ?)
                WHERE status IN ('running', 'paused', 'queued')
                """,
                (msg, now, now),
            ).rowcount
            conn.commit()
        return int(c1 or 0), int(c2 or 0)


class SQLiteCheckpointSaver(BaseCheckpointSaver):
    """Persistent SQLite-backed LangGraph checkpointer keyed by thread_id."""

    def __init__(self, db_path: Optional[Path] = None):
        super().__init__()
        self.db_path = Path(db_path or _default_conversations_db_path())
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_tables(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS langgraph_checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    parent_checkpoint_id TEXT,
                    type TEXT NOT NULL,
                    checkpoint BLOB NOT NULL,
                    meta_type TEXT NOT NULL DEFAULT 'msgpack',
                    metadata BLOB NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                );
                """
            )
            cp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(langgraph_checkpoints);").fetchall()}
            if "meta_type" not in cp_cols:
                conn.execute("ALTER TABLE langgraph_checkpoints ADD COLUMN meta_type TEXT NOT NULL DEFAULT 'msgpack';")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS langgraph_writes (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    type TEXT NOT NULL,
                    value BLOB NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                );
                """
            )
            conn.commit()

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = get_checkpoint_id(config)

        with self._lock, self._connect() as conn:
            if checkpoint_id:
                row = conn.execute(
                    "SELECT * FROM langgraph_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                    (thread_id, checkpoint_ns, checkpoint_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM langgraph_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? ORDER BY checkpoint_id DESC LIMIT 1",
                    (thread_id, checkpoint_ns),
                ).fetchone()
            if row is None:
                return None

            cid = row["checkpoint_id"]
            write_rows = conn.execute(
                "SELECT task_id, channel, type, value FROM langgraph_writes WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ? ORDER BY idx ASC",
                (thread_id, checkpoint_ns, cid),
            ).fetchall()

        checkpoint = self.serde.loads_typed((row["type"], row["checkpoint"]))
        meta_type = row["meta_type"] if "meta_type" in row.keys() else "msgpack"
        metadata = self.serde.loads_typed((meta_type, row["metadata"]))
        pending_writes = [
            (w["task_id"], w["channel"], self.serde.loads_typed((w["type"], w["value"])))
            for w in write_rows
        ]
        parent_cfg = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": row["parent_checkpoint_id"],
                }
            }
            if row["parent_checkpoint_id"]
            else None
        )
        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": cid,
                }
            },
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_cfg,
            pending_writes=pending_writes,
        )

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        if not config:
            return iter([])
        tup = self.get_tuple(config)
        return iter([tup] if tup else [])

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        cid = checkpoint["id"]
        parent_cid = config["configurable"].get("checkpoint_id")
        cp_type, cp_bytes = self.serde.dumps_typed(checkpoint)
        meta_type, meta_bytes = self.serde.dumps_typed(metadata)

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO langgraph_checkpoints (
                    thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                    type, checkpoint, meta_type, metadata
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (thread_id, checkpoint_ns, cid, parent_cid, cp_type, cp_bytes, meta_type, meta_bytes),
            )
            conn.commit()
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": cid,
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        cid = config["configurable"]["checkpoint_id"]
        with self._lock, self._connect() as conn:
            for idx, (channel, val) in enumerate(writes):
                val_type, val_bytes = self.serde.dumps_typed(val)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO langgraph_writes (
                        thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (thread_id, checkpoint_ns, cid, task_id, idx, channel, val_type, val_bytes),
                )
            conn.commit()


conversation_store = ConversationStore()
checkpoint_saver = SQLiteCheckpointSaver()

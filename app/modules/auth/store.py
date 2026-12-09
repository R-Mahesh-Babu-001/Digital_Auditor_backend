"""SQLite persistence for users, revoked JWT tokens, and workspace ownership."""
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Optional
import uuid

from app.modules.auth.models import AuthenticatedUser, Role
from app.modules.auth.security import hash_password, verify_password
from app.modules.knowledge.config import BACKEND_DIR


def _default_auth_db_path() -> Path:
    env_path = os.getenv("CONVERSATIONS_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    data_dir = os.getenv("DATA_DIR", "").strip()
    base = Path(data_dir) if data_dir else (BACKEND_DIR / "data")
    return base / "conversations.sqlite3"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class UserRecord:
    user_id: str
    email: str
    full_name: str
    password_hash: str
    role: Role
    is_active: bool
    created_at: str
    updated_at: str


class AuthStore:
    """Thread-safe SQLite store for users, token revocations, and workspaces."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or _default_auth_db_path())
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
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    full_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS revoked_tokens (
                    jti TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_revoked_tokens_exp ON revoked_tokens(expires_at);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS workspaces (
                    workspace_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workspaces_owner ON workspaces(owner_user_id);"
            )
            conn.commit()

    def count_users(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return int(row["cnt"]) if row else 0

    def create_user(
        self,
        *,
        email: str,
        password: str,
        full_name: str,
        role: Role = Role.AUDITOR,
    ) -> UserRecord:
        norm_email = email.strip().lower()
        pw_hash = hash_password(password)
        now = _utc_now()
        user_id = str(uuid.uuid4())
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT 1 FROM users WHERE email = ?", (norm_email,)).fetchone()
            if existing is not None:
                raise ValueError(f"An account with email '{norm_email}' already exists.")
            conn.execute(
                """
                INSERT INTO users (user_id, email, full_name, password_hash, role, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (user_id, norm_email, full_name.strip() or "Audit User", pw_hash, role.value, now, now),
            )
            conn.commit()
        return UserRecord(
            user_id=user_id,
            email=norm_email,
            full_name=full_name.strip() or "Audit User",
            password_hash=pw_hash,
            role=role,
            is_active=True,
            created_at=now,
            updated_at=now,
        )

    def authenticate_user(self, *, email: str, password: str) -> Optional[UserRecord]:
        norm_email = email.strip().lower()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (norm_email,)).fetchone()
        if row is None or not bool(row["is_active"]):
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return self._row_to_user(row)

    def get_user_by_id(self, user_id: str) -> Optional[UserRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def revoke_token(self, *, jti: str, user_id: str, expires_at: int) -> None:
        now = _utc_now()
        now_ts = int(datetime.now(timezone.utc).timestamp())
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM revoked_tokens WHERE expires_at < ?", (now_ts,))
            conn.execute(
                """
                INSERT OR IGNORE INTO revoked_tokens (jti, user_id, expires_at, revoked_at)
                VALUES (?, ?, ?, ?)
                """,
                (jti, user_id, expires_at, now),
            )
            conn.commit()

    def is_token_revoked(self, jti: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT 1 FROM revoked_tokens WHERE jti = ?", (jti,)).fetchone()
        return row is not None

    # --- Workspace ownership & CRUD ---
    def create_workspace(
        self,
        *,
        owner_user_id: str,
        name: str,
        description: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> dict[str, Any]:
        ws_id = (workspace_id or "").strip() or str(uuid.uuid4())
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO workspaces (workspace_id, owner_user_id, name, description, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ws_id, owner_user_id, name.strip(), description.strip() if description else None, now, now),
            )
            conn.commit()
        return {
            "workspace_id": ws_id,
            "owner_user_id": owner_user_id,
            "name": name.strip(),
            "description": description.strip() if description else None,
            "created_at": now,
            "updated_at": now,
        }

    def list_workspaces(self, user: AuthenticatedUser) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if user.role == Role.ADMIN:
                rows = conn.execute("SELECT * FROM workspaces ORDER BY updated_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workspaces WHERE owner_user_id = ? ORDER BY updated_at DESC",
                    (user.user_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_workspace(self, workspace_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return dict(row) if row else None

    def update_workspace(
        self,
        *,
        workspace_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
            if existing is None:
                return None
            next_name = name.strip() if name and name.strip() else existing["name"]
            next_desc = description.strip() if description is not None else existing["description"]
            conn.execute(
                "UPDATE workspaces SET name = ?, description = ?, updated_at = ? WHERE workspace_id = ?",
                (next_name, next_desc, now, workspace_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return dict(row) if row else None

    def delete_workspace(self, workspace_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM workspaces WHERE workspace_id = ?", (workspace_id,))
            conn.commit()
            return cur.rowcount > 0

    def check_workspace_access(
        self,
        user: AuthenticatedUser,
        workspace_id: Optional[str],
        *,
        auto_provision: bool = False,
    ) -> None:
        """Verify that user is authorized to access workspace_id. Raises PermissionError on violation."""
        if not workspace_id or workspace_id.strip() in ("", "__default__"):
            return
        ws_id = workspace_id.strip()
        if user.role == Role.ADMIN:
            return
        ws = self.get_workspace(ws_id)
        if ws is None:
            if auto_provision and user.role in (Role.ADMIN, Role.AUDITOR):
                self.create_workspace(
                    owner_user_id=user.user_id,
                    name=ws_id,
                    workspace_id=ws_id,
                )
                return
            raise PermissionError(f"Workspace '{ws_id}' does not exist or is not accessible.")
        if ws["owner_user_id"] != user.user_id:
            raise PermissionError(f"You do not have access to workspace '{ws_id}'.")

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> UserRecord:
        return UserRecord(
            user_id=row["user_id"],
            email=row["email"],
            full_name=row["full_name"],
            password_hash=row["password_hash"],
            role=Role(row["role"]),
            is_active=bool(row["is_active"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


auth_store = AuthStore()

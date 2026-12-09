"""Domain models and roles for authentication and RBAC."""
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Role(str, Enum):
    ADMIN = "ADMIN"
    AUDITOR = "AUDITOR"
    REVIEWER = "REVIEWER"
    VIEWER = "VIEWER"


# Role capability sets
WRITE_ROLES = {Role.ADMIN, Role.AUDITOR}
AUDIT_RUN_ROLES = {Role.ADMIN, Role.AUDITOR}
CHAT_ROLES = {Role.ADMIN, Role.AUDITOR, Role.REVIEWER}
READ_ROLES = {Role.ADMIN, Role.AUDITOR, Role.REVIEWER, Role.VIEWER}


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    email: str
    full_name: str
    role: Role
    is_active: bool = True
    token_jti: str = ""
    created_at: Optional[str] = None

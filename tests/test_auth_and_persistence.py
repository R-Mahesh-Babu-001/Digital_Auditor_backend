"""Tests for Authentication, RBAC, Workspace/Conversation Isolation, Rate Limiting, and Persistent Execution State."""
from datetime import timedelta
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.modules.auth.dependencies import rate_limiter
from app.modules.auth.models import Role
from app.modules.auth.security import create_jwt_token
from app.modules.auth.store import auth_store
from app.modules.audit.service import audit_service
from app.modules.conversations.store import conversation_store
from app.modules.crawler.manager import crawl_manager


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def _register_and_headers(client: TestClient, email: str, password: str = "StrongPass123!", role: str | None = None):
    payload = {"email": email, "password": password, "full_name": email.split("@")[0]}
    if role:
        payload["role"] = role
    res = client.post("/api/auth/register", json=payload)
    assert res.status_code == 200, res.text
    data = res.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data


def test_unauthenticated_access_rejected():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/workspaces").status_code == 401
        assert client.get("/api/conversations").status_code == 401
        assert client.get("/api/knowledge/documents").status_code == 401
        assert client.post("/api/audit/chat", json={"question": "hi"}).status_code == 401
        assert client.post("/api/audit/runs/start", json={"url": "https://example.com"}).status_code == 401


def test_register_login_refresh_logout_and_expired_token(tmp_path, monkeypatch):
    # Ensure user creation works cleanly
    with TestClient(app) as client:
        email = f"auditor_{id(client)}@example.com"
        headers, reg_data = _register_and_headers(client, email)
        assert reg_data["user"]["role"] == "AUDITOR"

        # Me endpoint
        me = client.get("/api/auth/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["email"] == email

        # Invalid login
        bad_login = client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
        assert bad_login.status_code == 401

        # Valid login
        good_login = client.post("/api/auth/login", json={"email": email, "password": "StrongPass123!"})
        assert good_login.status_code == 200
        refresh_tok = good_login.json()["refresh_token"]

        # Refresh rotation
        ref_res = client.post("/api/auth/refresh", json={"refresh_token": refresh_tok})
        assert ref_res.status_code == 200
        new_access = ref_res.json()["access_token"]
        # Old refresh token must be revoked
        assert client.post("/api/auth/refresh", json={"refresh_token": refresh_tok}).status_code == 401

        # Logout revokes access token
        out_res = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {new_access}"})
        assert out_res.status_code == 200
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_access}"}).status_code == 401

        # Expired token rejected
        expired_tok, _, _ = create_jwt_token(
            subject=reg_data["user"]["user_id"],
            email=email,
            role="AUDITOR",
            token_type="access",
            expires_delta=timedelta(seconds=-10),
        )
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired_tok}"}).status_code == 401


def test_rbac_viewer_cannot_mutate_or_start_audit():
    with TestClient(app) as client:
        viewer_email = f"viewer_{id(client)}@example.com"
        headers, _ = _register_and_headers(client, viewer_email, role="VIEWER")

        assert client.get("/api/workspaces", headers=headers).status_code == 200
        assert client.post("/api/workspaces", headers=headers, json={"name": "Nope"}).status_code == 403
        assert client.post("/api/audit/runs/start", headers=headers, json={"url": "https://example.com"}).status_code == 403
        assert client.post("/api/audit/chat", headers=headers, json={"question": "hello"}).status_code == 403


def test_cross_user_workspace_and_conversation_isolation():
    with TestClient(app) as client:
        h1, u1 = _register_and_headers(client, f"user1_{id(client)}@example.com")
        h2, u2 = _register_and_headers(client, f"user2_{id(client)}@example.com")

        # User 1 creates workspace
        ws_res = client.post("/api/workspaces", headers=h1, json={"name": "User1 WS"})
        assert ws_res.status_code == 200
        ws_id = ws_res.json()["workspace"]["workspace_id"]

        # User 2 cannot upload to or list User 1's workspace
        list_2 = client.get("/api/knowledge/documents", headers=h2, params={"workspace_id": ws_id})
        assert list_2.status_code == 403
        del_2 = client.delete(f"/api/workspaces/{ws_id}", headers=h2)
        assert del_2.status_code == 403

        # User 1 owns a conversation
        conv_id = f"conv-iso-{id(client)}"
        conversation_store.ensure_conversation(
            conversation_id=conv_id,
            thread_id="01930000-0000-7000-8000-000000000001",
            workspace_id=ws_id,
            user_id=u1["user"]["user_id"],
        )
        assert client.get(f"/api/conversations/{conv_id}/history", headers=h1).status_code == 200
        assert client.get(f"/api/conversations/{conv_id}/history", headers=h2).status_code == 403


def test_persistent_audit_and_crawl_recovery_after_restart():
    with TestClient(app) as client:
        h1, u1 = _register_and_headers(client, f"persist_{id(client)}@example.com")
        h2, _ = _register_and_headers(client, f"other_{id(client)}@example.com")
        uid = u1["user"]["user_id"]

        audit_id = f"audit-persist-{id(client)}"
        crawl_id = f"crawl-persist-{id(client)}"

        conversation_store.upsert_audit_run(
            audit_run_id=audit_id,
            crawl_id=crawl_id,
            user_id=uid,
            target_url="https://example.com",
            status="crawling",
            current_stage="crawling",
            discovered_pages=5,
            audited_pages=2,
            coverage_percent=40.0,
        )
        conversation_store.upsert_crawl_session(
            crawl_id=crawl_id,
            audit_run_id=audit_id,
            user_id=uid,
            original_url="https://example.com",
            origin="https://example.com",
            status="running",
            pages_discovered=5,
            pages_visited=2,
        )

        # Simulate backend restart marking in-flight executions as interrupted
        c_a, c_c = conversation_store.mark_interrupted_executions()
        assert c_a >= 1
        assert c_c >= 1

        # Clear in-memory dicts to prove SQLite fallback works
        audit_service._runs.pop(audit_id, None)
        crawl_manager._sessions.pop(crawl_id, None)

        a_res = client.get(f"/api/audit/runs/{audit_id}/status", headers=h1)
        assert a_res.status_code == 200
        assert a_res.json()["status"] == "interrupted"
        assert "restart" in (a_res.json()["error"] or "").lower()

        c_res = client.get(f"/api/crawler/{crawl_id}/status", headers=h1)
        assert c_res.status_code == 200
        assert c_res.json()["status"] == "interrupted"

        # Cross-user access to persisted run is blocked
        assert client.get(f"/api/audit/runs/{audit_id}/status", headers=h2).status_code == 403
        assert client.get(f"/api/crawler/{crawl_id}/status", headers=h2).status_code == 403


def test_rate_limiting_enforced(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    with TestClient(app) as client:
        for i in range(20):
            res = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrongpassword"})
            assert res.status_code == 401
        blocked = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrongpassword"})
        assert blocked.status_code == 429


def test_profile_me_returns_authenticated_user_without_sensitive_fields():
    with TestClient(app) as client:
        email_a = f"profile_a_{id(client)}@example.com"
        email_b = f"profile_b_{id(client)}@example.com"
        h_a, _ = _register_and_headers(client, email_a, role="AUDITOR")
        h_b, _ = _register_and_headers(client, email_b, role="REVIEWER")

        me_a = client.get("/api/auth/me", headers=h_a)
        assert me_a.status_code == 200
        body_a = me_a.json()
        assert body_a["email"] == email_a
        assert body_a["role"] == "AUDITOR"
        assert body_a["created_at"] is not None
        assert "password_hash" not in body_a
        assert "token_jti" not in body_a

        me_b = client.get("/api/auth/me", headers=h_b)
        assert me_b.status_code == 200
        body_b = me_b.json()
        assert body_b["email"] == email_b
        assert body_b["role"] == "REVIEWER"
        assert body_b["user_id"] != body_a["user_id"]


def test_orchestrator_mode_routing_context():
    from app.agents.orchestrator import orchestrate_intent
    import app.agents.audit_agent  # noqa: F401
    from app.main import AuditRequest

    req_default = AuditRequest(question="Explain ISO 27001")
    assert req_default.mode == "chat"

    req_audit = AuditRequest(question="Audit security headers", mode="audit")
    assert req_audit.mode == "audit"

    chat_route = orchestrate_intent({"user_message": "What is TLS?", "mode": "chat"})
    assert chat_route["selected_agent_id"] == "digital_audit"
    assert chat_route["detected_intent"] == "audit_copilot"

    audit_route = orchestrate_intent({"user_message": "Check security headers", "mode": "audit"})
    assert audit_route["selected_agent_id"] == "digital_audit"
    assert audit_route["detected_intent"] == "audit_execution"

"""Tests for the mandatory URL validation gate in Audit mode."""
import socket
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from app.agents.contracts import AgentResult
from app.agents.orchestrator import run_orchestrator
from app.main import app
from app.modules.auth.dependencies import rate_limiter
from app.modules.browser.security import validate_audit_url_input, validate_url_security
from app.modules.conversations.store import conversation_store
from app.observability import generate_uuid7


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def _mock_public_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]


def _mock_private_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 443))]


def test_url_validation_rules_http_https_and_rejections():
    with patch("app.modules.browser.security.socket.getaddrinfo", side_effect=_mock_public_dns):
        st_http, url_http, err_http = validate_audit_url_input("Audit http://example.com/path")
        assert st_http == "approved"
        assert url_http == "http://example.com/path"
        assert err_http is None

        st_https, url_https, err_https = validate_audit_url_input("https://example.com")
        assert st_https == "approved"
        assert url_https == "https://example.com/"
        assert err_https is None

    # Missing URL
    st_missing, url_missing, _ = validate_audit_url_input("Perform a full security audit")
    assert st_missing == "missing"
    assert url_missing is None

    # Unsupported protocols
    for bad in ("file:///etc/passwd", "ftp://example.com", "javascript:alert(1)"):
        st, u, err = validate_audit_url_input(bad)
        assert st == "invalid", f"Expected {bad} to be invalid"
        assert u is None
        assert err

    # Malformed URLs & embedded credentials
    for malformed in (
        "https://example..com",
        "http://",
        "https://example.com:99999",
        "https://user:pass@example.com",
    ):
        st, u, err = validate_audit_url_input(malformed)
        assert st == "invalid", f"Expected {malformed} to be invalid"
        assert u is None

    # Localhost & private networks
    for ssrf_target in (
        "http://localhost:8000",
        "http://127.0.0.1",
        "http://10.0.0.1",
        "http://192.168.1.1",
        "http://169.254.169.254/latest/meta-data",
    ):
        st, u, err = validate_audit_url_input(ssrf_target)
        assert st == "invalid", f"Expected {ssrf_target} to be blocked"
        assert u is None

    # DNS resolution returning private IP is blocked
    with patch("app.modules.browser.security.socket.getaddrinfo", side_effect=_mock_private_dns):
        ok, reason, _ = validate_url_security("https://rebind.example.com")
        assert ok is False
        assert "non-public" in reason.lower() or "private" in reason.lower()


def test_audit_mode_missing_and_invalid_url_never_invokes_agent_or_crawler():
    agent_mock = MagicMock()
    audit_start_mock = MagicMock()
    crawl_start_mock = MagicMock()

    with (
        patch("app.agents.audit_agent.invoke_digital_audit_subgraph", agent_mock),
        patch("app.modules.audit.service.audit_service.start_audit", audit_start_mock),
        patch("app.modules.crawler.manager.crawl_manager.register_session", crawl_start_mock),
        patch("app.modules.crawler.manager.crawl_manager.create_crawl_context", crawl_start_mock),
    ):
        conv_id = generate_uuid7()
        tid = generate_uuid7()

        # 1. Missing URL
        res_missing = run_orchestrator(
            question="Perform a security and SEO audit",
            thread_id=tid,
            conversation_id=conv_id,
            user_id="user-1",
            workspace_id="ws-1",
            mode="audit",
        )
        assert res_missing["answer"] == "Please provide the website URL you want me to audit before I proceed."
        assert res_missing["requires_url"] is True
        assert res_missing["validated_url"] is None
        assert res_missing["intent"] == "audit_url_required"
        agent_mock.assert_not_called()
        audit_start_mock.assert_not_called()
        crawl_start_mock.assert_not_called()

        # 2. Invalid / SSRF URL
        res_invalid = run_orchestrator(
            question="http://127.0.0.1:8000",
            thread_id=tid,
            conversation_id=conv_id,
            user_id="user-1",
            workspace_id="ws-1",
            mode="audit",
        )
        assert res_invalid["requires_url"] is True
        assert res_invalid["validated_url"] is None
        assert res_invalid["intent"] == "audit_url_invalid"
        assert "invalid or blocked" in res_invalid["answer"].lower()
        agent_mock.assert_not_called()
        audit_start_mock.assert_not_called()
        crawl_start_mock.assert_not_called()

        # 3. Empty message rejected
        with pytest.raises(ValueError):
            run_orchestrator(
                question="   ",
                thread_id=tid,
                conversation_id=conv_id,
                user_id="user-1",
                workspace_id="ws-1",
                mode="audit",
            )


def test_audit_mode_resumes_pending_request_after_valid_url_and_isolates_by_user_workspace():
    captured_tasks = []

    def _fake_agent(task):
        captured_tasks.append(task)
        return AgentResult(
            agent_id="digital_audit",
            status="completed",
            answer=f"Audited {task.validated_url}",
            intent="audit_execution",
        )

    with (
        patch("app.agents.browser.security.socket.getaddrinfo", side_effect=_mock_public_dns)
        if False
        else patch("app.modules.browser.security.socket.getaddrinfo", side_effect=_mock_public_dns),
        patch("app.agents.audit_agent.invoke_digital_audit_subgraph", side_effect=_fake_agent),
    ):
        conv_id = generate_uuid7()
        tid = generate_uuid7()

        # Turn 1: User 1 asks for audit without URL
        r1 = run_orchestrator(
            question="Check accessibility and speed",
            thread_id=tid,
            conversation_id=conv_id,
            user_id="user-1",
            workspace_id="ws-1",
            mode="audit",
        )
        assert r1["requires_url"] is True
        assert len(captured_tasks) == 0

        # Turn 2: Same user & workspace supplies valid URL -> resumes pending request
        r2 = run_orchestrator(
            question="https://example.com",
            thread_id=tid,
            conversation_id=conv_id,
            user_id="user-1",
            workspace_id="ws-1",
            mode="audit",
        )
        assert r2["requires_url"] is False
        assert r2["validated_url"] == "https://example.com/"
        assert r2["answer"] == "Audited https://example.com/"
        assert len(captured_tasks) == 1
        assert captured_tasks[0].validated_url == "https://example.com/"
        assert "Check accessibility and speed" in captured_tasks[0].question

        # Isolation check: User 2 in a different workspace on a new thread cannot inherit User 1's pending request
        tid2 = generate_uuid7()
        conv_id2 = generate_uuid7()
        run_orchestrator(
            question="User 1 private audit",
            thread_id=tid2,
            conversation_id=conv_id2,
            user_id="user-1",
            workspace_id="ws-1",
            mode="audit",
        )
        r_other = run_orchestrator(
            question="https://example.com",
            thread_id=tid2,
            conversation_id=conv_id2,
            user_id="user-2",
            workspace_id="ws-2",
            mode="audit",
        )
        assert len(captured_tasks) == 2
        assert "User 1 private audit" not in captured_tasks[1].question


def test_chat_mode_does_not_require_url_and_uses_shared_rag():
    captured_tasks = []

    def _fake_agent(task):
        captured_tasks.append(task)
        return AgentResult(
            agent_id="digital_audit",
            status="completed",
            answer="Internal auditing evaluates risk and controls.",
            intent="general_chat",
        )

    mock_rag_res = MagicMock()
    mock_rag_res.context_text = "Shared RAG context"
    mock_rag_res.citations = []

    with (
        patch("app.agents.audit_agent.invoke_digital_audit_subgraph", side_effect=_fake_agent),
        patch("app.agents.orchestrator.shared_rag_service.retrieve", return_value=mock_rag_res) as rag_mock,
    ):
        res = run_orchestrator(
            question="Explain internal auditing",
            thread_id=generate_uuid7(),
            conversation_id=generate_uuid7(),
            user_id="user-1",
            workspace_id="ws-1",
            mode="chat",
            shared_knowledge_scope="workspace",
        )
        assert res["requires_url"] is False
        assert "Internal auditing" in res["answer"]
        rag_mock.assert_called_once()
        assert len(captured_tasks) == 1
        assert captured_tasks[0].mode == "chat"


def test_api_audit_chat_enforces_url_gate_in_audit_mode():
    with TestClient(app) as client:
        email = f"urlgate_{id(client)}@example.com"
        reg = client.post(
            "/api/auth/register",
            json={"email": email, "password": "StrongPass123!", "full_name": "Gate Tester"},
        )
        assert reg.status_code == 200
        headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

        # Audit mode without URL -> returns clarification without invoking agent
        res = client.post(
            "/api/audit/chat",
            headers=headers,
            json={"question": "Perform an audit", "mode": "audit"},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["requires_url"] is True
        assert data["validated_url"] is None
        assert data["answer"] == "Please provide the website URL you want me to audit before I proceed."

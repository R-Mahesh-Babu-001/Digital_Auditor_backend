"""Integration tests 1-9 for persistent conversation continuity, LangGraph memory, and turn-scoped guideline invocation."""
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from tests.conftest import authenticate_client
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.agents import audit_agent as audit_agent_module
from app.main import app
from app.modules.conversations.store import ConversationStore, SQLiteCheckpointSaver
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.services.knowledge_service import KnowledgeService


class LocalEmbedder(GeminiEmbedder):
    def __init__(self):
        super().__init__(model="gemini-embedding-2", dimensions=768, api_key="test-key")

    def embed_documents(self, texts: list[str], batch_size: int = 50) -> list[list[float]]:
        return [[0.5] + [0.0] * 767 for _ in texts]

    def embed_query(self, query: str) -> list[float]:
        return [0.5] + [0.0] * 767


@pytest.fixture()
def conv_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "conversations.sqlite3"
    store = ConversationStore(db_path)
    cp = SQLiteCheckpointSaver(db_path)
    monkeypatch.setattr("app.agents.audit_agent.conversation_store", store)
    monkeypatch.setattr("app.modules.conversations.router.conversation_store", store)
    monkeypatch.setattr("app.modules.audit.service.conversation_store", store)
    monkeypatch.setattr(audit_agent_module, "audit_graph", audit_agent_module.graph_builder.compile(checkpointer=cp))

    k_cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        sqlite_path=tmp_path / "knowledge.sqlite3",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="test_conv_v1",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        chunk_size_tokens=800,
        chunk_overlap_tokens=120,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
    )
    k_svc = KnowledgeService(config=k_cfg, embedder=LocalEmbedder())
    monkeypatch.setattr("app.modules.knowledge.router.knowledge_service", k_svc)
    monkeypatch.setattr("app.agents.audit_agent.knowledge_service", k_svc)
    return store, cp, k_svc, db_path


def test_1_2_3_continuity_after_audit_and_non_sticky_guideline(conv_env, monkeypatch):
    store, _, k_svc, _ = conv_env
    client = authenticate_client(TestClient(app))

    conv_id = "01945000-0000-7000-8000-000000000001"
    thread_id = "01945000-0000-7000-8000-000000000002"

    # Upload ITC guideline
    g_res = client.post(
        "/api/knowledge/upload",
        files={"file": ("ITC_Content_Guideline.md", b"# 1. Purpose\nProtect ITC reputation.\n", "text/markdown")},
        data={"workspace_id": "ws-1"},
    ).json()["document"]
    gid = g_res["document_id"]

    # Record completed audit inside this same conversation
    store.append_message(
        message_id="msg-audit-req-1",
        conversation_id=conv_id,
        thread_id=thread_id,
        role="user",
        content="Audit https://bingosnacks.com/",
        message_type="audit_request",
        guideline_id=gid,
        guideline_filename="ITC_Content_Guideline.md",
        audit_run_id="audit-1",
    )
    store.save_audit_artifact(
        audit_run_id="audit-1",
        conversation_id=conv_id,
        thread_id=thread_id,
        target_url="https://bingosnacks.com/",
        audit_status="completed",
        crawl_status="completed",
        discovered_pages=152,
        audited_pages=15,
        failed_pages=0,
        coverage_percent=9.9,
        findings=[
            {
                "finding_id": "F-ACC-01",
                "severity": "Critical",
                "category": "Accessibility",
                "title": "ARIA required child structure violation",
                "observed_value": "3 elements missing required ARIA children",
                "evidence_ref": "[role='list']",
                "recommendation": "Add valid role='listitem' children.",
            }
        ],
        report_markdown="# 1. Purpose\nAssessment of https://bingosnacks.com/ against ITC guideline.",
        guideline_id=gid,
        guideline_filename="ITC_Content_Guideline.md",
        citations=[],
        evidence_citations=[],
        created_at="2026-12-03T10:00:00+00:00",
        completed_at="2026-12-03T10:01:00+00:00",
    )
    store.append_message(
        message_id="msg-audit-rep-1",
        conversation_id=conv_id,
        thread_id=thread_id,
        role="assistant",
        content="# 1. Purpose\nAssessment of https://bingosnacks.com/ against ITC guideline.",
        message_type="audit_report",
        guideline_id=gid,
        guideline_filename="ITC_Content_Guideline.md",
        audit_run_id="audit-1",
    )

    retriever_spy = MagicMock(wraps=k_svc.retriever.retrieve)
    monkeypatch.setattr(k_svc.retriever, "retrieve", retriever_spy)

    captured_prompts = []

    def fake_llm(messages, config=None):
        captured_prompts.append(messages)
        q = messages[-1].content.lower()
        if "what website" in q:
            ans = "We audited https://bingosnacks.com/."
        elif "how many pages" in q:
            ans = "The audit evaluated 15 out of 152 discovered pages."
        elif "simple terms" in q:
            ans = "Some interactive lists are missing required ARIA child roles, which confuses screen readers."
        elif "langgraph" in q:
            ans = "LangGraph is a stateful orchestration framework for LLM workflows."
        else:
            ans = "Summary of findings."
        return SimpleNamespace(
            content=ans,
            usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
            response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
        )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_llm
    monkeypatch.setattr(audit_agent_module, "llm", mock_llm)

    # Follow-up 1 (guideline_id=None)
    r1 = client.post(
        "/api/audit/chat",
        json={
            "question": "What website did we audit?",
            "conversation_id": conv_id,
            "thread_id": thread_id,
            "message_id": "m-1",
            "guideline_id": None,
        },
    )
    assert r1.status_code == 200
    assert "https://bingosnacks.com/" in r1.json()["answer"]
    assert r1.json()["guideline_id"] is None
    retriever_spy.assert_not_called()
    assert "https://bingosnacks.com/" in captured_prompts[-1][-1].content

    # Follow-up 2: How many pages?
    r2 = client.post(
        "/api/audit/chat",
        json={"question": "How many pages were audited?", "conversation_id": conv_id, "thread_id": thread_id, "message_id": "m-2"},
    )
    assert r2.status_code == 200
    assert "15 out of 152" in r2.json()["answer"]
    retriever_spy.assert_not_called()

    # Follow-up 3: Explain finding
    r3 = client.post(
        "/api/audit/chat",
        json={"question": "Explain the accessibility finding in simple terms.", "conversation_id": conv_id, "thread_id": thread_id, "message_id": "m-3"},
    )
    assert r3.status_code == 200
    assert "ARIA" in r3.json()["answer"]
    retriever_spy.assert_not_called()

    # Follow-up 4: General question — guideline is NOT sticky
    r4 = client.post(
        "/api/audit/chat",
        json={"question": "What is LangGraph?", "conversation_id": conv_id, "thread_id": thread_id, "message_id": "m-4"},
    )
    assert r4.status_code == 200
    assert r4.json()["guideline_id"] is None
    retriever_spy.assert_not_called()


def test_4_5_6_7_8_9_reinvoke_multi_audit_reload_and_idempotency(conv_env, monkeypatch):
    store, _, _, db_path = conv_env
    client = authenticate_client(TestClient(app))

    conv_id = "01945000-0000-7000-8000-000000000010"
    thread_id = "01945000-0000-7000-8000-000000000011"

    # Upload two distinct guidelines A and B
    id_a = client.post(
        "/api/knowledge/upload",
        files={"file": ("Guideline-A.md", b"# Alpha Rule\nUse alpha controls.", "text/markdown")},
        data={"workspace_id": "ws-2"},
    ).json()["document"]["document_id"]
    id_b = client.post(
        "/api/knowledge/upload",
        files={"file": ("Guideline-B.md", b"# Beta Rule\nUse beta controls.", "text/markdown")},
        data={"workspace_id": "ws-2"},
    ).json()["document"]["document_id"]

    # Record two audits in the same conversation
    store.save_audit_artifact(
        audit_run_id="audit-a",
        conversation_id=conv_id,
        thread_id=thread_id,
        target_url="https://first-site.com/",
        audit_status="completed",
        crawl_status="completed",
        discovered_pages=20,
        audited_pages=10,
        failed_pages=0,
        coverage_percent=50.0,
        findings=[],
        report_markdown="First audit report",
        guideline_id=None,
        guideline_filename=None,
        citations=[],
        evidence_citations=[],
        created_at="2026-12-03T10:00:00+00:00",
        completed_at="2026-12-03T10:01:00+00:00",
    )
    store.save_audit_artifact(
        audit_run_id="audit-b",
        conversation_id=conv_id,
        thread_id=thread_id,
        target_url="https://second-site.org/",
        audit_status="completed",
        crawl_status="completed",
        discovered_pages=30,
        audited_pages=12,
        failed_pages=0,
        coverage_percent=40.0,
        findings=[],
        report_markdown="Second audit report",
        guideline_id=None,
        guideline_filename=None,
        citations=[],
        evidence_citations=[],
        created_at="2026-12-03T10:05:00+00:00",
        completed_at="2026-12-03T10:06:00+00:00",
    )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = lambda msgs, config=None: SimpleNamespace(
        content=f"Handled: {msgs[-1].content[:60]}",
        usage_metadata={"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
        response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
    )
    monkeypatch.setattr(audit_agent_module, "llm", mock_llm)

    # Invoke Guideline A
    ra = client.post(
        "/api/audit/chat",
        json={
            "question": "Explain alpha controls",
            "conversation_id": conv_id,
            "thread_id": thread_id,
            "message_id": "m-a",
            "guideline_id": id_a,
            "workspace_id": "ws-2",
        },
    )
    assert ra.status_code == 200
    assert ra.json()["citations"][0]["original_filename"] == "Guideline-A.md"

    # Retry same message_id -> idempotent, no duplicate user message
    ra_retry = client.post(
        "/api/audit/chat",
        json={
            "question": "Explain alpha controls",
            "conversation_id": conv_id,
            "thread_id": thread_id,
            "message_id": "m-a",
            "guideline_id": id_a,
            "workspace_id": "ws-2",
        },
    )
    assert ra_retry.status_code == 200

    # Invoke Guideline B
    rb = client.post(
        "/api/audit/chat",
        json={
            "question": "Explain beta controls",
            "conversation_id": conv_id,
            "thread_id": thread_id,
            "message_id": "m-b",
            "guideline_id": id_b,
            "workspace_id": "ws-2",
        },
    )
    assert rb.status_code == 200
    assert rb.json()["citations"][0]["original_filename"] == "Guideline-B.md"

    # Re-instantiate ConversationStore & SQLiteCheckpointSaver (simulating restart/reload)
    reloaded_store = ConversationStore(db_path)
    reloaded_cp = SQLiteCheckpointSaver(db_path)
    hist = reloaded_store.get_messages(conv_id)
    user_msgs_with_ma = [m for m in hist if m["message_id"] == "m-a"]
    assert len(user_msgs_with_ma) == 1
    audits = reloaded_store.get_audit_artifacts(conv_id)
    assert [a["target_url"] for a in audits] == ["https://first-site.com/", "https://second-site.org/"]
    assert reloaded_cp.get_tuple({"configurable": {"thread_id": thread_id}}) is not None

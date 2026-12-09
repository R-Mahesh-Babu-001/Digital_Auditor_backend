"""Comprehensive offline tests for the Multi-Agent Orchestrator & Project-Wide Shared RAG."""
from pathlib import Path
from types import SimpleNamespace
import hashlib

import pytest

from app.agents import (
    AgentMetadata,
    AgentResult,
    AgentTask,
    agent_registry,
    orchestrator_graph,
    run_orchestrator,
)
from app.agents.audit_agent import (
    digital_audit_subgraph,
    invoke_digital_audit_subgraph,
)
from app.knowledge import (
    KnowledgeScope,
    RetrievalRequest,
    SharedRAGService,
    shared_rag_service,
)
from app.knowledge.services.rag_service import SharedKnowledgeCatalogue
from app.knowledge.vectorstore.chroma_store import SharedChromaStore
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.retrieval.retriever import DocumentNotFoundError
from app.modules.knowledge.storage.object_store import LocalObjectStore


class _DeterministicEmbedder:
    """Offline deterministic embedder for ChromaDB vector indexing & retrieval tests."""

    model = "gemini-embedding-2"
    dimensions = 16

    def _vec(self, text: str) -> list[float]:
        digest = hashlib.sha256((text or "").encode("utf-8")).digest()
        lower = (text or "").lower()
        base = [b / 255.0 for b in digest[:12]]
        kw = [
            1.0 if "privacy" in lower or "consent" in lower else 0.0,
            1.0 if "accessibility" in lower or "wcag" in lower else 0.0,
            1.0 if "security" in lower or "headers" in lower else 0.0,
            1.0 if "cookie" in lower or "banner" in lower else 0.0,
        ]
        return base + kw

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return self._vec(query)


@pytest.fixture
def isolated_rag_service(tmp_path: Path) -> SharedRAGService:
    """Creates an isolated SharedRAGService backed by tmp_path ChromaDB + SQLite."""
    cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        sqlite_path=tmp_path / "knowledge.db",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="test_shared_knowledge_v1",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=16,
        chunk_size_tokens=300,
        chunk_overlap_tokens=50,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
    )
    catalogue = SharedKnowledgeCatalogue(tmp_path / "shared_catalogue.db")
    chroma = SharedChromaStore(
        persist_directory=str(tmp_path / "chroma"),
        collection_name="test_shared_knowledge_v1",
    )
    object_store = LocalObjectStore(tmp_path / "objects")
    return SharedRAGService(
        config=cfg,
        catalogue=catalogue,
        vector_store=chroma,
        embedder=_DeterministicEmbedder(),
        object_store=object_store,
    )


# ---------------------------------------------------------------------------
# A. Agent Architecture Tests (Items 1 - 8)
# ---------------------------------------------------------------------------

def test_01_main_orchestrator_is_top_level_entry_point():
    assert orchestrator_graph is not None
    assert "orchestrate_intent" in orchestrator_graph.nodes
    assert "retrieve_shared_context" in orchestrator_graph.nodes
    assert "delegate_to_specialist" in orchestrator_graph.nodes
    assert "aggregate_response" in orchestrator_graph.nodes


def test_02_digital_audit_agent_registered_in_agent_registry():
    meta = agent_registry.get_agent("digital_audit")
    assert meta is not None
    assert meta.metadata.agent_id == "digital_audit"
    assert meta.metadata.enabled is True
    assert "digital_audit" in {a.agent_id for a in agent_registry.get_available_agents()}


def test_02b_exactly_two_production_agents():
    """Enforce that production has exactly two agents: main_orchestrator + digital_audit."""
    registered_ids = [a.agent_id for a in agent_registry.list_agents()]
    available_ids = [a.agent_id for a in agent_registry.get_available_agents()]
    # Main Orchestrator is the parent graph (not a specialist registry entry)
    assert "main_orchestrator" not in registered_ids
    assert orchestrator_graph is not None
    # Digital Audit Agent is the sole specialist registered in production
    assert registered_ids == ["digital_audit"]
    assert available_ids == ["digital_audit"]
    production_agents = ["main_orchestrator", *available_ids]
    assert production_agents == ["main_orchestrator", "digital_audit"]
    assert len(production_agents) == 2


def test_03_digital_audit_agent_is_compiled_subgraph():
    assert digital_audit_subgraph is not None
    assert "retrieve_guideline" in digital_audit_subgraph.nodes
    assert "retrieve_section_context" in digital_audit_subgraph.nodes
    assert "load_conversation_context" in digital_audit_subgraph.nodes


def test_04_orchestrator_routes_to_digital_audit_agent(monkeypatch):
    captured_tasks: list[AgentTask] = []

    def _fake_invoke(task: AgentTask) -> AgentResult:
        captured_tasks.append(task)
        return AgentResult(
            agent_id="digital_audit",
            status="completed",
            answer="Audit response from subgraph",
            intent="guideline_audit",
            sources=[{"title": "WCAG Guide", "scope": "guideline"}],
        )

    monkeypatch.setattr("app.agents.audit_agent.invoke_digital_audit_subgraph", _fake_invoke)
    res = run_orchestrator(
        question="Audit https://example.com against privacy policy",
        thread_id="thread-orch-01",
        workspace_id="ws-1",
        user_id="user-1",
    )
    assert res["selected_agent_id"] == "digital_audit"
    assert res["answer"] == "Audit response from subgraph"
    assert len(captured_tasks) == 1
    assert captured_tasks[0].workspace_id == "ws-1"
    assert captured_tasks[0].user_id == "user-1"


def test_05_06_parent_child_state_mapping_and_agent_result(monkeypatch):
    seen_state: dict = {}

    def _fake_subgraph_invoke(state: dict, config: dict = None) -> dict:
        seen_state.update(state)
        return {
            "answer": "Mapped child output",
            "sources": [{"document_id": "g-1", "title": "Policy"}],
            "citations": [{"id": "c-1"}],
            "document_citations": [{"id": "dc-1"}],
            "intent": "audit_copilot",
        }

    monkeypatch.setattr("app.agents.audit_agent.audit_graph", SimpleNamespace(invoke=_fake_subgraph_invoke))

    task = AgentTask(
        task_id="task-1",
        agent_id="digital_audit",
        question="Check cookie banner compliance",
        thread_id="t-map-1",
        conversation_id="c-map-1",
        workspace_id="ws-map",
        user_id="u-map",
        guideline_id="guide-99",
        message_id="m-1",
        audit_run_id="run-7",
        retrieved_context="Shared workspace note",
    )
    result = invoke_digital_audit_subgraph(task)
    assert "Check cookie banner compliance" in seen_state["question"]
    assert "Shared workspace note" in seen_state["question"]
    assert seen_state["workspace_id"] == "ws-map"
    assert seen_state["user_id"] == "u-map"
    assert seen_state["guideline_id"] == "guide-99"
    assert seen_state["audit_run_id"] == "run-7"
    assert result.agent_id == "digital_audit"
    assert result.status == "completed"
    assert result.answer == "Mapped child output"
    assert len(result.sources) == 1


def test_07_orchestrator_propagates_domain_errors_cleanly(monkeypatch):
    def _raise_not_found(task: AgentTask) -> AgentResult:
        raise DocumentNotFoundError("Guideline missing")

    monkeypatch.setattr("app.agents.audit_agent.invoke_digital_audit_subgraph", _raise_not_found)
    with pytest.raises(DocumentNotFoundError):
        run_orchestrator(
            question="Audit with missing guideline",
            thread_id="t-err-1",
            guideline_id="missing-guide",
        )


def test_08_register_and_invoke_mocked_future_agent():
    class _FutureComplianceGraph:
        def invoke(self, task: dict) -> AgentResult:
            return AgentResult(
                agent_id="future_compliance_agent",
                status="completed",
                answer=f"Future agent handled: {task['question']}",
                intent="compliance_check",
                sources=[{"title": "SOC2 Control"}],
            )

    agent_id = "future_compliance_agent"
    try:
        agent_registry.register_agent(
            metadata=AgentMetadata(
                agent_id=agent_id,
                agent_name="Future Compliance Agent",
                description="Mocked specialist agent for extensibility verification.",
                capabilities=["soc2", "shared_rag"],
                enabled=True,
            ),
            graph=_FutureComplianceGraph(),
        )
        res = run_orchestrator(
            question="Verify SOC2 controls",
            thread_id="t-future-1",
            requested_agent_id=agent_id,
            workspace_id="ws-future",
            user_id="user-future",
        )
        assert res["selected_agent_id"] == agent_id
        assert "Future agent handled: Verify SOC2 controls" in res["answer"]
        assert res["sources"][0]["title"] == "SOC2 Control"
    finally:
        agent_registry.unregister_agent(agent_id)


# ---------------------------------------------------------------------------
# B. Shared RAG Infrastructure Tests (Items 9 - 21)
# ---------------------------------------------------------------------------

def test_09_10_11_shared_rag_ingestion_chunking_embedding_and_indexing(isolated_rag_service: SharedRAGService):
    doc = isolated_rag_service.ingest_document(
        filename="privacy_playbook.txt",
        content=(
            b"Privacy consent banners must provide clear opt-in and opt-out controls. "
            b"Users must be able to withdraw consent at any time without dark patterns."
        ),
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-alpha",
        user_id="user-1",
        title="Privacy Playbook",
    )
    assert doc.document_id
    assert doc.scope == KnowledgeScope.WORKSPACE
    assert doc.workspace_id == "ws-alpha"
    assert doc.chunk_count >= 1
    assert doc.status == "INDEXED"

    result = isolated_rag_service.retrieve_for_workspace(
        query="privacy consent opt-in controls",
        workspace_id="ws-alpha",
        top_k=3,
    )
    assert result.total_hits >= 1
    assert "consent" in result.context_text.lower()


def test_12_main_orchestrator_consumes_shared_rag_directly(
    isolated_rag_service: SharedRAGService,
    monkeypatch,
):
    isolated_rag_service.ingest_document(
        filename="workspace_sop.txt",
        content=b"Security headers SOP: Always enforce Strict-Transport-Security and Content-Security-Policy.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-orch-rag",
        user_id="user-1",
    )
    monkeypatch.setattr("app.agents.orchestrator.shared_rag_service", isolated_rag_service)

    captured_task_context: list[str] = []

    def _fake_specialist(task: AgentTask) -> AgentResult:
        captured_task_context.append(task.retrieved_context or "")
        return AgentResult(
            agent_id="digital_audit",
            status="completed",
            answer="Used orchestrator shared context",
            sources=[],
        )

    monkeypatch.setattr("app.agents.audit_agent.invoke_digital_audit_subgraph", _fake_specialist)

    res = run_orchestrator(
        question="What does our security headers SOP require?",
        thread_id="t-orch-rag-1",
        workspace_id="ws-orch-rag",
        user_id="user-1",
        shared_knowledge_scope="workspace",
    )
    assert captured_task_context
    assert "Strict-Transport-Security" in captured_task_context[0]
    assert len(res["citations"]) >= 1


def test_13_digital_audit_agent_consumes_shared_rag(monkeypatch):
    calls: list[RetrievalRequest] = []

    class _MockResult:
        def __init__(self, text: str):
            self.context_text = text
            self.citations = [{"title": "Guide A"}]
            self.chunks = [
                {
                    "chunk_id": "c-1",
                    "document_id": "guide-123",
                    "original_filename": "guide.pdf",
                    "text": text,
                    "page_number": 1,
                    "section_title": "Accessibility",
                    "section_path": "Accessibility",
                    "source_location": "p.1",
                    "chunk_index": 0,
                    "distance": 0.1,
                }
            ]
            self.total_hits = 1

    def _fake_retrieve(req: RetrievalRequest, **kwargs):
        calls.append(req)
        return _MockResult("Guideline chunk via shared_rag_service")

    monkeypatch.setattr("app.agents.audit_agent.shared_rag_service", SimpleNamespace(retrieve=_fake_retrieve))

    from app.agents.audit_agent import retrieve_guideline

    out = retrieve_guideline(
        {
            "question": "Check accessibility",
            "guideline_id": "guide-123",
            "workspace_id": "ws-1",
            "user_id": "u-1",
        }
    )
    assert len(calls) == 1
    assert calls[0].scope == KnowledgeScope.GUIDELINE
    assert calls[0].document_id == "guide-123"
    assert "Guideline chunk via shared_rag_service" in out["retrieved_chunks"][0]["text"]


def test_14_mocked_future_agent_consumes_shared_rag(isolated_rag_service: SharedRAGService):
    isolated_rag_service.ingest_document(
        filename="wcag_checklist.txt",
        content=b"WCAG 2.2 AA requires visible focus indicators and 4.5:1 contrast ratio.",
        scope=KnowledgeScope.AGENT,
        agent_id="a11y_agent",
        workspace_id="ws-a11y",
    )

    class _A11yAgent:
        def invoke(self, task: dict) -> AgentResult:
            rag = isolated_rag_service.retrieve(
                RetrievalRequest(
                    query=task["question"],
                    scope=KnowledgeScope.AGENT,
                    agent_id="a11y_agent",
                    workspace_id=task.get("workspace_id"),
                    top_k=3,
                )
            )
            return AgentResult(
                agent_id="a11y_agent",
                status="completed",
                answer=f"Checked with shared RAG: {rag.context_text}",
                citations=rag.citations,
            )

    try:
        agent_registry.register_agent(
            metadata=AgentMetadata(
                agent_id="a11y_agent",
                agent_name="Accessibility Agent",
                description="Uses shared RAG for WCAG checks.",
                capabilities=["a11y"],
                enabled=True,
            ),
            graph=_A11yAgent(),
        )
        res = run_orchestrator(
            question="contrast ratio rules",
            thread_id="t-a11y-1",
            requested_agent_id="a11y_agent",
            workspace_id="ws-a11y",
        )
        assert "4.5:1 contrast ratio" in res["answer"]
    finally:
        agent_registry.unregister_agent("a11y_agent")


def test_15_non_agent_backend_service_consumes_shared_rag(isolated_rag_service: SharedRAGService):
    isolated_rag_service.ingest_document(
        filename="billing_policy.txt",
        content=b"Workspace billing policy: Invoices are generated on the 1st of each month.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-non-agent",
    )

    def non_agent_policy_lookup(rag: SharedRAGService, workspace_id: str, topic: str) -> str:
        return rag.retrieve_for_workspace(query=topic, workspace_id=workspace_id, top_k=2).context_text

    ctx = non_agent_policy_lookup(isolated_rag_service, "ws-non-agent", "invoices generated")
    assert "Invoices are generated" in ctx


def test_16_workspace_isolation(isolated_rag_service: SharedRAGService):
    isolated_rag_service.ingest_document(
        filename="secret_a.txt",
        content=b"Workspace A secret compliance token rule.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-A",
    )
    isolated_rag_service.ingest_document(
        filename="secret_b.txt",
        content=b"Workspace B different policy content.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-B",
    )

    res_b = isolated_rag_service.retrieve_for_workspace(
        query="Workspace A secret compliance",
        workspace_id="ws-B",
        top_k=5,
    )
    assert "Workspace A secret" not in res_b.context_text


def test_17_user_level_isolation(isolated_rag_service: SharedRAGService):
    isolated_rag_service.ingest_document(
        filename="user1_notes.txt",
        content=b"User1 private audit note: check checkout flow.",
        scope=KnowledgeScope.USER,
        user_id="user-1",
        workspace_id="ws-shared",
    )
    res_user2 = isolated_rag_service.retrieve_for_user(
        query="private audit note checkout flow",
        user_id="user-2",
        workspace_id="ws-shared",
        top_k=5,
    )
    assert res_user2.total_hits == 0
    assert "User1 private audit note" not in res_user2.context_text

    res_user1 = isolated_rag_service.retrieve_for_user(
        query="private audit note checkout flow",
        user_id="user-1",
        workspace_id="ws-shared",
        top_k=5,
    )
    assert res_user1.total_hits >= 1


def test_18_document_level_filtering(isolated_rag_service: SharedRAGService):
    doc1 = isolated_rag_service.ingest_document(
        filename="doc_one.txt",
        content=b"Document one discusses cookie banner timing.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-docfilter",
    )
    isolated_rag_service.ingest_document(
        filename="doc_two.txt",
        content=b"Document two discusses TLS cipher suites.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-docfilter",
    )
    res = isolated_rag_service.retrieve_by_document(
        query="cookie banner or TLS",
        document_id=doc1.document_id,
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-docfilter",
        top_k=5,
    )
    assert res.total_hits >= 1
    assert all(item.document_id == doc1.document_id for item in res.chunks)


def test_19_document_deletion_and_reindex(isolated_rag_service: SharedRAGService):
    doc = isolated_rag_service.ingest_document(
        filename="ephemeral.txt",
        content=b"Temporary policy about cookie consent popups.",
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-del",
        user_id="u-del",
    )
    reindexed = isolated_rag_service.reindex_document(document_id=doc.document_id, user_id="u-del")
    assert reindexed.document_id == doc.document_id
    assert reindexed.chunk_count >= 1

    deleted = isolated_rag_service.delete_document(
        document_id=doc.document_id,
        scope=KnowledgeScope.WORKSPACE,
        workspace_id="ws-del",
    )
    assert deleted is True
    after = isolated_rag_service.retrieve_for_workspace(
        query="cookie consent popups",
        workspace_id="ws-del",
        top_k=5,
    )
    assert after.total_hits == 0


def test_20_21_existing_guideline_and_attachment_retrieval_via_shared_rag():
    class _FakeKnowledgeSvc:
        def retrieve(self, **kwargs):
            return {
                "context": "Guideline text",
                "chunks": [{"chunk_id": "g1", "document_id": "doc-g", "text": "Guideline text", "score": 0.9}],
                "sources": [{"document_id": "doc-g", "title": "Guide"}],
            }

    class _FakeAttachmentSvc:
        def retrieve_for_conversation(self, **kwargs):
            return (
                [{"chunk_id": "a1", "attachment_id": "doc-a", "text": "Attachment text", "distance": 0.15}],
                [{"document_id": "doc-a", "filename": "evidence.pdf"}],
            )

    g_res = shared_rag_service.retrieve(
        RetrievalRequest(query="guideline", scope=KnowledgeScope.GUIDELINE, document_id="doc-g", workspace_id="ws-1"),
        knowledge_service=_FakeKnowledgeSvc(),
    )
    assert "Guideline text" in g_res.context_text
    assert g_res.total_hits == 1

    a_res = shared_rag_service.retrieve(
        RetrievalRequest(
            query="attachment",
            scope=KnowledgeScope.CONVERSATION_ATTACHMENT,
            conversation_id="conv-1",
            workspace_id="ws-1",
        ),
        attachment_service=_FakeAttachmentSvc(),
    )
    assert "Attachment text" in a_res.context_text
    assert a_res.total_hits == 1

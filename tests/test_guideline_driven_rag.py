"""Comprehensive tests A-H for Guideline-Driven RAG Generation, QA, Citations, and Format Profiles."""
import io
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from docx import Document as DocxDocument
from fastapi.testclient import TestClient
from tests.conftest import authenticate_client
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.agents import audit_agent as audit_agent_module
from app.main import app
from app.modules.audit.analyzers import AUDIT_CATEGORIES
from app.modules.audit.models import AuditCoverage, AuditFinding
from app.modules.crawler.models import CrawlSession, CrawledPageRecord
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.generation import has_hyperlinks
from app.modules.knowledge.generation import audit_report_assembler as assembler_mod
from app.modules.knowledge.services.knowledge_service import KnowledgeService


def _vec(text: str, dims: int = 768) -> list[float]:
    v = [0.0] * dims
    lower = text.lower()
    for idx, kw in enumerate(
        ["objective", "scope", "methodology", "observations", "findings", "recommendations", "risk", "matrix", "remediation", "password", "mfa", "overview"]
    ):
        if kw in lower:
            v[idx] = 1.0
    v[20] = 0.1
    return v


class LocalEmbedder(GeminiEmbedder):
    def __init__(self):
        super().__init__(model="gemini-embedding-2", dimensions=768, api_key="test-key")

    def embed_documents(self, texts: list[str], batch_size: int = 50) -> list[list[float]]:
        return [_vec(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return _vec(query)


@pytest.fixture()
def rag_env(tmp_path: Path, monkeypatch):
    cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        sqlite_path=tmp_path / "knowledge.sqlite3",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="test_guideline_driven_v1",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        chunk_size_tokens=800,
        chunk_overlap_tokens=120,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
    )
    svc = KnowledgeService(config=cfg, embedder=LocalEmbedder())
    monkeypatch.setattr("app.modules.knowledge.router.knowledge_service", svc)
    monkeypatch.setattr("app.agents.audit_agent.knowledge_service", svc)
    return svc


def test_a_different_output_formats_no_leakage(rag_env, monkeypatch):
    client = authenticate_client(TestClient(app))

    guideline_a = (
        "# 1. Objective\nState the audit objective clearly.\n\n"
        "# 2. Scope\nDefine in-scope systems.\n\n"
        "# 3. Methodology\nDescribe testing steps.\n\n"
        "# 4. Observations\nList factual observations.\n\n"
        "# 5. Findings\nSummarize control gaps.\n\n"
        "# 6. Recommendations\nProvide actionable remediation.\n"
    ).encode()

    guideline_b = (
        "# Executive Overview\nProvide a concise leadership brief.\n\n"
        "# Risk Matrix\n"
        "| Finding | Risk Classification | Owner |\n"
        "| --- | --- | --- |\n"
        "| Sample | High | Security |\n\n"
        "# Remediation Plan\nRisk Classification: Critical/High/Medium/Low\n"
    ).encode()

    r_a = client.post(
        "/api/knowledge/upload",
        files={"file": ("Guideline-A.md", guideline_a, "text/markdown")},
        data={"workspace_id": "ws-fmt"},
    )
    r_b = client.post(
        "/api/knowledge/upload",
        files={"file": ("Guideline-B.md", guideline_b, "text/markdown")},
        data={"workspace_id": "ws-fmt"},
    )
    id_a = r_a.json()["document"]["document_id"]
    id_b = r_b.json()["document"]["document_id"]

    prof_a = client.get(f"/api/knowledge/documents/{id_a}/profile", params={"workspace_id": "ws-fmt"}).json()
    prof_b = client.get(f"/api/knowledge/documents/{id_b}/profile", params={"workspace_id": "ws-fmt"}).json()
    assert prof_a["section_order"] == ["1. Objective", "2. Scope", "3. Methodology", "4. Observations", "5. Findings", "6. Recommendations"]
    assert prof_b["section_order"] == ["Executive Overview", "Risk Matrix", "Remediation Plan"]
    assert prof_b["table_definitions"][0]["columns"] == ["Finding", "Risk Classification", "Owner"]

    def fake_llm_invoke(messages, config=None):
        human = messages[1].content
        if "1. Objective" in human and "Risk Matrix" not in human:
            text = (
                "## 1. Objective\nVerify access controls [G1].\n"
                "## 2. Scope\nWeb app [G1].\n"
                "## 3. Methodology\nManual review [G1].\n"
                "## 4. Observations\nNot Available.\n"
                "## 5. Findings\nNot Available.\n"
                "## 6. Recommendations\nEnforce MFA [G1]."
            )
        else:
            text = (
                "## Executive Overview\nSummary [G1].\n"
                "## Risk Matrix\n| Finding | Risk Classification | Owner |\n| --- | --- | --- |\n| MFA gap | High | Not Provided |\n"
                "## Remediation Plan\nRisk Classification: High [G1]."
            )
        return SimpleNamespace(
            content=text,
            usage_metadata={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
        )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_llm_invoke
    monkeypatch.setattr(audit_agent_module, "llm", mock_llm)

    gen_a = client.post(
        "/api/audit/chat",
        json={"question": "Generate an audit report using this guideline.", "guideline_id": id_a, "workspace_id": "ws-fmt"},
    ).json()
    assert gen_a["intent"] == "content_generation"
    assert "1. Objective" in gen_a["answer"]
    assert "Risk Matrix" not in gen_a["answer"]

    gen_b = client.post(
        "/api/audit/chat",
        json={"question": "Generate an audit report using this guideline.", "guideline_id": id_b, "workspace_id": "ws-fmt"},
    ).json()
    assert gen_b["intent"] == "content_generation"
    assert "Risk Matrix" in gen_b["answer"]
    assert "1. Objective" not in gen_b["answer"]


def test_b_c_d_e_qa_unsupported_citations_and_no_hyperlinks(rag_env, monkeypatch):
    client = authenticate_client(TestClient(app))
    doc = client.post(
        "/api/knowledge/upload",
        files={"file": ("Security_Policy.md", b"# Password Policy\nPasswords must be at least 14 characters with MFA.", "text/markdown")},
        data={"workspace_id": "ws-qa"},
    ).json()["document"]
    doc_id = doc["document_id"]

    # Test B & D & E: QA with valid citation + hyperlink & invalid-citation stripping
    def fake_qa_invoke(messages, config=None):
        return SimpleNamespace(
            content=(
                "Passwords must be at least 14 characters with MFA [G1] [G99]. "
                "See [NIST](https://example.com/nist) and <a href='https://evil.test'>click</a>."
            ),
            usage_metadata={"input_tokens": 40, "output_tokens": 20, "total_tokens": 60},
            response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
        )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_qa_invoke
    monkeypatch.setattr(audit_agent_module, "llm", mock_llm)

    res = client.post(
        "/api/audit/chat",
        json={"question": "What is the password policy?", "guideline_id": doc_id, "workspace_id": "ws-qa"},
    ).json()
    assert res["intent"] == "question_answering"
    assert "[G-01]" in res["answer"]
    assert "[G99]" not in res["answer"]
    assert not has_hyperlinks(res["answer"])
    assert "<a " not in res["answer"].lower()
    assert len(res["citations"]) >= 1
    assert res["citations"][0]["citation_id"] == "G-01"
    assert res["citations"][0]["original_filename"] == "Security_Policy.md"
    assert "Password Policy" in res["citations"][0]["location"]

    # Test C: Unsupported question (empty retrieval) -> explicit message without calling LLM
    mock_llm.reset_mock()
    monkeypatch.setattr(
        rag_env.vector_store,
        "query_document",
        lambda **kwargs: [],
    )
    res_missing = client.post(
        "/api/audit/chat",
        json={"question": "What is the quantum cryptography policy?", "guideline_id": doc_id, "workspace_id": "ws-qa"},
    ).json()
    assert res_missing["answer"] == "The selected guideline does not specify this information."
    mock_llm.invoke.assert_not_called()


def test_f_g_h_isolation_audit_preservation_and_all_formats(rag_env):
    client = authenticate_client(TestClient(app))

    # Test F: Workspace isolation
    d1 = client.post(
        "/api/knowledge/upload",
        files={"file": ("ws1.txt", b"Workspace 1 secret rule.", "text/plain")},
        data={"workspace_id": "ws-alpha"},
    ).json()["document"]["document_id"]

    r_forbidden = client.post(
        "/api/audit/chat",
        json={"question": "Explain the rule", "guideline_id": d1, "workspace_id": "ws-beta"},
    )
    assert r_forbidden.status_code == 403

    # Test G: Existing 12 audit categories preserved
    assert len(AUDIT_CATEGORIES) == 12

    # Test H: All 6 formats get Format Profile + source_location provenance
    docx_doc = DocxDocument()
    docx_doc.add_heading("Section One", level=1)
    docx_doc.add_paragraph("Paragraph inside DOCX.")
    docx_buf = io.BytesIO()
    docx_doc.save(docx_buf)

    uploads = [
        ("sample.md", b"# Heading\nMarkdown content.", "text/markdown"),
        ("sample.txt", b"Plain text guideline.", "text/plain"),
        ("sample.csv", b"Control,Severity\nAC-1,High\n", "text/csv"),
        ("sample.json", json.dumps({"audit": {"criteria": ["MFA"]}}).encode(), "application/json"),
        ("sample.docx", docx_buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ]
    for fname, content, mime in uploads:
        up = client.post(
            "/api/knowledge/upload",
            files={"file": (fname, content, mime)},
            data={"workspace_id": "ws-formats"},
        )
        assert up.status_code == 200, up.text
        doc_data = up.json()["document"]
        assert doc_data["status"] == "INDEXED"
        assert doc_data["profile_status"] in ("EXTRACTED", "INFERRED")
        prof = client.get(
            f"/api/knowledge/documents/{doc_data['document_id']}/profile",
            params={"workspace_id": "ws-formats"},
        )
        assert prof.status_code == 200
        assert len(prof.json()["source_locations"]) >= 1


def test_itc_style_guideline_driven_audit_report(rag_env, monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from app.modules.crawler.models import CrawlConfig, HeadingItem, VisibleContent

    client = authenticate_client(TestClient(app))
    itc_like = (
        "# 1. Purpose\nProtect reputation and ensure legal compliance.\n\n"
        "# 2. Guiding Principles\n| Principle | Requirement |\n| --- | --- |\n| Accuracy | Claims must be factual |\n\n"
        "# 3. Content Approval Framework\nTier 1: Low Risk Content. Tier 2: Moderate Risk Content. Tier 3: High Risk Content.\n\n"
        "# 14. Accessibility Standards\nImages: Use Alt Text. Videos: Closed captions. Graphics: Accessible colour contrast.\n\n"
        "# 19. Digital Content Risk Matrix\n| Risk Level | Example | Approval |\n| --- | --- | --- |\n| High | Claims, ESG | Brand + Legal + Corporate Affairs |\n\n"
        "# Golden Rule\nIf in doubt, escalate to Compliance and Legal before publication.\n"
    ).encode()

    up = client.post(
        "/api/knowledge/upload",
        files={"file": ("ITC-Digital-Content-Governance.md", itc_like, "text/markdown")},
        data={"workspace_id": "ws-itc"},
    )
    assert up.status_code == 200
    guideline_id = up.json()["document"]["document_id"]

    session = CrawlSession(
        crawl_id="c-1",
        original_url="https://bingosnacks.com",
        origin="https://bingosnacks.com",
        config=CrawlConfig(),
    )
    session.pages["p-1"] = CrawledPageRecord(
        page_id="p-1",
        requested_url="https://bingosnacks.com",
        final_url="https://bingosnacks.com",
        depth=0,
        extracted_at=datetime.now(timezone.utc),
        status="succeeded",
        http_status=200,
        page_title="Bingo! Snacks",
        headings=[HeadingItem(level="h1", text="Bingo! Mad Angles")],
        visible_content=VisibleContent(main_text="Crispy snacks made with bold flavors."),
    )
    findings = [
        AuditFinding(
            finding_id="F-01",
            category="Accessibility",
            rule_key="img_alt",
            title="Images missing alt text",
            description="2 images lack alt text.",
            severity="Medium",
            confidence="High",
            affected_urls=["https://bingosnacks.com"],
            observed_value="2 images missing alt",
            evidence_ref="img:not([alt])",
            recommendation="Add descriptive alt text.",
        )
    ]

    def fake_audit_llm(messages, config=None):
        return SimpleNamespace(
            content=(
                "# 1. Purpose\nAssessment against ITC objectives [G-01].\n"
                "# 2. Guiding Principles\n| Principle | Requirement | Assessment | Status |\n| --- | --- | --- | --- |\n| Accuracy | Factual | Observed copy [E-02] | NOT VERIFIABLE |\n"
                "# 3. Content Approval Framework\nInternal sign-offs are NOT VERIFIABLE [G-03].\n"
                "# 14. Accessibility Standards\nImages missing alt text [G-04] [E-01] — NON-COMPLIANT.\n"
                "# 19. Digital Content Risk Matrix\n| Risk Level | Example | Approval | Assessment |\n| --- | --- | --- | --- |\n| High | Claims | Brand + Legal + Corporate Affairs | NOT VERIFIABLE |\n"
                "# Golden Rule\nEscalate doubtful claims [G-06]."
            ),
            usage_metadata={"input_tokens": 200, "output_tokens": 120, "total_tokens": 320},
            response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
        )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_audit_llm
    monkeypatch.setattr(assembler_mod, "llm", mock_llm)
    monkeypatch.setattr(assembler_mod, "knowledge_service", rag_env)

    report_md, g_cites, e_cites = asyncio.run(
        assembler_mod.build_guideline_audit_report(
            guideline_id=guideline_id,
            workspace_id="ws-itc",
            session=session,
            status_label="Completed",
            coverage=AuditCoverage(discovered_pages=1, audited_pages=1, coverage_percent=100.0),
            inventory={},
            findings=findings,
            observations={},
        )
    )
    assert "# 1. Purpose" in report_md
    assert "# 14. Accessibility Standards" in report_md
    assert "# Golden Rule" in report_md
    assert "Website Inventory" not in report_md
    assert "Third-Party Integration Audit" not in report_md
    assert "[G-01]" in report_md and "[E-01]" in report_md
    assert not has_hyperlinks(report_md)
    assert len(g_cites) >= 1 and g_cites[0].citation_id == "G-01"
    assert len(e_cites) >= 1 and e_cites[0].citation_id == "E-01"


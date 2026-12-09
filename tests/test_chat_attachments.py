"""Tests B-I for direct chat attachments, multi-format parsers, isolation, and [D-01] citations."""
import io
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
import zipfile

from docx import Document as DocxDocument
from fastapi.testclient import TestClient
from tests.conftest import authenticate_client
import openpyxl
from pptx import Presentation
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.agents import audit_agent as audit_agent_module
from app.main import app
from app.modules.attachments.service import AttachmentService
from app.modules.attachments.store import AttachmentCatalogue, AttachmentVectorStore
from app.modules.conversations.store import ConversationStore, SQLiteCheckpointSaver
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.services.knowledge_service import KnowledgeService
from app.modules.knowledge.storage.file_store import DocumentFileStore


def _att_vec(text: str, dims: int = 768) -> list[float]:
    v = [0.0] * dims
    lower = text.lower()
    for idx, kw in enumerate(["risk", "security", "mfa", "excel", "revenue", "slide", "html", "rtf", "odt", "summary"]):
        if kw in lower:
            v[idx] = 1.0
    v[15] = 0.1
    return v


class LocalEmbedder(GeminiEmbedder):
    def __init__(self):
        super().__init__(model="gemini-embedding-2", dimensions=768, api_key="test-key")

    def embed_documents(self, texts: list[str], batch_size: int = 50) -> list[list[float]]:
        return [_att_vec(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return _att_vec(query)


def _make_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Findings"
    ws.append(["Control", "Risk", "Owner"])
    ws.append(["AC-1", "High", "Security"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_pptx_bytes() -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Q4 Security Review"
    slide.placeholders[1].text = "Key risk: unencrypted backups."
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_odt_bytes() -> bytes:
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        "<office:body><office:text>"
        "<text:h>ODT Heading</text:h>"
        "<text:p>ODT body paragraph about audit controls.</text:p>"
        "</office:text></office:body></office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("content.xml", content_xml)
    return buf.getvalue()


@pytest.fixture()
def att_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "conversations.sqlite3"
    conv_store = ConversationStore(db_path)
    cp = SQLiteCheckpointSaver(db_path)
    monkeypatch.setattr("app.agents.audit_agent.conversation_store", conv_store)
    monkeypatch.setattr("app.modules.conversations.router.conversation_store", conv_store)
    monkeypatch.setattr(audit_agent_module, "audit_graph", audit_agent_module.graph_builder.compile(checkpointer=cp))

    cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        sqlite_path=tmp_path / "knowledge.sqlite3",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="test_guidelines_v1",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        chunk_size_tokens=800,
        chunk_overlap_tokens=120,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
    )
    k_svc = KnowledgeService(config=cfg, embedder=LocalEmbedder())
    att_svc = AttachmentService(
        config=cfg,
        catalogue=AttachmentCatalogue(db_path),
        file_store=DocumentFileStore(tmp_path / "attachments"),
        vector_store=AttachmentVectorStore(tmp_path / "chroma", "test_chat_attachments_v1"),
        embedder=LocalEmbedder(),
    )
    monkeypatch.setattr("app.modules.knowledge.router.knowledge_service", k_svc)
    monkeypatch.setattr("app.agents.audit_agent.knowledge_service", k_svc)
    monkeypatch.setattr("app.modules.attachments.router.attachment_service", att_svc)
    monkeypatch.setattr("app.agents.audit_agent.attachment_service", att_svc)
    return att_svc, k_svc


def test_b_multiformat_attachments_and_validation(att_env):
    att_svc, _ = att_env
    client = authenticate_client(TestClient(app))
    conv_id = "01946000-0000-7000-8000-000000000001"
    tid = "01946000-0000-7000-8000-000000000002"

    docx_doc = DocxDocument()
    docx_doc.add_heading("Word Section", level=1)
    docx_doc.add_paragraph("Risk assessment details in Word.")
    docx_buf = io.BytesIO()
    docx_doc.save(docx_buf)

    files = [
        ("files", ("sheet.xlsx", _make_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ("files", ("deck.pptx", _make_pptx_bytes(), "application/vnd.openxmlformats-officedocument.presentationml.presentation")),
        ("files", ("doc.docx", docx_buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
        ("files", ("page.html", b"<h1>HTML Title</h1><p>Security summary.</p>", "text/html")),
        ("files", ("note.rtf", b"{\\rtf1\\ansi RTF security note.}", "application/rtf")),
        ("files", ("writer.odt", _make_odt_bytes(), "application/vnd.oasis.opendocument.text")),
    ]
    res = client.post(
        "/api/attachments/upload",
        files=files,
        data={"conversation_id": conv_id, "thread_id": tid, "workspace_id": "ws-1"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["uploaded_count"] == 6
    assert all(r["attachment"]["status"] == "INDEXED" for r in body["results"])
    assert all(r["attachment"]["document_type"] == "chat_attachment" for r in body["results"])

    # Verify source locations for XLSX worksheet and PPTX slide
    _, cites = att_svc.retrieve_for_conversation(question="security risk slide worksheet", conversation_id=conv_id, workspace_id="ws-1", top_k=10)
    locs = " | ".join(c.location for c in cites)
    assert "Worksheet 'Findings'" in locs
    assert "Slide 1: Q4 Security Review" in locs

    # Reject executable
    bad = client.post(
        "/api/attachments/upload",
        files=[("files", ("malware.exe", b"MZ123", "application/octet-stream"))],
        data={"conversation_id": conv_id, "thread_id": tid},
    )
    assert bad.status_code == 400


def test_c_d_e_f_g_h_attachment_qa_multi_doc_and_isolation(att_env, monkeypatch):
    _, _ = att_env
    client = authenticate_client(TestClient(app))

    chat_a = "01946000-0000-7000-8000-000000000010"
    tid_a = "01946000-0000-7000-8000-000000000011"
    chat_b = "01946000-0000-7000-8000-000000000020"
    tid_b = "01946000-0000-7000-8000-000000000021"

    # Upload two attachments in Chat A
    up = client.post(
        "/api/attachments/upload",
        files=[
            ("files", ("Security_Report.md", b"# Risks\n1. Weak MFA\n2. Unencrypted backups\n3. Open ports", "text/markdown")),
            ("files", ("Audit_Results.xlsx", _make_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
        data={"conversation_id": chat_a, "thread_id": tid_a, "workspace_id": "ws-att"},
    )
    assert up.status_code == 200

    # Test F: Attachments must NOT appear in Guideline library or have Format Profiles
    g_list = client.get("/api/knowledge/documents", params={"workspace_id": "ws-att"}).json()
    assert g_list["total"] == 0

    # Upload an actual guideline via /api/knowledge/upload -> must NOT appear in /api/attachments
    client.post(
        "/api/knowledge/upload",
        files={"file": ("ITC_Guideline.md", b"# 1. Purpose\nITC guideline.", "text/markdown")},
        data={"workspace_id": "ws-att"},
    )
    att_list_a = client.get("/api/attachments", params={"conversation_id": chat_a, "workspace_id": "ws-att"}).json()
    assert att_list_a["total"] == 2
    assert all(a["original_filename"] != "ITC_Guideline.md" for a in att_list_a["attachments"])

    # Test G: Chat B must NOT see Chat A's attachments
    att_list_b = client.get("/api/attachments", params={"conversation_id": chat_b, "workspace_id": "ws-att"}).json()
    assert att_list_b["total"] == 0

    # Test C, D, E, H: Ask questions in Chat A without `/`
    captured_sys = []

    def fake_llm(messages, config=None):
        captured_sys.append(messages[0].content)
        return SimpleNamespace(
            content="Summary of Security_Report.md [D-01] and Audit_Results.xlsx [D-02].",
            usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
            response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
        )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_llm
    monkeypatch.setattr(audit_agent_module, "llm", mock_llm)

    r_compare = client.post(
        "/api/audit/chat",
        json={
            "question": "Compare these two documents and list the main risks.",
            "conversation_id": chat_a,
            "thread_id": tid_a,
            "workspace_id": "ws-att",
            "guideline_id": None,
        },
    )
    assert r_compare.status_code == 200
    body = r_compare.json()
    assert len(body["document_citations"]) >= 2
    cited_files = {c["original_filename"] for c in body["document_citations"]}
    assert "Security_Report.md" in cited_files
    assert "Audit_Results.xlsx" in cited_files
    assert body["citations"] == []  # No guideline citations invoked

    # Chat B asks same question -> zero attachment citations from Chat A
    r_b = client.post(
        "/api/audit/chat",
        json={
            "question": "Summarise Security_Report.md",
            "conversation_id": chat_b,
            "thread_id": tid_b,
            "workspace_id": "ws-att",
            "guideline_id": None,
        },
    )
    assert r_b.status_code == 200
    assert r_b.json()["document_citations"] == []

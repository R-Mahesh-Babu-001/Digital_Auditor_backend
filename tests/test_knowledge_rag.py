"""Comprehensive unit and integration tests for the Knowledge / RAG system and LangGraph integration."""
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from docx import Document as DocxDocument
from fastapi.testclient import TestClient
from tests.conftest import authenticate_client
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.agents import audit_agent as audit_agent_module
from app.main import app
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.embeddings.gemini_embedder import EmbeddingServiceError, GeminiEmbedder
from app.modules.knowledge.schemas import DocumentStatus
from app.modules.knowledge.services.knowledge_service import KnowledgeService
from app.modules.knowledge.storage.catalogue import DocumentCatalogue
from app.modules.knowledge.storage.chroma_store import ChromaVectorStore, VectorStoreUnavailableError


def _make_deterministic_embedding(text: str, dims: int = 768) -> list[float]:
    """Deterministic unit-ish vector based on keywords for local retrieval tests without network."""
    vec = [0.0] * dims
    lower = text.lower()
    keywords = [
        ("access", 0),
        ("mfa", 1),
        ("password", 2),
        ("encryption", 3),
        ("gdpr", 4),
        ("consent", 5),
        ("backup", 6),
        ("logging", 7),
        ("firewall", 8),
        ("tls", 9),
    ]
    for kw, idx in keywords:
        if kw in lower:
            vec[idx] = 1.0
    # Fallback non-zero component so cosine similarity is well-defined
    vec[10] = 0.1
    return vec


class FakeEmbedder(GeminiEmbedder):
    def __init__(self, dims: int = 768):
        super().__init__(model="gemini-embedding-2", dimensions=dims, api_key="test-key")

    def embed_documents(self, texts: list[str], batch_size: int = 50) -> list[list[float]]:
        return [_make_deterministic_embedding(t, self.dimensions) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return _make_deterministic_embedding(query, self.dimensions)


def _make_minimal_pdf(pages_text: list[str]) -> bytes:
    """Build a valid minimal multi-page PDF with extractable text streams (no external font deps)."""
    objects: list[bytes] = []
    # 1: Catalog, 2: Pages
    page_obj_nums = []
    next_id = 3
    page_entries = []
    for text in pages_text:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
        page_entries.append((content_id, page_id, stream))
        page_obj_nums.append(page_id)

    font_id = next_id
    kids_str = " ".join(f"{pid} 0 R" for pid in page_obj_nums)

    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids_str}] /Count {len(page_obj_nums)} >>\nendobj\n".encode())
    for content_id, page_id, stream in page_entries:
        objects.append(
            f"{content_id} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode()
            + stream
            + b"\nendstream\nendobj\n"
        )
        objects.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>\nendobj\n".encode()
        )
    objects.append(
        f"{font_id} 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n".encode()
    )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    return bytes(out)


def _make_docx_bytes() -> bytes:
    doc = DocxDocument()
    doc.add_heading("Access Control Policy", level=1)
    doc.add_paragraph("All administrative accounts must enforce MFA and least-privilege access.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Control"
    table.cell(0, 1).text = "Requirement"
    table.cell(1, 0).text = "AC-1"
    table.cell(1, 1).text = "Review user access quarterly"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


@pytest.fixture()
def isolated_knowledge(tmp_path: Path, monkeypatch):
    cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        sqlite_path=tmp_path / "knowledge.sqlite3",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="test_guideline_chunks_v1",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        chunk_size_tokens=800,
        chunk_overlap_tokens=120,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
    )
    svc = KnowledgeService(config=cfg, embedder=FakeEmbedder(768))
    monkeypatch.setattr("app.modules.knowledge.router.knowledge_service", svc)
    monkeypatch.setattr("app.agents.audit_agent.knowledge_service", svc)
    return svc, cfg


def test_upload_all_supported_formats(isolated_knowledge):
    client = authenticate_client(TestClient(app))

    # 1. PDF
    pdf_bytes = _make_minimal_pdf(["Access control requires MFA.", "Encryption uses TLS 1.3."])
    r_pdf = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001.pdf", pdf_bytes, "application/pdf")},
        data={"workspace_id": "ws-1"},
    )
    assert r_pdf.status_code == 200, r_pdf.text
    assert r_pdf.json()["document"]["status"] == "INDEXED"
    assert r_pdf.json()["document"]["chunk_count"] >= 2

    # 2. TXT
    r_txt = client.post(
        "/api/knowledge/upload",
        files={"file": ("notes.txt", b"Firewall rules must deny inbound traffic by default.", "text/plain")},
        data={"workspace_id": "ws-1"},
    )
    assert r_txt.status_code == 200
    assert r_txt.json()["document"]["status"] == "INDEXED"

    # 3. Markdown
    r_md = client.post(
        "/api/knowledge/upload",
        files={"file": ("guide.md", b"# Logging\nAudit logs must be immutable.\n", "text/markdown")},
        data={"workspace_id": "ws-1"},
    )
    assert r_md.status_code == 200
    assert r_md.json()["document"]["status"] == "INDEXED"

    # 4. CSV
    r_csv = client.post(
        "/api/knowledge/upload",
        files={"file": ("controls.csv", b"id,requirement\nC1,Enable MFA\nC2,Encrypt backups\n", "text/csv")},
        data={"workspace_id": "ws-1"},
    )
    assert r_csv.status_code == 200
    assert r_csv.json()["document"]["status"] == "INDEXED"

    # 5. JSON
    r_json = client.post(
        "/api/knowledge/upload",
        files={"file": ("policy.json", json.dumps({"gdpr": {"consent": "explicit"}}).encode(), "application/json")},
        data={"workspace_id": "ws-1"},
    )
    assert r_json.status_code == 200
    assert r_json.json()["document"]["status"] == "INDEXED"

    # 6. DOCX
    r_docx = client.post(
        "/api/knowledge/upload",
        files={
            "file": (
                "Security-Policy.docx",
                _make_docx_bytes(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        data={"workspace_id": "ws-1"},
    )
    assert r_docx.status_code == 200
    assert r_docx.json()["document"]["status"] == "INDEXED"


def test_validation_rejects_empty_invalid_corrupt_oversized(isolated_knowledge):
    svc, cfg = isolated_knowledge
    client = authenticate_client(TestClient(app))

    # Empty
    r_empty = client.post("/api/knowledge/upload", files={"file": ("empty.txt", b"", "text/plain")})
    assert r_empty.status_code == 400

    # Invalid extension
    r_ext = client.post("/api/knowledge/upload", files={"file": ("script.exe", b"MZ123", "application/octet-stream")})
    assert r_ext.status_code == 400

    # Corrupt PDF
    r_bad_pdf = client.post("/api/knowledge/upload", files={"file": ("bad.pdf", b"not a pdf", "application/pdf")})
    assert r_bad_pdf.status_code == 400

    # Corrupt JSON
    r_bad_json = client.post("/api/knowledge/upload", files={"file": ("bad.json", b"{invalid", "application/json")})
    assert r_bad_json.status_code == 400

    # Oversized
    svc.config = KnowledgeConfig(**{**cfg.__dict__, "max_upload_bytes": 50})
    r_big = client.post("/api/knowledge/upload", files={"file": ("big.txt", b"a" * 100, "text/plain")})
    assert r_big.status_code == 400


def test_duplicate_detection_and_workspace_scoping(isolated_knowledge):
    svc, _ = isolated_knowledge
    client = authenticate_client(TestClient(app))
    content = b"# Access Control\nEnforce MFA for all admin users."

    # First upload in ws-a
    r1 = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001.md", content, "text/markdown")},
        data={"workspace_id": "ws-a"},
    )
    assert r1.status_code == 200
    assert r1.json()["duplicate"] is False
    doc1_id = r1.json()["document"]["document_id"]

    # Same content, same filename, same workspace -> duplicate
    r2 = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001.md", content, "text/markdown")},
        data={"workspace_id": "ws-a"},
    )
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    assert r2.json()["document"]["document_id"] == doc1_id

    # Same content, renamed filename, same workspace -> duplicate
    r3 = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001-copy.md", content, "text/markdown")},
        data={"workspace_id": "ws-a"},
    )
    assert r3.status_code == 200
    assert r3.json()["duplicate"] is True
    assert r3.json()["document"]["document_id"] == doc1_id
    assert svc.vector_store.count_document_chunks(doc1_id, workspace_id="ws-a") == r1.json()["document"]["chunk_count"]

    # Same content in different workspace ws-b -> separate document
    r4 = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001.md", content, "text/markdown")},
        data={"workspace_id": "ws-b"},
    )
    assert r4.status_code == 200
    assert r4.json()["duplicate"] is False
    assert r4.json()["document"]["document_id"] != doc1_id


def test_failure_handling_embedding_and_chroma(isolated_knowledge):
    svc, _ = isolated_knowledge
    client = authenticate_client(TestClient(app))

    # Embedding API failure
    with patch.object(svc.embedder, "embed_documents", side_effect=EmbeddingServiceError("API down")):
        r_fail = client.post(
            "/api/knowledge/upload",
            files={"file": ("fail.txt", b"Some guideline text", "text/plain")},
            data={"workspace_id": "ws-err"},
        )
        assert r_fail.status_code == 502

    docs = svc.list_documents(workspace_id="ws-err").documents
    assert len(docs) == 1
    assert docs[0].status == DocumentStatus.FAILED

    # Chroma failure
    with patch.object(svc.vector_store, "upsert_chunks", side_effect=VectorStoreUnavailableError("Disk full")):
        r_chroma = client.post(
            "/api/knowledge/upload",
            files={"file": ("fail2.txt", b"Other guideline text", "text/plain")},
            data={"workspace_id": "ws-err"},
        )
        assert r_chroma.status_code == 503


def test_retrieval_isolation_metadata_and_persistence(isolated_knowledge):
    svc, cfg = isolated_knowledge
    client = authenticate_client(TestClient(app))

    pdf_bytes = _make_minimal_pdf(["Page one covers access control and MFA.", "Page two covers backup retention."])
    r_iso = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001.pdf", pdf_bytes, "application/pdf")},
        data={"workspace_id": "ws-1"},
    )
    iso_id = r_iso.json()["document"]["document_id"]

    r_gdpr = client.post(
        "/api/knowledge/upload",
        files={"file": ("GDPR.md", b"# Consent\nGDPR requires explicit user consent.", "text/markdown")},
        data={"workspace_id": "ws-1"},
    )
    gdpr_id = r_gdpr.json()["document"]["document_id"]

    # Query ISO-27001 only -> must never return GDPR chunks
    res = client.post(
        "/api/knowledge/retrieve",
        json={"question": "What about GDPR consent and access MFA?", "document_id": iso_id, "workspace_id": "ws-1"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["total_chunks"] > 0
    assert all(c["document_id"] == iso_id for c in data["chunks"])
    assert any(c["page_number"] in (1, 2) for c in data["chunks"])

    # Workspace isolation
    r_wrong_ws = client.post(
        "/api/knowledge/retrieve",
        json={"question": "MFA", "document_id": iso_id, "workspace_id": "ws-other"},
    )
    assert r_wrong_ws.status_code == 403

    # Missing document
    r_missing = client.post(
        "/api/knowledge/retrieve",
        json={"question": "MFA", "document_id": "non-existent-id", "workspace_id": "ws-1"},
    )
    assert r_missing.status_code == 404

    # Persistence after re-instantiating catalogue and ChromaVectorStore
    reloaded_cat = DocumentCatalogue(cfg.sqlite_path)
    reloaded_chroma = ChromaVectorStore(cfg.chroma_persist_directory, cfg.chroma_collection_name)
    assert reloaded_cat.get_by_id(iso_id).status == DocumentStatus.INDEXED
    assert reloaded_chroma.is_document_indexed(gdpr_id, workspace_id="ws-1")


def test_langgraph_chat_general_and_rag(isolated_knowledge, monkeypatch):
    client = authenticate_client(TestClient(app))

    r_doc = client.post(
        "/api/knowledge/upload",
        files={"file": ("ISO-27001.md", b"# Access Control\nVerify MFA on all privileged logins.", "text/markdown")},
        data={"workspace_id": "ws-chat"},
    )
    doc_id = r_doc.json()["document"]["document_id"]

    captured_messages = []

    def fake_invoke(messages, config=None):
        captured_messages.append(messages)
        return SimpleNamespace(
            content="Based on ISO-27001.md (Section: Access Control), verify MFA on all privileged logins.",
            usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
            response_metadata={"model_name": "gemini-flash-lite-latest", "model_provider": "google_genai"},
        )

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_invoke
    monkeypatch.setattr(audit_agent_module, "llm", mock_llm)

    # Case A: Normal chat without guideline_id
    r_general = client.post("/api/audit/chat", json={"question": "What is a digital audit?"})
    assert r_general.status_code == 200
    assert r_general.json()["sources"] == []
    assert "<guideline_evidence>" not in captured_messages[-1][1].content

    # Case B: Guideline-selected RAG chat
    r_rag = client.post(
        "/api/audit/chat",
        json={
            "question": "What access control checks are required?",
            "guideline_id": doc_id,
            "workspace_id": "ws-chat",
        },
    )
    assert r_rag.status_code == 200
    body = r_rag.json()
    assert body["guideline_id"] == doc_id
    assert len(body["sources"]) >= 1
    assert body["sources"][0]["original_filename"] == "ISO-27001.md"
    assert "<guideline_evidence>" in captured_messages[-1][1].content
    assert "Verify MFA on all privileged logins." in captured_messages[-1][1].content


def test_gemini_embedder_content_items_and_validation(isolated_knowledge):
    from google.genai import types

    svc, _ = isolated_knowledge
    embedder = GeminiEmbedder(model="gemini-embedding-2", dimensions=768, api_key="test-key")
    mock_client = MagicMock()
    embedder._client = mock_client

    # Empty input
    assert embedder.embed_documents([]) == []
    with pytest.raises(EmbeddingServiceError, match="empty"):
        embedder.embed_query("   ")

    # Reproduce 7-input -> 1-output aggregated failure (e.g. if API returned 1 embedding for 7 chunks)
    mock_client.models.embed_content.return_value = SimpleNamespace(
        embeddings=[SimpleNamespace(values=[0.1] * 768)]
    )
    chunks_7 = [f"Chunk {i} content" for i in range(7)]
    with pytest.raises(EmbeddingServiceError, match="Expected 7 embeddings from Gemini, received 1"):
        embedder.embed_documents(chunks_7)

    # Incorrect dimensions (512 instead of 768)
    mock_client.models.embed_content.return_value = SimpleNamespace(
        embeddings=[SimpleNamespace(values=[0.2] * 512) for _ in range(7)]
    )
    with pytest.raises(EmbeddingServiceError, match="dimension mismatch"):
        embedder.embed_documents(chunks_7)

    # Corrected behavior: passes 7 separate types.Content objects and returns 7 distinct 768-dim vectors in order
    def fake_embed_content(*, model, contents, config):
        assert model == "gemini-embedding-2"
        assert config.output_dimensionality == 768
        assert config.task_type == "RETRIEVAL_DOCUMENT"
        assert isinstance(contents, list) and len(contents) == 7
        assert all(isinstance(item, types.Content) and len(item.parts) == 1 for item in contents)
        return SimpleNamespace(
            embeddings=[
                SimpleNamespace(values=[float(i + 1) / 10.0] + [0.0] * 767)
                for i in range(len(contents))
            ]
        )

    mock_client.models.embed_content.side_effect = fake_embed_content
    vectors = embedder.embed_documents(chunks_7)
    assert len(vectors) == 7
    assert all(len(v) == 768 for v in vectors)
    assert [v[0] for v in vectors] == [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]

    # End-to-end 7-section markdown upload using this embedder stores 7 chunks in ChromaDB without partial failures
    svc._embedder = embedder
    md_7 = "\n\n".join(f"# Section {i}\nRequirement {i} for audit verification." for i in range(7)).encode()
    res = svc.upload_document(
        filename="seven-sections.md",
        content_type="text/markdown",
        content=md_7,
        workspace_id="ws-seven",
    )
    assert res.document.status == DocumentStatus.INDEXED
    assert res.document.chunk_count == 7
    stored_chunks = svc.vector_store.get_document_chunks(res.document.document_id, workspace_id="ws-seven")
    assert len(stored_chunks) == 7
    assert all(c["metadata"]["document_id"] == res.document.document_id for c in stored_chunks)
    assert all(c["metadata"]["workspace_id"] == "ws-seven" for c in stored_chunks)


def test_scanned_pdf_ocr_fallback_and_native_pdf(monkeypatch):
    from app.modules.knowledge.ingestion import parsers as parsers_mod

    # Build a minimal valid PDF with an empty page stream (simulating a scanned/image-only PDF)
    empty_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n183\n%%EOF\n"
    )

    # When tesseract is available and returns text, OCR fallback succeeds and marks (OCR)
    monkeypatch.setattr(parsers_mod.shutil, "which", lambda cmd: "/usr/bin/tesseract" if cmd == "tesseract" else None)
    monkeypatch.setattr(parsers_mod, "_ocr_pdf_page_from_doc", lambda doc, idx: "Scanned Control\nEnforce MFA on all accounts.")
    segs = parsers_mod.parse_pdf(empty_pdf, "scanned.pdf")
    assert len(segs) == 1
    assert "Enforce MFA on all accounts." in segs[0].text
    assert "(OCR)" in (segs[0].source_location or "")

    # Native text PDF still extracts via pypdf without invoking OCR
    called = []
    monkeypatch.setattr(parsers_mod, "_ocr_pdf_page_from_doc", lambda doc, idx: called.append(idx) or "")
    native_pdf = _make_minimal_pdf(["Native PDF text content exceeding minimum threshold."])
    native_segs = parsers_mod.parse_pdf(native_pdf, "native.pdf")
    assert len(native_segs) == 1
    assert "Native PDF text content exceeding minimum threshold." in native_segs[0].text
    assert called == []

    # Mixed PDF: page 1 has full native text, page 2 has only 1-char footer -> OCR runs ONLY on page 2
    ocr_calls = []

    def fake_mixed_ocr(doc, idx):
        ocr_calls.append(idx)
        return "Scanned Page Two Content\nVerify backup retention."

    monkeypatch.setattr(parsers_mod, "_ocr_pdf_page_from_doc", fake_mixed_ocr)
    mixed_pdf = _make_minimal_pdf(["Page One Native Text Exceeding Twenty Five Characters.", "2"])
    mixed_segs = parsers_mod.parse_pdf(mixed_pdf, "mixed.pdf")
    assert len(mixed_segs) == 2
    assert ocr_calls == [1]
    assert mixed_segs[0].page_number == 1 and "(OCR)" not in (mixed_segs[0].source_location or "")
    assert mixed_segs[1].page_number == 2 and "(OCR)" in (mixed_segs[1].source_location or "")
    assert "Verify backup retention." in mixed_segs[1].text


def test_ocr_error_propagation_and_pymupdf_rendering(monkeypatch):
    import io
    import pymupdf
    import pytesseract
    from PIL import Image
    from app.modules.knowledge.ingestion import parsers as parsers_mod
    from app.modules.knowledge.ingestion.validator import DocumentValidationError

    # Build a real image-only PDF with pymupdf and verify real page rendering to PIL.Image
    img = Image.new("RGB", (200, 80), color=(255, 255, 255))
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")

    doc = pymupdf.open()
    page = doc.new_page(width=200, height=80)
    page.insert_image(page.rect, stream=img_buf.getvalue())
    image_pdf_bytes = doc.tobytes()
    doc.close()

    render_doc = pymupdf.open(stream=image_pdf_bytes, filetype="pdf")
    try:
        pix = render_doc[0].get_pixmap(dpi=200, alpha=False)
        rendered = Image.open(io.BytesIO(pix.tobytes("png")))
        assert rendered.size[0] > 200 and rendered.size[1] > 80
        rendered.close()
    finally:
        render_doc.close()

    monkeypatch.setattr(parsers_mod.shutil, "which", lambda cmd: "/usr/bin/tesseract" if cmd == "tesseract" else None)

    # Timeout from pytesseract.image_to_string propagates through _ocr_pdf_page_from_doc as DocumentValidationError
    def raise_timeout(*args, **kwargs):
        raise RuntimeError("Tesseract process timeout")

    monkeypatch.setattr(pytesseract, "image_to_string", raise_timeout)
    with pytest.raises(DocumentValidationError):
        parsers_mod.parse_pdf(image_pdf_bytes, "timeout.pdf")

    # Missing Tesseract language / TesseractError propagates as DocumentValidationError
    def raise_tesseract_err(*args, **kwargs):
        raise pytesseract.TesseractError(1, "Error opening data file eng.traineddata")

    monkeypatch.setattr(pytesseract, "image_to_string", raise_tesseract_err)
    with pytest.raises(DocumentValidationError):
        parsers_mod.parse_pdf(image_pdf_bytes, "missing_lang.pdf")


def test_ocr_rotated_blank_multipage_and_missing_executable(monkeypatch):
    import io
    import pymupdf
    import pytesseract
    from PIL import Image
    from app.modules.knowledge.ingestion import parsers as parsers_mod
    from app.modules.knowledge.ingestion.validator import DocumentValidationError

    # Multi-page PDF: page 1 native, page 2 rotated image, page 3 blank
    doc = pymupdf.open()
    p1 = doc.new_page(width=400, height=200)
    p1.insert_text((40, 60), "Page One Native Governance Policy Exceeding Twenty Five Characters.")

    img = Image.new("RGB", (200, 80), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    p2 = doc.new_page(width=200, height=80)
    p2.set_rotation(90)
    p2.insert_image(p2.rect, stream=buf.getvalue())

    doc.new_page(width=200, height=80)  # Page 3: blank
    pdf_bytes = doc.tobytes()
    doc.close()

    # Missing executable: shutil.which returns None -> OCR skipped cleanly, only native page 1 extracted
    monkeypatch.setattr(parsers_mod.shutil, "which", lambda cmd: None)
    segs_no_tess = parsers_mod.parse_pdf(pdf_bytes, "no_tess.pdf")
    assert len(segs_no_tess) == 1
    assert segs_no_tess[0].page_number == 1

    # Mock pytesseract.image_to_string: page 2 (idx 1) returns OCR text, page 3 (idx 2) blank returns ""
    monkeypatch.setattr(parsers_mod.shutil, "which", lambda cmd: "/usr/bin/tesseract" if cmd == "tesseract" else None)
    calls = []

    def fake_ocr(pil_img, lang="eng", timeout=30):
        calls.append(pil_img.size)
        return "Rotated Scanned Control" if len(calls) == 1 else ""

    monkeypatch.setattr(pytesseract, "image_to_string", fake_ocr)
    segs = parsers_mod.parse_pdf(pdf_bytes, "multi.pdf")
    assert len(segs) == 2
    assert segs[0].page_number == 1 and "(OCR)" not in (segs[0].source_location or "")
    assert segs[1].page_number == 2 and "(OCR)" in (segs[1].source_location or "")
    assert "Rotated Scanned Control" in segs[1].text
    assert len(calls) == 2  # page 2 + blank page 3

    # Blank-only PDF raises DocumentValidationError (no extractable text)
    blank_doc = pymupdf.open()
    blank_doc.new_page(width=200, height=80)
    blank_bytes = blank_doc.tobytes()
    blank_doc.close()
    monkeypatch.setattr(pytesseract, "image_to_string", lambda *a, **kw: "")
    with pytest.raises(DocumentValidationError):
        parsers_mod.parse_pdf(blank_bytes, "blank.pdf")


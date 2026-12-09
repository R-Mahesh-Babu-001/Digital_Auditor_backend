"""Tests for S3ObjectStore, LocalObjectStore, prefix isolation, ownership, presigned URLs, failure handling, and OCR."""
from pathlib import Path
import sys
from unittest.mock import MagicMock

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from tests.conftest import authenticate_client
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.main import app
from app.modules.attachments.service import AttachmentService
from app.modules.attachments.store import AttachmentCatalogue, AttachmentVectorStore
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.embeddings.gemini_embedder import GeminiEmbedder
from app.modules.knowledge.ingestion import parsers as parsers_mod
from app.modules.knowledge.services.knowledge_service import KnowledgeService
from app.modules.knowledge.storage.file_store import DocumentFileStore
from app.modules.knowledge.storage.object_store import (
    ObjectStorageError,
    S3ObjectStore,
    build_audit_artifact_object_key,
)


class LocalEmbedder(GeminiEmbedder):
    def __init__(self):
        super().__init__(model="gemini-embedding-2", dimensions=768, api_key="test-key")

    def embed_documents(self, texts: list[str], batch_size: int = 50) -> list[list[float]]:
        return [[0.5] + [0.0] * 767 for _ in texts]

    def embed_query(self, query: str) -> list[float]:
        return [0.5] + [0.0] * 767


class FakeS3Client:
    """In-memory boto3 S3 client stub for testing S3ObjectStore without AWS network."""

    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.fail_put = False
        self.fail_get = False

    def put_object(self, **kwargs):
        if self.fail_put:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Denied"}}, "PutObject")
        key = (kwargs["Bucket"], kwargs["Key"])
        self.objects[key] = {
            "Body": kwargs["Body"],
            "ContentType": kwargs.get("ContentType"),
            "ServerSideEncryption": kwargs.get("ServerSideEncryption"),
        }

    def get_object(self, **kwargs):
        if self.fail_get:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject")
        key = (kwargs["Bucket"], kwargs["Key"])
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Not found"}}, "GetObject")
        data = self.objects[key]["Body"]
        body = MagicMock()
        body.read.return_value = data
        return {"Body": body}

    def delete_object(self, **kwargs):
        self.objects.pop((kwargs["Bucket"], kwargs["Key"]), None)

    def generate_presigned_url(self, ClientMethod, Params, ExpiresIn):
        return f"https://{Params['Bucket']}.s3.amazonaws.com/{Params['Key']}?X-Amz-Expires={ExpiresIn}"


@pytest.fixture()
def s3_env(tmp_path: Path, monkeypatch):
    fake_client = FakeS3Client()
    s3_store = S3ObjectStore(bucket="test-audit-bucket", region="us-east-1", client=fake_client)
    cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        sqlite_path=tmp_path / "knowledge.sqlite3",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="test_s3_guidelines",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        chunk_size_tokens=800,
        chunk_overlap_tokens=120,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
        storage_backend="s3",
        s3_documents_bucket="test-audit-bucket",
    )
    k_svc = KnowledgeService(config=cfg, embedder=LocalEmbedder(), object_store=s3_store)
    att_svc = AttachmentService(
        config=cfg,
        catalogue=AttachmentCatalogue(tmp_path / "conversations.sqlite3"),
        file_store=DocumentFileStore(tmp_path / "attachments"),
        vector_store=AttachmentVectorStore(tmp_path / "chroma", "test_s3_attachments"),
        embedder=LocalEmbedder(),
        object_store=s3_store,
    )
    monkeypatch.setattr("app.modules.knowledge.router.knowledge_service", k_svc)
    monkeypatch.setattr("app.modules.attachments.router.attachment_service", att_svc)
    return fake_client, s3_store, k_svc, att_svc, tmp_path


def test_s3_upload_download_dedup_prefixes_and_ownership(s3_env):
    fake_s3, _, _, _, _ = s3_env
    client = authenticate_client(TestClient(app))

    # 1. Guideline upload -> S3 prefix guidelines/{ws}/{doc_id}/original/{filename}
    r_g = client.post(
        "/api/knowledge/upload",
        files={"file": ("policy.md", b"# Policy\nEnforce S3 encryption.", "text/markdown")},
        data={"workspace_id": "ws-prod"},
    )
    assert r_g.status_code == 200, r_g.text
    g_doc = r_g.json()["document"]
    assert g_doc["bucket"] == "test-audit-bucket"
    assert g_doc["object_key"].startswith(f"guidelines/ws-prod/{g_doc['document_id']}/original/policy.md")
    assert fake_s3.objects[("test-audit-bucket", g_doc["object_key"])]["ServerSideEncryption"] == "AES256"

    # Duplicate upload -> does NOT create a second S3 object
    count_before = len(fake_s3.objects)
    r_g_dup = client.post(
        "/api/knowledge/upload",
        files={"file": ("policy-renamed.md", b"# Policy\nEnforce S3 encryption.", "text/markdown")},
        data={"workspace_id": "ws-prod"},
    )
    assert r_g_dup.status_code == 200 and r_g_dup.json()["duplicate"] is True
    assert len(fake_s3.objects) == count_before

    # Download & presigned URL with workspace ownership check
    dl_ok = client.get(f"/api/knowledge/documents/{g_doc['document_id']}/download", params={"workspace_id": "ws-prod"})
    assert dl_ok.status_code == 200 and b"Enforce S3 encryption" in dl_ok.content
    dl_bad = client.get(f"/api/knowledge/documents/{g_doc['document_id']}/download", params={"workspace_id": "ws-other"})
    assert dl_bad.status_code == 403

    pre = client.get(
        f"/api/knowledge/documents/{g_doc['document_id']}/presigned-url",
        params={"workspace_id": "ws-prod", "expires_in": 120},
    )
    assert pre.status_code == 200
    assert "X-Amz-Expires=120" in pre.json()["url"]

    # 2. Chat attachment upload -> S3 prefix chat-attachments/{ws}/{conv_id}/{att_id}/original/{filename}
    r_a = client.post(
        "/api/attachments/upload",
        files=[("files", ("notes.txt", b"Attachment note content.", "text/plain"))],
        data={"conversation_id": "conv-1", "thread_id": "01947000-0000-7000-8000-000000000001", "workspace_id": "ws-prod"},
    )
    assert r_a.status_code == 200
    att = r_a.json()["results"][0]["attachment"]
    assert att["object_key"].startswith(f"chat-attachments/ws-prod/conv-1/{att['attachment_id']}/original/notes.txt")

    # Conversation & workspace isolation on attachment download
    assert client.get(
        f"/api/attachments/{att['attachment_id']}/download",
        params={"conversation_id": "conv-1", "workspace_id": "ws-prod"},
    ).status_code == 200
    assert client.get(
        f"/api/attachments/{att['attachment_id']}/download",
        params={"conversation_id": "conv-other", "workspace_id": "ws-prod"},
    ).status_code == 403

    # Audit artifact prefix check
    assert build_audit_artifact_object_key("ws-prod", "run-9", "../report.md") == "audit-artifacts/ws-prod/run-9/report.md"


def test_s3_failures_ocr_and_local_mode(s3_env, monkeypatch):
    fake_s3, _, k_svc, _, tmp_path = s3_env
    client = authenticate_client(TestClient(app))

    # S3 upload failure -> 502, no silent fallback to local storage
    fake_s3.fail_put = True
    r_fail = client.post(
        "/api/knowledge/upload",
        files={"file": ("fail.txt", b"Should fail S3", "text/plain")},
        data={"workspace_id": "ws-err"},
    )
    assert r_fail.status_code == 502
    assert k_svc.list_documents(workspace_id="ws-err").total == 0
    fake_s3.fail_put = False

    # S3 download failure -> 502
    r_ok = client.post(
        "/api/knowledge/upload",
        files={"file": ("ok.txt", b"Valid S3 file", "text/plain")},
        data={"workspace_id": "ws-err"},
    )
    doc_id = r_ok.json()["document"]["document_id"]
    fake_s3.fail_get = True
    assert client.get(f"/api/knowledge/documents/{doc_id}/download", params={"workspace_id": "ws-err"}).status_code == 502
    fake_s3.fail_get = False

    # OCR after S3 upload + ChromaDB retrieval
    empty_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n183\n%%EOF\n"
    )
    monkeypatch.setattr(parsers_mod.shutil, "which", lambda cmd: "/usr/bin/tesseract" if cmd == "tesseract" else None)
    monkeypatch.setattr(parsers_mod, "_ocr_pdf_page_from_doc", lambda doc, i: "OCR Scanned Policy\nAll buckets must be private.")
    r_ocr = client.post(
        "/api/knowledge/upload",
        files={"file": ("scanned-s3.pdf", empty_pdf, "application/pdf")},
        data={"workspace_id": "ws-ocr"},
    )
    assert r_ocr.status_code == 200
    ocr_doc = r_ocr.json()["document"]
    assert ocr_doc["status"] == "INDEXED"
    ret = client.post(
        "/api/knowledge/retrieve",
        json={"question": "private buckets", "document_id": ocr_doc["document_id"], "workspace_id": "ws-ocr"},
    )
    assert ret.status_code == 200 and ret.json()["total_chunks"] == 1

    # Local storage mode -> presigned URL returns 400
    local_svc = KnowledgeService(
        config=KnowledgeConfig(
            data_dir=tmp_path / "local",
            documents_dir=tmp_path / "local/docs",
            sqlite_path=tmp_path / "local/k.sqlite3",
            chroma_persist_directory=tmp_path / "local/chroma",
            chroma_collection_name="local_col",
            gemini_embedding_model="gemini-embedding-2",
            gemini_embedding_dimensions=768,
            chunk_size_tokens=800,
            chunk_overlap_tokens=120,
            retrieval_top_k=5,
            max_upload_bytes=10 * 1024 * 1024,
            storage_backend="local",
        ),
        embedder=LocalEmbedder(),
    )
    up_l = local_svc.upload_document(filename="local.txt", content_type="text/plain", content=b"Local dev file.")
    with pytest.raises(ObjectStorageError, match="only available"):
        local_svc.get_presigned_download_url(up_l.document.document_id)

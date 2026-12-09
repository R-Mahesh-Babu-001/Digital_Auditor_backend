"""Integration tests for Dual Storage (Local filesystem + AWS S3)."""
import hashlib
import io
from pathlib import Path
import sys
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from tests.conftest import authenticate_client
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.main import app
from app.modules.attachments import router as att_router_mod
from app.modules.attachments.service import AttachmentService
from app.modules.attachments.store import AttachmentCatalogue, AttachmentVectorStore
from app.modules.knowledge import router as knowledge_router_mod
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.schemas import StorageState
from app.modules.knowledge.services.knowledge_service import KnowledgeService
from app.modules.knowledge.storage.catalogue import DocumentCatalogue
from app.modules.knowledge.storage.chroma_store import ChromaVectorStore
from app.modules.knowledge.storage.file_store import DocumentFileStore
from app.modules.knowledge.storage.object_store import (
    DualObjectStore,
    LocalObjectStore,
    ObjectStorageError,
    S3ObjectStore,
    create_object_store_from_env,
)


class FakeS3Client:
    """In-memory S3-compatible mock client tracking objects and failures."""

    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.fail_put = False
        self.fail_get = False
        self.fail_delete = False
        self.put_calls = 0

    def put_object(self, **kwargs):
        self.put_calls += 1
        if self.fail_put:
            raise RuntimeError("Simulated S3 outage on put_object")
        self.objects[(kwargs["Bucket"], kwargs["Key"])] = {
            "Body": kwargs["Body"],
            "ContentType": kwargs.get("ContentType", "application/octet-stream"),
            "SSE": kwargs.get("ServerSideEncryption"),
        }

    def get_object(self, **kwargs):
        if self.fail_get:
            raise RuntimeError("Simulated S3 outage on get_object")
        item = self.objects.get((kwargs["Bucket"], kwargs["Key"]))
        if item is None:
            raise KeyError(f"Missing S3 object: {kwargs}")
        return {"Body": io.BytesIO(item["Body"])}

    def delete_object(self, **kwargs):
        if self.fail_delete:
            raise RuntimeError("Simulated S3 outage on delete_object")
        self.objects.pop((kwargs["Bucket"], kwargs["Key"]), None)

    def generate_presigned_url(self, operation, Params=None, ExpiresIn=300):
        bucket = Params["Bucket"]
        key = Params["Key"]
        return f"https://{bucket}.s3.amazonaws.com/{key}?X-Amz-Expires={ExpiresIn}"


class FakeEmbedder:
    model = "gemini-embedding-2"
    dimensions = 768

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 768 for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [0.1] * 768


def _build_dual_env(tmp_path: Path, monkeypatch, primary_retrieval: str = "local"):
    fake_s3 = FakeS3Client()
    local_docs_dir = tmp_path / "documents"
    local_att_dir = tmp_path / "attachments"

    s3_store = S3ObjectStore(bucket="dual-test-bucket", region="us-east-1", client=fake_s3)
    guideline_dual = DualObjectStore(
        local_store=LocalObjectStore(local_docs_dir),
        s3_store=s3_store,
        primary_retrieval=primary_retrieval,
    )
    att_dual = DualObjectStore(
        local_store=LocalObjectStore(local_att_dir),
        s3_store=s3_store,
        primary_retrieval=primary_retrieval,
    )

    cfg = KnowledgeConfig(
        data_dir=tmp_path,
        documents_dir=local_docs_dir,
        sqlite_path=tmp_path / "knowledge.sqlite3",
        chroma_persist_directory=tmp_path / "chroma",
        chroma_collection_name="dual_guidelines_test",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        chunk_size_tokens=800,
        chunk_overlap_tokens=120,
        retrieval_top_k=5,
        max_upload_bytes=10 * 1024 * 1024,
        storage_backend="dual",
        aws_region="us-east-1",
        s3_documents_bucket="dual-test-bucket",
    )
    embedder = FakeEmbedder()
    ks = KnowledgeService(
        config=cfg,
        catalogue=DocumentCatalogue(cfg.sqlite_path),
        file_store=DocumentFileStore(local_docs_dir),
        vector_store=ChromaVectorStore(cfg.chroma_persist_directory, cfg.chroma_collection_name),
        embedder=embedder,
        object_store=guideline_dual,
    )
    atts = AttachmentService(
        config=cfg,
        catalogue=AttachmentCatalogue(tmp_path / "conversations.sqlite3"),
        file_store=DocumentFileStore(local_att_dir),
        vector_store=AttachmentVectorStore(cfg.chroma_persist_directory, "dual_attachments_test"),
        embedder=embedder,
        object_store=att_dual,
    )
    monkeypatch.setattr(knowledge_router_mod, "knowledge_service", ks)
    monkeypatch.setattr(att_router_mod, "attachment_service", atts)
    return fake_s3, cfg, ks, atts, guideline_dual, att_dual, s3_store


def test_dual_storage_env_configuration(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DUAL_STORAGE_ENABLED", "true")
    monkeypatch.setenv("LOCAL_STORAGE_ENABLED", "true")
    monkeypatch.setenv("S3_STORAGE_ENABLED", "true")
    monkeypatch.delenv("S3_DOCUMENTS_BUCKET", raising=False)

    # Must NOT silently fall back to local-only when S3_DOCUMENTS_BUCKET is missing
    with pytest.raises(ObjectStorageError):
        create_object_store_from_env(tmp_path / "docs")

    monkeypatch.setenv("S3_DOCUMENTS_BUCKET", "configured-dual-bucket")
    monkeypatch.setenv("PRIMARY_RETRIEVAL_BACKEND", "s3")
    store = create_object_store_from_env(tmp_path / "docs")
    assert isinstance(store, DualObjectStore)
    assert store.primary_retrieval == "s3"
    assert store.s3_store.bucket == "configured-dual-bucket"


def test_dual_storage_upload_isolation_fallback_restart_and_delete(tmp_path: Path, monkeypatch):
    fake_s3, cfg, ks, atts, g_dual, a_dual, s3_store = _build_dual_env(tmp_path, monkeypatch)
    client = authenticate_client(TestClient(app))

    g_bytes = b"Guideline Policy 1.0\nAll data must be encrypted in transit and at rest."
    a_bytes = b"Attachment Report\nQuarterly security audit findings for checkout service."
    g_hash = hashlib.sha256(g_bytes).hexdigest()
    a_hash = hashlib.sha256(a_bytes).hexdigest()

    # 1. Upload guideline + chat attachment in dual-storage mode
    r_g = client.post(
        "/api/knowledge/upload",
        files={"file": ("policy.txt", g_bytes, "text/plain")},
        data={"workspace_id": "ws-dual"},
    )
    assert r_g.status_code == 200, r_g.text
    g_doc = r_g.json()["document"]
    assert g_doc["storage_state"] == "BOTH_AVAILABLE"
    assert g_doc["content_hash"] == g_hash
    assert g_doc["object_key"].startswith(f"guidelines/ws-dual/{g_doc['document_id']}/original/")
    assert Path(g_doc["local_storage_path"]).read_bytes() == g_bytes
    assert fake_s3.objects[("dual-test-bucket", g_doc["object_key"])]["Body"] == g_bytes

    r_a = client.post(
        "/api/attachments/upload",
        files=[("files", ("findings.txt", a_bytes, "text/plain"))],
        data={"conversation_id": "conv-dual", "thread_id": "thread-dual", "workspace_id": "ws-dual"},
    )
    assert r_a.status_code == 200, r_a.text
    a_doc = r_a.json()["results"][0]["attachment"]
    assert a_doc["storage_state"] == "BOTH_AVAILABLE"
    assert a_doc["content_hash"] == a_hash
    assert a_doc["object_key"].startswith(f"chat-attachments/ws-dual/conv-dual/{a_doc['attachment_id']}/original/")
    assert Path(a_doc["local_storage_path"]).read_bytes() == a_bytes
    assert fake_s3.objects[("dual-test-bucket", a_doc["object_key"])]["Body"] == a_bytes

    # 2. Duplicate upload avoids creating duplicate objects
    puts_before = fake_s3.put_calls
    r_dup = client.post(
        "/api/knowledge/upload",
        files={"file": ("policy_copy.txt", g_bytes, "text/plain")},
        data={"workspace_id": "ws-dual"},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True
    assert r_dup.json()["document"]["document_id"] == g_doc["document_id"]
    assert fake_s3.put_calls == puts_before

    # 3. Workspace & conversation isolation
    assert client.get(f"/api/knowledge/documents/{g_doc['document_id']}/download?workspace_id=other-ws").status_code == 403
    assert (
        client.get(
            f"/api/attachments/{a_doc['attachment_id']}/download?conversation_id=wrong-conv&workspace_id=ws-dual"
        ).status_code
        == 403
    )

    # 4. Presigned URL & TTL validation/clamping (30..3600)
    r_pre = client.get(f"/api/knowledge/documents/{g_doc['document_id']}/presigned-url?workspace_id=ws-dual&expires_in=600")
    assert r_pre.status_code == 200
    assert "X-Amz-Expires=600" in r_pre.json()["url"]
    assert ks.get_presigned_download_url(g_doc["document_id"], workspace_id="ws-dual", expires_in=9999)["expires_in"] == 3600

    # 5. Primary retrieval (local) + Fallback retrieval (when local missing -> reads S3)
    assert client.get(f"/api/knowledge/documents/{g_doc['document_id']}/download?workspace_id=ws-dual").content == g_bytes
    Path(g_doc["local_storage_path"]).unlink()
    dl_fallback = client.get(f"/api/knowledge/documents/{g_doc['document_id']}/download?workspace_id=ws-dual")
    assert dl_fallback.status_code == 200 and dl_fallback.content == g_bytes

    # Restore local copy and test S3 failure fallback (reads local)
    g_dual.put_missing_copy(object_key=g_doc["object_key"], content=g_bytes, content_type="text/plain", target_backend="local")
    fake_s3.fail_get = True
    assert client.get(f"/api/knowledge/documents/{g_doc['document_id']}/download?workspace_id=ws-dual").content == g_bytes
    fake_s3.fail_get = False

    # 6. Simulated application restart: new KnowledgeService reads persisted SQLite + local disk
    ks_restarted = KnowledgeService(
        config=cfg,
        catalogue=DocumentCatalogue(cfg.sqlite_path),
        file_store=DocumentFileStore(cfg.documents_dir),
        vector_store=ChromaVectorStore(cfg.chroma_persist_directory, cfg.chroma_collection_name),
        embedder=FakeEmbedder(),
        object_store=DualObjectStore(local_store=LocalObjectStore(cfg.documents_dir), s3_store=s3_store),
    )
    restarted_bytes, _, _ = ks_restarted.download_document(g_doc["document_id"], workspace_id="ws-dual")
    assert restarted_bytes == g_bytes

    # 7. Dual delete removes BOTH local and S3 objects
    r_del_g = client.delete(f"/api/knowledge/documents/{g_doc['document_id']}?workspace_id=ws-dual")
    assert r_del_g.status_code == 200
    assert not Path(g_doc["local_storage_path"]).exists()
    assert ("dual-test-bucket", g_doc["object_key"]) not in fake_s3.objects

    r_del_a = client.delete(
        f"/api/attachments/{a_doc['attachment_id']}?conversation_id=conv-dual&workspace_id=ws-dual"
    )
    assert r_del_a.status_code == 200
    assert not Path(a_doc["local_storage_path"]).exists()
    assert ("dual-test-bucket", a_doc["object_key"]) not in fake_s3.objects


def test_dual_storage_partial_failures_and_recovery(tmp_path: Path, monkeypatch):
    fake_s3, cfg, ks, atts, g_dual, a_dual, s3_store = _build_dual_env(tmp_path, monkeypatch)

    # Case A: Local succeeds, S3 fails -> LOCAL_ONLY recorded, then recovered without duplicate
    fake_s3.fail_put = True
    doc_bytes = b"Partial Recovery Policy\nCheck storage consistency."
    res_a = ks.upload_document(
        filename="partial_s3.txt",
        content_type="text/plain",
        content=doc_bytes,
        workspace_id="ws-rec",
    )
    assert res_a.document.storage_state == StorageState.LOCAL_ONLY
    assert res_a.document.s3_error is not None
    assert Path(res_a.document.local_storage_path).read_bytes() == doc_bytes
    assert ("dual-test-bucket", res_a.document.object_key) not in fake_s3.objects

    # Recover missing S3 copy
    fake_s3.fail_put = False
    recovered_a = ks.recover_storage(res_a.document.document_id, workspace_id="ws-rec")
    assert recovered_a.storage_state == StorageState.BOTH_AVAILABLE
    assert recovered_a.s3_error is None
    assert fake_s3.objects[("dual-test-bucket", recovered_a.object_key)]["Body"] == doc_bytes

    # Case B: S3 succeeds, Local fails -> S3_ONLY recorded, then repaired on duplicate re-upload
    orig_local_put = g_dual.local_store.put_bytes
    monkeypatch.setattr(
        g_dual.local_store,
        "put_bytes",
        MagicMock(side_effect=OSError("Read-only local disk")),
    )
    doc_bytes_b = b"Partial Local Fail\nS3 copy survives."
    res_b = ks.upload_document(
        filename="partial_local.txt",
        content_type="text/plain",
        content=doc_bytes_b,
        workspace_id="ws-rec",
    )
    assert res_b.document.storage_state == StorageState.S3_ONLY
    assert res_b.document.local_error is not None
    assert ("dual-test-bucket", res_b.document.object_key) in fake_s3.objects

    # Restore local store and re-upload same content -> repairs local copy only
    monkeypatch.setattr(g_dual.local_store, "put_bytes", orig_local_put)
    repaired_b = ks.upload_document(
        filename="partial_local.txt",
        content_type="text/plain",
        content=doc_bytes_b,
        workspace_id="ws-rec",
    )
    assert repaired_b.duplicate is True
    assert repaired_b.document.storage_state == StorageState.BOTH_AVAILABLE
    assert repaired_b.document.local_error is None
    assert Path(repaired_b.document.local_storage_path).read_bytes() == doc_bytes_b

    # Case C: Both local and S3 fail -> raises ObjectStorageError
    fake_s3.fail_put = True
    monkeypatch.setattr(
        g_dual.local_store,
        "put_bytes",
        MagicMock(side_effect=OSError("Disk full")),
    )
    with pytest.raises(ObjectStorageError):
        ks.upload_document(
            filename="both_fail.txt",
            content_type="text/plain",
            content=b"Should fail on both stores",
            workspace_id="ws-rec",
        )

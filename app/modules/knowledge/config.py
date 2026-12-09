"""Configuration for the Knowledge / RAG module (server-only settings)."""
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[3]
load_dotenv(BACKEND_DIR / ".env")


def _default_data_dir() -> Path:
    env_dir = os.getenv("DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return BACKEND_DIR / "data"


@dataclass(frozen=True)
class KnowledgeConfig:
    data_dir: Path
    documents_dir: Path
    sqlite_path: Path
    chroma_persist_directory: Path
    chroma_collection_name: str
    gemini_embedding_model: str
    gemini_embedding_dimensions: int
    chunk_size_tokens: int
    chunk_overlap_tokens: int
    retrieval_top_k: int
    max_upload_bytes: int
    storage_backend: str = "local"
    aws_region: str = "us-east-1"
    s3_documents_bucket: Optional[str] = None
    s3_kms_key_id: Optional[str] = None
    s3_endpoint_url: Optional[str] = None

    @classmethod
    def from_env(cls) -> "KnowledgeConfig":
        data_dir = _default_data_dir()
        docs_dir = Path(os.getenv("KNOWLEDGE_DOCUMENTS_DIR", str(data_dir / "documents")))
        sqlite_path = Path(os.getenv("KNOWLEDGE_DB_PATH", str(data_dir / "knowledge.sqlite3")))
        chroma_dir = Path(os.getenv("CHROMA_PERSIST_DIRECTORY", str(data_dir / "chroma")))
        return cls(
            data_dir=data_dir,
            documents_dir=docs_dir,
            sqlite_path=sqlite_path,
            chroma_persist_directory=chroma_dir,
            chroma_collection_name=os.getenv("CHROMA_COLLECTION_NAME", "guideline_chunks_v1").strip()
            or "guideline_chunks_v1",
            gemini_embedding_model=os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-2").strip()
            or "gemini-embedding-2",
            gemini_embedding_dimensions=int(os.getenv("GEMINI_EMBEDDING_DIMENSIONS", "768")),
            chunk_size_tokens=int(os.getenv("RAG_CHUNK_SIZE_TOKENS", "800")),
            chunk_overlap_tokens=int(os.getenv("RAG_CHUNK_OVERLAP_TOKENS", "120")),
            retrieval_top_k=int(os.getenv("RAG_RETRIEVAL_TOP_K", "5")),
            max_upload_bytes=int(os.getenv("RAG_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))),
            storage_backend=os.getenv("STORAGE_BACKEND", "local").strip().lower() or "local",
            aws_region=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")).strip() or "us-east-1",
            s3_documents_bucket=os.getenv("S3_DOCUMENTS_BUCKET", "").strip() or None,
            s3_kms_key_id=os.getenv("S3_KMS_KEY_ID", "").strip() or None,
            s3_endpoint_url=os.getenv("S3_ENDPOINT_URL", "").strip() or None,
        )


DEFAULT_WORKSPACE_KEY = "__default__"


def normalize_workspace_id(workspace_id: str | None) -> str:
    """Normalize optional workspace_id into a non-empty key for SQLite & ChromaDB."""
    if workspace_id is None:
        return DEFAULT_WORKSPACE_KEY
    cleaned = workspace_id.strip()
    return cleaned if cleaned else DEFAULT_WORKSPACE_KEY


def denormalize_workspace_id(workspace_key: str) -> str | None:
    """Convert internal workspace key back to Optional[str] for API responses."""
    return None if workspace_key == DEFAULT_WORKSPACE_KEY else workspace_key

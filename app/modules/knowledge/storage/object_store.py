"""Unified object storage interface supporting Local filesystem (dev/test), AWS S3, and Dual (Local + S3)."""
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import re
from typing import Any, Optional, Protocol

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from app.modules.knowledge.config import normalize_workspace_id
from app.modules.knowledge.schemas import StorageState
from app.modules.knowledge.storage.file_store import sanitize_filename

logger = logging.getLogger(__name__)


class ObjectStorageError(RuntimeError):
    """Raised when object storage operations fail or are misconfigured."""


@dataclass(frozen=True)
class StoredObjectRef:
    provider: str  # "local" | "s3"
    bucket: Optional[str]
    object_key: str
    storage_path: str


def _safe_key_segment(raw: str, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._")
    return cleaned or fallback


def build_guideline_object_key(workspace_id: Optional[str], document_id: str, filename: str) -> str:
    ws_key = _safe_key_segment(normalize_workspace_id(workspace_id), "default")
    doc_id = _safe_key_segment(document_id)
    safe_name = sanitize_filename(filename).replace("/", "_")
    return f"guidelines/{ws_key}/{doc_id}/original/{safe_name}"


def build_attachment_object_key(
    workspace_id: Optional[str],
    conversation_id: str,
    attachment_id: str,
    filename: str,
) -> str:
    ws_key = _safe_key_segment(normalize_workspace_id(workspace_id), "default")
    conv_id = _safe_key_segment(conversation_id)
    att_id = _safe_key_segment(attachment_id)
    safe_name = sanitize_filename(filename).replace("/", "_")
    return f"chat-attachments/{ws_key}/{conv_id}/{att_id}/original/{safe_name}"


def build_audit_artifact_object_key(workspace_id: Optional[str], audit_run_id: str, filename: str) -> str:
    ws_key = _safe_key_segment(normalize_workspace_id(workspace_id), "default")
    run_id = _safe_key_segment(audit_run_id)
    safe_name = sanitize_filename(filename).replace("/", "_")
    return f"audit-artifacts/{ws_key}/{run_id}/{safe_name}"


class ObjectStore(Protocol):
    provider: str

    def put_bytes(self, *, object_key: str, content: bytes, content_type: str) -> StoredObjectRef: ...

    def get_bytes(self, *, object_key: str, bucket: Optional[str] = None) -> bytes: ...

    def delete_object(self, *, object_key: str, bucket: Optional[str] = None) -> bool: ...

    def generate_presigned_url(
        self,
        *,
        object_key: str,
        bucket: Optional[str] = None,
        expires_in: int = 300,
        filename: Optional[str] = None,
    ) -> str: ...


class LocalObjectStore:
    """Local filesystem object store for development and offline tests."""

    provider = "local"

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_key(self, object_key: str) -> Path:
        rel = Path(object_key.lstrip("/"))
        if ".." in rel.parts:
            raise ObjectStorageError("Invalid object key: path traversal detected.")
        target = (self.base_dir / rel).resolve()
        if self.base_dir not in target.parents and target != self.base_dir:
            raise ObjectStorageError("Invalid object key: outside storage root.")
        return target

    def put_bytes(self, *, object_key: str, content: bytes, content_type: str) -> StoredObjectRef:
        target = self._resolve_key(object_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return StoredObjectRef(
            provider="local",
            bucket=None,
            object_key=object_key,
            storage_path=str(target),
        )

    def get_bytes(self, *, object_key: str, bucket: Optional[str] = None) -> bytes:
        target = self._resolve_key(object_key)
        if not target.exists() or not target.is_file():
            raise ObjectStorageError(f"Object not found in local store: {object_key}")
        return target.read_bytes()

    def delete_object(self, *, object_key: str, bucket: Optional[str] = None) -> bool:
        try:
            target = self._resolve_key(object_key)
            if target.exists() and target.is_file():
                target.unlink()
                return True
        except OSError:
            return False
        return False

    def generate_presigned_url(
        self,
        *,
        object_key: str,
        bucket: Optional[str] = None,
        expires_in: int = 300,
        filename: Optional[str] = None,
    ) -> str:
        raise ObjectStorageError("Presigned URLs are only available when STORAGE_BACKEND=s3.")


class S3ObjectStore:
    """Private AWS S3 object store using ECS task IAM role (or standard boto3 credential chain)."""

    provider = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        kms_key_id: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        client: Any = None,
    ):
        if not bucket or not bucket.strip():
            raise ObjectStorageError("S3_DOCUMENTS_BUCKET must be configured when STORAGE_BACKEND=s3.")
        self.bucket = bucket.strip()
        self.region = (region or "us-east-1").strip()
        self.kms_key_id = kms_key_id.strip() if kms_key_id and kms_key_id.strip() else None
        self.endpoint_url = endpoint_url.strip() if endpoint_url and endpoint_url.strip() else None
        self._client = client or boto3.client(
            "s3",
            region_name=self.region,
            endpoint_url=self.endpoint_url,
        )

    def put_bytes(self, *, object_key: str, content: bytes, content_type: str) -> StoredObjectRef:
        kwargs: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": object_key,
            "Body": content,
            "ContentType": content_type or "application/octet-stream",
        }
        if self.kms_key_id:
            kwargs["ServerSideEncryption"] = "aws:kms"
            kwargs["SSEKMSKeyId"] = self.kms_key_id
        else:
            kwargs["ServerSideEncryption"] = "AES256"

        try:
            self._client.put_object(**kwargs)
        except (ClientError, BotoCoreError, Exception) as exc:
            raise ObjectStorageError(f"S3 upload failed for key '{object_key}': {exc}") from exc

        return StoredObjectRef(
            provider="s3",
            bucket=self.bucket,
            object_key=object_key,
            storage_path=f"s3://{self.bucket}/{object_key}",
        )

    def get_bytes(self, *, object_key: str, bucket: Optional[str] = None) -> bytes:
        target_bucket = bucket or self.bucket
        try:
            resp = self._client.get_object(Bucket=target_bucket, Key=object_key)
            return resp["Body"].read()
        except (ClientError, BotoCoreError, Exception) as exc:
            raise ObjectStorageError(f"S3 download failed for key '{object_key}': {exc}") from exc

    def delete_object(self, *, object_key: str, bucket: Optional[str] = None) -> bool:
        target_bucket = bucket or self.bucket
        try:
            self._client.delete_object(Bucket=target_bucket, Key=object_key)
            return True
        except (ClientError, BotoCoreError, Exception) as exc:
            raise ObjectStorageError(f"S3 delete failed for key '{object_key}': {exc}") from exc

    def generate_presigned_url(
        self,
        *,
        object_key: str,
        bucket: Optional[str] = None,
        expires_in: int = 300,
        filename: Optional[str] = None,
    ) -> str:
        target_bucket = bucket or self.bucket
        ttl = max(30, min(int(expires_in), 3600))
        params: dict[str, Any] = {"Bucket": target_bucket, "Key": object_key}
        if filename:
            safe_fn = sanitize_filename(filename).replace('"', "")
            params["ResponseContentDisposition"] = f'attachment; filename="{safe_fn}"'
        try:
            return self._client.generate_presigned_url(
                "get_object",
                Params=params,
                ExpiresIn=ttl,
            )
        except (ClientError, BotoCoreError, Exception) as exc:
            raise ObjectStorageError(f"S3 presigned URL generation failed for '{object_key}': {exc}") from exc


def _env_flag(name: str, default: Optional[bool] = None) -> Optional[bool]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class DualStorageResult:
    storage_state: StorageState
    object_key: str
    storage_path: str
    bucket: Optional[str]
    local_storage_path: Optional[str]
    local_ok: bool
    s3_ok: bool
    local_error: Optional[str] = None
    s3_error: Optional[str] = None


@dataclass(frozen=True)
class DualDeleteResult:
    local_deleted: bool
    s3_deleted: bool
    local_error: Optional[str] = None
    s3_error: Optional[str] = None

    @property
    def fully_deleted(self) -> bool:
        return self.local_deleted and self.s3_deleted


class DualObjectStore:
    """Maintains synchronized copies in both LocalObjectStore and S3ObjectStore."""

    provider = "dual"

    def __init__(
        self,
        *,
        local_store: LocalObjectStore,
        s3_store: S3ObjectStore,
        primary_retrieval: str = "local",
    ):
        self.local_store = local_store
        self.s3_store = s3_store
        pref = (primary_retrieval or "local").strip().lower()
        self.primary_retrieval = pref if pref in {"local", "s3"} else "local"

    def put_bytes_dual(self, *, object_key: str, content: bytes, content_type: str) -> DualStorageResult:
        local_ref: Optional[StoredObjectRef] = None
        s3_ref: Optional[StoredObjectRef] = None
        local_err: Optional[str] = None
        s3_err: Optional[str] = None

        try:
            local_ref = self.local_store.put_bytes(
                object_key=object_key,
                content=content,
                content_type=content_type,
            )
            local_target = self.local_store._resolve_key(object_key)
            if not local_target.exists() or local_target.stat().st_size != len(content):
                raise ObjectStorageError(f"Local verification failed for '{object_key}'.")
        except Exception as exc:
            local_ref = None
            local_err = str(exc)
            logger.warning("Dual storage local write failed for key=%s: %s", object_key, local_err)

        try:
            s3_ref = self.s3_store.put_bytes(
                object_key=object_key,
                content=content,
                content_type=content_type,
            )
        except Exception as exc:
            s3_ref = None
            s3_err = str(exc)
            logger.warning("Dual storage S3 write failed for key=%s: %s", object_key, s3_err)

        local_ok = local_ref is not None
        s3_ok = s3_ref is not None

        if local_ok and s3_ok:
            state = StorageState.BOTH_AVAILABLE
            storage_path = s3_ref.storage_path
        elif local_ok:
            state = StorageState.LOCAL_ONLY
            storage_path = local_ref.storage_path
        elif s3_ok:
            state = StorageState.S3_ONLY
            storage_path = s3_ref.storage_path
        else:
            raise ObjectStorageError(
                f"Both local and S3 storage writes failed for '{object_key}'. "
                f"Local error: {local_err}; S3 error: {s3_err}"
            )

        return DualStorageResult(
            storage_state=state,
            object_key=object_key,
            storage_path=storage_path,
            bucket=s3_ref.bucket if s3_ref is not None else self.s3_store.bucket,
            local_storage_path=local_ref.storage_path if local_ref is not None else None,
            local_ok=local_ok,
            s3_ok=s3_ok,
            local_error=local_err,
            s3_error=s3_err,
        )

    def put_missing_copy(
        self,
        *,
        object_key: str,
        content: bytes,
        content_type: str,
        target_backend: str,
    ) -> StoredObjectRef:
        if target_backend == "local":
            ref = self.local_store.put_bytes(object_key=object_key, content=content, content_type=content_type)
            local_target = self.local_store._resolve_key(object_key)
            if not local_target.exists() or local_target.stat().st_size != len(content):
                raise ObjectStorageError(f"Local recovery verification failed for '{object_key}'.")
            return ref
        if target_backend == "s3":
            return self.s3_store.put_bytes(object_key=object_key, content=content, content_type=content_type)
        raise ObjectStorageError(f"Unsupported recovery target '{target_backend}'.")

    def put_bytes(self, *, object_key: str, content: bytes, content_type: str) -> StoredObjectRef:
        res = self.put_bytes_dual(object_key=object_key, content=content, content_type=content_type)
        return StoredObjectRef(
            provider="dual",
            bucket=res.bucket,
            object_key=res.object_key,
            storage_path=res.storage_path,
        )

    def get_bytes_with_fallback(
        self,
        *,
        object_key: str,
        bucket: Optional[str] = None,
        expected_hash: Optional[str] = None,
        preferred_backend: Optional[str] = None,
    ) -> tuple[bytes, str]:
        pref = (preferred_backend or self.primary_retrieval).strip().lower()
        order = ["local", "s3"] if pref != "s3" else ["s3", "local"]
        errors: list[str] = []

        for source in order:
            try:
                if source == "local":
                    data = self.local_store.get_bytes(object_key=object_key)
                else:
                    data = self.s3_store.get_bytes(object_key=object_key, bucket=bucket)
                if expected_hash:
                    actual_hash = hashlib.sha256(data).hexdigest()
                    if actual_hash != expected_hash:
                        raise ObjectStorageError(
                            f"Content hash mismatch from {source} for '{object_key}'."
                        )
                logger.info("Retrieved object_key=%s from source=%s", object_key, source)
                return data, source
            except Exception as exc:
                errors.append(f"{source}: {exc}")
                logger.warning("Retrieval from %s failed for key=%s: %s", source, object_key, exc)

        raise ObjectStorageError(f"Failed to retrieve '{object_key}' from both local and S3: {'; '.join(errors)}")

    def get_bytes(self, *, object_key: str, bucket: Optional[str] = None) -> bytes:
        data, _ = self.get_bytes_with_fallback(object_key=object_key, bucket=bucket)
        return data

    def delete_dual(self, *, object_key: str, bucket: Optional[str] = None) -> DualDeleteResult:
        local_deleted = False
        s3_deleted = False
        local_err: Optional[str] = None
        s3_err: Optional[str] = None

        try:
            local_target = self.local_store._resolve_key(object_key)
            if not local_target.exists():
                local_deleted = True
            else:
                local_deleted = self.local_store.delete_object(object_key=object_key)
                if not local_deleted:
                    local_err = f"Failed to unlink local object '{object_key}'."
        except Exception as exc:
            local_err = str(exc)

        try:
            s3_deleted = self.s3_store.delete_object(object_key=object_key, bucket=bucket)
        except Exception as exc:
            s3_err = str(exc)

        return DualDeleteResult(
            local_deleted=local_deleted,
            s3_deleted=s3_deleted,
            local_error=local_err,
            s3_error=s3_err,
        )

    def delete_object(self, *, object_key: str, bucket: Optional[str] = None) -> bool:
        res = self.delete_dual(object_key=object_key, bucket=bucket)
        return res.fully_deleted

    def generate_presigned_url(
        self,
        *,
        object_key: str,
        bucket: Optional[str] = None,
        expires_in: int = 300,
        filename: Optional[str] = None,
    ) -> str:
        return self.s3_store.generate_presigned_url(
            object_key=object_key,
            bucket=bucket,
            expires_in=expires_in,
            filename=filename,
        )


def create_object_store_from_env(local_base_dir: Path) -> ObjectStore:
    dual_flag = _env_flag("DUAL_STORAGE_ENABLED", False)
    local_flag = _env_flag("LOCAL_STORAGE_ENABLED")
    s3_flag = _env_flag("S3_STORAGE_ENABLED")
    backend = os.getenv("STORAGE_BACKEND", "local").strip().lower() or "local"

    dual_enabled = bool(dual_flag) or (local_flag is True and s3_flag is True)
    if dual_enabled:
        if local_flag is False or s3_flag is False:
            raise ObjectStorageError(
                "DUAL_STORAGE_ENABLED=true requires both LOCAL_STORAGE_ENABLED and S3_STORAGE_ENABLED to be enabled."
            )
        local_store = LocalObjectStore(local_base_dir)
        s3_store = S3ObjectStore(
            bucket=os.getenv("S3_DOCUMENTS_BUCKET", ""),
            region=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")),
            kms_key_id=os.getenv("S3_KMS_KEY_ID"),
            endpoint_url=os.getenv("S3_ENDPOINT_URL"),
        )
        return DualObjectStore(
            local_store=local_store,
            s3_store=s3_store,
            primary_retrieval=os.getenv("PRIMARY_RETRIEVAL_BACKEND", "local"),
        )

    if backend == "s3" or (s3_flag is True and local_flag is not True):
        return S3ObjectStore(
            bucket=os.getenv("S3_DOCUMENTS_BUCKET", ""),
            region=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")),
            kms_key_id=os.getenv("S3_KMS_KEY_ID"),
            endpoint_url=os.getenv("S3_ENDPOINT_URL"),
        )
    if backend == "local" or local_flag is True:
        return LocalObjectStore(local_base_dir)
    raise ObjectStorageError(f"Unsupported STORAGE_BACKEND '{backend}'. Expected 'local', 's3', or dual storage.")

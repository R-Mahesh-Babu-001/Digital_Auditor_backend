"""Safe persistent filesystem storage for uploaded guideline documents."""
from pathlib import Path
import re


_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


def sanitize_filename(raw_name: str) -> str:
    """Strip any directory components and unsafe characters from a client filename."""
    base = Path(raw_name or "document").name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", base).strip(" .")
    return cleaned or "document"


class DocumentFileStore:
    """Stores uploaded documents under server-generated UUID filenames, preventing path traversal."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _safe_target_path(self, document_id: str, extension: str) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "", document_id)
        if not safe_id:
            raise ValueError("Invalid document_id")
        ext = extension.lower()
        if not _SAFE_EXT_RE.match(ext):
            raise ValueError(f"Invalid file extension: {extension}")
        candidate = (self.base_dir / f"{safe_id}{ext}").resolve()
        if candidate.parent != self.base_dir:
            raise ValueError("Path traversal detected")
        return candidate

    def save_bytes(self, document_id: str, extension: str, content: bytes) -> Path:
        target = self._safe_target_path(document_id, extension)
        target.write_bytes(content)
        return target

    def delete_file(self, storage_path: str | Path) -> bool:
        try:
            resolved = Path(storage_path).resolve()
            if resolved.parent != self.base_dir:
                return False
            if resolved.exists() and resolved.is_file():
                resolved.unlink()
                return True
        except OSError:
            return False
        return False

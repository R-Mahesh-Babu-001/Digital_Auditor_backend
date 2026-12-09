"""File upload validation for guideline documents and general chat attachments."""
from dataclasses import dataclass
import io
import json
from pathlib import Path
import zipfile

GUIDELINE_ALLOWED_EXTENSIONS = {".pdf", ".txt", ".md", ".json", ".csv", ".docx"}

ATTACHMENT_ALLOWED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".doc",
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".json",
    ".xlsx",
    ".xls",
    ".pptx",
    ".ppt",
    ".html",
    ".htm",
    ".rtf",
    ".odt",
}

ALLOWED_EXTENSIONS = GUIDELINE_ALLOWED_EXTENSIONS

ALLOWED_MIME_TYPES: dict[str, set[str]] = {
    ".pdf": {"application/pdf", "application/x-pdf", "application/octet-stream"},
    ".txt": {"text/plain", "application/octet-stream"},
    ".md": {"text/markdown", "text/x-markdown", "text/plain", "application/octet-stream"},
    ".markdown": {"text/markdown", "text/x-markdown", "text/plain", "application/octet-stream"},
    ".json": {"application/json", "text/json", "text/plain", "application/octet-stream"},
    ".csv": {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel", "application/octet-stream"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/zip",
        "application/octet-stream",
    },
    ".doc": {"application/msword", "application/octet-stream"},
    ".xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/zip",
        "application/octet-stream",
    },
    ".xls": {"application/vnd.ms-excel", "application/octet-stream"},
    ".pptx": {
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/zip",
        "application/octet-stream",
    },
    ".ppt": {"application/vnd.ms-powerpoint", "application/octet-stream"},
    ".html": {"text/html", "application/xhtml+xml", "text/plain", "application/octet-stream"},
    ".htm": {"text/html", "application/xhtml+xml", "text/plain", "application/octet-stream"},
    ".rtf": {"application/rtf", "text/rtf", "text/plain", "application/octet-stream"},
    ".odt": {
        "application/vnd.oasis.opendocument.text",
        "application/zip",
        "application/octet-stream",
    },
}

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class DocumentValidationError(ValueError):
    """Raised when an uploaded file fails security, format, or integrity validation."""


@dataclass(frozen=True)
class ValidatedUpload:
    original_filename: str
    extension: str
    mime_type: str
    content: bytes


def validate_upload(
    *,
    filename: str,
    content_type: str | None,
    content: bytes,
    max_upload_bytes: int = 10 * 1024 * 1024,
    allowed_extensions: set[str] | None = None,
) -> ValidatedUpload:
    """Validate extension, MIME type, file signature, size, and basic integrity."""
    allowed = allowed_extensions or GUIDELINE_ALLOWED_EXTENSIONS
    safe_name = Path(filename or "").name.strip()
    if not safe_name:
        raise DocumentValidationError("Filename is required.")

    ext = Path(safe_name).suffix.lower()
    if ext not in allowed:
        raise DocumentValidationError(
            f"Unsupported file extension '{ext or '(none)'}'. Allowed: {', '.join(sorted(allowed))}."
        )

    if not content or len(content) == 0:
        raise DocumentValidationError(f"Uploaded file '{safe_name}' is empty.")

    if len(content) > max_upload_bytes:
        limit_mb = max_upload_bytes / (1024 * 1024)
        raise DocumentValidationError(f"Uploaded file '{safe_name}' exceeds the {limit_mb:.0f} MB limit.")

    mime = (content_type or "application/octet-stream").split(";")[0].strip().lower()
    allowed_mimes = ALLOWED_MIME_TYPES.get(ext, {"application/octet-stream"})
    if mime and mime not in allowed_mimes:
        raise DocumentValidationError(
            f"MIME type '{mime}' does not match expected type for '{ext}' files."
        )

    # Signature / format integrity checks
    if ext == ".pdf":
        if b"%PDF-" not in content[:1024]:
            raise DocumentValidationError(f"File '{safe_name}' is not a valid PDF signature.")
    elif ext in {".docx", ".xlsx", ".pptx", ".odt"}:
        if not content.startswith(b"PK\x03\x04"):
            raise DocumentValidationError(f"File '{safe_name}' is not a valid {ext.upper()} archive.")
        required_entry = {
            ".docx": "word/document.xml",
            ".xlsx": "xl/workbook.xml",
            ".pptx": "ppt/presentation.xml",
            ".odt": "content.xml",
        }[ext]
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                if required_entry not in zf.namelist():
                    raise DocumentValidationError(f"File '{safe_name}' is missing {required_entry}.")
        except zipfile.BadZipFile as exc:
            raise DocumentValidationError(f"File '{safe_name}' is a corrupted {ext.upper()} archive.") from exc
    elif ext in {".doc", ".xls", ".ppt"}:
        if not (content.startswith(_OLE2_MAGIC) or content.startswith(b"PK\x03\x04")):
            raise DocumentValidationError(f"File '{safe_name}' is not a valid {ext.upper()} binary document.")
    elif ext == ".rtf":
        if not content.lstrip().startswith(b"{\\rtf"):
            raise DocumentValidationError(f"File '{safe_name}' is not a valid RTF document.")
    else:
        if b"\x00" in content[:4096]:
            raise DocumentValidationError(f"File '{safe_name}' appears to be binary rather than {ext} text.")
        if ext == ".json":
            try:
                text = content.decode("utf-8-sig")
                json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DocumentValidationError(f"File '{safe_name}' contains invalid JSON: {exc}") from exc

    return ValidatedUpload(
        original_filename=safe_name,
        extension=ext,
        mime_type=mime or "application/octet-stream",
        content=content,
    )

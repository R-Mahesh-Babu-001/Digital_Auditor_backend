"""Shared ingestion helpers reusing the validated multi-format parsers and OCR pipeline."""
from app.modules.knowledge.ingestion.parsers import ParsedSegment, normalize_text, parse_document
from app.modules.knowledge.ingestion.validator import (
    ATTACHMENT_ALLOWED_EXTENSIONS,
    GUIDELINE_ALLOWED_EXTENSIONS,
    DocumentValidationError,
    ValidatedUpload,
    validate_upload,
)

__all__ = [
    "ATTACHMENT_ALLOWED_EXTENSIONS",
    "DocumentValidationError",
    "GUIDELINE_ALLOWED_EXTENSIONS",
    "ParsedSegment",
    "ValidatedUpload",
    "normalize_text",
    "parse_document",
    "validate_upload",
]

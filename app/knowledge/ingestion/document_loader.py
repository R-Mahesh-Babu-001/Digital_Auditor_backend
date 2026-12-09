"""Unified document loader combining upload validation, parsing, OCR, and chunking."""
from app.knowledge.ingestion.chunker import TextChunk, chunk_segments
from app.knowledge.ingestion.parser import (
    ATTACHMENT_ALLOWED_EXTENSIONS,
    ParsedSegment,
    ValidatedUpload,
    parse_document,
    validate_upload,
)


def load_and_chunk_document(
    *,
    document_id: str,
    filename: str,
    content: bytes,
    content_type: str | None = None,
    chunk_size_tokens: int = 800,
    chunk_overlap_tokens: int = 120,
) -> tuple[ValidatedUpload, list[ParsedSegment], list[TextChunk]]:
    """Validate, parse (with OCR fallback for scanned PDFs), and chunk a document."""
    validated = validate_upload(
        filename=filename,
        content_type=content_type,
        content=content,
        allowed_extensions=ATTACHMENT_ALLOWED_EXTENSIONS,
    )
    segments = parse_document(validated.extension, validated.content, validated.original_filename)
    chunks = chunk_segments(
        document_id=document_id,
        segments=segments,
        chunk_size_tokens=chunk_size_tokens,
        chunk_overlap_tokens=chunk_overlap_tokens,
    )
    return validated, segments, chunks

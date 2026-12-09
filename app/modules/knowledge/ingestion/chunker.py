"""Section-aware chunking with RecursiveCharacterTextSplitter fallback."""
from dataclasses import dataclass
from typing import Optional
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.modules.knowledge.ingestion.parsers import ParsedSegment

CHARS_PER_TOKEN_APPROX = 4


@dataclass
class TextChunk:
    chunk_id: str
    chunk_index: int
    text: str
    page_number: Optional[int]
    section_title: Optional[str]
    section_path: Optional[str] = None
    source_location: Optional[str] = None


def chunk_segments(
    *,
    document_id: str,
    segments: list[ParsedSegment],
    chunk_size_tokens: int = 800,
    chunk_overlap_tokens: int = 120,
) -> list[TextChunk]:
    """Split parsed segments into deterministic chunks while preserving page and section metadata."""
    chunk_size_chars = max(200, chunk_size_tokens * CHARS_PER_TOKEN_APPROX)
    chunk_overlap_chars = max(0, min(chunk_overlap_tokens * CHARS_PER_TOKEN_APPROX, chunk_size_chars // 2))

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size_chars,
        chunk_overlap=chunk_overlap_chars,
        separators=["\n\n", "\n", ". ", " ", ""],
    )

    chunks: list[TextChunk] = []
    idx = 0
    for seg in segments:
        pieces = splitter.split_text(seg.text)
        for piece in pieces:
            cleaned = piece.strip()
            if not cleaned:
                continue
            chunks.append(
                TextChunk(
                    chunk_id=f"{document_id}:{idx}",
                    chunk_index=idx,
                    text=cleaned,
                    page_number=seg.page_number,
                    section_title=seg.section_title,
                    section_path=seg.section_path,
                    source_location=seg.source_location,
                )
            )
            idx += 1

    return chunks

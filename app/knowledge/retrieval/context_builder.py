"""Context assembly and plain-text citation builder for shared RAG."""
from app.knowledge.schemas.knowledge_models import RetrievedChunkItem


def build_shared_context_block(
    chunks: list[RetrievedChunkItem],
    *,
    citation_prefix: str = "K",
) -> tuple[str, list[dict]]:
    """
    Assemble a prompt-safe, untrusted-data context block and structured citations
    from retrieved chunks.
    """
    if not chunks:
        return "", []

    blocks: list[str] = []
    citations: list[dict] = []
    for idx, ch in enumerate(chunks, start=1):
        cite_id = f"{citation_prefix}-{idx:02d}"
        loc = ch.source_location or (
            f"Page {ch.page_number}" if ch.page_number is not None else f"Chunk {ch.chunk_index + 1}"
        )
        blocks.append(f"[{cite_id}] ({ch.original_filename} | {loc})\n{ch.text}")
        citations.append(
            {
                "citation_id": cite_id,
                "document_id": ch.document_id,
                "original_filename": ch.original_filename,
                "section": ch.section_path or ch.section_title,
                "location": loc,
                "chunk_id": ch.chunk_id,
                "excerpt": ch.text[:360],
                "scope": ch.scope.value,
            }
        )

    context_text = "<shared_knowledge_evidence>\n" + "\n\n---\n\n".join(blocks) + "\n</shared_knowledge_evidence>"
    return context_text, citations

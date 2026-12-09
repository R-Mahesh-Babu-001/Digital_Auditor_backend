"""Citation ledger builders ([G-01] guideline & [E-01] website evidence) and plain-text hyperlink guard."""
import re
from typing import Any

from app.modules.knowledge.schemas import CitationReference, EvidenceCitationReference

_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", re.IGNORECASE)
_HTML_ANCHOR_RE = re.compile(r"<a\b[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_GUIDELINE_CITE_RE = re.compile(r"\[G-?(\d+)\]")
_EVIDENCE_CITE_RE = re.compile(r"\[E-?(\d+)\]")


def _format_chunk_location(chunk: dict[str, Any]) -> str:
    if chunk.get("source_location"):
        return str(chunk["source_location"])
    parts: list[str] = []
    if chunk.get("page_number") is not None:
        parts.append(f"Page {chunk['page_number']}")
    if chunk.get("section_path"):
        parts.append(str(chunk["section_path"]))
    elif chunk.get("section_title"):
        parts.append(str(chunk["section_title"]))
    parts.append(f"Chunk {int(chunk.get('chunk_index', 0)) + 1}")
    return ", ".join(parts)


def build_citation_ledger(chunks: list[dict[str, Any]]) -> list[CitationReference]:
    """Assign deterministic [G-01], [G-02], ... citation IDs to retrieved chunks."""
    ledger: list[CitationReference] = []
    seen_chunk_ids: set[str] = set()
    for chunk in chunks:
        cid = str(chunk.get("chunk_id") or "")
        if cid and cid in seen_chunk_ids:
            continue
        if cid:
            seen_chunk_ids.add(cid)
        idx = len(ledger) + 1
        meta = chunk.get("metadata") if (isinstance(chunk.get("metadata"), dict) and chunk.get("metadata")) else chunk
        ledger.append(
            CitationReference(
                citation_id=f"G-{idx:02d}",
                document_id=str(meta.get("document_id") or chunk.get("document_id") or ""),
                original_filename=str(meta.get("original_filename") or chunk.get("original_filename") or "Guideline"),
                section=meta.get("section_path") or meta.get("section_title"),
                location=_format_chunk_location(meta),
                chunk_id=cid or f"chunk-{idx}",
                excerpt=str(chunk.get("text") or "")[:360],
            )
        )
    return ledger


def build_evidence_citation_ledger(
    *,
    session: Any,
    findings: list[Any],
) -> list[EvidenceCitationReference]:
    """Assign deterministic [E-01], [E-02], ... citation IDs to deterministic audit findings and crawled pages."""
    ledger: list[EvidenceCitationReference] = []
    raw_pages = getattr(session, "pages", {})
    page_items = list(raw_pages.values()) if isinstance(raw_pages, dict) else list(raw_pages or [])
    pages_by_url = {
        getattr(p, "final_url", None) or getattr(p, "requested_url", ""): p
        for p in page_items
    }

    for f in findings:
        idx = len(ledger) + 1
        affected = getattr(f, "affected_urls", []) or [getattr(session, "original_url", "")]
        first_url = str(affected[0]) if affected else str(getattr(session, "original_url", ""))
        page_obj = pages_by_url.get(first_url)
        page_title = getattr(page_obj, "page_title", None) if page_obj else None
        ledger.append(
            EvidenceCitationReference(
                citation_id=f"E-{idx:02d}",
                url=first_url,
                page_title=page_title,
                finding_id=getattr(f, "finding_id", None),
                category=getattr(f, "category", None),
                evidence_ref=str(getattr(f, "evidence_ref", "") or ""),
                observed_value=f"{getattr(f, 'title', '')}: {getattr(f, 'observed_value', '')}".strip(": "),
                capture_context=f"Deterministic {getattr(f, 'evidence_type', 'Confirmed')} finding ({getattr(f, 'severity', 'Info')})",
            )
        )

    for p in page_items:
        if getattr(p, "status", "") != "succeeded":
            continue
        idx = len(ledger) + 1
        page_url = str(getattr(p, "final_url", None) or getattr(p, "requested_url", ""))
        title = getattr(p, "page_title", None) or ""
        headings = getattr(p, "headings", []) or []
        h1s = [getattr(h, "text", "") for h in headings if getattr(h, "level", "") == "h1"]
        vis = getattr(p, "visible_content", None)
        snippet = str(getattr(vis, "main_text", "") or "")[:220]
        ledger.append(
            EvidenceCitationReference(
                citation_id=f"E-{idx:02d}",
                url=page_url,
                page_title=title or None,
                finding_id=None,
                category="Crawled Page Content",
                evidence_ref=f"HTTP {getattr(p, 'http_status', 'N/A')}, H1: {', '.join(h1s[:2]) or 'None'}",
                observed_value=snippet or f"Title: {title}",
                capture_context="Playwright headed Chromium DOM extraction",
            )
        )

    return ledger


def strip_hyperlinks(text: str) -> str:
    """Remove Markdown hyperlinks and HTML anchor tags while preserving readable label text."""
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", text)
    cleaned = _HTML_ANCHOR_RE.sub(r"\1", cleaned)
    return cleaned


def has_hyperlinks(text: str) -> bool:
    return bool(_MARKDOWN_LINK_RE.search(text) or _HTML_ANCHOR_RE.search(text))


def _normalize_g_id(num_str: str) -> str:
    return f"G-{int(num_str):02d}"


def _normalize_e_id(num_str: str) -> str:
    return f"E-{int(num_str):02d}"


def find_invalid_citation_ids(
    text: str,
    ledger: list[CitationReference],
    evidence_ledger: list[EvidenceCitationReference] | None = None,
) -> list[str]:
    valid_g = {c.citation_id for c in ledger}
    # Support matching both [G-01] and [G1] against G-01
    valid_g_nums = {int(c.citation_id.split("-")[-1]) for c in ledger if "-" in c.citation_id}
    invalid: set[str] = set()
    for m in _GUIDELINE_CITE_RE.finditer(text):
        num = int(m.group(1))
        if _normalize_g_id(m.group(1)) not in valid_g and num not in valid_g_nums:
            invalid.add(m.group(0))

    if evidence_ledger is not None:
        valid_e_nums = {int(e.citation_id.split("-")[-1]) for e in evidence_ledger if "-" in e.citation_id}
        for m in _EVIDENCE_CITE_RE.finditer(text):
            num = int(m.group(1))
            if num not in valid_e_nums:
                invalid.add(m.group(0))

    return sorted(invalid)


def remove_invalid_citation_ids(
    text: str,
    ledger: list[CitationReference],
    evidence_ledger: list[EvidenceCitationReference] | None = None,
) -> str:
    valid_g_nums = {int(c.citation_id.split("-")[-1]) for c in ledger if "-" in c.citation_id}

    def _repl_g(match: re.Match[str]) -> str:
        num = int(match.group(1))
        return f"[G-{num:02d}]" if num in valid_g_nums else ""

    cleaned = _GUIDELINE_CITE_RE.sub(_repl_g, text)

    if evidence_ledger is not None:
        valid_e_nums = {int(e.citation_id.split("-")[-1]) for e in evidence_ledger if "-" in e.citation_id}

        def _repl_e(match: re.Match[str]) -> str:
            num = int(match.group(1))
            return f"[E-{num:02d}]" if num in valid_e_nums else ""

        cleaned = _EVIDENCE_CITE_RE.sub(_repl_e, cleaned)

    return cleaned

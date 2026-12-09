"""Structure and format-profile extractor for uploaded guidelines."""
import re
from typing import Optional

from app.modules.knowledge.ingestion.parsers import ParsedSegment
from app.modules.knowledge.profiles.schema import (
    GuidelineFormatProfile,
    ProfileStatus,
    SectionNode,
    TableDefinition,
)

_NUMBERED_HEADING_RE = re.compile(r"^(\d+(?:\.\d+)*\.?)\s+(.+)$")
_FIELD_LABEL_RE = re.compile(r"^[-*]?\s*\*{0,2}([A-Z][A-Za-z0-9 /_-]{2,40})\*{0,2}:\s*(.*)$")


def _detect_numbering_style(titles: list[str]) -> str:
    if not titles:
        return "none"
    numbered = sum(1 for t in titles if _NUMBERED_HEADING_RE.match(t.strip()))
    if numbered >= max(1, len(titles) // 2):
        has_sub = any("." in (_NUMBERED_HEADING_RE.match(t.strip()).group(1).rstrip(".")) for t in titles if _NUMBERED_HEADING_RE.match(t.strip()))
        return "hierarchical_decimal" if has_sub else "decimal_numbered"
    return "unnumbered_headings"


def _extract_markdown_tables(text: str, section_title: Optional[str], source_loc: Optional[str]) -> list[TableDefinition]:
    lines = text.splitlines()
    tables: list[TableDefinition] = []
    i = 0
    while i < len(lines) - 1:
        line = lines[i].strip()
        next_line = lines[i + 1].strip()
        if "|" in line and re.match(r"^\|?[\s:-]+\|[\s|:-]*$", next_line):
            cols = [c.strip() for c in line.strip("|").split("|") if c.strip()]
            if cols:
                tables.append(
                    TableDefinition(
                        table_name=section_title or f"Table {len(tables) + 1}",
                        columns=cols,
                        section_title=section_title,
                        source_location=source_loc,
                    )
                )
            i += 2
            while i < len(lines) and "|" in lines[i]:
                i += 1
            continue
        i += 1
    return tables


def extract_format_profile(
    *,
    segments: list[ParsedSegment],
    original_filename: str,
    document_id: str,
    workspace_id: Optional[str],
    content_hash: str,
) -> GuidelineFormatProfile:
    """Deterministically extract the actual structure, sections, tables, and conventions of a guideline."""
    section_hierarchy: list[SectionNode] = []
    section_order: list[str] = []
    required_sections: list[str] = []
    optional_sections: list[str] = []
    table_definitions: list[TableDefinition] = []
    required_fields: list[str] = []
    source_locations: list[str] = []
    inferred_conventions: list[str] = []
    template_snippets: list[str] = []

    seen_sections: set[str] = set()
    seen_fields: set[str] = set()
    has_explicit_template = False

    for seg in segments:
        if seg.source_location:
            source_locations.append(seg.source_location)

        sec_title = (seg.section_title or "").strip()
        if sec_title and sec_title not in seen_sections:
            seen_sections.add(sec_title)
            section_order.append(sec_title)

            m = _NUMBERED_HEADING_RE.match(sec_title)
            numbering = m.group(1) if m else None
            level = getattr(seg, "heading_level", None) or (
                numbering.rstrip(".").count(".") + 1 if numbering else 1
            )
            is_optional = "optional" in sec_title.lower()
            if is_optional:
                optional_sections.append(sec_title)
            else:
                required_sections.append(sec_title)

            section_hierarchy.append(
                SectionNode(
                    title=sec_title,
                    level=level,
                    numbering=numbering,
                    parent_title=getattr(seg, "parent_section", None),
                    required=not is_optional,
                    summary=seg.text[:160].replace("\n", " "),
                    source_location=seg.source_location,
                )
            )

        # Extract Markdown tables or table headers from segment
        table_definitions.extend(_extract_markdown_tables(seg.text, sec_title or None, seg.source_location))
        if getattr(seg, "table_columns", None):
            table_definitions.append(
                TableDefinition(
                    table_name=sec_title or f"Table {len(table_definitions) + 1}",
                    columns=list(seg.table_columns),
                    section_title=sec_title or None,
                    source_location=seg.source_location,
                )
            )

        # Detect explicit field labels (e.g. "Risk Classification:", "Finding ID:")
        for line in seg.text.splitlines():
            fm = _FIELD_LABEL_RE.match(line.strip())
            if fm:
                field_name = fm.group(1).strip()
                if field_name not in seen_fields and not field_name.lower().startswith("http"):
                    seen_fields.add(field_name)
                    required_fields.append(field_name)

        lower_sec = sec_title.lower()
        lower_txt = seg.text.lower()
        if any(k in lower_sec or k in lower_txt[:120] for k in ("template", "example", "sample format", "output format")):
            has_explicit_template = True
            template_snippets.append(seg.text[:800])

    # Derive document title
    doc_title = section_order[0] if section_order else original_filename
    numbering_style = _detect_numbering_style(section_order)

    # Determine whether format was explicitly templated or inferred from document organization
    if has_explicit_template or table_definitions:
        profile_status = ProfileStatus.EXTRACTED
    else:
        profile_status = ProfileStatus.INFERRED
        inferred_conventions.append(
            "No explicit output template block found; section order and headings derived from document organization."
        )

    if not section_order:
        inferred_conventions.append("Document had no explicit headings; single-section fallback applied.")

    # Detect tone / style keywords without inventing rules
    joined_lower = "\n".join(s.text.lower() for s in segments[:5])
    if "table" in joined_lower and table_definitions:
        writing_style = "structured_tabular"
    elif "must" in joined_lower or "shall" in joined_lower:
        writing_style = "normative_formal"
    else:
        writing_style = "explanatory_formal"

    # Extract key domain terminology from headings & emphasized terms
    terminology: list[str] = []
    for t in section_order[:12]:
        clean_t = _NUMBERED_HEADING_RE.sub(r"\2", t).strip()
        if clean_t and clean_t not in terminology:
            terminology.append(clean_t)

    purpose = segments[0].text[:240].replace("\n", " ") if segments else ""

    return GuidelineFormatProfile(
        document_id=document_id,
        workspace_id=workspace_id,
        content_hash=content_hash,
        document_title=doc_title,
        document_type="template_guideline" if has_explicit_template else "policy_or_sop",
        purpose=purpose,
        language="en",
        section_hierarchy=section_hierarchy,
        section_order=section_order,
        required_sections=required_sections,
        optional_sections=optional_sections,
        table_definitions=table_definitions,
        numbering_style=numbering_style,
        writing_style=writing_style,
        terminology=terminology,
        required_fields=required_fields[:25],
        output_template="\n\n---\n\n".join(template_snippets) if template_snippets else None,
        citation_requirements="Use plain-text [G#] citations immediately after statements, mapped to exact source locations.",
        source_locations=source_locations[:50],
        inferred_conventions=inferred_conventions,
        profile_status=profile_status,
        profile_version="1.0",
    )

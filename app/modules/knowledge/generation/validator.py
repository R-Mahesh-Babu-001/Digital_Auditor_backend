"""Response validation for guideline compliance, citations, and hyperlink prevention."""
from dataclasses import dataclass, field
import re
from typing import Optional

from app.modules.knowledge.generation.citations import (
    find_invalid_citation_ids,
    has_hyperlinks,
    remove_invalid_citation_ids,
    strip_hyperlinks,
)
from app.modules.knowledge.profiles.schema import GuidelineFormatProfile
from app.modules.knowledge.schemas import CitationReference, EvidenceCitationReference

_NUM_PREFIX_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+")


@dataclass
class ValidationResult:
    is_valid: bool
    issues: list[str] = field(default_factory=list)
    sanitized_text: str = ""


def validate_guideline_response(
    *,
    text: str,
    profile: Optional[GuidelineFormatProfile],
    ledger: list[CitationReference],
    intent: str,
    evidence_ledger: Optional[list[EvidenceCitationReference]] = None,
) -> ValidationResult:
    """Validate citations, hyperlinks, and (for generation) required guideline sections."""
    issues: list[str] = []
    sanitized = text

    if has_hyperlinks(sanitized):
        issues.append("Hyperlinks detected and stripped from guideline response.")
        sanitized = strip_hyperlinks(sanitized)

    invalid_cites = find_invalid_citation_ids(sanitized, ledger, evidence_ledger=evidence_ledger)
    if invalid_cites:
        issues.append(f"Invalid citation IDs removed: {', '.join(invalid_cites)}")
        sanitized = remove_invalid_citation_ids(sanitized, ledger, evidence_ledger=evidence_ledger)

    if intent == "content_generation" and profile is not None:
        lower_text = sanitized.lower()
        missing_sections: list[str] = []
        for sec in profile.required_sections:
            stripped_sec = _NUM_PREFIX_RE.sub("", sec).strip().lower()
            if sec.lower() not in lower_text and (not stripped_sec or stripped_sec not in lower_text):
                missing_sections.append(sec)
        if missing_sections:
            issues.append(f"Missing required guideline sections: {', '.join(missing_sections)}")

        for tbl in profile.table_definitions:
            missing_cols = [c for c in tbl.columns if c.lower() not in lower_text]
            if missing_cols:
                issues.append(
                    f"Missing table columns for '{tbl.table_name or 'table'}': {', '.join(missing_cols)}"
                )

    return ValidationResult(
        is_valid=len(issues) == 0,
        issues=issues,
        sanitized_text=sanitized,
    )

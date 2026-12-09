"""Structured Guideline Format Profile schema."""
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field


class ProfileStatus(str, Enum):
    PENDING = "PENDING"
    EXTRACTED = "EXTRACTED"
    INFERRED = "INFERRED"
    FAILED = "FAILED"


class SectionNode(BaseModel):
    title: str
    level: int = 1
    numbering: Optional[str] = None
    parent_title: Optional[str] = None
    required: bool = True
    summary: Optional[str] = None
    source_location: Optional[str] = None


class TableDefinition(BaseModel):
    table_name: Optional[str] = None
    columns: list[str] = Field(default_factory=list)
    section_title: Optional[str] = None
    source_location: Optional[str] = None


class GuidelineFormatProfile(BaseModel):
    document_id: str
    workspace_id: Optional[str] = None
    content_hash: str
    document_title: str
    document_type: str = "guideline"
    purpose: str = ""
    language: str = "en"
    section_hierarchy: list[SectionNode] = Field(default_factory=list)
    section_order: list[str] = Field(default_factory=list)
    required_sections: list[str] = Field(default_factory=list)
    optional_sections: list[str] = Field(default_factory=list)
    table_definitions: list[TableDefinition] = Field(default_factory=list)
    numbering_style: str = "none"
    writing_style: str = "formal"
    terminology: list[str] = Field(default_factory=list)
    required_fields: list[str] = Field(default_factory=list)
    output_template: Optional[str] = None
    citation_requirements: str = "Use [G#] textual citations mapped to source locations."
    source_locations: list[str] = Field(default_factory=list)
    inferred_conventions: list[str] = Field(default_factory=list)
    profile_status: ProfileStatus = ProfileStatus.EXTRACTED
    profile_version: str = "1.0"

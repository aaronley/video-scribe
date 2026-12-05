"""Export configuration and output artifact schemas."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from video_scribe.schemas.document_ir import DiagramMode


class ExportFormat(StrEnum):
    MARKDOWN = "md"
    DOCX = "docx"
    PDF = "pdf"
    OBSIDIAN = "obsidian"
    NOTION = "notion"
    JSON_IR = "json"


class ExportOptions(BaseModel):
    formats: list[ExportFormat] = Field(default_factory=lambda: [ExportFormat.MARKDOWN])
    diagram_mode: DiagramMode = DiagramMode.HYBRID
    include_timestamps: bool = False
    include_provenance_json: bool = True
    docx_reference_path: str | None = None
    prefer_pandoc: bool = True
    prefer_clean_z1_figures: bool = True


class ExportArtifact(BaseModel):
    format: ExportFormat
    path: str
    size_bytes: int = Field(ge=0)
    engine: str
    assets_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)


class ExportResult(BaseModel):
    output_dir: str
    artifacts: list[ExportArtifact] = Field(default_factory=list)
    provenance_path: str | None = None
    assets_dir: str | None = None

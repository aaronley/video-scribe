"""Structured Document Block IR schemas for recognition, stitching, and export."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_scribe.schemas.video import MotionMode


class BlockType(StrEnum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST = "list"
    TABLE = "table"
    CODE = "code"
    EQUATION = "equation"
    FIGURE = "figure"
    CALLOUT = "callout"
    FOOTNOTE = "footnote"


class FigureType(StrEnum):
    FLOWCHART = "flowchart"
    ARCHITECTURE = "architecture"
    SEQUENCE = "sequence"
    CHART = "chart"
    SCREENSHOT = "screenshot"
    DIAGRAM = "diagram"
    OTHER = "other"


class DiagramMode(StrEnum):
    HYBRID = "hybrid"
    CROP = "crop"
    MERMAID = "mermaid"


class NormBBox(BaseModel):
    """Normalized bounding box [0.0, 1.0] relative to the referenced source keyframe."""

    x1: float = Field(ge=0.0, le=1.0)
    y1: float = Field(ge=0.0, le=1.0)
    x2: float = Field(ge=0.0, le=1.0)
    y2: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_order(self) -> NormBBox:
        if self.x2 <= self.x1 or self.y2 <= self.y1:
            raise ValueError("NormBBox requires x2 > x1 and y2 > y1")
        return self

    @classmethod
    def from_raw(
        cls,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        min_span: float = 1e-3,
    ) -> NormBBox | None:
        """Clamp raw VLM coordinates into [0.0, 1.0]; return None if degenerate."""
        cx1 = max(0.0, min(1.0, float(x1)))
        cy1 = max(0.0, min(1.0, float(y1)))
        cx2 = max(0.0, min(1.0, float(x2)))
        cy2 = max(0.0, min(1.0, float(y2)))
        if cx2 - cx1 < min_span or cy2 - cy1 < min_span:
            return None
        return cls(x1=cx1, y1=cy1, x2=cx2, y2=cy2)


class ProvenanceRef(BaseModel):
    frame_ids: list[str] = Field(default_factory=list)
    timestamp_start: float = Field(default=0.0, ge=0.0)
    timestamp_end: float = Field(default=0.0, ge=0.0)
    batch_id: str | None = None

    @model_validator(mode="after")
    def _validate_timestamps(self) -> ProvenanceRef:
        if self.timestamp_end < self.timestamp_start:
            self.timestamp_end = self.timestamp_start
        return self


class DocumentBlock(BaseModel):
    block_id: str = ""
    block_type: BlockType
    text: str = ""
    heading_level: int | None = Field(default=None, ge=1, le=6)
    heading_numbering: str | None = None
    code_language: str | None = None
    table_headers: list[str] = Field(default_factory=list)
    table_rows: list[list[str]] = Field(default_factory=list)
    equation_display: bool = True
    figure_type: FigureType | None = None
    figure_bbox: NormBBox | None = None
    figure_frame_id: str | None = None
    figure_asset_path: str | None = None
    mermaid_code: str | None = None
    truncated_top: bool = False
    truncated_bottom: bool = False
    continued_from_prev: bool = False
    provenance: ProvenanceRef | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    redaction_uncertain: bool = False

    @model_validator(mode="after")
    def _normalize_block_fields(self) -> DocumentBlock:
        if self.block_type == BlockType.HEADING and self.heading_level is None:
            self.heading_level = 2
        if self.block_type == BlockType.FIGURE and self.figure_type is None:
            self.figure_type = FigureType.OTHER
        return self


class BatchAnchorContext(BaseModel):
    """Read-only tail summary passed from batch i-1 into batch i for continuity."""

    prev_batch_id: str
    active_heading_path: list[str] = Field(default_factory=list)
    tail_blocks_preview: list[str] = Field(default_factory=list)
    open_table_headers: list[str] = Field(default_factory=list)
    open_code_language: str | None = None


class BatchRecognitionResult(BaseModel):
    batch_id: str
    batch_index: int = Field(ge=0)
    frame_ids: list[str] = Field(default_factory=list)
    timestamp_start: float = Field(default=0.0, ge=0.0)
    timestamp_end: float = Field(default=0.0, ge=0.0)
    blocks: list[DocumentBlock] = Field(default_factory=list)
    model_name: str = ""
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    raw_response_excerpt: str = ""
    warnings: list[str] = Field(default_factory=list)
    cache_fingerprint: str | None = None

    @model_validator(mode="after")
    def _validate_timestamps(self) -> BatchRecognitionResult:
        if self.timestamp_end < self.timestamp_start:
            self.timestamp_end = self.timestamp_start
        return self


class PrivacyViewMetadata(BaseModel):
    """Privacy view classification attached to MergedDocument (zero circular imports)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    view_kind: Literal["sanitized", "local_full"]
    policy_fingerprint: str = Field(min_length=1)
    restored: bool = False
    shareable_external: bool = False
    mapping_scope: str | None = None
    origin_kind: Literal[
        "local_pipeline",
        "cloud_sanitized",
        "untrusted_external_import",
    ] = "local_pipeline"
    unverified_block_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_view_safety(self) -> PrivacyViewMetadata:
        if (self.view_kind == "local_full" or self.restored) and self.shareable_external:
            raise ValueError(
                "local_full or restored views must never be marked shareable_external=True"
            )
        return self


class MergedDocument(BaseModel):
    job_id: str
    title: str = ""
    source_video: str
    detected_mode: MotionMode = MotionMode.AUTO
    blocks: list[DocumentBlock] = Field(default_factory=list)
    total_keyframes: int = Field(default=0, ge=0)
    total_batches: int = Field(default=0, ge=0)
    deduplicated_blocks: int = Field(default=0, ge=0)
    healed_boundaries: int = Field(default=0, ge=0)
    llm_arbitrated_boundaries: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)
    privacy_view: PrivacyViewMetadata | None = None

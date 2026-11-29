"""Pipeline job manifest, stitch decisions, inspection, and benchmark metrics schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from video_scribe.schemas.video import MotionMode, ROIBox, VideoMeta


class StageName(StrEnum):
    INIT = "init"
    PROBE = "probe"
    SCAN = "scan"
    EXTRACT_FRAMES = "extract_frames"
    RECOGNIZE = "recognize"
    STITCH = "stitch"
    EXPORT = "export"
    DONE = "done"


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_PICK = "awaiting_pick"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class StitchDecisionKind(StrEnum):
    EXACT_DEDUP = "exact_dedup"
    FUZZY_DEDUP = "fuzzy_dedup"
    HEALED_SPLIT = "healed_split"
    LLM_ARBITRATED = "llm_arbitrated"
    NO_OVERLAP = "no_overlap"


class StitchDecision(BaseModel):
    left_batch_id: str
    right_batch_id: str
    kind: StitchDecisionKind
    similarity_score: float = Field(default=0.0, ge=0.0, le=1.0)
    dropped_right_blocks: int = Field(default=0, ge=0)
    merged_boundary_block: bool = False
    detail: str = ""


class JobManifest(BaseModel):
    job_id: str
    video_meta: VideoMeta
    requested_mode: MotionMode = MotionMode.AUTO
    detected_mode: MotionMode = MotionMode.AUTO
    roi: ROIBox | None = None
    current_stage: StageName = StageName.INIT
    status: JobStatus = JobStatus.PENDING
    last_completed_segment: int = Field(default=-1, ge=-1)
    total_keyframes: int = Field(default=0, ge=0)
    total_batches: int = Field(default=0, ge=0)
    completed_batches: int = Field(default=0, ge=0)
    prompt_tokens_total: int = Field(default=0, ge=0)
    completion_tokens_total: int = Field(default=0, ge=0)
    cost_usd_total: float = Field(default=0.0, ge=0.0)
    created_at: str
    updated_at: str
    error_message: str | None = None


class InspectReport(BaseModel):
    video_meta: VideoMeta
    roi: ROIBox
    detected_mode: MotionMode
    estimated_keyframes: int = Field(ge=0)
    estimated_batches: int = Field(ge=0)
    estimated_prompt_tokens: int = Field(ge=0)
    roi_preview_path: str | None = None
    sample_frame_stats: dict[str, Any] = Field(default_factory=dict)


class BenchmarkMetrics(BaseModel):
    scenario_name: str
    keyframe_count: int = Field(ge=0)
    expected_section_coverage: float = Field(ge=0.0, le=1.0)
    text_recall: float = Field(ge=0.0, le=1.0)
    duplication_rate: float = Field(ge=0.0, le=1.0)
    heading_accuracy: float = Field(ge=0.0, le=1.0)
    table_fidelity: float = Field(ge=0.0, le=1.0)
    code_fidelity: float = Field(ge=0.0, le=1.0)
    latex_fidelity: float = Field(ge=0.0, le=1.0)
    peak_rss_mb: float = Field(ge=0.0)
    elapsed_sec: float = Field(ge=0.0)
    passed: bool

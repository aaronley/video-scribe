"""Video metadata, ROI geometry, motion observation, and keyframe schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class MotionMode(StrEnum):
    AUTO = "auto"
    PAGE_FLIP = "page"
    SCROLL = "scroll"


class FrameTriggerKind(StrEnum):
    INITIAL = "initial"
    PAGE_FLIP = "page_flip"
    SCROLL_STRIDE = "scroll_stride"
    SCENE_JUMP = "scene_jump"
    FINAL = "final"


class ROIBox(BaseModel):
    """Document content region of interest in pixel coordinates."""

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    sticky_top_px: int = Field(default=0, ge=0)
    sticky_bottom_px: int = Field(default=0, ge=0)
    scrollbar_right_px: int = Field(default=0, ge=0)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_margins(self) -> ROIBox:
        if self.sticky_top_px + self.sticky_bottom_px >= self.height:
            raise ValueError("sticky_top_px + sticky_bottom_px must be strictly less than height")
        if self.scrollbar_right_px >= self.width:
            raise ValueError("scrollbar_right_px must be strictly less than width")
        return self

    @property
    def content_x(self) -> int:
        return self.x

    @property
    def content_y(self) -> int:
        return self.y + self.sticky_top_px

    @property
    def content_width(self) -> int:
        return self.width - self.scrollbar_right_px

    @property
    def content_height(self) -> int:
        return self.height - self.sticky_top_px - self.sticky_bottom_px

    def scale(self, scale_x: float, scale_y: float, max_w: int, max_h: int) -> ROIBox:
        """Scale ROI box between low-res scan coordinates and full-res frame coordinates."""
        if scale_x <= 0.0 or scale_y <= 0.0:
            raise ValueError("scale_x and scale_y must be strictly positive")
        if max_w <= 0 or max_h <= 0:
            raise ValueError("max_w and max_h must be strictly positive")
        nx = max(0, min(max_w - 1, int(round(self.x * scale_x))))
        ny = max(0, min(max_h - 1, int(round(self.y * scale_y))))
        nw = max(1, min(max_w - nx, int(round(self.width * scale_x))))
        nh = max(1, min(max_h - ny, int(round(self.height * scale_y))))
        top = min(nh - 1, max(0, int(round(self.sticky_top_px * scale_y))))
        bottom = min(nh - 1 - top, max(0, int(round(self.sticky_bottom_px * scale_y))))
        sb = min(nw - 1, max(0, int(round(self.scrollbar_right_px * scale_x))))
        return ROIBox(
            x=nx,
            y=ny,
            width=nw,
            height=nh,
            sticky_top_px=top,
            sticky_bottom_px=bottom,
            scrollbar_right_px=sb,
            confidence=self.confidence,
        )


class DetectorCheckpoint(BaseModel):
    """JSON-serializable scan state persisted across 15-min segments and job resumes."""

    last_emitted_timestamp_sec: float = Field(default=-1.0, ge=-1.0)
    virtual_y: float = 0.0
    max_covered_y: float = 0.0
    acc_dy: float = 0.0
    anchor_dhash: int | None = None
    scroll_events: int = Field(default=0, ge=0)
    page_flip_events: int = Field(default=0, ge=0)
    detected_mode: MotionMode = MotionMode.AUTO
    segment_index: int = Field(default=0, ge=0)


class VideoMeta(BaseModel):
    path: str
    duration_sec: float = Field(ge=0.0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: float = Field(gt=0.0)
    avg_fps: float = Field(gt=0.0)
    is_vfr: bool = False
    codec: str = ""
    file_size_bytes: int = Field(default=0, ge=0)
    sha256_head: str = ""


class MotionObservation(BaseModel):
    frame_index: int = Field(ge=0)
    timestamp_sec: float = Field(ge=0.0)
    dhash_distance: int = Field(ge=0, le=64)
    changed_area_ratio: float = Field(ge=0.0, le=1.0)
    ssim_score: float | None = Field(default=None, ge=-1.0, le=1.0)
    shift_dx: float = 0.0
    shift_dy: float = 0.0
    phase_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    sharpness: float = Field(default=0.0, ge=0.0)
    virtual_y: float = 0.0
    classified_motion: Literal["static", "scroll", "page_flip", "scene_jump", "blur_skip"]


class KeyframeRecord(BaseModel):
    frame_id: str
    seq_index: int = Field(ge=0)
    timestamp_sec: float = Field(ge=0.0)
    trigger_kind: FrameTriggerKind
    image_path: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    sharpness: float = Field(default=0.0, ge=0.0)
    scroll_dy_from_prev: float = 0.0
    virtual_y: float = 0.0
    overlap_ratio_est: float = Field(default=0.0, ge=0.0, le=1.0)
    dhash_hex: str = ""
    segment_index: int = Field(default=0, ge=0)

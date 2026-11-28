"""Typed application configuration loaded from YAML + environment variables."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from video_scribe.schemas.export import ExportOptions


def _normalize_photo_enhance(value: Any) -> Any:
    """Accept YAML 1.1 booleans (``off``/``on``) and case-insensitive strings."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"auto", "on", "off"}:
            return lowered
    return value


class IngestConfig(BaseModel):
    scan_fps: float = Field(default=2.0, gt=0.0, le=30.0)
    scan_width: int = Field(default=480, ge=160, le=1920)
    segment_duration_sec: float = Field(default=900.0, ge=10.0)
    segment_overlap_sec: float = Field(default=5.0, ge=0.0)
    auto_roi: bool = True
    roi_sample_frames: int = Field(default=60, ge=5, le=300)
    pixel_diff_threshold: int = Field(default=18, ge=1, le=255)
    static_dhash_threshold: int = Field(default=2, ge=0, le=64)
    static_area_ratio_threshold: float = Field(default=0.004, ge=0.0, le=1.0)
    cursor_blob_max_area_ratio: float = Field(default=0.0015, ge=0.0, le=0.2)
    scroll_phase_confidence_min: float = Field(default=0.35, ge=0.0, le=1.0)
    scroll_max_dx_px: float = Field(default=6.0, ge=0.0)
    scroll_min_dy_px: float = Field(default=3.0, ge=0.5)
    scroll_stride_ratio: float = Field(default=0.70, gt=0.1, le=0.95)
    scroll_sharpness_window_sec: float = Field(default=0.5, ge=0.0, le=5.0)
    page_flip_ssim_diff_min: float = Field(default=0.08, ge=0.01, le=1.0)
    page_flip_settle_sec: float = Field(default=0.5, ge=0.0, le=5.0)
    keyframe_format: Literal["png", "jpg", "webp"] = "png"
    crop_keyframes_to_roi: bool = False
    photo_enhance: Literal["auto", "on", "off"] = "auto"

    @field_validator("photo_enhance", mode="before")
    @classmethod
    def _photo_enhance_values(cls, value: Any) -> Any:
        return _normalize_photo_enhance(value)

    @model_validator(mode="after")
    def _validate_segments(self) -> IngestConfig:
        if self.segment_overlap_sec >= self.segment_duration_sec:
            raise ValueError("segment_overlap_sec must be strictly less than segment_duration_sec")
        return self


class RecognitionConfig(BaseModel):
    provider: str = "openai_compatible"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    stitch_model: str = ""
    batch_size_scroll: int = Field(default=4, ge=1, le=16)
    batch_size_page: int = Field(default=6, ge=1, le=20)
    max_image_long_edge: int = Field(default=2048, ge=512, le=4096)
    concurrency: int = Field(default=4, ge=1, le=32)
    use_sequential_anchor: bool = False
    request_timeout_sec: float = Field(default=120.0, gt=1.0)
    max_retries: int = Field(default=4, ge=0, le=10)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=8192, ge=256, le=65536)
    max_cost_usd: float = Field(default=0.0, ge=0.0)


class StitchingConfig(BaseModel):
    window_size_blocks: int = Field(default=10, ge=2, le=50)
    dedup_high_threshold: float = Field(default=0.85, ge=0.5, le=1.0)
    dedup_low_threshold: float = Field(default=0.55, ge=0.1, le=0.95)
    enable_llm_arbiter: bool = True
    normalize_headings: bool = True

    @model_validator(mode="after")
    def _validate_thresholds(self) -> StitchingConfig:
        if self.dedup_low_threshold >= self.dedup_high_threshold:
            raise ValueError("dedup_low_threshold must be strictly less than dedup_high_threshold")
        return self


class ExportConfig(ExportOptions):
    """Export configuration inheriting the ExportOptions contract directly."""

    render_mermaid_for_docx: bool = True
    export_mermaid_svg: bool = False
    photo_enhance: Literal["auto", "on", "off"] = "auto"

    @field_validator("photo_enhance", mode="before")
    @classmethod
    def _photo_enhance_values(cls, value: Any) -> Any:
        return _normalize_photo_enhance(value)


class EnvOverrides(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VIDEO_SCRIBE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    vlm_base_url: str | None = None
    vlm_api_key: str | None = None
    vlm_model: str | None = None
    stitch_model: str | None = None
    concurrency: int | None = None
    max_cost_usd: float | None = None


class AppConfig(BaseModel):
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    recognition: RecognitionConfig = Field(default_factory=RecognitionConfig)
    stitching: StitchingConfig = Field(default_factory=StitchingConfig)
    export: ExportConfig = Field(default_factory=ExportConfig)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load default YAML config (if present), optional user YAML, and .env/env overrides."""
    data: dict[str, Any] = {}
    default_yaml = Path(__file__).resolve().parents[2] / "config" / "default.yaml"
    if default_yaml.exists():
        loaded = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = _deep_merge(data, loaded)

    if config_path is not None:
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        user_loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(user_loaded, dict):
            data = _deep_merge(data, user_loaded)

    env = EnvOverrides()
    rec_overrides: dict[str, Any] = {}
    if env.vlm_base_url:
        rec_overrides["base_url"] = env.vlm_base_url
    if env.vlm_api_key:
        rec_overrides["api_key"] = env.vlm_api_key
    if env.vlm_model:
        rec_overrides["model"] = env.vlm_model
    if env.stitch_model:
        rec_overrides["stitch_model"] = env.stitch_model
    if env.concurrency is not None:
        rec_overrides["concurrency"] = env.concurrency
    if env.max_cost_usd is not None:
        rec_overrides["max_cost_usd"] = env.max_cost_usd
    if rec_overrides:
        data = _deep_merge(data, {"recognition": rec_overrides})

    return AppConfig.model_validate(data)

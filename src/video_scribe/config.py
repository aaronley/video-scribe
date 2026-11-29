"""Typed application configuration loaded from YAML + environment variables."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from video_scribe.schemas.export import ExportOptions

ProviderName = Literal[
    "openai_compatible", "ollama", "lmstudio", "vllm", "llama_cpp", "sidecar"
]

PROVIDER_NAMES: tuple[str, ...] = (
    "openai_compatible",
    "ollama",
    "lmstudio",
    "vllm",
    "llama_cpp",
    "sidecar",
)

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "openai_compatible": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "batch_size_scroll": 4,
        "batch_size_page": 6,
        "concurrency": 4,
        "use_sequential_anchor": False,
        "request_timeout_sec": 120.0,
        "image_detail": "high",
    },
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5vl:7b",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "auto",
    },
    "lmstudio": {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen2.5-vl-7b-instruct",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "auto",
    },
    "vllm": {
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "Qwen/Qwen2.5-VL-7B-Instruct",
        "batch_size_scroll": 2,
        "batch_size_page": 2,
        "concurrency": 2,
        "use_sequential_anchor": False,
        "request_timeout_sec": 300.0,
        "image_detail": "auto",
    },
    "llama_cpp": {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "local-vlm",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "omit",
    },
    "sidecar": {
        "base_url": "http://127.0.0.1:8100",
        "model": "sidecar-ocr",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "omit",
    },
}


def _normalize_provider(value: Any) -> str:
    """Strip, lowercase, and validate a provider name."""
    if not isinstance(value, str):
        raise ValueError(f"provider must be a string, got {type(value).__name__}")
    normalized = value.strip().lower()
    if normalized not in PROVIDER_PRESETS:
        raise ValueError(
            f"unknown VLM provider {value!r}; supported: {', '.join(PROVIDER_NAMES)}"
        )
    return normalized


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
    photo_dewarp: Literal["auto", "on", "off"] = "auto"
    photo_dedup_burst: bool = False
    photo_burst_dhash_threshold: int = Field(default=10, ge=0, le=24)
    photo_burst_ssim_threshold: float = Field(default=0.80, ge=0.50, le=0.99)
    batch_capture_min_frames: int = Field(default=6, ge=2, le=500)
    batch_capture_chunk_size: int = Field(default=24, ge=2, le=64)

    @field_validator("photo_enhance", "photo_dewarp", mode="before")
    @classmethod
    def _photo_enhance_values(cls, value: Any) -> Any:
        return _normalize_photo_enhance(value)

    @model_validator(mode="after")
    def _validate_segments(self) -> IngestConfig:
        if self.segment_overlap_sec >= self.segment_duration_sec:
            raise ValueError("segment_overlap_sec must be strictly less than segment_duration_sec")
        return self


class RecognitionConfig(BaseModel):
    provider: ProviderName = "openai_compatible"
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
    image_detail: Literal["high", "low", "auto", "omit"] = "high"
    photo_enhance: Literal["auto", "on", "off"] = "auto"

    @field_validator("provider", mode="before")
    @classmethod
    def _provider_values(cls, value: Any) -> str:
        return _normalize_provider(value)

    @field_validator("photo_enhance", mode="before")
    @classmethod
    def _photo_enhance_values(cls, value: Any) -> Any:
        return _normalize_photo_enhance(value)

    @model_validator(mode="after")
    def _apply_provider_preset(self) -> RecognitionConfig:
        """Fill fields that were not explicitly provided from the provider preset."""
        preset = PROVIDER_PRESETS[self.provider]
        for field_name, preset_value in preset.items():
            if field_name not in self.model_fields_set:
                object.__setattr__(self, field_name, preset_value)
        return self


class StitchingConfig(BaseModel):
    window_size_blocks: int = Field(default=10, ge=2, le=50)
    dedup_high_threshold: float = Field(default=0.85, ge=0.5, le=1.0)
    dedup_low_threshold: float = Field(default=0.55, ge=0.1, le=0.95)
    enable_llm_arbiter: bool = True
    normalize_headings: bool = True
    filter_running_headers: bool = True
    merge_multipage_tables: bool = True
    validate_latex: bool = True
    check_reading_order: bool = True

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

    vlm_provider: str | None = None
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


def _env_recognition_overrides(env: EnvOverrides) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if env.vlm_base_url:
        overrides["base_url"] = env.vlm_base_url
    if env.vlm_api_key:
        overrides["api_key"] = env.vlm_api_key
    if env.vlm_model:
        overrides["model"] = env.vlm_model
    if env.stitch_model:
        overrides["stitch_model"] = env.stitch_model
    if env.concurrency is not None:
        overrides["concurrency"] = env.concurrency
    if env.max_cost_usd is not None:
        overrides["max_cost_usd"] = env.max_cost_usd
    return overrides


def _default_yaml_path() -> Path:
    """Resolve bundled ``config/default.yaml`` across source installs and PyInstaller bundles."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "config" / "default.yaml"
        if candidate.is_file():
            return candidate
    if getattr(sys, "frozen", False):
        exe_candidate = Path(sys.executable).resolve().parent / "config" / "default.yaml"
        if exe_candidate.is_file():
            return exe_candidate
    return Path(__file__).resolve().parents[2] / "config" / "default.yaml"


def load_config(
    config_path: Path | None = None,
    *,
    recognition_overrides: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Load default YAML, optional user YAML, environment, then CLI overrides.

    Provider presets are applied between the default YAML and the user YAML so a
    local preset never inherits the default cloud base URL or model.
    """
    default_data: dict[str, Any] = {}
    default_yaml = _default_yaml_path()
    if default_yaml.exists():
        loaded = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            default_data = loaded

    user_data: dict[str, Any] = {}
    if config_path is not None:
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        user_loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(user_loaded, dict):
            user_data = user_loaded

    env = EnvOverrides()
    env_rec = _env_recognition_overrides(env)
    cli_rec = {
        key: value
        for key, value in dict(recognition_overrides or {}).items()
        if value is not None
    }

    default_rec = default_data.get("recognition")
    default_rec = default_rec if isinstance(default_rec, dict) else {}
    user_rec = user_data.get("recognition")
    user_rec = user_rec if isinstance(user_rec, dict) else {}

    candidate_provider: Any = (
        cli_rec.get("provider")
        or env.vlm_provider
        or user_rec.get("provider")
        or default_rec.get("provider")
        or "openai_compatible"
    )
    final_provider = _normalize_provider(candidate_provider)

    recognition: dict[str, Any] = dict(default_rec)
    if final_provider != "openai_compatible":
        recognition.update(PROVIDER_PRESETS[final_provider])
    recognition.update(user_rec)
    recognition.update(env_rec)
    recognition.update(cli_rec)
    recognition["provider"] = final_provider

    data: dict[str, Any] = {
        key: value
        for key, value in default_data.items()
        if key != "recognition"
    }
    data = _deep_merge(
        data,
        {
            key: value
            for key, value in user_data.items()
            if key != "recognition"
        },
    )
    data["recognition"] = recognition

    return AppConfig.model_validate(data)

"""Typed application configuration loaded from YAML + environment variables."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from video_scribe.presets import (
    PRESETS_BY_ID,
    PROVIDER_NAMES,
    PROVIDER_OR_PRESET_NAMES,
    PROVIDER_PRESETS,
    STUDIO_PRESETS,
    PresetResolution,
    ProviderName,
    resolve_provider_or_preset,
)
from video_scribe.schemas.export import ExportOptions

__all__ = [
    "PRESETS_BY_ID",
    "PROVIDER_NAMES",
    "PROVIDER_OR_PRESET_NAMES",
    "PROVIDER_PRESETS",
    "STUDIO_PRESETS",
    "PresetResolution",
    "ProviderName",
    "resolve_provider_or_preset",
]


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


# --------------------------------------------------------------- Studio discovery helpers
#
# These helpers are intentionally dependency-free (no ``video_scribe.web`` imports)
# so both the CLI/MCP entry points and the Web Studio settings store can share them
# without creating a circular import.

STUDIO_SETTINGS_FILENAME = "studio_settings.json"
STUDIO_ENV_FILENAME = "studio.env"
STUDIO_ENV_KEY_NAME = "VIDEO_SCRIBE_VLM_API_KEY"
_NO_STUDIO_FALLBACK_ENV = "VIDEO_SCRIBE_NO_STUDIO_FALLBACK"
_STUDIO_POINTER_PATH_ENV = "VIDEO_SCRIBE_STUDIO_POINTER_PATH"
_STUDIO_CONFIG_DIR_ENV = "VIDEO_SCRIBE_CONFIG_DIR"
_STUDIO_ENV_POINTER_HOME = ".video-scribe"
_STUDIO_ENV_POINTER_NAME = "studio_pointer.json"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})


def _env_is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUTHY_ENV_VALUES


def studio_fallback_disabled() -> bool:
    """Return ``True`` when automatic global Studio discovery is disabled."""
    return _env_is_truthy(os.environ.get(_NO_STUDIO_FALLBACK_ENV))


def get_studio_pointer_path() -> Path:
    """Resolve the non-secret pointer file used to remember the Studio config dir."""
    override = os.environ.get(_STUDIO_POINTER_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / _STUDIO_ENV_POINTER_HOME / _STUDIO_ENV_POINTER_NAME


def read_studio_pointer() -> Path | None:
    """Read the pointer file; return the config dir only if it is absolute and exists."""
    try:
        raw = json.loads(get_studio_pointer_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    value = raw.get("config_dir")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute() or not candidate.is_dir():
            return None
    except (OSError, RuntimeError):
        return None
    return candidate


def write_studio_pointer(config_dir: Path) -> None:
    """Best-effort atomic write of the non-secret Studio config-dir pointer.

    Never writes an API key or any other secret; ignores OSError (read-only home).
    """
    try:
        resolved = str(Path(config_dir).expanduser().resolve())
    except (OSError, RuntimeError):
        return
    pointer = get_studio_pointer_path()
    payload = {
        "config_dir": resolved,
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    tmp_path: Path | None = None
    try:
        pointer.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{pointer.name}.", suffix=".tmp", dir=str(pointer.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, pointer)
    except OSError:
        return
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def parse_studio_env_key(
    env_path: Path, key_name: str = STUDIO_ENV_KEY_NAME
) -> str:
    """Parse a single key from ``studio.env`` (plain, single, or JSON double quotes)."""
    path = Path(env_path)
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip() != key_name:
            continue
        val = value.strip()
        if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
            try:
                return str(json.loads(val))
            except json.JSONDecodeError:
                return val[1:-1]
        if len(val) >= 2 and val.startswith("'") and val.endswith("'"):
            return val[1:-1]
        return val
    return ""


def discover_studio_config_dir(*, studio_config_dir: Path | None = None) -> Path | None:
    """Find the first candidate directory containing Studio settings or secrets."""
    candidates: list[Path] = []

    def _add(candidate: Path | None) -> None:
        if candidate is None:
            return
        try:
            expanded = Path(candidate).expanduser()
        except (OSError, RuntimeError):
            return
        if expanded not in candidates:
            candidates.append(expanded)

    if studio_config_dir is not None:
        _add(studio_config_dir)
    if not studio_fallback_disabled():
        env_dir = os.environ.get(_STUDIO_CONFIG_DIR_ENV, "").strip()
        if env_dir:
            _add(Path(env_dir))
        try:
            _add(Path.cwd())
        except (OSError, RuntimeError):
            pass
        _add(read_studio_pointer())
        try:
            _add(Path.home() / "VideoScribe")
        except (OSError, RuntimeError):
            pass

    for candidate in candidates:
        if not candidate.is_dir():
            continue
        if (candidate / STUDIO_SETTINGS_FILENAME).is_file() or (
            candidate / STUDIO_ENV_FILENAME
        ).is_file():
            return candidate
    return None


def load_studio_recognition_defaults(config_dir: Path) -> dict[str, Any]:
    """Extract recognition defaults from Studio settings + ``studio.env``.

    Corrupt JSON and invalid values are silently ignored; secrets are only
    surfaced when the Studio settings did not explicitly clear the key.
    """
    directory = Path(config_dir)
    collected: dict[str, Any] = {}

    try:
        payload = json.loads(
            (directory / STUDIO_SETTINGS_FILENAME).read_text(encoding="utf-8-sig")
        )
    except (OSError, ValueError):
        payload = {}
    vlm = payload.get("vlm") if isinstance(payload, dict) else None
    key_cleared = False
    if isinstance(vlm, dict):
        provider = vlm.get("provider")
        if isinstance(provider, str):
            normalized = provider.strip().lower()
            if normalized in PROVIDER_PRESETS:
                collected["provider"] = normalized
        base_url = vlm.get("base_url")
        if isinstance(base_url, str) and base_url.strip():
            collected["base_url"] = base_url.strip()
        model = vlm.get("model")
        if isinstance(model, str) and model.strip():
            collected["model"] = model.strip()
        key_cleared = vlm.get("key_cleared") is True

    api_key = parse_studio_env_key(directory / STUDIO_ENV_FILENAME)
    if api_key and not key_cleared:
        collected["api_key"] = api_key
    return collected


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
    photo_keyframe_format: Literal["png", "jpg", "webp"] = "webp"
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

    @model_validator(mode="before")
    @classmethod
    def _resolve_provider_alias(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        raw = data.get("provider")
        if not isinstance(raw, str):
            return data
        resolved = resolve_provider_or_preset(raw)
        updated = dict(data)
        updated["provider"] = resolved.provider
        if (
            resolved.preset_id is not None
            and resolved.preset_id not in PROVIDER_PRESETS
        ):
            existing_base = updated.get("base_url")
            if resolved.base_url and not (
                isinstance(existing_base, str) and existing_base.strip()
            ):
                updated["base_url"] = resolved.base_url
            existing_model = updated.get("model")
            if resolved.model and not (
                isinstance(existing_model, str) and existing_model.strip()
            ):
                updated["model"] = resolved.model
        return updated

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
    studio_config_dir: Path | None = None,
) -> AppConfig:
    """Load default YAML, Studio settings, user YAML, environment, then CLI overrides.

    Precedence (highest first): CLI ``recognition_overrides``, environment
    (``VIDEO_SCRIBE_*`` + local ``.env``), explicit ``--config`` YAML, discovered
    Studio settings (``studio_settings.json`` + ``studio.env``), bundled
    ``config/default.yaml``. Provider presets are applied between the default YAML
    and the user YAML so a local preset never inherits the default cloud base URL
    or model.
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

    discovered_studio_dir = discover_studio_config_dir(studio_config_dir=studio_config_dir)
    studio_rec: dict[str, Any] = (
        load_studio_recognition_defaults(discovered_studio_dir)
        if discovered_studio_dir is not None
        else {}
    )

    candidate_provider: Any = (
        cli_rec.get("provider")
        or env.vlm_provider
        or user_rec.get("provider")
        or studio_rec.get("provider")
        or default_rec.get("provider")
        or "openai_compatible"
    )
    resolved = resolve_provider_or_preset(candidate_provider)
    final_provider = resolved.provider

    recognition: dict[str, Any] = dict(default_rec)
    if final_provider != "openai_compatible":
        recognition.update(PROVIDER_PRESETS[final_provider])
    if resolved.preset_id is not None and resolved.preset_id not in PROVIDER_PRESETS:
        if resolved.base_url:
            recognition["base_url"] = resolved.base_url
        if resolved.model:
            recognition["model"] = resolved.model

    # Apply Studio defaults only when the effective provider still matches the
    # provider Studio saved, and only when no higher-precedence source explicitly
    # switched to a different cloud preset. This prevents a cloud preset's
    # base_url/model/key from leaking onto e.g. `--provider ollama`.
    studio_provider = str(studio_rec.get("provider") or "openai_compatible")
    studio_base = str(studio_rec.get("base_url") or "").strip().rstrip("/").lower()
    resolved_base = (resolved.base_url or "").strip().rstrip("/").lower()
    explicit_provider_raw = (
        cli_rec.get("provider") or env.vlm_provider or user_rec.get("provider")
    )
    allow_studio = (
        bool(studio_rec)
        and studio_provider == final_provider
        and (
            explicit_provider_raw is None
            or resolved.preset_id is None
            or (bool(studio_base) and studio_base == resolved_base)
        )
    )
    if allow_studio:
        recognition.update(
            {key: value for key, value in studio_rec.items() if key != "api_key"}
        )

    recognition.update(user_rec)
    recognition.update(env_rec)
    recognition.update(cli_rec)
    recognition["provider"] = final_provider

    # Inherit Studio's API key for the same cloud-compatible endpoint only, and
    # only when no higher-precedence source supplied a key of its own.
    studio_api_key = str(studio_rec.get("api_key") or "").strip()
    explicit_keys = [
        str(value).strip()
        for value in (
            cli_rec.get("api_key"),
            env_rec.get("api_key"),
            user_rec.get("api_key"),
        )
        if isinstance(value, str) and value.strip()
    ]
    if (
        studio_api_key
        and not explicit_keys
        and final_provider == "openai_compatible"
        and studio_provider == "openai_compatible"
    ):
        effective_base = (
            str(recognition.get("base_url") or "").strip().rstrip("/").lower()
        )
        if studio_base:
            inherit_key = effective_base == studio_base
        else:
            endpoint_overrides = [
                str(value).strip()
                for value in (
                    cli_rec.get("base_url"),
                    env_rec.get("base_url"),
                    user_rec.get("base_url"),
                )
                if isinstance(value, str) and value.strip()
            ]
            switched_cloud_alias = (
                explicit_provider_raw is not None and resolved.preset_id is not None
            )
            inherit_key = not endpoint_overrides and not switched_cloud_alias
        if inherit_key:
            recognition["api_key"] = studio_api_key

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

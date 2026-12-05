"""Typed application configuration loaded from YAML + environment variables."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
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
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    DestinationTrustClass,
    MarkCategory,
    PayloadProfile,
    PrivacyDecision,
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    VendorGovernanceMetadata,
    _parse_iso_utc_timestamp,
    _validate_canonical_host,
    derive_payload_profile,
)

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


class PrivacyChecksConfig(BaseModel):
    """Which local privacy detectors must run before any candidate is validated."""

    model_config = ConfigDict(extra="forbid")

    credentials: bool = True
    protected_marks: bool = True
    metadata: bool = True
    local_paths: bool = True
    canaries: bool = True
    embedded_images: bool = True
    raw_audio: bool = True
    visual_repeat: bool = True
    visual_logo: bool = True
    visual_dynamic: bool = True
    multilingual_semantic: bool = True
    ocr_deep_scan: bool = True


_ALLOWED_SEMANTIC_LANGUAGES: frozenset[str] = frozenset(
    {"de", "en", "es", "fr", "ja", "ko", "zh"}
)
_DEFAULT_SEMANTIC_LANGUAGES: tuple[str, ...] = ("de", "en", "es", "fr", "ja", "ko", "zh")
_CUSTOM_RULE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_URI_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]{1,20}:")


def _load_regex_parser() -> Any:
    try:
        import re._parser as regex_parser  # type: ignore[import-not-found]

        return regex_parser
    except ImportError:  # pragma: no cover - Python < 3.11 fallback
        import sre_parse

        return sre_parse


def _branch_can_match_empty(parser: Any, subpattern: Any) -> bool:
    for op, av in subpattern:
        name = str(op)
        if name in {"AT", "ASSERT", "ASSERT_NOT"}:
            continue
        if name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
            min_count, _max_count, inner = av
            if min_count == 0 or _branch_can_match_empty(parser, inner):
                continue
            return False
        if name == "SUBPATTERN":
            if _branch_can_match_empty(parser, av[3]):
                continue
            return False
        if name == "BRANCH":
            if any(_branch_can_match_empty(parser, br) for br in av[1]):
                continue
            return False
        return False
    return True


def _branch_first_chars(parser: Any, subpattern: Any) -> tuple[bool, set[int]]:
    """Return ``(is_wildcard_or_complex, first_codepoints)`` for overlap detection."""
    for op, av in subpattern:
        name = str(op)
        if name in {"AT", "ASSERT", "ASSERT_NOT"}:
            continue
        if name == "LITERAL":
            return False, {int(av)}
        if name == "IN":
            chars: set[int] = set()
            for item_op, item_av in av:
                item_name = str(item_op)
                if item_name == "LITERAL":
                    chars.add(int(item_av))
                elif item_name == "RANGE":
                    lo, hi = int(item_av[0]), int(item_av[1])
                    if hi - lo > 256:
                        return True, set()
                    chars.update(range(lo, hi + 1))
                else:
                    return True, set()
            return False, chars
        if name == "SUBPATTERN":
            return _branch_first_chars(parser, av[3])
        return True, set()
    return True, set()


def _branches_overlap(parser: Any, branches: Sequence[Any]) -> bool:
    seen_chars: set[int] = set()
    wildcard_count = 0
    for branch in branches:
        if _branch_can_match_empty(parser, branch):
            return True
        is_wild, chars = _branch_first_chars(parser, branch)
        if is_wild:
            wildcard_count += 1
            if wildcard_count > 1 or seen_chars:
                return True
        else:
            if wildcard_count > 0 or (seen_chars & chars):
                return True
            seen_chars.update(chars)
    return False


def validate_safe_regex_pattern(pattern: str) -> str:
    """Validate custom regex syntax and reject ReDoS-prone AST constructs (fail-closed)."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("custom rule pattern must be a non-empty string")
    if len(pattern) > 256:
        raise ValueError("custom rule pattern exceeds 256-character limit")
    parser = _load_regex_parser()
    try:
        parsed = parser.parse(pattern)
    except re.error as exc:
        raise ValueError(f"invalid custom rule regex: {exc}") from exc

    max_repeat_const = getattr(parser, "MAXREPEAT", 0xFFFFFFFF)

    def _is_unbounded(max_count: Any) -> bool:
        return max_count is None or max_count == max_repeat_const or int(max_count) > 64

    def _walk(nodes: Any, *, in_repeat: bool, in_multi_repeat: bool = False) -> None:
        prev_unbounded = False
        for op, av in nodes:
            name = str(op)
            if name in {"GROUPREF", "GROUPREF_EXISTS", "GROUPREF_IGNORE"}:
                raise ValueError("custom rule regex must not use backreferences")
            if name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
                min_count, max_count, inner = av
                is_quantifier = not (int(min_count) == 1 and max_count == 1)
                if is_quantifier and in_repeat:
                    raise ValueError("custom rule regex must not contain nested quantifiers")
                unbounded = _is_unbounded(max_count)
                if unbounded and prev_unbounded:
                    raise ValueError(
                        "custom rule regex must not contain adjacent unbounded quantifiers"
                    )
                is_multi = is_quantifier and (unbounded or int(max_count) > 1)
                _walk(
                    inner,
                    in_repeat=in_repeat or is_quantifier,
                    in_multi_repeat=in_multi_repeat or is_multi,
                )
                prev_unbounded = unbounded
                continue
            prev_unbounded = False
            if name == "SUBPATTERN":
                _walk(av[3], in_repeat=in_repeat, in_multi_repeat=in_multi_repeat)
            elif name == "BRANCH":
                if in_multi_repeat and _branches_overlap(parser, av[1]):
                    raise ValueError(
                        "custom rule regex must not quantify overlapping alternations"
                    )
                for branch in av[1]:
                    _walk(branch, in_repeat=in_repeat, in_multi_repeat=in_multi_repeat)
            elif name in {"ASSERT", "ASSERT_NOT"}:
                _walk(av[1], in_repeat=in_repeat, in_multi_repeat=in_multi_repeat)

    _walk(parsed, in_repeat=False, in_multi_repeat=False)
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid custom rule regex: {exc}") from exc
    return pattern


def validate_local_template_path(value: str) -> str:
    """Ensure logo template paths are local filesystem paths (no URI/UNC/null bytes)."""
    if not isinstance(value, str):
        raise ValueError("logo template path must be a string")
    if "\x00" in value:
        raise ValueError("logo template path must not contain null bytes")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("logo template path must not be empty")
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError("logo template path must not be a network UNC path")
    # Allow Windows drive letter (e.g. C:\ or E:/) while rejecting URI schemes (http:, file:, smb:)
    if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
        if len(cleaned) >= 3 and cleaned[2] in ("\\", "/"):
            return cleaned
    if _URI_SCHEME_PREFIX_RE.match(cleaned):
        raise ValueError("logo template path must not contain a URI scheme")
    return cleaned


def _canonicalize_terms(values: Sequence[str]) -> list[str]:
    return sorted({str(item).strip() for item in values if str(item).strip()})


def _custom_rule_collision_id(rule_id: str, pattern: str) -> str:
    digest = hashlib.sha256(pattern.encode("utf-8")).hexdigest()[:8]
    return f"{rule_id[:50]}_u_{digest}"


class CustomSemanticRuleConfig(BaseModel):
    """Organization or user-defined regex semantic detection rule (AST ReDoS guarded)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str = Field(min_length=1, max_length=64)
    pattern: str = Field(min_length=1, max_length=256)
    category: MarkCategory
    decision_floor: (
        Literal[
            PrivacyDecision.REVIEW,
            PrivacyDecision.LOCAL_ONLY,
            PrivacyDecision.BLOCK,
        ]
        | None
    ) = None
    policy_reason: ReasonCode | None = None
    case_sensitive: bool = False
    confidence: float = Field(default=0.96, ge=0.0, le=1.0)

    @field_validator("rule_id")
    @classmethod
    def _validate_rule_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _CUSTOM_RULE_ID_RE.fullmatch(cleaned):
            raise ValueError(
                "rule_id must match ^[A-Za-z0-9._-]{1,64}$ without whitespace or separators"
            )
        return cleaned

    @field_validator("pattern")
    @classmethod
    def _validate_pattern(cls, value: str) -> str:
        return validate_safe_regex_pattern(value)


class PrivacySemanticPolicyConfig(BaseModel):
    """P2 multi-engine semantic, multilingual, logo template, and overlap policy settings."""

    model_config = ConfigDict(extra="forbid")

    company_names: list[str] = Field(default_factory=list)
    person_names: list[str] = Field(default_factory=list)
    project_codes: list[str] = Field(default_factory=list)
    internal_domains: list[str] = Field(default_factory=list)
    custom_terms: list[str] = Field(default_factory=list)
    high_sensitivity_terms: list[str] = Field(default_factory=list)
    custom_rules: list[CustomSemanticRuleConfig] = Field(default_factory=list)
    enabled_languages: list[str] = Field(default_factory=lambda: list(_DEFAULT_SEMANTIC_LANGUAGES))
    min_confidence_for_auto_redact: float = Field(default=0.75, ge=0.0, le=1.0)
    logo_template_paths: list[str] = Field(default_factory=list)
    max_body_overlap_ratio: float = Field(default=0.25, ge=0.0, le=1.0)

    @field_validator(
        "company_names",
        "person_names",
        "project_codes",
        "internal_domains",
        "custom_terms",
        "high_sensitivity_terms",
    )
    @classmethod
    def _canonicalize_term_lists(cls, value: list[str]) -> list[str]:
        return _canonicalize_terms(value)

    @field_validator("enabled_languages")
    @classmethod
    def _validate_languages(cls, value: list[str]) -> list[str]:
        cleaned = sorted({str(item).strip().lower() for item in value if str(item).strip()})
        unknown = [lang for lang in cleaned if lang not in _ALLOWED_SEMANTIC_LANGUAGES]
        if unknown:
            raise ValueError(
                f"unsupported semantic language(s): {', '.join(unknown)}; "
                f"allowed: {', '.join(sorted(_ALLOWED_SEMANTIC_LANGUAGES))}"
            )
        return cleaned

    @field_validator("logo_template_paths")
    @classmethod
    def _validate_logo_paths(cls, value: list[str]) -> list[str]:
        return sorted({validate_local_template_path(item) for item in value})

    @field_validator("custom_rules")
    @classmethod
    def _canonicalize_custom_rules(
        cls, value: list[CustomSemanticRuleConfig]
    ) -> list[CustomSemanticRuleConfig]:
        by_key: dict[tuple[str, str], CustomSemanticRuleConfig] = {}
        for rule in value:
            by_key[(rule.rule_id, rule.pattern)] = rule
        return [by_key[key] for key in sorted(by_key)]


class PrivacyPseudonymizationConfig(BaseModel):
    """P3 reversible pseudonymization gates (P1–P2 keep this disabled by default)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    mapping_local_only: bool = True
    encrypt_at_rest: bool = True
    allow_persistent: bool = False
    mapping_scope: Literal["job", "collection"] = "job"


class PrivacyProjectionConfig(BaseModel):
    """P3 structured minimal-projection priority and authorized local figure-crop limits."""

    model_config = ConfigDict(extra="forbid")

    structured_first: bool = True
    allow_authorized_figure_crops: bool = True
    max_figure_crops_per_batch: int = Field(default=6, ge=0, le=32)
    min_body_retention_ratio: float = Field(default=0.80, ge=0.0, le=1.0)


class PrivacyAuditConfig(BaseModel):
    """Minimal, secret-free audit trail configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    redact_secrets: bool = True
    include_raw_content: bool = False
    max_text_chars: int = Field(default=500, ge=32, le=10_000)


class PrivacyRetentionConfig(BaseModel):
    """Z0/Z1 retention windows consumed by P4 cleanup."""

    model_config = ConfigDict(extra="forbid")

    z0_retention_days: int = Field(default=30, ge=0)
    z1_retention_days: int = Field(default=7, ge=0)
    keep_audit_events: bool = True


def _canonicalize_proxy_url(value: Any) -> str | None:
    """Validate and canonicalize an explicit corporate proxy URL."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("proxy_url must be a string or null")
    text = value.strip()
    if not text:
        raise ValueError("proxy_url must not be empty")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise ValueError("proxy_url must not contain control characters")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid proxy_url: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("proxy_url scheme must be http or https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("proxy_url must not contain userinfo")
    if parts.query or parts.fragment:
        raise ValueError("proxy_url must not contain a query or fragment")
    if parts.path not in ("", "/"):
        raise ValueError("proxy_url path must be empty or '/'")
    host = _validate_canonical_host(parts.hostname or "")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    return f"{scheme}://{authority}"


class PrivacyProxyTrustConfig(BaseModel):
    """Local/corporate proxy trust boundary (P4 §2.4)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["direct_only", "corporate_explicit"] = "direct_only"
    proxy_url: str | None = None
    require_tls_proxy: bool = True
    allow_loopback_http_proxy: bool = False
    allowed_proxy_hosts: list[str] = Field(default_factory=list)
    proxy_hosts_locked_empty: bool = False
    ca_bundle_path: str | None = None
    trust_env: Literal[False] = False

    @field_validator("proxy_url", mode="before")
    @classmethod
    def _validate_proxy_url(cls, value: Any) -> str | None:
        return _canonicalize_proxy_url(value)

    @field_validator("allowed_proxy_hosts")
    @classmethod
    def _canonicalize_proxy_hosts(cls, value: list[str]) -> list[str]:
        hosts = {_validate_canonical_host(str(item).strip()) for item in value}
        return sorted(hosts)

    @field_validator("ca_bundle_path", mode="before")
    @classmethod
    def _validate_ca_bundle_path(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = validate_local_template_path(value)
        return cleaned or None

    @model_validator(mode="after")
    def _validate_proxy_invariants(self) -> PrivacyProxyTrustConfig:
        if self.mode == "direct_only" and self.proxy_url is not None:
            raise ValueError("proxy_url is not allowed when proxy mode is direct_only")
        if self.proxy_hosts_locked_empty and self.allowed_proxy_hosts:
            raise ValueError(
                "allowed_proxy_hosts must be empty when proxy_hosts_locked_empty is true"
            )
        return self


_PROXY_MODE_SEVERITY: dict[str, int] = {
    "corporate_explicit": 0,
    "direct_only": 1,
}


def _tightest_proxy_mode(low: str, high: str) -> Literal["direct_only", "corporate_explicit"]:
    tightest = (
        low
        if _PROXY_MODE_SEVERITY[low] >= _PROXY_MODE_SEVERITY[high]
        else high
    )
    return "direct_only" if tightest == "direct_only" else "corporate_explicit"


def _tighten_proxy_policy(
    effective: PrivacyProxyTrustConfig,
    locked: PrivacyProxyTrustConfig,
) -> PrivacyProxyTrustConfig:
    """Apply an org-locked proxy topology; strictly idempotent for every input."""
    if locked.mode == "direct_only":
        return PrivacyProxyTrustConfig(
            mode="direct_only",
            proxy_url=None,
            require_tls_proxy=True,
            allow_loopback_http_proxy=False,
            allowed_proxy_hosts=[],
            proxy_hosts_locked_empty=False,
            ca_bundle_path=locked.ca_bundle_path,
        )
    if effective.mode == "direct_only":
        # A user layer never configured a proxy: inherit the whole locked topology.
        return PrivacyProxyTrustConfig(
            mode="corporate_explicit",
            proxy_url=locked.proxy_url,
            require_tls_proxy=locked.require_tls_proxy,
            allow_loopback_http_proxy=locked.allow_loopback_http_proxy,
            allowed_proxy_hosts=list(locked.allowed_proxy_hosts),
            proxy_hosts_locked_empty=locked.proxy_hosts_locked_empty,
            ca_bundle_path=locked.ca_bundle_path,
        )
    if (
        effective.proxy_hosts_locked_empty
        or locked.proxy_hosts_locked_empty
    ):
        hosts: list[str] = []
        locked_empty = True
    elif not locked.allowed_proxy_hosts:
        hosts = []
        locked_empty = bool(effective.allowed_proxy_hosts)
    elif effective.allowed_proxy_hosts:
        intersection = sorted(
            set(effective.allowed_proxy_hosts) & set(locked.allowed_proxy_hosts)
        )
        hosts = intersection
        locked_empty = not intersection
    else:
        hosts = list(locked.allowed_proxy_hosts)
        locked_empty = False
    return PrivacyProxyTrustConfig(
        mode="corporate_explicit",
        proxy_url=locked.proxy_url or effective.proxy_url,
        require_tls_proxy=(
            effective.require_tls_proxy or locked.require_tls_proxy
        ),
        allow_loopback_http_proxy=(
            effective.allow_loopback_http_proxy
            and locked.allow_loopback_http_proxy
        ),
        allowed_proxy_hosts=hosts,
        proxy_hosts_locked_empty=locked_empty,
        ca_bundle_path=locked.ca_bundle_path or effective.ca_bundle_path,
    )


class PrivacyConfig(BaseModel):
    """Privacy Shield policy (default off for ADR-03 backward compatibility)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1)
    enabled: bool = False
    mode: PrivacyMode = PrivacyMode.STANDARD
    default_decision: PrivacyDecision = PrivacyDecision.ALLOW
    fail_closed: bool = True
    require_authorization: bool = True
    require_independent_validation: bool = True
    allow_original_upload: bool = False
    allow_raw_audio_upload: bool = False
    allow_external_tools: bool = False
    allow_unapproved_destinations: bool = False
    approved_destinations: list[ApprovedDestination] = Field(default_factory=list)
    checks: PrivacyChecksConfig = Field(default_factory=PrivacyChecksConfig)
    pseudonymization: PrivacyPseudonymizationConfig = Field(
        default_factory=PrivacyPseudonymizationConfig
    )
    projection: PrivacyProjectionConfig = Field(
        default_factory=PrivacyProjectionConfig
    )
    audit: PrivacyAuditConfig = Field(default_factory=PrivacyAuditConfig)
    retention: PrivacyRetentionConfig = Field(default_factory=PrivacyRetentionConfig)
    proxy: PrivacyProxyTrustConfig = Field(default_factory=PrivacyProxyTrustConfig)
    semantic: PrivacySemanticPolicyConfig = Field(default_factory=PrivacySemanticPolicyConfig)
    watermark_attenuation: Literal["off", "auto", "on"] = "off"
    processing_profile: ProcessingProfile = ProcessingProfile.SANITIZED_MEDIA
    org_policy_locked_failure: bool = False

    @field_validator("watermark_attenuation", mode="before")
    @classmethod
    def _watermark_attenuation_values(cls, value: Any) -> Any:
        return _normalize_photo_enhance(value)

    @property
    def effective_processing_profile(self) -> ProcessingProfile:
        """Return effective ProcessingProfile (``OFFLINE`` forces ``LOCAL_ONLY``, FR-06)."""
        if self.mode == PrivacyMode.OFFLINE:
            return ProcessingProfile.LOCAL_ONLY
        return self.processing_profile

    @property
    def effective_payload_profile(self) -> PayloadProfile:
        """Strictly derived, read-only Z1 candidate payload profile (H-ADR-13 / FR-06)."""
        return derive_payload_profile(self.mode, self.processing_profile)

    @model_validator(mode="after")
    def _enforce_processing_profile_invariants(self) -> PrivacyConfig:
        """Reject explicit conflicting media flags and deterministically clamp B/C/D (FR-06)."""
        effective_profile = self.effective_processing_profile
        non_media_profiles = {
            ProcessingProfile.STRUCTURED_ONLY,
            ProcessingProfile.TASK_MINIMAL,
            ProcessingProfile.LOCAL_ONLY,
        }
        if effective_profile in non_media_profiles:
            if "allow_original_upload" in self.model_fields_set and self.allow_original_upload:
                raise ValueError(
                    f"effective_processing_profile={effective_profile.value!r} conflicts with "
                    "allow_original_upload=True (FR-06)"
                )
            if "allow_raw_audio_upload" in self.model_fields_set and self.allow_raw_audio_upload:
                raise ValueError(
                    f"effective_processing_profile={effective_profile.value!r} conflicts with "
                    "allow_raw_audio_upload=True (FR-06)"
                )
            if (
                "projection" in self.model_fields_set
                and "allow_authorized_figure_crops" in self.projection.model_fields_set
                and self.projection.allow_authorized_figure_crops
            ):
                raise ValueError(
                    f"effective_processing_profile={effective_profile.value!r} conflicts with "
                    "projection.allow_authorized_figure_crops=True (FR-06)"
                )
            if (
                effective_profile
                in {ProcessingProfile.STRUCTURED_ONLY, ProcessingProfile.TASK_MINIMAL}
                and "projection" in self.model_fields_set
                and "structured_first" in self.projection.model_fields_set
                and not self.projection.structured_first
            ):
                raise ValueError(
                    f"effective_processing_profile={effective_profile.value!r} conflicts with "
                    "projection.structured_first=False (FR-06)"
                )
            self.allow_original_upload = False
            self.allow_raw_audio_upload = False
            projection_updates: dict[str, Any] = {}
            if self.projection.allow_authorized_figure_crops:
                projection_updates["allow_authorized_figure_crops"] = False
            if (
                effective_profile
                in {ProcessingProfile.STRUCTURED_ONLY, ProcessingProfile.TASK_MINIMAL}
                and not self.projection.structured_first
            ):
                projection_updates["structured_first"] = True
            if projection_updates:
                self.projection = self.projection.model_copy(update=projection_updates)
        return self

    @classmethod
    def strict_default(cls) -> PrivacyConfig:
        """Return the fail-closed policy every Privacy Shield entry point starts from.

        ``approved_destinations`` intentionally relies on the default empty list
        rather than setting it in ``model_fields_set``, so an explicit user
        ``--policy`` layer can supply approved endpoints without being
        intersected to ``[]`` against the synthetic default layer, while an
        unconfigured strict default still approves zero destinations and an
        organization-locked policy always tightens every field unconditionally.
        """
        return cls(
            enabled=True,
            mode=PrivacyMode.STRICT,
            default_decision=PrivacyDecision.LOCAL_ONLY,
            fail_closed=True,
            require_authorization=True,
            require_independent_validation=True,
            allow_original_upload=False,
            allow_raw_audio_upload=False,
            allow_external_tools=False,
            allow_unapproved_destinations=False,
        )

    @classmethod
    def h7_strict_default(cls) -> PrivacyConfig:
        """Return the strict H7 clean-room default (Profile B: ``structured_only``, 0 media)."""
        return cls(
            enabled=True,
            mode=PrivacyMode.STRICT,
            default_decision=PrivacyDecision.LOCAL_ONLY,
            fail_closed=True,
            require_authorization=True,
            require_independent_validation=True,
            allow_original_upload=False,
            allow_raw_audio_upload=False,
            allow_external_tools=False,
            allow_unapproved_destinations=False,
            processing_profile=ProcessingProfile.STRUCTURED_ONLY,
            projection=PrivacyProjectionConfig(
                structured_first=True,
                allow_authorized_figure_crops=False,
            ),
        )


_MODE_SEVERITY: dict[PrivacyMode, int] = {
    PrivacyMode.STANDARD: 0,
    PrivacyMode.STRICT: 1,
    PrivacyMode.OFFLINE: 2,
}
_PROCESSING_PROFILE_SEVERITY: dict[ProcessingProfile, int] = {
    ProcessingProfile.SANITIZED_MEDIA: 0,
    ProcessingProfile.STRUCTURED_ONLY: 1,
    ProcessingProfile.TASK_MINIMAL: 2,
    ProcessingProfile.LOCAL_ONLY: 3,
}
_DECISION_SEVERITY: dict[PrivacyDecision, int] = {
    PrivacyDecision.ALLOW: 0,
    PrivacyDecision.REVIEW: 1,
    PrivacyDecision.LOCAL_ONLY: 2,
    PrivacyDecision.BLOCK: 3,
}
_TRUST_SEVERITY = {
    "local_trusted_runtime": 0,
    "approved_cloud": 1,
    "loopback_unverified": 2,
    "unapproved_external": 3,
}
_WATERMARK_ATTENUATION_SEVERITY: dict[str, int] = {
    "off": 0,
    "auto": 1,
    "on": 2,
}


def _tightest_mode(low: PrivacyMode, high: PrivacyMode) -> PrivacyMode:
    return low if _MODE_SEVERITY[low] >= _MODE_SEVERITY[high] else high


def _tightest_processing_profile(
    low: ProcessingProfile, high: ProcessingProfile
) -> ProcessingProfile:
    return (
        low
        if _PROCESSING_PROFILE_SEVERITY[low] >= _PROCESSING_PROFILE_SEVERITY[high]
        else high
    )


def _clamp_non_media_profile_flags(cfg: PrivacyConfig) -> PrivacyConfig:
    """Force-clamp media-upload flags whenever effective profile is B/C/D or mode is OFFLINE."""
    effective_profile = cfg.effective_processing_profile
    if effective_profile in {
        ProcessingProfile.STRUCTURED_ONLY,
        ProcessingProfile.TASK_MINIMAL,
        ProcessingProfile.LOCAL_ONLY,
    }:
        projection = cfg.projection
        projection_updates: dict[str, Any] = {}
        if projection.allow_authorized_figure_crops:
            projection_updates["allow_authorized_figure_crops"] = False
        if (
            effective_profile
            in {ProcessingProfile.STRUCTURED_ONLY, ProcessingProfile.TASK_MINIMAL}
            and not projection.structured_first
        ):
            projection_updates["structured_first"] = True
        if projection_updates:
            projection = projection.model_copy(update=projection_updates)
        return cfg.model_copy(
            update={
                "allow_original_upload": False,
                "allow_raw_audio_upload": False,
                "projection": projection,
            }
        )
    return cfg


def _tightest_decision(low: PrivacyDecision, high: PrivacyDecision) -> PrivacyDecision:
    return low if _DECISION_SEVERITY[low] >= _DECISION_SEVERITY[high] else high


def _tightest_watermark_attenuation(
    low: Literal["off", "auto", "on"],
    high: Literal["off", "auto", "on"],
) -> Literal["off", "auto", "on"]:
    return (
        low
        if _WATERMARK_ATTENUATION_SEVERITY[low] >= _WATERMARK_ATTENUATION_SEVERITY[high]
        else high
    )


def _destination_key(destination: ApprovedDestination) -> tuple[str, str, str, int, str]:
    default_port = 443 if destination.scheme == "https" else 80
    return (
        destination.destination_id,
        destination.scheme,
        destination.host.lower(),
        int(destination.port or default_port),
        destination.path_prefix,
    )


def _tighten_vendor_governance(
    first: VendorGovernanceMetadata,
    second: VendorGovernanceMetadata,
) -> VendorGovernanceMetadata:
    """Monotonically intersect vendor governance metadata; unverified/conflicting -> UNKNOWN."""
    runtime_location: Literal["local", "self_hosted", "cloud", "unknown"] = (
        first.runtime_location
        if first.runtime_location == second.runtime_location
        else "unknown"
    )
    if "no" in {first.training_opt_out, second.training_opt_out}:
        training_opt_out: Literal["yes", "no", "unknown"] = "no"
    elif "unknown" in {first.training_opt_out, second.training_opt_out}:
        training_opt_out = "unknown"
    else:
        training_opt_out = "yes"
    retention = (
        first.data_retention_policy
        if first.data_retention_policy.strip().casefold()
        == second.data_retention_policy.strip().casefold()
        and first.data_retention_policy.strip().upper() != "UNKNOWN"
        else "UNKNOWN"
    )
    residency = (
        first.data_residency_region
        if first.data_residency_region.strip().casefold()
        == second.data_residency_region.strip().casefold()
        and first.data_residency_region.strip().upper() != "UNKNOWN"
        else "UNKNOWN"
    )
    reviewed: str | None = None
    if first.contract_reviewed_at_utc and second.contract_reviewed_at_utc:
        first_dt = _parse_iso_utc_timestamp(
            first.contract_reviewed_at_utc, "contract_reviewed_at_utc"
        ).astimezone(UTC)
        second_dt = _parse_iso_utc_timestamp(
            second.contract_reviewed_at_utc, "contract_reviewed_at_utc"
        ).astimezone(UTC)
        reviewed = min(first_dt, second_dt).isoformat().replace("+00:00", "Z")
    return VendorGovernanceMetadata(
        runtime_location=runtime_location,
        data_retention_policy=retention,
        training_opt_out=training_opt_out,
        data_residency_region=residency,
        contract_reviewed_at_utc=reviewed,
    )


def _intersect_destinations(
    layers: list[list[ApprovedDestination]],
) -> list[ApprovedDestination]:
    """Intersect destination whitelists by id + canonical endpoint, tightening each entry."""
    if not layers:
        return []
    result = list(layers[0])
    for other in layers[1:]:
        index = {_destination_key(dest): dest for dest in result}
        narrowed: list[ApprovedDestination] = []
        for candidate in other:
            existing = index.get(_destination_key(candidate))
            if existing is None:
                continue
            if existing.allowed_models and candidate.allowed_models:
                models = tuple(
                    model for model in existing.allowed_models if model in candidate.allowed_models
                )
                if not models:
                    # An empty intersection must never degrade into an empty tuple
                    # (which would wildcard every model): drop the destination.
                    continue
            else:
                models = existing.allowed_models or candidate.allowed_models
            if existing.allowed_purposes and candidate.allowed_purposes:
                purposes = tuple(
                    purpose
                    for purpose in existing.allowed_purposes
                    if purpose in candidate.allowed_purposes
                )
                if not purposes:
                    # Same as models: an empty purpose intersection is denied, not "*".
                    continue
            else:
                purposes = existing.allowed_purposes or candidate.allowed_purposes
            trust = DestinationTrustClass(
                max(
                    (existing.trust_class.value, candidate.trust_class.value),
                    key=lambda value: _TRUST_SEVERITY.get(value, 99),
                )
            )
            governance = _tighten_vendor_governance(
                existing.vendor_governance, candidate.vendor_governance
            )
            narrowed.append(
                candidate.model_copy(
                    update={
                        "trust_class": trust,
                        "allowed_models": models,
                        "allowed_purposes": purposes,
                        "require_tls": existing.require_tls or candidate.require_tls,
                        "vendor_governance": governance,
                    }
                )
            )
        result = narrowed
    return result


_CATEGORY_SEVERITY: dict[MarkCategory, int] = {
    MarkCategory.SECRET_BODY: 100,
    MarkCategory.PROTECTED: 90,
    MarkCategory.UNKNOWN_MARK: 70,
    MarkCategory.CODE_ID: 60,
    MarkCategory.VIS_DYNAMIC: 55,
    MarkCategory.VIS_REPEAT: 52,
    MarkCategory.VIS_LOGO: 51,
    MarkCategory.TEXT_ENTITY: 50,
    MarkCategory.VIS_TEXT: 45,
    MarkCategory.AUDIO_ENTITY: 40,
    MarkCategory.HIDDEN_CONTENT: 35,
    MarkCategory.DOC_METADATA: 30,
    MarkCategory.IMG_METADATA: 30,
}


def _tighten_decision_floor(
    first: Literal[
        PrivacyDecision.REVIEW, PrivacyDecision.LOCAL_ONLY, PrivacyDecision.BLOCK
    ]
    | None,
    second: Literal[
        PrivacyDecision.REVIEW, PrivacyDecision.LOCAL_ONLY, PrivacyDecision.BLOCK
    ]
    | None,
) -> Literal[PrivacyDecision.REVIEW, PrivacyDecision.LOCAL_ONLY, PrivacyDecision.BLOCK] | None:
    if first is None:
        return second
    if second is None:
        return first
    return first if _DECISION_SEVERITY[first] >= _DECISION_SEVERITY[second] else second


def _merge_custom_rules(
    effective_rules: Sequence[CustomSemanticRuleConfig],
    locked_rules: Sequence[CustomSemanticRuleConfig],
) -> list[CustomSemanticRuleConfig]:
    """Union custom rules while guaranteeing locked rules are never overridden."""
    merged_by_id: dict[str, CustomSemanticRuleConfig] = {}
    for rule in locked_rules:
        existing = merged_by_id.get(rule.rule_id)
        if existing is None or existing.pattern == rule.pattern:
            if existing is None:
                merged_by_id[rule.rule_id] = rule
            else:
                tighter_cat = (
                    existing.category
                    if _CATEGORY_SEVERITY.get(existing.category, 0)
                    >= _CATEGORY_SEVERITY.get(rule.category, 0)
                    else rule.category
                )
                merged_by_id[rule.rule_id] = existing.model_copy(
                    update={
                        "category": tighter_cat,
                        "decision_floor": _tighten_decision_floor(
                            existing.decision_floor, rule.decision_floor
                        ),
                        "policy_reason": existing.policy_reason or rule.policy_reason,
                        "case_sensitive": existing.case_sensitive and rule.case_sensitive,
                        "confidence": max(existing.confidence, rule.confidence),
                    }
                )
        else:
            alt_id = _custom_rule_collision_id(rule.rule_id, rule.pattern)
            merged_by_id[alt_id] = rule.model_copy(update={"rule_id": alt_id})

    for rule in effective_rules:
        existing = merged_by_id.get(rule.rule_id)
        if existing is None:
            merged_by_id[rule.rule_id] = rule
            continue
        if existing.pattern == rule.pattern:
            tighter_cat = (
                existing.category
                if _CATEGORY_SEVERITY.get(existing.category, 0)
                >= _CATEGORY_SEVERITY.get(rule.category, 0)
                else rule.category
            )
            merged_by_id[rule.rule_id] = existing.model_copy(
                update={
                    "category": tighter_cat,
                    "decision_floor": _tighten_decision_floor(
                        existing.decision_floor, rule.decision_floor
                    ),
                    "policy_reason": existing.policy_reason or rule.policy_reason,
                    "case_sensitive": existing.case_sensitive and rule.case_sensitive,
                    "confidence": max(existing.confidence, rule.confidence),
                }
            )
        else:
            # Never let a colliding user rule_id replace a locked/earlier rule's pattern.
            alt_id = _custom_rule_collision_id(rule.rule_id, rule.pattern)
            merged_by_id[alt_id] = rule.model_copy(update={"rule_id": alt_id})

    return sorted(merged_by_id.values(), key=lambda item: (item.rule_id, item.pattern))


def _tighten_semantic_policy(
    effective: PrivacySemanticPolicyConfig,
    locked: PrivacySemanticPolicyConfig,
) -> PrivacySemanticPolicyConfig:
    return PrivacySemanticPolicyConfig(
        company_names=_canonicalize_terms([*effective.company_names, *locked.company_names]),
        person_names=_canonicalize_terms([*effective.person_names, *locked.person_names]),
        project_codes=_canonicalize_terms([*effective.project_codes, *locked.project_codes]),
        internal_domains=_canonicalize_terms(
            [*effective.internal_domains, *locked.internal_domains]
        ),
        custom_terms=_canonicalize_terms([*effective.custom_terms, *locked.custom_terms]),
        high_sensitivity_terms=_canonicalize_terms(
            [*effective.high_sensitivity_terms, *locked.high_sensitivity_terms]
        ),
        custom_rules=_merge_custom_rules(effective.custom_rules, locked.custom_rules),
        enabled_languages=sorted(
            set(effective.enabled_languages) | set(locked.enabled_languages)
        ),
        min_confidence_for_auto_redact=max(
            effective.min_confidence_for_auto_redact,
            locked.min_confidence_for_auto_redact,
        ),
        logo_template_paths=sorted(
            set(effective.logo_template_paths) | set(locked.logo_template_paths)
        ),
        max_body_overlap_ratio=min(
            effective.max_body_overlap_ratio,
            locked.max_body_overlap_ratio,
        ),
    )


_NESTED_AND_FIELDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("pseudonymization", "allow_persistent"),
        ("audit", "include_raw_content"),
        ("projection", "allow_authorized_figure_crops"),
    }
)
_NESTED_MIN_FIELDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("audit", "max_text_chars"),
        ("retention", "z0_retention_days"),
        ("retention", "z1_retention_days"),
        ("projection", "max_figure_crops_per_batch"),
    }
)
_NESTED_MAX_FIELDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("projection", "min_body_retention_ratio"),
    }
)


def _merge_nested_config(
    base: BaseModel,
    override: BaseModel,
    *,
    section: str = "",
    seen: dict[tuple[str, str], bool] | None = None,
) -> BaseModel:
    """Merge a nested policy block monotonically using cross-layer seen tracking."""
    data = base.model_dump()
    for name in override.model_fields_set:
        value = getattr(override, name)
        key = (section, name)
        already_seen = bool(seen and seen.get(key, False))
        if seen is not None:
            seen[key] = True
        if not already_seen:
            data[name] = value
            continue
        if key in _NESTED_AND_FIELDS:
            data[name] = bool(data.get(name)) and bool(value)
        elif key == ("pseudonymization", "mapping_scope"):
            data[name] = "job" if "job" in {data.get(name), value} else "collection"
        elif key in _NESTED_MIN_FIELDS:
            data[name] = min(int(data.get(name, value)), int(value))
        elif key in _NESTED_MAX_FIELDS:
            data[name] = max(float(data.get(name, value)), float(value))
        elif isinstance(value, bool):
            data[name] = bool(data.get(name)) or value
        elif isinstance(value, int) and name.endswith("_days"):
            data[name] = min(int(data.get(name, value)), value)
        else:
            data[name] = value
    return type(base).model_validate(data)


def tighten_with_org_policy(effective: PrivacyConfig, locked: PrivacyConfig) -> PrivacyConfig:
    """Apply an organization policy across *all* of its effective fields.

    Unlike a plain layer merge this never relies on ``model_fields_set``: every
    omitted field in the org policy still contributes its secure default, so an
    org policy can never be bypassed by leaving a field out (P0-2). Monotonic
    tightening rules: switches that authorize capability use logical AND,
    switches that add protection use logical OR, modes/decisions take the most
    restrictive value, retention windows take the minimum, and destination
    allowlists are intersected unconditionally.
    """
    allow_names = (
        "allow_original_upload",
        "allow_raw_audio_upload",
        "allow_external_tools",
        "allow_unapproved_destinations",
    )
    update: dict[str, Any] = {
        "schema_version": max(effective.schema_version, locked.schema_version),
        "enabled": effective.enabled or locked.enabled,
        "mode": _tightest_mode(effective.mode, locked.mode),
        "default_decision": _tightest_decision(
            effective.default_decision, locked.default_decision
        ),
        "fail_closed": effective.fail_closed or locked.fail_closed,
        "require_authorization": (
            effective.require_authorization or locked.require_authorization
        ),
        "require_independent_validation": (
            effective.require_independent_validation
            or locked.require_independent_validation
        ),
        "org_policy_locked_failure": (
            effective.org_policy_locked_failure or locked.org_policy_locked_failure
        ),
        "watermark_attenuation": _tightest_watermark_attenuation(
            effective.watermark_attenuation, locked.watermark_attenuation
        ),
        "processing_profile": _tightest_processing_profile(
            effective.processing_profile, locked.processing_profile
        ),
    }
    for name in allow_names:
        update[name] = bool(getattr(effective, name)) and bool(getattr(locked, name))

    update["approved_destinations"] = _intersect_destinations(
        [list(effective.approved_destinations), list(locked.approved_destinations)]
    )

    checks_data = effective.checks.model_dump()
    locked_checks = locked.checks.model_dump()
    update["checks"] = PrivacyChecksConfig.model_validate(
        {name: bool(value) or bool(locked_checks.get(name)) for name, value in checks_data.items()}
    )

    update["pseudonymization"] = PrivacyPseudonymizationConfig(
        enabled=effective.pseudonymization.enabled or locked.pseudonymization.enabled,
        mapping_local_only=(
            effective.pseudonymization.mapping_local_only
            or locked.pseudonymization.mapping_local_only
        ),
        encrypt_at_rest=(
            effective.pseudonymization.encrypt_at_rest
            or locked.pseudonymization.encrypt_at_rest
        ),
        allow_persistent=(
            effective.pseudonymization.allow_persistent
            and locked.pseudonymization.allow_persistent
        ),
        mapping_scope=(
            "job"
            if "job"
            in {
                effective.pseudonymization.mapping_scope,
                locked.pseudonymization.mapping_scope,
            }
            else "collection"
        ),
    )
    update["projection"] = PrivacyProjectionConfig(
        structured_first=(
            effective.projection.structured_first or locked.projection.structured_first
        ),
        allow_authorized_figure_crops=(
            effective.projection.allow_authorized_figure_crops
            and locked.projection.allow_authorized_figure_crops
        ),
        max_figure_crops_per_batch=min(
            effective.projection.max_figure_crops_per_batch,
            locked.projection.max_figure_crops_per_batch,
        ),
        min_body_retention_ratio=max(
            effective.projection.min_body_retention_ratio,
            locked.projection.min_body_retention_ratio,
        ),
    )
    update["audit"] = PrivacyAuditConfig(
        enabled=effective.audit.enabled or locked.audit.enabled,
        redact_secrets=effective.audit.redact_secrets or locked.audit.redact_secrets,
        include_raw_content=(
            effective.audit.include_raw_content and locked.audit.include_raw_content
        ),
        max_text_chars=min(
            effective.audit.max_text_chars, locked.audit.max_text_chars
        ),
    )
    update["retention"] = PrivacyRetentionConfig(
        z0_retention_days=min(
            effective.retention.z0_retention_days, locked.retention.z0_retention_days
        ),
        z1_retention_days=min(
            effective.retention.z1_retention_days, locked.retention.z1_retention_days
        ),
        keep_audit_events=(
            effective.retention.keep_audit_events or locked.retention.keep_audit_events
        ),
    )
    update["proxy"] = _tighten_proxy_policy(effective.proxy, locked.proxy)
    update["semantic"] = _tighten_semantic_policy(effective.semantic, locked.semantic)
    return _clamp_non_media_profile_flags(effective.model_copy(update=update))


_PROXY_MERGE_FIELDS: tuple[str, ...] = (
    "mode",
    "proxy_url",
    "require_tls_proxy",
    "allow_loopback_http_proxy",
    "allowed_proxy_hosts",
    "proxy_hosts_locked_empty",
    "ca_bundle_path",
)


def _merge_proxy_configs(
    state: PrivacyProxyTrustConfig,
    layer: PrivacyProxyTrustConfig,
    seen: dict[str, bool],
) -> PrivacyProxyTrustConfig:
    """Merge one explicit proxy layer with cross-layer seen tracking (monotonic)."""
    fields = layer.model_fields_set
    if not fields:
        return state
    data = state.model_dump()
    if "mode" in fields:
        data["mode"] = (
            layer.mode if not seen["mode"] else _tightest_proxy_mode(state.mode, layer.mode)
        )
    if "proxy_url" in fields and layer.proxy_url is not None:
        data["proxy_url"] = layer.proxy_url
    if "require_tls_proxy" in fields:
        data["require_tls_proxy"] = (
            (bool(state.require_tls_proxy) or layer.require_tls_proxy)
            if seen["require_tls_proxy"]
            else layer.require_tls_proxy
        )
    if "allow_loopback_http_proxy" in fields:
        data["allow_loopback_http_proxy"] = (
            (bool(state.allow_loopback_http_proxy) and layer.allow_loopback_http_proxy)
            if seen["allow_loopback_http_proxy"]
            else layer.allow_loopback_http_proxy
        )
    if "allowed_proxy_hosts" in fields:
        if not seen["allowed_proxy_hosts"]:
            data["allowed_proxy_hosts"] = list(layer.allowed_proxy_hosts)
            data["proxy_hosts_locked_empty"] = layer.proxy_hosts_locked_empty
        else:
            current = list(state.allowed_proxy_hosts)
            incoming = list(layer.allowed_proxy_hosts)
            if current and incoming:
                intersection = sorted(set(current) & set(incoming))
                data["allowed_proxy_hosts"] = intersection
                if not intersection:
                    data["proxy_hosts_locked_empty"] = True
            else:
                data["allowed_proxy_hosts"] = []
                data["proxy_hosts_locked_empty"] = True
    if "proxy_hosts_locked_empty" in fields and layer.proxy_hosts_locked_empty:
        data["proxy_hosts_locked_empty"] = True
        data["allowed_proxy_hosts"] = []
    if "ca_bundle_path" in fields and layer.ca_bundle_path is not None:
        data["ca_bundle_path"] = layer.ca_bundle_path
    for key in fields:
        if key in seen:
            seen[key] = True
    if data["mode"] == "direct_only":
        data["proxy_url"] = None
        data["allowed_proxy_hosts"] = []
        data["allow_loopback_http_proxy"] = False
        data["proxy_hosts_locked_empty"] = False
        data["require_tls_proxy"] = True
    return PrivacyProxyTrustConfig.model_validate(data)


def merge_privacy_configs(layers: list[PrivacyConfig]) -> PrivacyConfig:
    """Merge policy layers low → high with monotonic tightening and set intersection."""
    result = PrivacyConfig()
    destination_layers: list[list[ApprovedDestination]] = []
    allow_names = (
        "allow_original_upload",
        "allow_raw_audio_upload",
        "allow_external_tools",
        "allow_unapproved_destinations",
    )
    allow_seen: dict[str, bool] = {name: False for name in allow_names}
    allow_value: dict[str, bool] = {name: True for name in allow_names}
    nested_seen: dict[tuple[str, str], bool] = {}
    proxy_seen: dict[str, bool] = {name: False for name in _PROXY_MERGE_FIELDS}

    for layer in layers:
        fields = layer.model_fields_set
        if "enabled" in fields or layer.enabled:
            result.enabled = result.enabled or layer.enabled
        if "fail_closed" in fields:
            result.fail_closed = result.fail_closed or layer.fail_closed
        for name in ("require_authorization", "require_independent_validation"):
            if name in fields:
                setattr(result, name, bool(getattr(result, name)) or bool(getattr(layer, name)))
        if "mode" in fields:
            result.mode = _tightest_mode(result.mode, layer.mode)
        if "default_decision" in fields:
            result.default_decision = _tightest_decision(
                result.default_decision, layer.default_decision
            )
        if "schema_version" in fields:
            result.schema_version = max(result.schema_version, layer.schema_version)
        if "org_policy_locked_failure" in fields:
            result.org_policy_locked_failure = (
                result.org_policy_locked_failure or layer.org_policy_locked_failure
            )
        if "watermark_attenuation" in fields:
            result.watermark_attenuation = _tightest_watermark_attenuation(
                result.watermark_attenuation, layer.watermark_attenuation
            )
        if "processing_profile" in fields:
            result.processing_profile = _tightest_processing_profile(
                result.processing_profile, layer.processing_profile
            )
        for name in allow_names:
            if name in fields:
                allow_seen[name] = True
                allow_value[name] = allow_value[name] and bool(getattr(layer, name))
        if "approved_destinations" in fields:
            destination_layers.append(list(layer.approved_destinations))
        for name, model in (
            ("checks", PrivacyChecksConfig),
            ("pseudonymization", PrivacyPseudonymizationConfig),
            ("projection", PrivacyProjectionConfig),
            ("audit", PrivacyAuditConfig),
            ("retention", PrivacyRetentionConfig),
        ):
            if name in fields:
                nested = _merge_nested_config(
                    getattr(result, name),
                    getattr(layer, name),
                    section=name,
                    seen=nested_seen,
                )
                setattr(result, name, model.model_validate(nested.model_dump()))
        if "proxy" in fields:
            result.proxy = _merge_proxy_configs(result.proxy, layer.proxy, proxy_seen)
        if "semantic" in fields:
            result.semantic = _tighten_semantic_policy(layer.semantic, result.semantic)

    for name in allow_names:
        setattr(result, name, allow_value[name] if allow_seen[name] else False)
    if destination_layers:
        result.approved_destinations = _intersect_destinations(destination_layers)
    return _clamp_non_media_profile_flags(result)


ORG_POLICY_ENV_VAR = "VIDEO_SCRIBE_ORG_POLICY_PATH"
_DEFAULT_ORG_POLICY_NAME = "org_policy.yaml"


def org_policy_readonly_path() -> Path:
    """Return the OS-level read-only organization policy location (never from ``.env``).

    On Windows this asks the shell for the machine-wide ``CSIDL_COMMON_APPDATA``
    folder (``SHGetFolderPathW``). ``PROGRAMDATA`` is deliberately not consulted:
    a user-controlled environment variable must not be able to redirect the
    read-only trust anchor.
    """
    if os.name == "nt":
        base = os.environ.get("SystemDrive", "C:") + r"\ProgramData"
        try:
            import ctypes

            windll = getattr(ctypes, "windll", None)
            if windll is not None:
                buffer = ctypes.create_unicode_buffer(260)
                result = windll.shell32.SHGetFolderPathW(0, 0x0023, 0, 0, buffer)
                if result == 0 and buffer.value:
                    base = buffer.value
        except Exception:
            base = os.environ.get("SystemDrive", "C:") + r"\ProgramData"
        return Path(base) / "VideoScribe" / _DEFAULT_ORG_POLICY_NAME
    return Path("/etc/video-scribe") / _DEFAULT_ORG_POLICY_NAME


def resolve_org_policy_path(
    org_policy_path: Path | None = None,
) -> tuple[Path | None, bool]:
    """Resolve the org-policy path and whether it was explicitly requested.

    Priority: function argument > system read-only path (when it exists) > the
    explicit OS environment variable (``os.environ`` only, never ``.env``).
    """
    if org_policy_path is not None:
        return Path(org_policy_path), True
    system_path = org_policy_readonly_path()
    if system_path.is_file():
        return system_path, True
    env_value = os.environ.get(ORG_POLICY_ENV_VAR, "").strip()
    if env_value:
        return Path(env_value).expanduser(), True
    return None, False


def _load_privacy_document(path: Path) -> PrivacyConfig:
    """Load a privacy policy YAML, accepting either a bare policy or a ``privacy:`` key."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Privacy policy {path} must be a YAML mapping")
    payload = raw.get("privacy", raw)
    if not isinstance(payload, dict):
        raise ValueError(f"Privacy policy {path} 'privacy' key must be a mapping")
    return PrivacyConfig.model_validate(payload)


def _fail_closed_privacy_config() -> PrivacyConfig:
    """Fail-closed policy applied when an explicit org policy is corrupt/unreadable."""
    return PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.OFFLINE,
        default_decision=PrivacyDecision.BLOCK,
        fail_closed=True,
        require_authorization=True,
        require_independent_validation=True,
        allow_original_upload=False,
        allow_raw_audio_upload=False,
        allow_external_tools=False,
        allow_unapproved_destinations=False,
        approved_destinations=[],
        processing_profile=ProcessingProfile.LOCAL_ONLY,
        org_policy_locked_failure=True,
    )


class AppConfig(BaseModel):
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    recognition: RecognitionConfig = Field(default_factory=RecognitionConfig)
    stitching: StitchingConfig = Field(default_factory=StitchingConfig)
    export: ExportConfig = Field(default_factory=ExportConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)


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
    privacy_overrides: Mapping[str, Any] | None = None,
    privacy_policy_path: Path | None = None,
    org_policy_path: Path | None = None,
) -> AppConfig:
    """Load default YAML, Studio settings, user YAML, environment, then CLI overrides.

    Precedence (highest first): CLI ``recognition_overrides``, environment
    (``VIDEO_SCRIBE_*`` + local ``.env``), explicit ``--config`` YAML, discovered
    Studio settings (``studio_settings.json`` + ``studio.env``), bundled
    ``config/default.yaml``. Provider presets are applied between the default YAML
    and the user YAML so a local preset never inherits the default cloud base URL
    or model.

    Privacy policy layers (lowest to highest) are: privacy default, user YAML,
    explicit ``--privacy-policy`` YAML, CLI/API overrides, then the reserved
    organization policy (system read-only path, or ``VIDEO_SCRIBE_ORG_POLICY_PATH``
    read from ``os.environ`` only). Layers merge with monotonic tightening and
    whitelist intersection; a corrupt explicit org policy fails closed.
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

    user_privacy = user_data.get("privacy")
    default_privacy = default_data.get("privacy")
    privacy_layers: list[PrivacyConfig] = [PrivacyConfig()]
    if isinstance(default_privacy, dict):
        privacy_layers.append(PrivacyConfig.model_validate(default_privacy))
    if isinstance(user_privacy, dict):
        privacy_layers.append(PrivacyConfig.model_validate(user_privacy))
    if privacy_policy_path is not None:
        if not Path(privacy_policy_path).exists():
            raise FileNotFoundError(f"Privacy policy not found: {privacy_policy_path}")
        privacy_layers.append(_load_privacy_document(Path(privacy_policy_path)))
    if privacy_overrides:
        privacy_layers.append(PrivacyConfig.model_validate(dict(privacy_overrides)))
    merged_privacy = merge_privacy_configs(privacy_layers)
    from video_scribe.privacy.governance import load_active_org_policy_with_status

    org_locked, org_status = load_active_org_policy_with_status(org_policy_path)
    if org_status.locked_failure:
        merged_privacy = _fail_closed_privacy_config()
    elif org_locked is not None:
        merged_privacy = tighten_with_org_policy(merged_privacy, org_locked)
    data["privacy"] = merged_privacy.model_dump(mode="json")

    app = AppConfig.model_validate(data)
    return app.model_copy(update={"privacy": merged_privacy})

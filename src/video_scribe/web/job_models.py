"""Shared job constants, exceptions, record model, and submission payload parsers."""

from __future__ import annotations

import inspect
import os
import re
import threading
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from video_scribe.batch import SUPPORTED_VIDEO_EXTENSIONS
from video_scribe.cancellation import JobCancelledError
from video_scribe.config import (
    PROVIDER_PRESETS,
    RecognitionConfig,
    resolve_provider_or_preset,
)
from video_scribe.export.registry import artifact_mime_map
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES
from video_scribe.ingest.images import (
    ALL_IMAGE_EXTENSIONS,
    ImageSortMode,
    _natural_key,
    discover_images,
)
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.pipeline import PipelineError, _plain_job_dir_name
from video_scribe.presets import resolve_provider_or_preset as _resolve_preset_alias
from video_scribe.recognition.openai_vlm import is_local_endpoint
from video_scribe.schemas.export import ExportFormat

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_JSON_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_PREVIEW_BYTES = 200 * 1024  # 200 KiB
UPLOAD_CHUNK_SIZE = 64 * 1024  # 64 KiB
MAX_FILES_PER_UPLOAD = 2000
MAX_TOTAL_UPLOADS = 10000
MAX_JOB_LOGS = 300
MAX_FILENAME_STEM_LEN = 160

_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*]+')
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)

_FORBIDDEN_JOB_FILES: frozenset[str] = frozenset(
    {
        "state.db",
        "state.db-wal",
        "state.db-shm",
        "manifest.json",
        "review.json",
        "merged_document.json",
        "stitch_decisions.json",
        "batches_plan.json",
        "image_sources.json",
        "asr_transcript.json",
        "revision_history.json",
        "revision_plan.json",
        "revision_cache.json",
        "frame_selection.json",
        "export_artifacts.json",
        "privacy",
    }
)
_ARTIFACT_MIME_OVERRIDES: dict[str, str] = dict(artifact_mime_map())

_SUPPORTED_SOURCE_KINDS: frozenset[str] = frozenset(
    {"auto", "video", "images", "batch_collection"}
)
_SUPPORTED_SUBTITLE_MODES: frozenset[str] = frozenset({"off", "auto"})
_SUPPORTED_REVISION_MODES: frozenset[str] = frozenset(
    {"plan_only", "apply_patch", "vlm"}
)

JobLane = Literal["light", "heavy"]


class JobBusyError(RuntimeError):
    """Raised when a job cannot be revised while queued or running."""


class UnsupportedRevisionTargetError(ValueError):
    """Raised when attempting whole-collection revision on a batch collection."""


class RevisionNotFoundError(FileNotFoundError):
    """Raised when a revision target job or merged document does not exist."""


class AINotReadyError(RuntimeError):
    """Raised when an AI-consuming action is requested before AI is configured."""


class IdempotencyConflictError(RuntimeError):
    """Raised when an Idempotency-Key is reused with a different request payload."""


class FormatUnavailableError(ValueError):
    """Raised when a requested export format lacks a required local capability."""

    def __init__(self, fmt: str, reason_key: str) -> None:
        super().__init__(f"Format {fmt!r} unavailable ({reason_key})")
        self.fmt = fmt
        self.reason_key = reason_key


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _collect_known_secrets(*extra: str) -> list[str]:
    candidates: list[str] = []
    for item in extra:
        cleaned = (item or "").strip()
        if cleaned:
            candidates.append(cleaned)
    for env_key in ("VIDEO_SCRIBE_VLM_API_KEY", "OPENAI_API_KEY"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(val)
    return list(dict.fromkeys(candidates))


def _redact_text(text: str | None, secrets_list: Sequence[str]) -> str | None:
    if text is None:
        return None
    return redact_secrets(text, secrets_list)


def _validate_studio_job_id(raw: str) -> str:
    """Validate a Studio job id as a plain, non-hidden, non-reserved directory name."""
    name = _plain_job_dir_name(raw)
    if name.startswith(".") or name == "_uploads" or ":" in name:
        raise PipelineError(f"Unsafe job id {raw!r}: reserved or hidden name")
    stem = name.partition(".")[0].casefold()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise PipelineError(f"Unsafe job id {raw!r}: reserved device name")
    return name


def _sanitize_upload_filename(
    raw_header: str,
    *,
    supported_video_extensions: frozenset[str],
    all_image_extensions: frozenset[str],
) -> tuple[str, str]:
    """Percent-decode, sanitize, and allowlist-check ``X-VS-Filename``."""
    from urllib.parse import unquote

    decoded = unquote(raw_header, encoding="utf-8", errors="replace")
    base = decoded.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _CONTROL_CHARS_RE.sub("", base)
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError("Invalid filename")

    path_obj = Path(cleaned)
    ext = path_obj.suffix.lower()
    stem = path_obj.stem.strip(" .")
    if not stem or not ext:
        raise ValueError("Filename must include a non-empty stem and extension")

    if ext in supported_video_extensions:
        kind = "video"
    elif ext in all_image_extensions:
        kind = "image"
    else:
        raise ValueError(f"Unsupported file extension {ext!r}")

    if stem.casefold() in _WINDOWS_RESERVED_STEMS:
        stem = f"{stem}_file"
    if len(stem) > MAX_FILENAME_STEM_LEN:
        stem = stem[:MAX_FILENAME_STEM_LEN].rstrip(" .") or "upload"

    return f"{stem}{ext}", kind


def _is_allowlisted_artifact_name(filename: str) -> bool:
    """Return True only for flat, non-state exported document artifacts."""
    if (
        not filename
        or "\x00" in filename
        or "/" in filename
        or "\\" in filename
        or ":" in filename
    ):
        return False
    if filename in {".", ".."}:
        return False
    lowered = filename.lower()
    if lowered in _FORBIDDEN_JOB_FILES:
        return False
    if lowered in {"provenance.json", "collection_provenance.json"}:
        return True
    return lowered.endswith(
        (".md", ".docx", ".pdf", "_obsidian.zip", "_notion.zip", ".ir.json")
    )


def _declares_keyword(func: Callable[..., Any], name: str) -> bool:
    """True only when ``func`` declares ``name`` explicitly (not via ``**kwargs``)."""
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters


def _artifact_kind(filename: str) -> str:
    lowered = filename.lower()
    if lowered.endswith(".md"):
        return "md"
    if lowered.endswith(".docx"):
        return "docx"
    if lowered.endswith(".pdf"):
        return "pdf"
    if lowered.endswith("_obsidian.zip"):
        return "obsidian"
    if lowered.endswith("_notion.zip"):
        return "notion"
    if lowered.endswith(".ir.json"):
        return "json"
    if lowered in {"provenance.json", "collection_provenance.json"}:
        return "provenance"
    return "file"


def _has_studio_outputs(directory: Path) -> bool:
    """True when ``directory`` contains an inspection report or allowlisted artifact."""
    if not directory.is_dir():
        return False
    if (directory / "inspection_report.html").is_file():
        return True
    try:
        for entry in directory.iterdir():
            if entry.is_file() and _is_allowlisted_artifact_name(entry.name):
                return True
    except OSError:
        return False
    return False


def _truncate_utf8_text(text: str, max_bytes: int = MAX_PREVIEW_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _infer_stage_from_progress(message: str, current: str) -> str:
    lowered = message.lower()
    if "stage 1" in lowered or "probing" in lowered or "scanning" in lowered:
        return "scan"
    if "ingesting" in lowered:
        return "extract_frames"
    if "stage 3" in lowered or "[batch " in lowered:
        return "recognize"
    if "stage 4" in lowered or "stitch" in lowered:
        return "stitch"
    if "stage 5" in lowered or "export" in lowered:
        return "export"
    if "revis" in lowered:
        return "revise"
    if "done:" in lowered:
        return "done"
    return current


def _norm_url(value: str | None) -> str:
    return str(value or "").strip().rstrip("/").lower()


def apply_recognition_overrides(
    base: RecognitionConfig,
    *,
    provider: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    apply_env_fallback: bool = False,
) -> RecognitionConfig:
    """Apply provider/endpoint overrides with strict cross-endpoint API key isolation."""
    rec = base
    req_provider = (
        provider.strip().lower()
        if isinstance(provider, str) and provider.strip()
        else None
    )
    req_base_url = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
    req_model = model.strip() if isinstance(model, str) and model.strip() else None
    req_api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None

    if req_provider:
        try:
            resolved = resolve_provider_or_preset(req_provider)
        except ValueError as exc:
            raise ValueError(f"Invalid provider {req_provider!r}") from exc
        provider_changed = resolved.provider != rec.provider
        cloud_alias = (
            resolved.preset_id is not None
            and resolved.preset_id not in PROVIDER_PRESETS
        )
        effective_base = (
            req_base_url
            or (resolved.base_url if cloud_alias and resolved.base_url else None)
            or (
                str(PROVIDER_PRESETS[resolved.provider]["base_url"])
                if provider_changed
                else rec.base_url
            )
        )
        effective_model = (
            req_model
            or (resolved.model if cloud_alias and resolved.model else None)
            or (
                str(PROVIDER_PRESETS[resolved.provider]["model"])
                if provider_changed
                else rec.model
            )
        )
        same_target = not provider_changed and _norm_url(effective_base) == _norm_url(rec.base_url)
        rec_data: dict[str, Any] = {
            "provider": resolved.provider,
            "base_url": effective_base,
            "model": effective_model,
        }
        if req_api_key:
            rec_data["api_key"] = req_api_key
        if same_target:
            rec = RecognitionConfig.model_validate({**rec.model_dump(), **rec_data})
        else:
            rec = RecognitionConfig.model_validate(rec_data)
    else:
        updates: dict[str, Any] = {}
        if req_base_url:
            updates["base_url"] = req_base_url
        if req_model:
            updates["model"] = req_model
        if req_api_key:
            updates["api_key"] = req_api_key
        elif req_base_url and _norm_url(req_base_url) != _norm_url(rec.base_url):
            updates["api_key"] = ""
        if updates:
            rec = rec.model_copy(update=updates)

    if apply_env_fallback and not (rec.api_key or "").strip():
        env_key = os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "").strip()
        if not env_key and rec.provider != "sidecar" and not is_local_endpoint(rec.base_url):
            env_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if env_key:
            rec = rec.model_copy(update={"api_key": env_key})
    return rec


def parse_sort_mode(raw_sort: Any) -> ImageSortMode:
    """Validate and narrow a photo sequence sort mode string to ``ImageSortMode``."""
    sort_mode = str(raw_sort or "auto").strip().lower()
    if sort_mode == "auto":
        return "auto"
    if sort_mode == "natural":
        return "natural"
    if sort_mode == "input":
        return "input"
    if sort_mode == "mtime":
        return "mtime"
    if sort_mode == "exif":
        return "exif"
    raise ValueError(f"Invalid sort_mode {sort_mode!r}")


def parse_export_formats_list(raw_formats: Any) -> list[ExportFormat]:
    """Parse a non-empty list of export format names into ``ExportFormat``."""
    if not isinstance(raw_formats, list) or not raw_formats:
        raise ValueError("'formats' must be a non-empty list")
    parsed: list[ExportFormat] = []
    for item in raw_formats:
        try:
            parsed.append(ExportFormat(str(item).strip().lower()))
        except ValueError as exc:
            raise ValueError(f"Invalid export format {item!r}") from exc
    return parsed


def parse_common_job_options(
    payload: dict[str, Any], default_lang: str
) -> dict[str, Any]:
    """Validate shared formats, language, enhance mode, and provider overrides."""
    raw_formats = payload.get("formats")
    parsed_formats = (
        parse_export_formats_list(raw_formats) if raw_formats is not None else None
    )

    lang_raw = str(payload.get("lang") or default_lang).strip().lower().split("-", 1)[0]
    if lang_raw not in SUPPORTED_REPORT_LOCALES:
        raise ValueError(f"Unsupported report language {lang_raw!r}")

    enhance_val = payload.get("enhance")
    enhance: str | None = None
    if enhance_val is not None and str(enhance_val).strip():
        enhance = str(enhance_val).strip().lower()
        if enhance not in {"auto", "on", "off"}:
            raise ValueError(f"Invalid enhance mode {enhance!r}")

    provider_val = payload.get("provider")
    provider: str | None = None
    if provider_val is not None and str(provider_val).strip():
        raw_provider = str(provider_val).strip().lower()
        try:
            resolved_provider = _resolve_preset_alias(raw_provider)
        except ValueError as exc:
            raise ValueError(f"Invalid provider {raw_provider!r}") from exc
        provider = resolved_provider.preset_id or resolved_provider.provider

    base_url = (
        str(payload["base_url"]).strip()
        if isinstance(payload.get("base_url"), str) and payload["base_url"].strip()
        else None
    )
    model = (
        str(payload["model"]).strip()
        if isinstance(payload.get("model"), str) and payload["model"].strip()
        else None
    )
    api_key = (
        str(payload["api_key"]).strip()
        if isinstance(payload.get("api_key"), str) and payload["api_key"].strip()
        else None
    )
    watermark = str(payload.get("watermark_attenuation") or "").strip().lower() or None
    if watermark is not None and watermark not in {"off", "auto", "on"}:
        raise ValueError(f"Invalid watermark attenuation {watermark!r}")
    options = {
        "formats": parsed_formats,
        "lang": lang_raw,
        "enhance": enhance,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "watermark_attenuation": watermark,
    }
    for _key in ("privacy_mode", "privacy_policy", "processing_profile"):
        options[_key] = payload.get(_key)
    return options


def _resolve_batch_collection_source(
    merged_payload: dict[str, Any], raw_source_path: str
) -> tuple[str, list[Path], str, dict[str, Any]]:
    raw_path_str = raw_source_path.strip()
    if "\x00" in raw_path_str:
        raise ValueError("Invalid source_path")
    src = Path(raw_path_str)
    if not src.exists() or not src.is_dir():
        raise ValueError(f"Batch collection directory not found: {src}")
    batch_title = (
        merged_payload["title"].strip()
        if isinstance(merged_payload.get("title"), str) and merged_payload["title"].strip()
        else None
    )
    subtitles_mode = str(merged_payload.get("subtitles") or "off").strip().lower()
    if subtitles_mode not in _SUPPORTED_SUBTITLE_MODES:
        raise ValueError(f"Invalid subtitles mode {subtitles_mode!r}; use off or auto")
    asr_model = (
        merged_payload["asr_model"].strip()
        if isinstance(merged_payload.get("asr_model"), str)
        and merged_payload["asr_model"].strip()
        else None
    )
    extra = {
        "title": batch_title,
        "subtitles": subtitles_mode,
        "asr_model": asr_model,
        "include_toc": bool(merged_payload.get("include_toc", True)),
        "continue_on_error": bool(merged_payload.get("continue_on_error", False)),
    }
    return "batch_collection", [src], batch_title or f"{src.name} (batch)", extra


def _resolve_upload_source(
    raw_upload_id: str, uploads_root: Path
) -> tuple[str, list[Path], str]:
    upload_id = raw_upload_id.strip()
    if not _UPLOAD_ID_RE.fullmatch(upload_id):
        raise ValueError("Invalid upload_id")
    upload_dir = (uploads_root / upload_id).resolve()
    if not upload_dir.is_relative_to(uploads_root) or not upload_dir.is_dir():
        raise ValueError(f"Upload session not found: {upload_id}")
    files = sorted(
        (
            p
            for p in upload_dir.iterdir()
            if p.is_file()
            and not p.name.startswith(".")
            and not p.name.endswith(".part")
        ),
        key=lambda p: _natural_key(p.name),
    )
    videos = [p for p in files if p.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS]
    images = [p for p in files if p.suffix.lower() in ALL_IMAGE_EXTENSIONS]
    if videos and images:
        raise ValueError("Upload session mixes videos and images; submit one type per job")
    if len(videos) > 1:
        raise ValueError("Upload session contains multiple videos; submit one video per job")
    if videos:
        return "video", [videos[0]], videos[0].name
    if images:
        return "images", images, f"{len(images)} image(s) ({images[0].name})"
    raise ValueError(f"No supported video or image files in upload {upload_id}")


def _resolve_paths_source(raw_source_paths: list[Any]) -> tuple[str, list[Path], str]:
    resolved_list: list[Path] = []
    for item in raw_source_paths:
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise ValueError("Invalid source_paths entry")
        p = Path(item.strip())
        if not p.is_file():
            raise ValueError(f"Source path not found: {p}")
        resolved_list.append(p)
    videos = [p for p in resolved_list if p.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS]
    images = [p for p in resolved_list if p.suffix.lower() in ALL_IMAGE_EXTENSIONS]
    if videos and images:
        raise ValueError("Cannot mix videos and images in source paths")
    if len(videos) > 1:
        raise ValueError("Use a directory with batch_collection for multiple videos")
    if videos:
        return "video", [videos[0]], videos[0].name
    if images:
        return "images", images, f"{len(images)} image(s) ({images[0].name})"
    raise ValueError("No supported video or image files in source_paths")


def _resolve_single_path_source(
    raw_source_path: str, sort_mode: ImageSortMode, recursive: bool
) -> tuple[str, list[Path], str]:
    raw_path_str = raw_source_path.strip()
    if "\x00" in raw_path_str:
        raise ValueError("Invalid source_path")
    src = Path(raw_path_str)
    if src.is_file():
        ext = src.suffix.lower()
        if ext in SUPPORTED_VIDEO_EXTENSIONS:
            return "video", [src], src.name
        if ext in ALL_IMAGE_EXTENSIONS:
            return "images", [src], src.name
        raise ValueError(f"Unsupported source file type: {ext!r}")
    if src.is_dir():
        discovered, _eff = discover_images([src], sort_mode=sort_mode, recursive=recursive)
        if not discovered:
            raise ValueError(f"No supported images found in directory: {src}")
        return "images", [src], f"{src.name} ({len(discovered)} images)"
    raise ValueError(f"Source path not found: {src}")


def resolve_submission_source(
    merged_payload: dict[str, Any],
    raw_source_kind: str,
    uploads_root: Path,
    sort_mode: ImageSortMode,
    recursive: bool,
) -> tuple[str, list[Path], str, dict[str, Any]]:
    """Resolve upload/path inputs into ``(source_kind, source_inputs, display, batch_opts)``."""
    src_obj = merged_payload.get("source")
    raw_upload_id = merged_payload.get("upload_id")
    raw_source_path = merged_payload.get("source_path")
    raw_source_paths = (
        merged_payload.get("source_paths")
        if merged_payload.get("source_paths") is not None
        else merged_payload.get("paths")
    )
    if isinstance(src_obj, dict):
        if raw_upload_id is None and src_obj.get("upload_id") is not None:
            raw_upload_id = src_obj.get("upload_id")
        if raw_source_path is None and src_obj.get("path") is not None:
            raw_source_path = src_obj.get("path")
        if raw_source_paths is None and src_obj.get("paths") is not None:
            raw_source_paths = src_obj.get("paths")

    has_upload = isinstance(raw_upload_id, str) and bool(raw_upload_id.strip())
    has_source = isinstance(raw_source_path, str) and bool(raw_source_path.strip())
    has_paths = isinstance(raw_source_paths, list) and len(raw_source_paths) > 0
    if raw_source_kind == "batch_collection":
        if has_upload or not has_source:
            raise ValueError("batch_collection requires a local directory 'source_path'")
        return _resolve_batch_collection_source(merged_payload, str(raw_source_path))
    if sum((has_upload, has_source, has_paths)) != 1:
        raise ValueError("Provide exactly one of 'upload_id' or 'source_path'")

    batch_defaults: dict[str, Any] = {
        "title": None,
        "subtitles": "off",
        "asr_model": None,
        "include_toc": True,
        "continue_on_error": False,
    }
    if has_upload:
        kind, inputs, display = _resolve_upload_source(str(raw_upload_id), uploads_root)
    elif has_paths:
        assert isinstance(raw_source_paths, list)
        kind, inputs, display = _resolve_paths_source(raw_source_paths)
    else:
        kind, inputs, display = _resolve_single_path_source(
            str(raw_source_path), sort_mode, recursive
        )
    return kind, inputs, display, batch_defaults


def _resolve_contained_child(root: Path, child_name: str, label: str) -> Path:
    """Resolve ``root/child_name`` twice so Windows 8.3 short-path flips settle."""
    for _ in range(2):
        resolved_root = root.resolve()
        child = (resolved_root / child_name).resolve()
        if child.is_relative_to(resolved_root):
            return child
    raise PipelineError(f"Job {label} directory escapes {label}_root: {child_name!r}")


def resolve_job_dirs(
    work_root: Path, output_root: Path, job_id: str
) -> tuple[Path, Path, Path | None]:
    """Validate ``job_id`` and resolve work, studio-output, and effective output dirs."""
    validated = _validate_studio_job_id(job_id)
    # Re-resolve roots on each pass so Windows 8.3 short paths (e.g. RUNNER~1)
    # match freshly created child directories resolved via GetFinalPathNameByHandleW.
    work_dir = _resolve_contained_child(work_root, validated, "work")
    studio_out = _resolve_contained_child(output_root, validated, "output")

    legacy_out = (work_dir / "output").resolve()
    if _has_studio_outputs(studio_out):
        effective: Path | None = studio_out
    elif _has_studio_outputs(legacy_out):
        effective = legacy_out
    elif studio_out.is_dir():
        effective = studio_out
    elif legacy_out.is_dir():
        effective = legacy_out
    else:
        effective = None
    return work_dir, studio_out, effective


def choose_unique_upload_target(
    upload_dir: Path, sanitized_filename: str, inflight_uploads: set[Path]
) -> tuple[Path, str]:
    """Select a collision-free destination path inside ``upload_dir``."""
    stem, ext = Path(sanitized_filename).stem, Path(sanitized_filename).suffix
    candidate_name, counter = sanitized_filename, 2
    while True:
        target = (upload_dir / candidate_name).resolve()
        if not target.is_relative_to(upload_dir):
            raise ValueError("Upload file escapes upload directory")
        if not target.exists() and target not in inflight_uploads:
            return target, candidate_name
        candidate_name = f"{stem}_{counter}{ext}"
        counter += 1


@dataclass(slots=True)
class StudioJobRecord:
    """In-memory state for a Web Studio extraction job."""

    job_id: str
    source_kind: str
    source_display: str
    source_inputs: list[Path]
    work_dir: Path
    output_dir: Path
    status: str = "queued"
    stage: str = "queued"
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    error: str | None = None
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_JOB_LOGS))
    options: dict[str, Any] = field(default_factory=dict)
    known_secrets: tuple[str, ...] = ()
    active_run_id: str | None = None
    lane: JobLane = "heavy"

    def append_log(self, message: str) -> None:
        safe = _redact_text(message, self.known_secrets) or ""
        self.logs.append(safe)
        self.stage = _infer_stage_from_progress(safe, self.stage)
        self.updated_at = _utc_now_iso()

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source_kind": self.source_kind,
            "source_display": self.source_display,
            "status": self.status,
            "stage": self.stage,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error": _redact_text(self.error, self.known_secrets),
            "historical": False,
            "lane": self.lane,
        }

    def to_detail_snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source_kind": self.source_kind,
            "source_display": self.source_display,
            "status": self.status,
            "stage": self.stage,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "logs": list(self.logs),
            "error": _redact_text(self.error, self.known_secrets),
            "lane": self.lane,
        }


def classify_job_lane(source_kind: str, options: Mapping[str, Any]) -> JobLane:
    """Route fast interactive work to the light lane and heavy extractions to the heavy lane."""
    if source_kind == "batch_collection":
        return "heavy"
    operation = str(options.get("operation") or "extract")
    if operation in {"revise_patch", "revise_vlm"}:
        return "light"
    if operation == "extract" and options.get("action") == "scan":
        return "light"
    return "heavy"


def pop_next_runnable_job_id(
    queue: deque[str],
    jobs: Mapping[str, StudioJobRecord],
    running_job_ids: set[str],
) -> str | None:
    """Pop the first queued id not already running (non head-of-line blocking)."""
    index = 0
    while index < len(queue):
        job_id = queue[index]
        record = jobs.get(job_id)
        if record is None or record.status != "queued":
            del queue[index]
            continue
        if job_id in running_job_ids:
            index += 1
            continue
        del queue[index]
        return job_id
    return None


def remove_all_from_queue(queue: deque[str], job_id: str) -> int:
    """Remove every occurrence of ``job_id`` from ``queue`` and return the count."""
    removed = 0
    for _ in range(len(queue)):
        item = queue.popleft()
        if item == job_id:
            removed += 1
        else:
            queue.append(item)
    return removed


def drain_queued_jobs_for_shutdown(
    queues: Sequence[deque[str]],
    jobs: Mapping[str, StudioJobRecord],
) -> tuple[list[str], list[Path]]:
    """Cancel every unstarted queued job across all lanes for a bounded shutdown."""
    cancelled: list[str] = []
    patch_paths: list[Path] = []
    for queue in queues:
        while queue:
            job_id = queue.popleft()
            record = jobs.get(job_id)
            if record is None or record.status != "queued":
                continue
            record.status, record.stage = "cancelled", "cancelled"
            record.updated_at = _utc_now_iso()
            record.logs.append("Cancelled during server shutdown")
            raw_patch = record.options.get("patch_path")
            if raw_patch:
                patch_paths.append(Path(raw_patch))
            cancelled.append(job_id)
    return cancelled, patch_paths


def handle_worker_cancelled(
    record: StudioJobRecord,
    run_id: str,
    exc: JobCancelledError,
    lock: threading.Lock,
    reconcile: Callable[[StudioJobRecord], None],
) -> None:
    """Apply a paused/cancelled terminal transition guarded by the run generation."""
    reconcile_cancelled = False
    with lock:
        if record.active_run_id == run_id:
            if record.status != "cancelled":
                record.status = "paused" if exc.reason == "paused" else "cancelled"
            record.stage, record.error, record.updated_at = record.status, None, _utc_now_iso()
            reconcile_cancelled = record.status == "cancelled"
    if reconcile_cancelled:
        reconcile(record)
    record.append_log(f"Job {record.status}: {exc}")


def handle_worker_failed(
    record: StudioJobRecord,
    run_id: str,
    exc: Exception,
    lock: threading.Lock,
) -> None:
    """Apply a redacted failure transition guarded by the run generation."""
    safe_err = (
        _redact_text(f"{exc.__class__.__name__}: {exc}", record.known_secrets)
        or exc.__class__.__name__
    )
    with lock:
        if record.active_run_id == run_id:
            record.status, record.stage = "failed", "failed"
            record.error, record.updated_at = safe_err[:2000], _utc_now_iso()
    record.append_log(f"Failed: {safe_err[:500]}")


def handle_worker_completed(
    record: StudioJobRecord,
    run_id: str,
    lock: threading.Lock,
    reconcile: Callable[[StudioJobRecord], None],
) -> None:
    """Apply a completed transition guarded by the run generation."""
    reconcile_cancelled, completed_msg = False, False
    with lock:
        if record.active_run_id == run_id and record.status == "cancelled":
            record.stage, record.updated_at = "cancelled", _utc_now_iso()
            reconcile_cancelled = True
        elif record.active_run_id == run_id and record.status == "running":
            record.status, record.stage, record.error = "completed", "done", None
            record.updated_at, completed_msg = _utc_now_iso(), True
    if reconcile_cancelled:
        reconcile(record)
    if completed_msg:
        record.append_log(f"Completed job {record.job_id}")


__all__ = [
    "AINotReadyError",
    "FormatUnavailableError",
    "IdempotencyConflictError",
    "JobBusyError",
    "JobLane",
    "MAX_FILENAME_STEM_LEN",
    "MAX_FILES_PER_UPLOAD",
    "MAX_JOB_LOGS",
    "MAX_JSON_BODY_BYTES",
    "MAX_PREVIEW_BYTES",
    "MAX_TOTAL_UPLOADS",
    "MAX_UPLOAD_BYTES",
    "RevisionNotFoundError",
    "StudioJobRecord",
    "UPLOAD_CHUNK_SIZE",
    "UnsupportedRevisionTargetError",
    "_ARTIFACT_MIME_OVERRIDES",
    "_CONTROL_CHARS_RE",
    "_FORBIDDEN_JOB_FILES",
    "_SUPPORTED_REVISION_MODES",
    "_SUPPORTED_SOURCE_KINDS",
    "_SUPPORTED_SUBTITLE_MODES",
    "_UNSAFE_FILENAME_CHARS_RE",
    "_UPLOAD_ID_RE",
    "_WINDOWS_RESERVED_STEMS",
    "_artifact_kind",
    "_collect_known_secrets",
    "_declares_keyword",
    "_has_studio_outputs",
    "_infer_stage_from_progress",
    "_is_allowlisted_artifact_name",
    "_redact_text",
    "_sanitize_upload_filename",
    "_truncate_utf8_text",
    "_utc_now_iso",
    "_validate_studio_job_id",
    "apply_recognition_overrides",
    "choose_unique_upload_target",
    "classify_job_lane",
    "drain_queued_jobs_for_shutdown",
    "parse_common_job_options",
    "parse_export_formats_list",
    "parse_sort_mode",
    "pop_next_runnable_job_id",
    "remove_all_from_queue",
    "resolve_job_dirs",
    "resolve_submission_source",
]

"""Zero-dependency loopback HTTP server and job manager for Video-Scribe Web Studio."""

from __future__ import annotations

import dataclasses
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from pydantic import ValidationError

from video_scribe import __version__
from video_scribe.batch import SUPPORTED_VIDEO_EXTENSIONS
from video_scribe.config import (
    PROVIDER_NAMES,
    PROVIDER_PRESETS,
    AppConfig,
    RecognitionConfig,
)
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES
from video_scribe.export.review_server import (
    ALLOWED_STATIC_DIRS,
    DEFAULT_POLL_MS,
    MAX_REVIEW_BYTES,
    _atomic_write_json,
    _guess_mime_type,
    _inject_live_config,
    _safe_json_for_script,
)
from video_scribe.ingest.dewarp import DEWARP_MODES
from video_scribe.ingest.images import (
    ALL_IMAGE_EXTENSIONS,
    IMAGE_SORT_MODES,
    _natural_key,
    discover_images,
)
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.pipeline import (
    PipelineError,
    VideoScribePipeline,
    _accepts_keyword,
    _plain_job_dir_name,
)
from video_scribe.recognition.openai_vlm import (
    check_vlm_endpoint,
    is_local_endpoint,
    recognition_is_configured,
)
from video_scribe.revision import (
    ReviewDocument,
    RevisionError,
    RevisionPatch,
    default_review_path,
    extract_actionable_items,
    load_revision_history,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.video import MotionMode

STUDIO_TEMPLATE_PATH = Path(__file__).with_name("templates") / "studio.html"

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
        "revision_history.json",
        "revision_plan.json",
    }
)
_ARTIFACT_MIME_OVERRIDES: dict[str, str] = {
    ".md": "text/markdown; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".json": "application/json; charset=utf-8",
}

_TMP_SEQ_LOCK = threading.Lock()
_TMP_SEQ = 0
_PROTO_POLLUTION_KEYS: frozenset[str] = frozenset(
    {"__proto__", "constructor", "prototype"}
)
_WILDCARD_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", ""})
_SUPPORTED_SOURCE_KINDS: frozenset[str] = frozenset(
    {"auto", "video", "images", "batch_collection"}
)
_SUPPORTED_SUBTITLE_MODES: frozenset[str] = frozenset({"off", "auto"})
_SUPPORTED_REVISION_MODES: frozenset[str] = frozenset(
    {"plan_only", "apply_patch", "vlm"}
)


class JobBusyError(RuntimeError):
    """Raised when a job cannot be revised while queued or running."""


class UnsupportedRevisionTargetError(ValueError):
    """Raised when attempting whole-collection revision on a batch collection."""


class RevisionNotFoundError(FileNotFoundError):
    """Raised when a revision target job or merged document does not exist."""


def _has_unsafe_json_keys(value: Any) -> bool:
    """Iteratively reject prototype-pollution object keys anywhere in a JSON tree."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                if isinstance(key, str) and key in _PROTO_POLLUTION_KEYS:
                    return True
                if isinstance(item, (dict, list)):
                    stack.append(item)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return False


def _next_tmp_seq() -> int:
    global _TMP_SEQ
    with _TMP_SEQ_LOCK:
        _TMP_SEQ += 1
        return _TMP_SEQ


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


def _sanitize_upload_filename(raw_header: str) -> tuple[str, str]:
    """Percent-decode, sanitize, and allowlist-check ``X-VS-Filename``."""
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

    if ext in SUPPORTED_VIDEO_EXTENSIONS:
        kind = "video"
    elif ext in ALL_IMAGE_EXTENSIONS:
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
    if not filename or "\x00" in filename or "/" in filename or "\\" in filename or ":" in filename:
        return False
    if filename in {".", ".."}:
        return False
    lowered = filename.lower()
    if lowered in _FORBIDDEN_JOB_FILES:
        return False
    if lowered in {"provenance.json", "collection_provenance.json"}:
        return True
    return lowered.endswith((".md", ".docx", ".ir.json"))


def _artifact_kind(filename: str) -> str:
    lowered = filename.lower()
    if lowered.endswith(".md"):
        return "md"
    if lowered.endswith(".docx"):
        return "docx"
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
        }


class StudioJobManager:
    """Sequential background worker and read-only job/artifact resolver."""

    def __init__(
        self,
        *,
        base_config: AppConfig | None = None,
        work_root: Path | str = Path("work"),
        output_root: Path | str = Path("output"),
        pipeline_factory: Callable[..., Any] | None = None,
        default_lang: str = "zh",
        max_logs: int = MAX_JOB_LOGS,
    ) -> None:
        self._base_config = base_config if base_config is not None else AppConfig()
        self._work_root = Path(work_root).resolve()
        self._output_root = Path(output_root).resolve()
        self._uploads_root = (self._work_root / "_uploads").resolve()
        self._pipeline_factory = pipeline_factory
        self._default_lang = default_lang if default_lang in SUPPORTED_REPORT_LOCALES else "zh"
        self._max_logs = max(1, int(max_logs))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, StudioJobRecord] = {}
        self._queue: deque[str] = deque()
        self._stopping = False
        self._stopped = False
        self._worker: threading.Thread | None = None

        self._upload_lock = threading.Lock()
        self._review_io_lock = threading.Lock()
        self._inflight_uploads: set[Path] = set()
        self._total_uploaded_files = 0

    @property
    def work_root(self) -> Path:
        return self._work_root

    @property
    def output_root(self) -> Path:
        return self._output_root

    @property
    def uploads_root(self) -> Path:
        return self._uploads_root

    @property
    def is_stopping(self) -> bool:
        with self._lock:
            return self._stopping or self._stopped

    def _ensure_worker_locked(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="vs-studio-worker",
                daemon=True,
            )
            self._worker.start()

    def begin_shutdown(self) -> list[str]:
        """Enter shutdown mode, reject future jobs, and cancel queued unstarted jobs."""
        cancelled: list[str] = []
        patch_paths: list[Path] = []
        with self._cond:
            self._stopping = True
            while self._queue:
                job_id = self._queue.popleft()
                record = self._jobs.get(job_id)
                if record is not None and record.status == "queued":
                    record.status = "cancelled"
                    record.stage = "cancelled"
                    record.updated_at = _utc_now_iso()
                    record.logs.append("Cancelled during server shutdown")
                    raw_patch = record.options.get("patch_path")
                    if raw_patch:
                        patch_paths.append(Path(raw_patch))
                    cancelled.append(job_id)
            self._cond.notify_all()
        for patch_path in patch_paths:
            try:
                patch_path.unlink(missing_ok=True)
            except OSError:
                pass
        return cancelled

    def stop(self, timeout: float = 5.0) -> None:
        """Stop accepting jobs, cancel queued jobs, and join the worker thread."""
        self.begin_shutdown()
        with self._lock:
            worker = self._worker
            self._stopped = True
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=max(0.0, float(timeout)))

    # ------------------------------------------------------------------ uploads
    def validate_upload_id(self, raw_upload_id: str | None) -> str:
        if raw_upload_id is None or not raw_upload_id.strip():
            upload_id = f"up_{secrets.token_hex(8)}"
        else:
            upload_id = raw_upload_id.strip()
            if not _UPLOAD_ID_RE.fullmatch(upload_id):
                raise ValueError("Invalid X-VS-Upload-Id")
        candidate = (self._uploads_root / upload_id).resolve()
        if not candidate.is_relative_to(self._uploads_root):
            raise ValueError("Upload directory escapes uploads root")
        return upload_id

    def reserve_upload_destination(
        self,
        upload_id: str,
        sanitized_filename: str,
    ) -> tuple[Path, Path, str]:
        """Reserve a unique destination path and ``.part`` staging path under lock."""
        upload_dir = (self._uploads_root / upload_id).resolve()
        if not upload_dir.is_relative_to(self._uploads_root):
            raise ValueError("Upload directory escapes uploads root")

        with self._upload_lock:
            if self._total_uploaded_files >= MAX_TOTAL_UPLOADS:
                raise OverflowError("Server lifetime upload file limit exceeded")

            upload_dir.mkdir(parents=True, exist_ok=True)
            existing_count = sum(
                1
                for entry in upload_dir.iterdir()
                if entry.is_file()
                and not entry.name.startswith(".")
                and not entry.name.endswith(".part")
            )
            inflight_in_dir = sum(
                1 for p in self._inflight_uploads if p.parent == upload_dir
            )
            if existing_count + inflight_in_dir >= MAX_FILES_PER_UPLOAD:
                raise OverflowError("Per-upload file limit exceeded")

            stem = Path(sanitized_filename).stem
            ext = Path(sanitized_filename).suffix
            candidate_name = sanitized_filename
            counter = 2
            while True:
                target = (upload_dir / candidate_name).resolve()
                if not target.is_relative_to(upload_dir):
                    raise ValueError("Upload file escapes upload directory")
                if not target.exists() and target not in self._inflight_uploads:
                    break
                candidate_name = f"{stem}_{counter}{ext}"
                counter += 1

            self._inflight_uploads.add(target)
            self._total_uploaded_files += 1
            part_path = (
                upload_dir
                / f".{candidate_name}.{os.getpid()}.{threading.get_ident()}.{_next_tmp_seq()}.part"
            )
            return target, part_path, candidate_name

    def release_upload_reservation(self, target: Path, *, committed: bool) -> None:
        with self._upload_lock:
            self._inflight_uploads.discard(target)
            if not committed and self._total_uploaded_files > 0:
                self._total_uploaded_files -= 1

    # ------------------------------------------------------------------ resolution
    def resolve_job_dirs(self, job_id: str) -> tuple[Path, Path, Path | None]:
        """Validate ``job_id`` and resolve work, studio-output, and effective output dirs."""
        validated = _validate_studio_job_id(job_id)
        work_dir = (self._work_root / validated).resolve()
        if not work_dir.is_relative_to(self._work_root):
            raise PipelineError(f"Job work directory escapes work_root: {validated!r}")
        studio_out = (self._output_root / validated).resolve()
        if not studio_out.is_relative_to(self._output_root):
            raise PipelineError(f"Job output directory escapes output_root: {validated!r}")

        legacy_out = (work_dir / "output").resolve()
        if _has_studio_outputs(studio_out):
            effective = studio_out
        elif _has_studio_outputs(legacy_out):
            effective = legacy_out
        elif studio_out.is_dir():
            effective = studio_out
        elif legacy_out.is_dir():
            effective = legacy_out
        else:
            effective = None
        return work_dir, studio_out, effective

    def _scan_historical_jobs(self) -> dict[str, dict[str, Any]]:
        """Read-only scan of ``manifest.json`` and ``batch_manifest.json``."""
        results: dict[str, dict[str, Any]] = {}
        if not self._work_root.is_dir():
            return results

        secrets_list = _collect_known_secrets(self._base_config.recognition.api_key)
        try:
            entries = sorted(self._work_root.iterdir(), key=lambda p: p.name)
        except OSError:
            return results

        for entry in entries:
            name = entry.name
            if name == "_uploads" or name.startswith(".") or not entry.is_dir():
                continue
            try:
                _validate_studio_job_id(name)
            except PipelineError:
                continue
            manifest_path = entry / "manifest.json"
            batch_manifest_path = entry / "batch_manifest.json"
            if manifest_path.is_file():
                try:
                    raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, dict):
                    continue
                video_meta = (
                    raw.get("video_meta")
                    if isinstance(raw.get("video_meta"), dict)
                    else {}
                )
                source_raw = str(video_meta.get("path") or "")
                codec = str(video_meta.get("codec") or "")
                source_kind = "images" if codec == "image_sequence" else "video"
                _wd, _studio_out, eff_out = self.resolve_job_dirs(name)
                results[name] = {
                    "job_id": name,
                    "source_kind": source_kind,
                    "source_display": Path(source_raw).name if source_raw else name,
                    "status": str(raw.get("status") or "unknown"),
                    "stage": str(raw.get("current_stage") or "unknown"),
                    "created_at": str(raw.get("created_at") or ""),
                    "updated_at": str(raw.get("updated_at") or ""),
                    "error": _redact_text(
                        str(raw["error_message"]) if raw.get("error_message") else None,
                        secrets_list,
                    ),
                    "has_report": bool(eff_out and (eff_out / "inspection_report.html").is_file()),
                    "is_batch_collection": False,
                    "historical": True,
                }
                continue
            if batch_manifest_path.is_file():
                try:
                    raw = json.loads(batch_manifest_path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, dict):
                    continue
                root_raw = str(raw.get("root_dir") or "")
                title_raw = str(raw.get("title") or "").strip()
                items_raw = raw.get("items") if isinstance(raw.get("items"), list) else []
                display_base = title_raw or (Path(root_raw).name if root_raw else name)
                source_display = (
                    f"{display_base} ({len(items_raw)} items)" if items_raw else display_base
                )
                status_val = str(raw.get("status") or "unknown")
                updated_at = str(raw.get("updated_at") or "")
                _wd, _studio_out, eff_out = self.resolve_job_dirs(name)
                results[name] = {
                    "job_id": name,
                    "source_kind": "batch_collection",
                    "source_display": source_display,
                    "status": status_val,
                    "stage": "done" if status_val == "completed" else status_val,
                    "created_at": str(raw.get("created_at") or updated_at),
                    "updated_at": updated_at,
                    "error": None,
                    "has_report": bool(eff_out and (eff_out / "inspection_report.html").is_file()),
                    "is_batch_collection": True,
                    "historical": True,
                }
        return results

    def list_jobs(self) -> list[dict[str, Any]]:
        historical = self._scan_historical_jobs()
        with self._lock:
            active_records = list(self._jobs.values())
        merged: dict[str, dict[str, Any]] = dict(historical)
        for record in active_records:
            summary = record.to_summary_dict()
            _wd, _so, eff_out = self.resolve_job_dirs(record.job_id)
            summary["has_report"] = bool(
                eff_out and (eff_out / "inspection_report.html").is_file()
            )
            summary["is_batch_collection"] = record.source_kind == "batch_collection"
            merged[record.job_id] = summary
        return sorted(
            merged.values(),
            key=lambda item: (str(item.get("updated_at") or ""), str(item.get("job_id") or "")),
            reverse=True,
        )

    def _collect_artifacts_and_preview(
        self, job_id: str, output_dir: Path | None
    ) -> tuple[list[dict[str, Any]], str | None, str]:
        if output_dir is None or not output_dir.is_dir():
            return [], None, ""
        artifacts: list[dict[str, Any]] = []
        markdown_preview = ""
        encoded_job = quote(job_id, safe="")
        try:
            entries = sorted(output_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_file() or not _is_allowlisted_artifact_name(entry.name):
                continue
            try:
                size_bytes = entry.stat().st_size
            except OSError:
                continue
            kind = _artifact_kind(entry.name)
            encoded_name = quote(entry.name, safe="")
            artifacts.append(
                {
                    "name": entry.name,
                    "size_bytes": size_bytes,
                    "kind": kind,
                    "download_url": f"/api/jobs/{encoded_job}/artifacts/{encoded_name}",
                }
            )
            if kind == "md" and not markdown_preview:
                try:
                    raw_md = entry.read_text(encoding="utf-8", errors="replace")
                    markdown_preview = _truncate_utf8_text(raw_md, MAX_PREVIEW_BYTES)
                except OSError:
                    markdown_preview = ""

        report_url = (
            f"/reports/{encoded_job}/inspection_report.html"
            if (output_dir / "inspection_report.html").is_file()
            else None
        )
        return artifacts, report_url, markdown_preview

    def _summarize_review(self, work_dir: Path, validated_id: str) -> dict[str, Any]:
        review_path = default_review_path(work_dir)
        empty = {
            "exists": False,
            "actionable_count": 0,
            "flagged_count": 0,
            "noted_count": 0,
        }
        with self._review_io_lock:
            if not review_path.is_file():
                return empty
            try:
                parsed = json.loads(review_path.read_text(encoding="utf-8-sig"))
                if not isinstance(parsed, dict) or _has_unsafe_json_keys(parsed):
                    return empty
                doc = ReviewDocument.model_validate(parsed)
                if doc.job_id != validated_id:
                    return empty
                actionable = extract_actionable_items(doc)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
                return empty
        flagged_count = sum(1 for item in actionable if item.status == "flagged")
        noted_count = sum(1 for item in actionable if item.note.strip())
        return {
            "exists": True,
            "actionable_count": len(actionable),
            "flagged_count": flagged_count,
            "noted_count": noted_count,
        }

    def read_review_payload(self, job_id: str) -> dict[str, Any]:
        work_dir, _studio_out, _eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        if not work_dir.is_dir():
            raise FileNotFoundError(f"Job {validated_id!r} not found")
        review_path = default_review_path(work_dir)
        with self._review_io_lock:
            if not review_path.is_file():
                return {"exists": False, "review": None, "mtime_ns": None}
            try:
                mtime_ns = review_path.stat().st_mtime_ns
                raw_text = review_path.read_text(encoding="utf-8-sig")
                parsed = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": f"Failed to read review.json: {exc}",
                }
            if not isinstance(parsed, dict):
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": "review.json root must be a JSON object",
                }
            if _has_unsafe_json_keys(parsed):
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": "review.json contains unsafe object keys",
                }
            try:
                doc = ReviewDocument.model_validate(parsed)
            except ValidationError as exc:
                msg = exc.errors()[0].get("msg", "validation failed")
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": f"Invalid review schema: {msg}",
                }
            if doc.job_id != validated_id:
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": (
                        f"review.json job_id {doc.job_id!r} does not match "
                        f"job {validated_id!r}"
                    ),
                }
            return {
                "exists": True,
                "review": parsed,
                "mtime_ns": mtime_ns,
            }

    def save_review_payload(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        work_dir, _studio_out, _eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        if not work_dir.is_dir():
            raise FileNotFoundError(f"Job {validated_id!r} not found")
        if not isinstance(payload, dict):
            raise ValueError("invalid_review_payload")
        if _has_unsafe_json_keys(payload):
            raise ValueError("unsafe_review_keys")
        try:
            doc = ReviewDocument.model_validate(payload)
        except ValidationError as exc:
            msg = exc.errors()[0].get("msg", "validation failed")
            raise ValueError(f"invalid_review_schema:{msg}") from exc
        for item in (*doc.items, *doc.actionable_items):
            if item.block_id in _PROTO_POLLUTION_KEYS:
                raise ValueError("unsafe_review_keys")
        if doc.job_id != validated_id:
            raise ValueError("job_id_mismatch")

        review_path = default_review_path(work_dir)
        with self._review_io_lock:
            mtime_ns = _atomic_write_json(review_path, payload)
        summary = payload.get("summary")
        return {
            "ok": True,
            "saved_at": datetime.now(UTC).isoformat(),
            "review_path": str(review_path),
            "mtime_ns": mtime_ns,
            "summary": summary if isinstance(summary, dict) else {},
        }

    def read_report_status_payload(self, job_id: str) -> dict[str, Any]:
        work_dir, _studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        if not work_dir.is_dir():
            raise FileNotFoundError(f"Job {validated_id!r} not found")
        report_path = (eff_out / "inspection_report.html") if eff_out is not None else None
        review_path = default_review_path(work_dir)

        report_mtime_ns: int | None = None
        try:
            if report_path is not None and report_path.is_file():
                report_mtime_ns = report_path.stat().st_mtime_ns
        except OSError:
            report_mtime_ns = None

        review_mtime_ns: int | None = None
        try:
            if review_path.is_file():
                review_mtime_ns = review_path.stat().st_mtime_ns
        except OSError:
            review_mtime_ns = None

        latest_revision_id: str | None = None
        revision_count = 0
        try:
            history = load_revision_history(work_dir)
        except (RevisionError, OSError):
            history = None
        if history is not None and history.revisions:
            revision_count = len(history.revisions)
            latest_revision_id = history.revisions[-1].revision_id

        return {
            "job_id": validated_id,
            "report_mtime_ns": report_mtime_ns,
            "latest_revision_id": latest_revision_id,
            "revision_count": revision_count,
            "review_exists": review_mtime_ns is not None,
            "review_mtime_ns": review_mtime_ns,
        }

    def get_job_detail(self, job_id: str) -> dict[str, Any] | None:
        work_dir, _studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        with self._lock:
            record = self._jobs.get(validated_id)
            if record is not None:
                snapshot = {
                    "job_id": record.job_id,
                    "source_kind": record.source_kind,
                    "source_display": record.source_display,
                    "status": record.status,
                    "stage": record.stage,
                    "created_at": record.created_at,
                    "updated_at": record.updated_at,
                    "logs": list(record.logs),
                    "error": _redact_text(record.error, record.known_secrets),
                }
            else:
                snapshot = None

        if snapshot is None:
            historical = self._scan_historical_jobs().get(validated_id)
            if historical is None and eff_out is None:
                return None
            if historical is not None:
                snapshot = {
                    "job_id": historical["job_id"],
                    "source_kind": historical["source_kind"],
                    "source_display": historical["source_display"],
                    "status": historical["status"],
                    "stage": historical["stage"],
                    "created_at": historical["created_at"],
                    "updated_at": historical["updated_at"],
                    "logs": [],
                    "error": historical["error"],
                }
            else:
                snapshot = {
                    "job_id": validated_id,
                    "source_kind": "video",
                    "source_display": validated_id,
                    "status": "completed",
                    "stage": "done",
                    "created_at": "",
                    "updated_at": "",
                    "logs": [],
                    "error": None,
                }

        artifacts, report_url, markdown_preview = self._collect_artifacts_and_preview(
            validated_id, eff_out
        )
        is_batch = snapshot.get("source_kind") == "batch_collection" or (
            (work_dir / "batch_manifest.json").is_file()
            and not (work_dir / "merged_document.json").is_file()
        )
        snapshot["artifacts"] = artifacts
        snapshot["report_url"] = report_url
        snapshot["markdown_preview"] = markdown_preview
        snapshot["is_batch_collection"] = bool(is_batch)
        snapshot["review_summary"] = self._summarize_review(work_dir, validated_id)
        return snapshot

    def resolve_artifact_path(self, job_id: str, raw_name: str) -> tuple[int, Path | None]:
        """Resolve an exported artifact strictly from ``job_output_dir``."""
        try:
            _work_dir, _studio_out, eff_out = self.resolve_job_dirs(job_id)
        except PipelineError:
            return HTTPStatus.FORBIDDEN, None

        decoded = unquote(raw_name, encoding="utf-8", errors="replace")
        if not decoded or "\x00" in decoded or "/" in decoded or "\\" in decoded or ":" in decoded:
            return HTTPStatus.FORBIDDEN, None
        if decoded in {".", ".."} or not _is_allowlisted_artifact_name(decoded):
            return HTTPStatus.FORBIDDEN, None
        if eff_out is None or not eff_out.is_dir():
            return HTTPStatus.NOT_FOUND, None

        base = eff_out.resolve()
        try:
            candidate = (base / decoded).resolve()
        except (OSError, RuntimeError, ValueError):
            return HTTPStatus.FORBIDDEN, None
        if not candidate.is_relative_to(base):
            return HTTPStatus.FORBIDDEN, None
        if not candidate.is_file():
            return HTTPStatus.NOT_FOUND, None
        return HTTPStatus.OK, candidate

    def resolve_report_asset(self, job_id: str, raw_relpath: str) -> tuple[int, Path | None]:
        """Resolve ``inspection_report.html`` or allowlisted static assets."""
        try:
            _work_dir, _studio_out, eff_out = self.resolve_job_dirs(job_id)
        except PipelineError:
            return HTTPStatus.FORBIDDEN, None

        decoded = unquote(raw_relpath, encoding="utf-8", errors="replace").lstrip("/")
        if not decoded or "\x00" in decoded or "\\" in decoded or ":" in decoded:
            return HTTPStatus.FORBIDDEN, None
        segments = decoded.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            return HTTPStatus.FORBIDDEN, None

        if segments == ["inspection_report.html"]:
            allowed = True
        elif len(segments) >= 2 and segments[0] in ALLOWED_STATIC_DIRS:
            allowed = True
        else:
            allowed = False

        if not allowed:
            if segments[0].lower() in _FORBIDDEN_JOB_FILES:
                return HTTPStatus.FORBIDDEN, None
            return HTTPStatus.NOT_FOUND, None

        if eff_out is None or not eff_out.is_dir():
            return HTTPStatus.NOT_FOUND, None
        base = eff_out.resolve()
        try:
            candidate = base.joinpath(*segments).resolve()
        except (OSError, RuntimeError, ValueError):
            return HTTPStatus.FORBIDDEN, None
        if not candidate.is_relative_to(base):
            return HTTPStatus.FORBIDDEN, None
        if not candidate.is_file():
            return HTTPStatus.NOT_FOUND, None
        return HTTPStatus.OK, candidate

    # ------------------------------------------------------------------ submission & worker
    def _parse_common_job_options(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_formats = payload.get("formats")
        parsed_formats: list[ExportFormat] | None = None
        if raw_formats is not None:
            if not isinstance(raw_formats, list) or not raw_formats:
                raise ValueError("'formats' must be a non-empty list")
            parsed_formats = []
            for item in raw_formats:
                try:
                    parsed_formats.append(ExportFormat(str(item).strip().lower()))
                except ValueError as exc:
                    raise ValueError(f"Invalid export format {item!r}") from exc

        lang_raw = str(payload.get("lang") or self._default_lang).strip().lower().split("-", 1)[0]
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
            provider = str(provider_val).strip().lower()
            if provider not in PROVIDER_NAMES:
                raise ValueError(f"Invalid provider {provider!r}")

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
        return {
            "formats": parsed_formats,
            "lang": lang_raw,
            "enhance": enhance,
            "provider": provider,
            "base_url": base_url,
            "model": model,
            "api_key": api_key,
        }

    def submit(self, payload: dict[str, Any]) -> StudioJobRecord:
        """Validate job payload and enqueue for sequential execution."""
        if not isinstance(payload, dict):
            raise ValueError("Job payload must be a JSON object")

        raw_source_kind = str(payload.get("source_kind") or "").strip().lower()
        if raw_source_kind and raw_source_kind not in _SUPPORTED_SOURCE_KINDS:
            raise ValueError(f"Invalid source_kind {raw_source_kind!r}")

        raw_upload_id = payload.get("upload_id")
        raw_source_path = payload.get("source_path")
        has_upload = isinstance(raw_upload_id, str) and bool(raw_upload_id.strip())
        has_source = isinstance(raw_source_path, str) and bool(raw_source_path.strip())
        if raw_source_kind == "batch_collection":
            if has_upload or not has_source:
                raise ValueError("batch_collection requires a local directory 'source_path'")
        elif has_upload == has_source:
            raise ValueError("Provide exactly one of 'upload_id' or 'source_path'")

        raw_sort = (
            payload.get("sort_mode")
            if payload.get("sort_mode") is not None
            else payload.get("sort")
        )
        sort_mode = str(raw_sort or "auto").strip().lower()
        if sort_mode not in IMAGE_SORT_MODES:
            raise ValueError(f"Invalid sort_mode {sort_mode!r}")
        recursive = bool(payload.get("recursive", False))

        batch_title: str | None = None
        subtitles_mode = "off"
        asr_model: str | None = None
        include_toc = True
        continue_on_error = False

        if raw_source_kind == "batch_collection":
            raw_path_str = str(raw_source_path).strip()
            if "\x00" in raw_path_str:
                raise ValueError("Invalid source_path")
            src = Path(raw_path_str)
            if not src.exists() or not src.is_dir():
                raise ValueError(f"Batch collection directory not found: {src}")
            if isinstance(payload.get("title"), str) and payload["title"].strip():
                batch_title = payload["title"].strip()
            subtitles_mode = str(payload.get("subtitles") or "off").strip().lower()
            if subtitles_mode not in _SUPPORTED_SUBTITLE_MODES:
                raise ValueError(f"Invalid subtitles mode {subtitles_mode!r}; use off or auto")
            if isinstance(payload.get("asr_model"), str) and payload["asr_model"].strip():
                asr_model = payload["asr_model"].strip()
            include_toc = bool(payload.get("include_toc", True))
            continue_on_error = bool(payload.get("continue_on_error", False))
            source_kind = "batch_collection"
            source_inputs = [src]
            source_display = batch_title or f"{src.name} (batch)"
        elif has_upload:
            upload_id = str(raw_upload_id).strip()
            if not _UPLOAD_ID_RE.fullmatch(upload_id):
                raise ValueError("Invalid upload_id")
            upload_dir = (self._uploads_root / upload_id).resolve()
            if not upload_dir.is_relative_to(self._uploads_root) or not upload_dir.is_dir():
                raise ValueError(f"Upload session not found: {upload_id}")
            files = sorted(
                (
                    p
                    for p in upload_dir.iterdir()
                    if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part")
                ),
                key=lambda p: _natural_key(p.name),
            )
            videos = [p for p in files if p.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS]
            images = [p for p in files if p.suffix.lower() in ALL_IMAGE_EXTENSIONS]
            if videos and images:
                raise ValueError(
                    "Upload session mixes videos and images; submit one type per job"
                )
            if len(videos) > 1:
                raise ValueError(
                    "Upload session contains multiple videos; submit one video per job"
                )
            if videos:
                source_kind = "video"
                source_inputs = [videos[0]]
                source_display = videos[0].name
            elif images:
                source_kind = "images"
                source_inputs = images
                source_display = f"{len(images)} image(s) ({images[0].name})"
            else:
                raise ValueError(f"No supported video or image files in upload {upload_id}")
        else:
            raw_path_str = str(raw_source_path).strip()
            if "\x00" in raw_path_str:
                raise ValueError("Invalid source_path")
            src = Path(raw_path_str)
            if src.is_file():
                ext = src.suffix.lower()
                if ext in SUPPORTED_VIDEO_EXTENSIONS:
                    source_kind = "video"
                    source_inputs = [src]
                    source_display = src.name
                elif ext in ALL_IMAGE_EXTENSIONS:
                    source_kind = "images"
                    source_inputs = [src]
                    source_display = src.name
                else:
                    raise ValueError(f"Unsupported source file type: {ext!r}")
            elif src.is_dir():
                discovered, _eff = discover_images(
                    [src], sort_mode=sort_mode, recursive=recursive  # type: ignore[arg-type]
                )
                if not discovered:
                    raise ValueError(f"No supported images found in directory: {src}")
                source_kind = "images"
                source_inputs = [src]
                source_display = f"{src.name} ({len(discovered)} images)"
            else:
                raise ValueError(f"Source path not found: {src}")

        if raw_source_kind in {"video", "images"} and source_kind != raw_source_kind:
            raise ValueError(
                f"Requested source_kind={raw_source_kind!r} does not match detected {source_kind!r}"
            )

        raw_job_id = payload.get("job_id")
        if raw_job_id is not None and str(raw_job_id).strip():
            job_id = _validate_studio_job_id(str(raw_job_id))
        else:
            job_id = f"studio_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}_{secrets.token_hex(3)}"

        work_dir, output_dir, _eff = self.resolve_job_dirs(job_id)

        default_mode = "page" if source_kind == "images" else "auto"
        mode_raw = str(payload.get("mode") or default_mode).strip().lower()
        try:
            requested_mode = MotionMode(mode_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid mode {mode_raw!r}; use auto, page, or scroll") from exc

        common_opts = self._parse_common_job_options(payload)
        generate_report = bool(payload.get("generate_report", True))

        dedup_burst_val = payload.get("dedup_burst")
        dedup_burst = None if dedup_burst_val is None else bool(dedup_burst_val)

        dewarp_val = payload.get("dewarp")
        dewarp: str | None = None
        if dewarp_val is not None and str(dewarp_val).strip():
            dewarp = str(dewarp_val).strip().lower()
            if dewarp not in DEWARP_MODES:
                raise ValueError(f"Invalid dewarp mode {dewarp!r}")

        known_secrets = tuple(
            _collect_known_secrets(
                self._base_config.recognition.api_key, common_opts["api_key"] or ""
            )
        )
        record = StudioJobRecord(
            job_id=job_id,
            source_kind=source_kind,
            source_display=source_display,
            source_inputs=source_inputs,
            work_dir=work_dir,
            output_dir=output_dir,
            status="queued",
            stage="queued",
            logs=deque(maxlen=self._max_logs),
            known_secrets=known_secrets,
            options={
                "operation": "extract",
                "mode": requested_mode,
                "sort_mode": sort_mode,
                "recursive": recursive,
                "title": batch_title,
                "subtitles": subtitles_mode,
                "asr_model": asr_model,
                "include_toc": include_toc,
                "continue_on_error": continue_on_error,
                "generate_report": generate_report,
                "dedup_burst": dedup_burst,
                "dewarp": dewarp,
                **common_opts,
            },
        )
        record.append_log(f"Queued {source_kind} job {job_id}: {source_display}")

        with self._cond:
            if self._stopping or self._stopped:
                raise RuntimeError("Server is shutting down")
            if job_id in self._jobs:
                raise FileExistsError(f"Job {job_id!r} already exists in this session")
            self._jobs[job_id] = record
            self._queue.append(job_id)
            self._ensure_worker_locked()
            self._cond.notify_all()
        return record

    def revise_job(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Plan or enqueue a revision (``plan_only``, ``apply_patch``, or ``vlm``)."""
        if not isinstance(payload, dict):
            raise ValueError("Revision payload must be a JSON object")

        work_dir, studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name

        with self._lock:
            existing = self._jobs.get(validated_id)
            if existing is not None and existing.status in {"queued", "running"}:
                raise JobBusyError(
                    f"Job {validated_id!r} is currently {existing.status}"
                )
            existing_kind = existing.source_kind if existing is not None else None

        if existing_kind == "batch_collection":
            raise UnsupportedRevisionTargetError(
                "Batch collections cannot be revised as a whole; "
                "revise an individual child job under items/<child_job_id>."
            )
        if not work_dir.is_dir():
            raise RevisionNotFoundError(f"Job {validated_id!r} not found")
        if (work_dir / "batch_manifest.json").is_file() and not (
            work_dir / "merged_document.json"
        ).is_file():
            raise UnsupportedRevisionTargetError(
                "Batch collections cannot be revised as a whole; "
                "revise an individual child job under items/<child_job_id>."
            )
        if not (work_dir / "merged_document.json").is_file():
            raise RevisionNotFoundError(
                f"No merged_document.json found for job {validated_id!r}"
            )

        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in _SUPPORTED_REVISION_MODES:
            raise ValueError(
                f"Invalid revision mode {mode!r}; use plan_only, apply_patch, or vlm"
            )

        if mode == "plan_only":
            if self.is_stopping:
                raise RuntimeError("Server is shutting down")
            pipeline = self._instantiate_pipeline(self._base_config, lambda _msg: None)
            plan = pipeline.plan_revision(None, job_id=validated_id, work_dir=work_dir)
            plan_dict = (
                plan.model_dump(mode="json", by_alias=True)
                if hasattr(plan, "model_dump")
                else plan
            )
            targets_count = (
                len(plan.targets)
                if hasattr(plan, "targets")
                else len(plan_dict.get("targets", []) if isinstance(plan_dict, dict) else [])
            )
            return {
                "ok": True,
                "mode": "plan_only",
                "job_id": validated_id,
                "targets_count": targets_count,
                "plan": plan_dict,
            }

        common_opts = self._parse_common_job_options(payload)
        target_out = eff_out if eff_out is not None else studio_out
        patch_path: Path | None = None

        if mode == "apply_patch":
            raw_patch = payload.get("patch")
            if not isinstance(raw_patch, dict):
                raise ValueError("'patch' must be a JSON object")
            if _has_unsafe_json_keys(raw_patch):
                raise ValueError("Patch contains unsafe object keys")
            try:
                patch_obj = RevisionPatch.model_validate(raw_patch)
            except ValidationError as exc:
                msg = exc.errors()[0].get("msg", "validation failed")
                raise ValueError(f"Invalid revision patch: {msg}") from exc
            if patch_obj.job_id is not None and patch_obj.job_id != validated_id:
                raise ValueError(
                    f"Patch job_id {patch_obj.job_id!r} does not match job {validated_id!r}"
                )
            patch_path = (
                work_dir
                / f".studio_patch_{int(time.time() * 1000)}_{_next_tmp_seq()}.json"
            )
            _atomic_write_json(patch_path, raw_patch)

        known_secrets = tuple(
            _collect_known_secrets(
                self._base_config.recognition.api_key, common_opts["api_key"] or ""
            )
        )
        operation = "revise_patch" if mode == "apply_patch" else "revise_vlm"
        rev_options: dict[str, Any] = {
            "operation": operation,
            "patch_path": str(patch_path) if patch_path is not None else None,
            **common_opts,
        }

        try:
            with self._cond:
                if self._stopping or self._stopped:
                    raise RuntimeError("Server is shutting down")
                record = self._jobs.get(validated_id)
                if record is not None and record.status in {"queued", "running"}:
                    raise JobBusyError(
                        f"Job {validated_id!r} is currently {record.status}"
                    )
                if record is None:
                    hist = self._scan_historical_jobs().get(validated_id)
                    record = StudioJobRecord(
                        job_id=validated_id,
                        source_kind=(hist["source_kind"] if hist else "video"),
                        source_display=(
                            hist["source_display"] if hist else validated_id
                        ),
                        source_inputs=[],
                        work_dir=work_dir,
                        output_dir=target_out,
                        status="queued",
                        stage="queued",
                        logs=deque(maxlen=self._max_logs),
                        known_secrets=known_secrets,
                        options=rev_options,
                    )
                    self._jobs[validated_id] = record
                else:
                    record.output_dir = target_out
                    record.status = "queued"
                    record.stage = "queued"
                    record.error = None
                    record.updated_at = _utc_now_iso()
                    record.known_secrets = tuple(
                        dict.fromkeys((*record.known_secrets, *known_secrets))
                    )
                    record.options = rev_options
                record.append_log(f"Queued revision ({mode}) for {validated_id}")
                self._queue.append(validated_id)
                self._ensure_worker_locked()
                self._cond.notify_all()
        except BaseException:
            if patch_path is not None:
                patch_path.unlink(missing_ok=True)
            raise

        return {
            "ok": True,
            "mode": mode,
            "job_id": record.job_id,
            "status": record.status,
            "stage": record.stage,
        }

    def _build_job_config(self, opts: dict[str, Any]) -> AppConfig:
        rec = self._base_config.recognition
        req_provider = opts.get("provider")
        req_base_url = opts.get("base_url")
        req_model = opts.get("model")
        req_api_key = opts.get("api_key")

        if req_provider and req_provider != rec.provider:
            rec_data: dict[str, Any] = {"provider": req_provider}
            if req_base_url:
                rec_data["base_url"] = req_base_url
            if req_model:
                rec_data["model"] = req_model
            if req_api_key:
                rec_data["api_key"] = req_api_key
            new_rec = RecognitionConfig.model_validate(rec_data)
        else:
            updates: dict[str, Any] = {}
            if req_base_url:
                updates["base_url"] = req_base_url
            if req_model:
                updates["model"] = req_model
            if req_api_key:
                updates["api_key"] = req_api_key
            new_rec = rec.model_copy(update=updates) if updates else rec

        new_export = self._base_config.export
        if opts.get("formats") is not None:
            new_export = new_export.model_copy(update={"formats": opts["formats"]})
        enhance = opts.get("enhance")
        new_ingest = self._base_config.ingest
        if enhance is not None:
            new_rec = new_rec.model_copy(update={"photo_enhance": enhance})
            new_ingest = new_ingest.model_copy(update={"photo_enhance": enhance})
            new_export = new_export.model_copy(update={"photo_enhance": enhance})

        return self._base_config.model_copy(
            update={
                "ingest": new_ingest,
                "recognition": new_rec,
                "export": new_export,
            }
        )

    def _instantiate_pipeline(
        self, job_config: AppConfig, progress_cb: Callable[[str], None]
    ) -> Any:
        factory = self._pipeline_factory
        if factory is None:
            return VideoScribePipeline(
                job_config,
                work_root=self._work_root,
                progress=progress_cb,
            )
        kwargs: dict[str, Any] = {}
        if _accepts_keyword(factory, "work_root"):
            kwargs["work_root"] = self._work_root
        if _accepts_keyword(factory, "progress"):
            kwargs["progress"] = progress_cb
        return factory(job_config, **kwargs)

    def _execute_job(self, record: StudioJobRecord) -> None:
        opts = record.options
        operation = str(opts.get("operation") or "extract")
        job_config = self._build_job_config(opts)
        record.append_log("Starting pipeline execution")
        pipeline = self._instantiate_pipeline(job_config, record.append_log)
        record.output_dir.mkdir(parents=True, exist_ok=True)

        if operation == "revise_patch":
            patch_path = Path(str(opts["patch_path"]))
            with self._lock:
                record.stage = "revise"
                record.updated_at = _utc_now_iso()
            record.append_log("Applying revision patch and re-exporting")
            try:
                rev_kwargs: dict[str, Any] = {
                    "job_id": record.job_id,
                    "work_dir": record.work_dir,
                    "output_dir": record.output_dir,
                    "run_export": True,
                    "generate_report": True,
                    "report_locale": opts.get("lang", self._default_lang),
                }
                review_file = default_review_path(record.work_dir)
                if review_file.is_file():
                    rev_kwargs["review_path"] = review_file
                if opts.get("formats") is not None:
                    rev_kwargs["export_options"] = job_config.export
                if opts.get("enhance") is not None and _accepts_keyword(
                    pipeline.apply_revision_patch, "photo_enhance"
                ):
                    rev_kwargs["photo_enhance"] = opts["enhance"]
                pipeline.apply_revision_patch(patch_path, **rev_kwargs)
            finally:
                try:
                    patch_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return

        if operation == "revise_vlm":
            with self._lock:
                record.stage = "revise"
                record.updated_at = _utc_now_iso()
            record.append_log("Running VLM revision and re-exporting")
            vlm_kwargs: dict[str, Any] = {
                "job_id": record.job_id,
                "work_dir": record.work_dir,
                "output_dir": record.output_dir,
                "run_export": True,
                "generate_report": True,
                "report_locale": opts.get("lang", self._default_lang),
            }
            if opts.get("formats") is not None:
                vlm_kwargs["export_options"] = job_config.export
            if opts.get("enhance") is not None and _accepts_keyword(
                pipeline.revise_with_vlm, "photo_enhance"
            ):
                vlm_kwargs["photo_enhance"] = opts["enhance"]
            pipeline.revise_with_vlm(None, **vlm_kwargs)
            return

        if record.source_kind == "batch_collection":
            batch_kwargs: dict[str, Any] = {
                "collection_id": record.job_id,
                "title": opts.get("title"),
                "recursive": opts.get("recursive", False),
                "mode": opts["mode"],
                "sort_mode": opts["sort_mode"],
                "work_dir": record.work_dir,
                "output_dir": record.output_dir,
                "subtitles": opts.get("subtitles", "off"),
                "asr_model": opts.get("asr_model"),
                "include_toc": opts.get("include_toc", True),
                "generate_report": opts.get("generate_report", True),
                "report_locale": opts.get("lang", self._default_lang),
                "continue_on_error": opts.get("continue_on_error", False),
            }
            if opts.get("enhance") is not None and _accepts_keyword(
                pipeline.batch_extract, "photo_enhance"
            ):
                batch_kwargs["photo_enhance"] = opts["enhance"]
            if opts.get("dedup_burst") is not None and _accepts_keyword(
                pipeline.batch_extract, "dedup_burst"
            ):
                batch_kwargs["dedup_burst"] = opts["dedup_burst"]
            if opts.get("dewarp") is not None and _accepts_keyword(
                pipeline.batch_extract, "dewarp"
            ):
                batch_kwargs["dewarp"] = opts["dewarp"]
            pipeline.batch_extract(record.source_inputs[0], **batch_kwargs)
            return

        if record.source_kind == "video":
            extract_kwargs: dict[str, Any] = {
                "job_id": record.job_id,
                "mode": opts["mode"],
                "work_dir": record.work_dir,
                "output_dir": record.output_dir,
            }
            if opts.get("enhance") is not None and _accepts_keyword(
                pipeline.extract, "photo_enhance"
            ):
                extract_kwargs["photo_enhance"] = opts["enhance"]
            pipeline.extract(record.source_inputs[0], **extract_kwargs)
        else:
            img_kwargs: dict[str, Any] = {
                "job_id": record.job_id,
                "mode": opts["mode"],
                "sort_mode": opts["sort_mode"],
                "recursive": opts["recursive"],
                "work_dir": record.work_dir,
                "output_dir": record.output_dir,
            }
            if opts.get("enhance") is not None and _accepts_keyword(
                pipeline.extract_images, "photo_enhance"
            ):
                img_kwargs["photo_enhance"] = opts["enhance"]
            if opts.get("dedup_burst") is not None and _accepts_keyword(
                pipeline.extract_images, "dedup_burst"
            ):
                img_kwargs["dedup_burst"] = opts["dedup_burst"]
            if opts.get("dewarp") is not None and _accepts_keyword(
                pipeline.extract_images, "dewarp"
            ):
                img_kwargs["dewarp"] = opts["dewarp"]
            pipeline.extract_images(record.source_inputs, **img_kwargs)

        if opts.get("generate_report", True):
            with self._lock:
                record.stage = "report"
                record.updated_at = _utc_now_iso()
            record.append_log("Generating offline inspection report")
            pipeline.generate_report(
                record.job_id,
                work_dir=record.work_dir,
                output_dir=record.output_dir,
                locale=opts.get("lang", self._default_lang),
            )

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait(timeout=0.5)
                if not self._queue and self._stopping:
                    return
                job_id = self._queue.popleft()
                record = self._jobs.get(job_id)
                if record is None or record.status != "queued":
                    continue
                record.status = "running"
                record.stage = "init"
                record.updated_at = _utc_now_iso()

            try:
                self._execute_job(record)
            except Exception as exc:
                safe_err = _redact_text(
                    f"{exc.__class__.__name__}: {exc}", record.known_secrets
                ) or exc.__class__.__name__
                with self._lock:
                    record.status = "failed"
                    record.stage = "failed"
                    record.error = safe_err[:2000]
                    record.updated_at = _utc_now_iso()
                record.append_log(f"Failed: {safe_err[:500]}")
            else:
                with self._lock:
                    record.status = "completed"
                    record.stage = "done"
                    record.error = None
                    record.updated_at = _utc_now_iso()
                record.append_log(f"Completed job {record.job_id}")


class _LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _IPv6ThreadingHTTPServer(_LoopbackThreadingHTTPServer):
    address_family = socket.AF_INET6


def _add_allowed_host(allowed: set[str], raw_entry: str, port: int) -> None:
    cleaned = raw_entry.strip().lower()
    if not cleaned:
        return
    allowed.add(cleaned)
    has_explicit_port = (
        ("]:" in cleaned) if cleaned.startswith("[") else (":" in cleaned)
    )
    if not has_explicit_port:
        allowed.add(f"{cleaned}:{port}")


class WebStudioServer:
    """Zero-dependency loopback HTTP server for the Video-Scribe Web Studio."""

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        work_root: Path | str = Path("work"),
        output_root: Path | str = Path("output"),
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        lang: str = "zh",
        pipeline_factory: Callable[..., Any] | None = None,
        template_path: Path | None = None,
        extra_allowed_hosts: Sequence[str] = (),
    ) -> None:
        if not isinstance(host, str):
            raise ValueError(f"host must be a string; got {host!r}")
        if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
            raise ValueError(f"port must be an integer between 0 and 65535; got {port!r}")
        if token is not None and (not isinstance(token, str) or not token.strip()):
            raise ValueError("token must be a non-empty string when explicitly provided")
        norm_lang = lang.strip().lower().split("-", 1)[0]
        if norm_lang not in SUPPORTED_REPORT_LOCALES:
            raise ValueError(f"Unsupported studio language {lang!r}")

        self._bind_host = host.strip()
        self._config = config if config is not None else AppConfig()
        self._lang = norm_lang
        self._token = token if token is not None else secrets.token_urlsafe(32)
        self._template_path = (
            Path(template_path) if template_path is not None else STUDIO_TEMPLATE_PATH
        )
        self._job_manager = StudioJobManager(
            base_config=self._config,
            work_root=work_root,
            output_root=output_root,
            pipeline_factory=pipeline_factory,
            default_lang=self._lang,
        )

        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._serving_main = False
        self._closed = False
        self._shutdown_requested = False
        self._stopped_by_client = False

        handler_cls = self._build_handler_class()
        server_cls = (
            _IPv6ThreadingHTTPServer
            if ":" in self._bind_host
            else _LoopbackThreadingHTTPServer
        )
        self._httpd = server_cls((self._bind_host, port), handler_cls)
        self._port = int(self._httpd.server_address[1])
        allowed = {
            f"127.0.0.1:{self._port}",
            f"localhost:{self._port}",
            f"[::1]:{self._port}",
        }
        if self._port == 80:
            allowed.update({"127.0.0.1", "localhost", "[::1]"})

        if self._bind_host not in _WILDCARD_HOSTS:
            norm_bind = self._bind_host.lower()
            if ":" in norm_bind and not norm_bind.startswith("["):
                norm_bind = f"[{norm_bind}]"
            allowed.add(f"{norm_bind}:{self._port}")
            if self._port == 80:
                allowed.add(norm_bind)

        for entry in extra_allowed_hosts:
            if isinstance(entry, str):
                _add_allowed_host(allowed, entry, self._port)
        env_hosts = os.environ.get("VIDEO_SCRIBE_UI_ALLOWED_HOSTS", "")
        for entry in env_hosts.split(","):
            _add_allowed_host(allowed, entry, self._port)

        self._allowed_hosts = frozenset(allowed)

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        display_host = (
            "127.0.0.1" if self._bind_host in _WILDCARD_HOSTS else self._bind_host
        )
        if ":" in display_host and not display_host.startswith("["):
            display_host = f"[{display_host}]"
        return f"http://{display_host}:{self._port}/"

    @property
    def token(self) -> str:
        return self._token

    @property
    def job_manager(self) -> StudioJobManager:
        return self._job_manager

    @property
    def work_root(self) -> Path:
        return self._job_manager.work_root

    @property
    def output_root(self) -> Path:
        return self._job_manager.output_root

    @property
    def stopped_by_client(self) -> bool:
        return self._stopped_by_client

    def start(self) -> None:
        with self._state_lock:
            if self._closed:
                raise RuntimeError("WebStudioServer has already been stopped")
            if self._thread is not None or self._serving_main:
                raise RuntimeError("WebStudioServer is already running")
            thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name=f"vs-web-studio-{self._port}",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def serve_forever(self) -> None:
        with self._state_lock:
            if self._closed:
                raise RuntimeError("WebStudioServer has already been stopped")
            if self._thread is not None or self._serving_main:
                raise RuntimeError("WebStudioServer is already running")
            self._serving_main = True
        try:
            self._httpd.serve_forever(poll_interval=0.2)
        finally:
            with self._state_lock:
                self._serving_main = False

    def _schedule_client_shutdown(self) -> None:
        with self._state_lock:
            self._stopped_by_client = True
            if self._shutdown_requested or self._closed:
                return
            self._shutdown_requested = True
            active = self._serving_main or (
                self._thread is not None and self._thread.is_alive()
            )

        def _do_shutdown() -> None:
            time.sleep(0.03)
            self._job_manager.stop(timeout=5.0)
            if active:
                try:
                    self._httpd.shutdown()
                except Exception:
                    pass

        threading.Thread(
            target=_do_shutdown,
            name=f"vs-studio-shutdown-{self._port}",
            daemon=True,
        ).start()

    def stop(self) -> None:
        with self._state_lock:
            already_closed = self._closed
            thread = self._thread
            self._closed = True
            self._thread = None
        self._job_manager.stop(timeout=5.0)
        if thread is not None and thread is not threading.current_thread():
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            thread.join(timeout=5.0)
        if not already_closed:
            try:
                self._httpd.server_close()
            except Exception:
                pass

    def __enter__(self) -> WebStudioServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def _is_valid_host(self, host_headers: list[str] | None) -> bool:
        if not host_headers or len(host_headers) != 1:
            return False
        return host_headers[0].strip().lower() in self._allowed_hosts

    def _is_valid_token(self, provided: str | None) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(
            provided.encode("utf-8"), self._token.encode("utf-8")
        )

    def _render_studio_html(self) -> bytes:
        html_text = self._template_path.read_text(encoding="utf-8")
        studio_cfg = {
            "token": self._token,
            "lang": self._lang,
            "version": __version__,
        }
        script_tag = (
            '<script id="vs-studio-config" type="application/json">'
            f"{_safe_json_for_script(studio_cfg)}"
            "</script>"
        )
        head, sep, tail = html_text.rpartition("</body>")
        if sep:
            rendered = f"{head}{script_tag}\n{sep}{tail}"
        else:
            rendered = f"{html_text}\n{script_tag}\n"
        return rendered.encode("utf-8")

    def _config_payload(self) -> dict[str, Any]:
        rec = self._config.recognition
        has_env_key = bool(
            os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "").strip()
            or (
                rec.provider != "sidecar"
                and not is_local_endpoint(rec.base_url)
                and os.environ.get("OPENAI_API_KEY", "").strip()
            )
        )
        has_api_key = bool((rec.api_key or "").strip()) or has_env_key
        providers_payload = [
            {
                "name": name,
                "base_url": PROVIDER_PRESETS[name]["base_url"],
                "model": PROVIDER_PRESETS[name]["model"],
                "is_local": is_local_endpoint(PROVIDER_PRESETS[name]["base_url"]),
            }
            for name in PROVIDER_NAMES
        ]
        return {
            "version": __version__,
            "lang": self._lang,
            "work_root": str(self.work_root),
            "output_root": str(self.output_root),
            "defaults": {
                "provider": rec.provider,
                "base_url": rec.base_url,
                "model": rec.model,
                "has_api_key": has_api_key,
                "mode": "auto",
                "formats": [fmt.value for fmt in self._config.export.formats],
                "enhance": self._config.ingest.photo_enhance,
                "dewarp": self._config.ingest.photo_dewarp,
                "dedup_burst": self._config.ingest.photo_dedup_burst,
                "generate_report": True,
            },
            "providers": providers_payload,
            "limits": {
                "max_upload_bytes": MAX_UPLOAD_BYTES,
                "max_files_per_upload": MAX_FILES_PER_UPLOAD,
                "max_total_uploads": MAX_TOTAL_UPLOADS,
            },
            "recent_jobs": self._job_manager.list_jobs()[:30],
        }

    def _check_vlm_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        rec = self._config.recognition
        req_provider = (
            str(body["provider"]).strip().lower()
            if isinstance(body.get("provider"), str) and body["provider"].strip()
            else rec.provider
        )
        if req_provider not in PROVIDER_NAMES:
            raise ValueError(f"Invalid provider {req_provider!r}")

        req_base_url = (
            str(body["base_url"]).strip()
            if isinstance(body.get("base_url"), str) and body["base_url"].strip()
            else None
        )
        req_model = (
            str(body["model"]).strip()
            if isinstance(body.get("model"), str) and body["model"].strip()
            else None
        )
        req_api_key = (
            str(body["api_key"]).strip()
            if isinstance(body.get("api_key"), str) and body["api_key"].strip()
            else None
        )
        timeout_sec = float(body.get("timeout_sec") or 10.0)
        timeout_sec = max(1.0, min(60.0, timeout_sec))

        if req_provider != rec.provider:
            rec_data: dict[str, Any] = {"provider": req_provider}
            if req_base_url:
                rec_data["base_url"] = req_base_url
            if req_model:
                rec_data["model"] = req_model
            if req_api_key:
                rec_data["api_key"] = req_api_key
            effective = RecognitionConfig.model_validate(rec_data)
        else:
            updates: dict[str, Any] = {}
            if req_base_url:
                updates["base_url"] = req_base_url
            if req_model:
                updates["model"] = req_model
            if req_api_key:
                updates["api_key"] = req_api_key
            effective = rec.model_copy(update=updates) if updates else rec

        if not (effective.api_key or "").strip():
            env_key = os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "").strip()
            if (
                not env_key
                and effective.provider != "sidecar"
                and not is_local_endpoint(effective.base_url)
            ):
                env_key = os.environ.get("OPENAI_API_KEY", "").strip()
            if env_key:
                effective = effective.model_copy(update={"api_key": env_key})

        secrets_list = _collect_known_secrets(rec.api_key, effective.api_key, req_api_key or "")
        result = check_vlm_endpoint(effective, timeout_sec=timeout_sec)
        payload = dataclasses.asdict(result)
        payload["ok"] = bool(
            result.configured and result.reachable and result.model_found is not False
        )
        payload["configured"] = bool(recognition_is_configured(effective) and result.configured)
        if payload.get("error"):
            payload["error"] = _redact_text(str(payload["error"]), secrets_list)
        if payload.get("hint"):
            payload["hint"] = _redact_text(str(payload["hint"]), secrets_list)
        return payload

    def _build_handler_class(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                *,
                content_type: str,
                head_only: bool = False,
                close: bool = False,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                if close:
                    self.close_connection = True
                self.send_response(int(status))
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if extra_headers:
                    for key, val in extra_headers.items():
                        self.send_header(key, val)
                if close:
                    self.send_header("Connection", "close")
                self.end_headers()
                if not head_only and body:
                    self.wfile.write(body)

            def _send_json(
                self,
                status: int,
                payload: dict[str, Any],
                *,
                head_only: bool = False,
                close: bool = False,
            ) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(
                    status,
                    encoded,
                    content_type="application/json; charset=utf-8",
                    head_only=head_only,
                    close=close,
                )

            def _check_host(self, *, head_only: bool = False) -> bool:
                if not owner._is_valid_host(self.headers.get_all("Host")):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "invalid_host"},
                        head_only=head_only,
                        close=True,
                    )
                    return False
                return True

            def _check_token(self, *, head_only: bool = False) -> bool:
                if not owner._is_valid_token(self.headers.get("X-VS-Token")):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "forbidden"},
                        head_only=head_only,
                        close=True,
                    )
                    return False
                return True

            def _validate_content_length(
                self,
                *,
                max_bytes: int,
                require_header: bool = True,
                require_positive: bool = False,
            ) -> int | None:
                if self.headers.get_all("Transfer-Encoding"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "transfer_encoding_not_supported"},
                        close=True,
                    )
                    return None
                cl_headers = self.headers.get_all("Content-Length") or []
                if len(cl_headers) == 0:
                    if require_header:
                        self._send_json(
                            HTTPStatus.LENGTH_REQUIRED,
                            {"error": "content_length_required"},
                            close=True,
                        )
                        return None
                    return 0
                if len(cl_headers) > 1:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_content_length"},
                        close=True,
                    )
                    return None
                raw_cl = cl_headers[0].strip()
                if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_content_length"},
                        close=True,
                    )
                    return None
                content_length = int(raw_cl)
                if require_positive and content_length <= 0:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_content_length"},
                        close=True,
                    )
                    return None
                if content_length > max_bytes:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"error": "payload_too_large"},
                        close=True,
                    )
                    return None
                return content_length

            def _read_json_body(
                self,
                *,
                allow_empty: bool = False,
                max_bytes: int = MAX_JSON_BODY_BYTES,
            ) -> dict[str, Any] | None:
                content_length = self._validate_content_length(
                    max_bytes=max_bytes,
                    require_header=not allow_empty,
                )
                if content_length is None:
                    return None
                if content_length == 0:
                    return {} if allow_empty else self._reject_json("empty_body")
                body = self.rfile.read(content_length)
                if len(body) != content_length:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "truncated_body"},
                        close=True,
                    )
                    return None
                try:
                    decoded = body.decode("utf-8")
                    parsed = json.loads(decoded)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_json"},
                    )
                    return None
                if not isinstance(parsed, dict):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "json_object_required"},
                    )
                    return None
                return parsed

            def _reject_json(self, code: str) -> None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": code})
                return None

            def _handle_upload(self) -> None:
                content_length = self._validate_content_length(
                    max_bytes=MAX_UPLOAD_BYTES,
                    require_header=True,
                    require_positive=True,
                )
                if content_length is None:
                    return

                raw_filename = self.headers.get("X-VS-Filename")
                if raw_filename is None or not raw_filename.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "missing_filename"},
                        close=True,
                    )
                    return

                try:
                    upload_id = owner._job_manager.validate_upload_id(
                        self.headers.get("X-VS-Upload-Id")
                    )
                    sanitized_name, kind = _sanitize_upload_filename(raw_filename)
                except ValueError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_upload_request", "detail": str(exc)},
                        close=True,
                    )
                    return

                try:
                    target_path, part_path, final_name = (
                        owner._job_manager.reserve_upload_destination(
                            upload_id, sanitized_name
                        )
                    )
                except OverflowError as exc:
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {"error": "upload_limit_exceeded", "detail": str(exc)},
                        close=True,
                    )
                    return
                except ValueError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_upload_request", "detail": str(exc)},
                        close=True,
                    )
                    return

                committed = False
                bytes_written = 0
                error_response: tuple[HTTPStatus, dict[str, Any]] | None = None
                try:
                    remaining = content_length
                    with part_path.open("wb") as fh:
                        while remaining > 0:
                            chunk = self.rfile.read(min(UPLOAD_CHUNK_SIZE, remaining))
                            if not chunk:
                                break
                            fh.write(chunk)
                            bytes_written += len(chunk)
                            remaining -= len(chunk)

                    if bytes_written != content_length:
                        error_response = (
                            HTTPStatus.BAD_REQUEST,
                            {
                                "error": "truncated_upload",
                                "expected": content_length,
                                "received": bytes_written,
                            },
                        )
                    else:
                        for attempt in range(3):
                            try:
                                os.replace(part_path, target_path)
                                break
                            except PermissionError:
                                if attempt == 2:
                                    raise
                                time.sleep(0.05)
                        committed = True
                except OSError as exc:
                    error_response = (
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"upload_write_failed: {exc.__class__.__name__}"},
                    )
                finally:
                    owner._job_manager.release_upload_reservation(
                        target_path, committed=committed
                    )
                    if part_path.exists():
                        try:
                            part_path.unlink()
                        except OSError:
                            pass

                if error_response is not None:
                    self._send_json(error_response[0], error_response[1], close=True)
                    return

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "upload_id": upload_id,
                        "filename": final_name,
                        "size_bytes": bytes_written,
                        "kind": kind,
                    },
                )

            def _handle_save_review(self, job_id: str) -> None:
                body = self._read_json_body(
                    allow_empty=False, max_bytes=MAX_REVIEW_BYTES
                )
                if body is None:
                    return
                try:
                    result = owner._job_manager.save_review_payload(job_id, body)
                except PipelineError:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "invalid_job_id"},
                    )
                    return
                except FileNotFoundError:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "job_not_found"},
                    )
                    return
                except ValueError as exc:
                    msg = str(exc)
                    if msg == "unsafe_review_keys":
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "unsafe_review_keys"},
                        )
                    elif msg == "job_id_mismatch":
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "job_id_mismatch"},
                        )
                    elif msg.startswith("invalid_review_schema:"):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {
                                "error": "invalid_review_schema",
                                "detail": msg.split(":", 1)[1],
                            },
                        )
                    else:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "invalid_review_payload", "detail": msg},
                        )
                    return
                except OSError as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"write_failed: {exc}"},
                    )
                    return
                self._send_json(HTTPStatus.OK, result)

            def _handle_get_or_head(self, *, head_only: bool) -> None:
                if not self._check_host(head_only=head_only):
                    return
                raw_path = urlsplit(self.path).path

                if raw_path.startswith("/api/"):
                    if not self._check_token(head_only=head_only):
                        return
                    if raw_path == "/api/config":
                        self._send_json(
                            HTTPStatus.OK,
                            owner._config_payload(),
                            head_only=head_only,
                        )
                        return
                    if raw_path == "/api/jobs":
                        self._send_json(
                            HTTPStatus.OK,
                            {"jobs": owner._job_manager.list_jobs()},
                            head_only=head_only,
                        )
                        return
                    if raw_path.startswith("/api/jobs/"):
                        tail = raw_path[len("/api/jobs/") :]
                        if "/artifacts/" in tail:
                            job_part, _, name_part = tail.partition("/artifacts/")
                            job_id = unquote(job_part)
                            status, artifact_path = owner._job_manager.resolve_artifact_path(
                                job_id, name_part
                            )
                            if status != HTTPStatus.OK or artifact_path is None:
                                self._send_json(
                                    status,
                                    {
                                        "error": (
                                            "forbidden"
                                            if status == HTTPStatus.FORBIDDEN
                                            else "not_found"
                                        )
                                    },
                                    head_only=head_only,
                                )
                                return
                            try:
                                data = artifact_path.read_bytes()
                            except OSError:
                                self._send_json(
                                    HTTPStatus.NOT_FOUND,
                                    {"error": "not_found"},
                                    head_only=head_only,
                                )
                                return
                            ext = artifact_path.suffix.lower()
                            content_type = _ARTIFACT_MIME_OVERRIDES.get(
                                ext, _guess_mime_type(artifact_path)
                            )
                            encoded_name = quote(artifact_path.name, safe="")
                            self._send_bytes(
                                HTTPStatus.OK,
                                data,
                                content_type=content_type,
                                head_only=head_only,
                                extra_headers={
                                    "Content-Disposition": (
                                        f"attachment; filename*=UTF-8''{encoded_name}"
                                    )
                                },
                            )
                            return

                        if "/" in tail:
                            job_part, _, sub_part = tail.partition("/")
                            if job_part and sub_part in {"review", "report-status"}:
                                job_id = unquote(job_part)
                                try:
                                    payload = (
                                        owner._job_manager.read_review_payload(job_id)
                                        if sub_part == "review"
                                        else owner._job_manager.read_report_status_payload(
                                            job_id
                                        )
                                    )
                                except PipelineError:
                                    self._send_json(
                                        HTTPStatus.FORBIDDEN,
                                        {"error": "invalid_job_id"},
                                        head_only=head_only,
                                    )
                                    return
                                except FileNotFoundError:
                                    self._send_json(
                                        HTTPStatus.NOT_FOUND,
                                        {"error": "job_not_found"},
                                        head_only=head_only,
                                    )
                                    return
                                self._send_json(
                                    HTTPStatus.OK,
                                    payload,
                                    head_only=head_only,
                                )
                                return

                        if "/" not in tail and tail:
                            job_id = unquote(tail)
                            try:
                                detail = owner._job_manager.get_job_detail(job_id)
                            except PipelineError:
                                self._send_json(
                                    HTTPStatus.FORBIDDEN,
                                    {"error": "invalid_job_id"},
                                    head_only=head_only,
                                )
                                return
                            if detail is None:
                                self._send_json(
                                    HTTPStatus.NOT_FOUND,
                                    {"error": "job_not_found"},
                                    head_only=head_only,
                                )
                                return
                            self._send_json(
                                HTTPStatus.OK,
                                detail,
                                head_only=head_only,
                            )
                            return

                    if raw_path in {"/api/uploads", "/api/check-vlm", "/api/shutdown"}:
                        self._send_json(
                            HTTPStatus.METHOD_NOT_ALLOWED,
                            {"error": "method_not_allowed"},
                            head_only=head_only,
                            close=True,
                        )
                        return

                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "not_found"},
                        head_only=head_only,
                    )
                    return

                if raw_path == "/":
                    try:
                        body = owner._render_studio_html()
                    except OSError:
                        self._send_json(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"error": "studio_template_missing"},
                            head_only=head_only,
                        )
                        return
                    self._send_bytes(
                        HTTPStatus.OK,
                        body,
                        content_type="text/html; charset=utf-8",
                        head_only=head_only,
                    )
                    return

                if raw_path.startswith("/reports/"):
                    rest = raw_path[len("/reports/") :]
                    job_part, sep, rel_part = rest.partition("/")
                    if not job_part or not sep or not rel_part:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": "not_found"},
                            head_only=head_only,
                        )
                        return
                    decoded_job = unquote(job_part)
                    status, asset_path = owner._job_manager.resolve_report_asset(
                        decoded_job, rel_part
                    )
                    if status != HTTPStatus.OK or asset_path is None:
                        self._send_json(
                            status,
                            {
                                "error": (
                                    "forbidden"
                                    if status == HTTPStatus.FORBIDDEN
                                    else "not_found"
                                )
                            },
                            head_only=head_only,
                        )
                        return
                    if rel_part == "inspection_report.html":
                        try:
                            work_dir, _so, _eo = owner._job_manager.resolve_job_dirs(
                                decoded_job
                            )
                        except PipelineError:
                            work_dir = None
                        if work_dir is not None and work_dir.is_dir():
                            try:
                                mtime_ns = asset_path.stat().st_mtime_ns
                                html_text = asset_path.read_text(encoding="utf-8")
                            except OSError:
                                self._send_json(
                                    HTTPStatus.NOT_FOUND,
                                    {"error": "not_found"},
                                    head_only=head_only,
                                )
                                return
                            validated_id = work_dir.name
                            encoded_job = quote(validated_id, safe="")
                            live_config = {
                                "job_id": validated_id,
                                "token": owner._token,
                                "poll_ms": DEFAULT_POLL_MS,
                                "report_mtime_ns": mtime_ns,
                                "review_url": f"/api/jobs/{encoded_job}/review",
                                "status_url": f"/api/jobs/{encoded_job}/report-status",
                                "shutdown_url": "",
                            }
                            data = _inject_live_config(html_text, live_config).encode(
                                "utf-8"
                            )
                            self._send_bytes(
                                HTTPStatus.OK,
                                data,
                                content_type="text/html; charset=utf-8",
                                head_only=head_only,
                            )
                            return
                    try:
                        data = asset_path.read_bytes()
                    except OSError:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": "not_found"},
                            head_only=head_only,
                        )
                        return
                    self._send_bytes(
                        HTTPStatus.OK,
                        data,
                        content_type=_guess_mime_type(asset_path),
                        head_only=head_only,
                    )
                    return

                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found"},
                    head_only=head_only,
                )

            def do_GET(self) -> None:
                self._handle_get_or_head(head_only=False)

            def do_HEAD(self) -> None:
                self._handle_get_or_head(head_only=True)

            def do_POST(self) -> None:
                if not self._check_host():
                    return
                raw_path = urlsplit(self.path).path
                if not raw_path.startswith("/api/"):
                    self._send_json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"error": "method_not_allowed"},
                        close=True,
                    )
                    return
                if not self._check_token():
                    return

                if raw_path == "/api/uploads":
                    self._handle_upload()
                    return

                if raw_path == "/api/check-vlm":
                    body = self._read_json_body(allow_empty=True)
                    if body is None:
                        return
                    try:
                        result = owner._check_vlm_payload(body)
                    except ValueError as exc:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "invalid_request", "detail": str(exc)},
                        )
                        return
                    self._send_json(HTTPStatus.OK, result)
                    return

                if raw_path == "/api/jobs":
                    if owner._job_manager.is_stopping:
                        cl = self._validate_content_length(
                            max_bytes=MAX_JSON_BODY_BYTES, require_header=False
                        )
                        if cl is None:
                            return
                        self._send_json(
                            HTTPStatus.SERVICE_UNAVAILABLE,
                            {"error": "server_shutting_down"},
                            close=True,
                        )
                        return
                    body = self._read_json_body(allow_empty=False)
                    if body is None:
                        return
                    try:
                        record = owner._job_manager.submit(body)
                    except RuntimeError:
                        self._send_json(
                            HTTPStatus.SERVICE_UNAVAILABLE,
                            {"error": "server_shutting_down"},
                            close=True,
                        )
                        return
                    except FileExistsError as exc:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "job_already_exists", "detail": str(exc)},
                        )
                        return
                    except (ValueError, PipelineError) as exc:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "invalid_job_request", "detail": str(exc)},
                        )
                        return
                    self._send_json(
                        HTTPStatus.ACCEPTED,
                        {
                            "job_id": record.job_id,
                            "status": record.status,
                            "stage": record.stage,
                        },
                    )
                    return

                if raw_path.startswith("/api/jobs/"):
                    tail = raw_path[len("/api/jobs/") :]
                    if "/" in tail:
                        job_part, _, sub_part = tail.partition("/")
                        if job_part and sub_part == "review":
                            self._handle_save_review(unquote(job_part))
                            return
                        if job_part and sub_part == "revise":
                            if owner._job_manager.is_stopping:
                                cl = self._validate_content_length(
                                    max_bytes=MAX_REVIEW_BYTES, require_header=False
                                )
                                if cl is None:
                                    return
                                self._send_json(
                                    HTTPStatus.SERVICE_UNAVAILABLE,
                                    {"error": "server_shutting_down"},
                                    close=True,
                                )
                                return
                            job_id = unquote(job_part)
                            try:
                                _validate_studio_job_id(job_id)
                            except PipelineError:
                                self._send_json(
                                    HTTPStatus.FORBIDDEN,
                                    {"error": "invalid_job_id"},
                                    close=True,
                                )
                                return
                            body = self._read_json_body(
                                allow_empty=True, max_bytes=MAX_REVIEW_BYTES
                            )
                            if body is None:
                                return
                            try:
                                result = owner._job_manager.revise_job(job_id, body)
                            except JobBusyError as exc:
                                self._send_json(
                                    HTTPStatus.CONFLICT,
                                    {"error": "job_busy", "detail": str(exc)},
                                )
                                return
                            except UnsupportedRevisionTargetError as exc:
                                self._send_json(
                                    HTTPStatus.BAD_REQUEST,
                                    {
                                        "error": "batch_collection_revision_unsupported",
                                        "detail": str(exc),
                                    },
                                )
                                return
                            except RevisionNotFoundError as exc:
                                self._send_json(
                                    HTTPStatus.NOT_FOUND,
                                    {"error": "job_not_found", "detail": str(exc)},
                                )
                                return
                            except RuntimeError:
                                self._send_json(
                                    HTTPStatus.SERVICE_UNAVAILABLE,
                                    {"error": "server_shutting_down"},
                                    close=True,
                                )
                                return
                            except (ValueError, PipelineError, RevisionError) as exc:
                                self._send_json(
                                    HTTPStatus.BAD_REQUEST,
                                    {
                                        "error": "invalid_revision_request",
                                        "detail": str(exc),
                                    },
                                )
                                return
                            status_code = (
                                HTTPStatus.OK
                                if result.get("mode") == "plan_only"
                                else HTTPStatus.ACCEPTED
                            )
                            self._send_json(status_code, result)
                            return

                if raw_path == "/api/shutdown":
                    cl = self._validate_content_length(
                        max_bytes=4096, require_header=False
                    )
                    if cl is None:
                        return
                    if cl > 0:
                        self.rfile.read(cl)
                    owner._job_manager.begin_shutdown()
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "stopping": True},
                        close=True,
                    )
                    owner._schedule_client_shutdown()
                    return

                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found"},
                    close=True,
                )

            def do_PUT(self) -> None:
                if not self._check_host():
                    return
                raw_path = urlsplit(self.path).path
                if raw_path.startswith("/api/jobs/"):
                    tail = raw_path[len("/api/jobs/") :]
                    if "/" in tail:
                        job_part, _, sub_part = tail.partition("/")
                        if job_part and sub_part == "review":
                            if not self._check_token():
                                return
                            self._handle_save_review(unquote(job_part))
                            return
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "method_not_allowed"},
                    close=True,
                )

            def _reject_method(self) -> None:
                if not self._check_host():
                    return
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "method_not_allowed"},
                    close=True,
                )

            do_DELETE = _reject_method
            do_PATCH = _reject_method
            do_OPTIONS = _reject_method

        return _Handler


__all__ = [
    "MAX_FILES_PER_UPLOAD",
    "MAX_JOB_LOGS",
    "MAX_PREVIEW_BYTES",
    "MAX_TOTAL_UPLOADS",
    "MAX_UPLOAD_BYTES",
    "STUDIO_TEMPLATE_PATH",
    "StudioJobManager",
    "StudioJobRecord",
    "UPLOAD_CHUNK_SIZE",
    "WebStudioServer",
]

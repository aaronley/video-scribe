"""Read-only filesystem views, path resolution, and frame/source inspectors for Studio."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from PIL import Image
from pydantic import ValidationError

from video_scribe.batch import SUPPORTED_VIDEO_EXTENSIONS
from video_scribe.ingest.images import ALL_IMAGE_EXTENSIONS, _natural_key
from video_scribe.pipeline import PipelineError, _is_full_roi
from video_scribe.revision import (
    ReviewDocument,
    RevisionError,
    default_review_path,
    extract_actionable_items,
    load_revision_history,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import JobManifest
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore
from video_scribe.web import privacy_views as _privacy_views
from video_scribe.web.http_security import (
    ALLOWED_STATIC_DIRS,
    PROTO_POLLUTION_KEYS,
    atomic_write_json,
    guess_mime_type,
    has_unsafe_json_keys,
    resolve_allowlisted_static_path,
)
from video_scribe.web.job_models import (
    _CONTROL_CHARS_RE,
    _FORBIDDEN_JOB_FILES,
    MAX_PREVIEW_BYTES,
    StudioJobRecord,
    _artifact_kind,
    _collect_known_secrets,
    _is_allowlisted_artifact_name,
    _redact_text,
    _truncate_utf8_text,
    _validate_studio_job_id,
    resolve_job_dirs,
)
from video_scribe.web.privacy_views import sanitize_job_source_name_if_private as _sanitize_source


def _parse_single_manifest_summary(
    name: str, manifest_path: Path, eff_out: Path | None, secrets_list: Sequence[str]
) -> dict[str, Any] | None:
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    raw_vm = raw.get("video_meta")
    video_meta: dict[str, Any] = raw_vm if isinstance(raw_vm, dict) else {}
    source_raw = str(video_meta.get("path") or "")
    codec = str(video_meta.get("codec") or "")
    return {
        "job_id": name,
        "source_kind": "images" if codec == "image_sequence" else "video",
        "source_display": Path(source_raw).name if source_raw else name,
        "status": str(raw.get("status") or "unknown"),
        "stage": str(raw.get("current_stage") or "unknown"),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "error": _redact_text(
            str(raw["error_message"]) if raw.get("error_message") else None, secrets_list
        ),
        "has_report": bool(eff_out and (eff_out / "inspection_report.html").is_file()),
        "is_batch_collection": False,
        "historical": True,
    }


def _parse_batch_manifest_summary(
    name: str, batch_manifest_path: Path, eff_out: Path | None
) -> dict[str, Any] | None:
    try:
        raw = json.loads(batch_manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    root_raw = str(raw.get("root_dir") or "")
    title_raw = str(raw.get("title") or "").strip()
    items_raw = raw.get("items") if isinstance(raw.get("items"), list) else []
    display_base = title_raw or (Path(root_raw).name if root_raw else name)
    status_val = str(raw.get("status") or "unknown")
    updated_at = str(raw.get("updated_at") or "")
    return {
        "job_id": name,
        "source_kind": "batch_collection",
        "source_display": f"{display_base} ({len(items_raw)} items)" if items_raw else display_base,
        "status": status_val,
        "stage": "done" if status_val == "completed" else status_val,
        "created_at": str(raw.get("created_at") or updated_at),
        "updated_at": updated_at,
        "error": None,
        "has_report": bool(eff_out and (eff_out / "inspection_report.html").is_file()),
        "is_batch_collection": True,
        "historical": True,
    }


def scan_historical_jobs(
    work_root: Path, output_root: Path, base_api_key: str
) -> dict[str, dict[str, Any]]:
    """Read-only scan of ``manifest.json`` and ``batch_manifest.json``."""
    results: dict[str, dict[str, Any]] = {}
    if not work_root.is_dir():
        return results
    secrets_list = _collect_known_secrets(base_api_key)
    try:
        entries = sorted(work_root.iterdir(), key=lambda p: p.name)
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
            _wd, _so, eff_out = resolve_job_dirs(work_root, output_root, name)
            summary = _parse_single_manifest_summary(name, manifest_path, eff_out, secrets_list)
            if summary is not None:
                summary["source_display"] = _sanitize_source(entry, summary["source_display"])
                results[name] = summary
            continue
        if batch_manifest_path.is_file():
            _wd, _so, eff_out = resolve_job_dirs(work_root, output_root, name)
            summary = _parse_batch_manifest_summary(name, batch_manifest_path, eff_out)
            if summary is not None:
                summary["source_display"] = _sanitize_source(entry, summary["source_display"])
                results[name] = summary
    return results


def collect_artifacts_and_preview(
    job_id: str, output_dir: Path | None
) -> tuple[list[dict[str, Any]], str | None, str]:
    """List allowlisted output artifacts, report URL, and truncated Markdown preview."""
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


def append_failed_export_statuses(work_dir: Path, artifacts: list[dict[str, Any]]) -> None:
    """Append failed format entries recorded in ``export_artifacts.json``."""
    ok_kinds = {str(art.get("kind") or "") for art in artifacts}
    status_path = work_dir / "export_artifacts.json"
    if not status_path.is_file():
        return
    try:
        status_data = json.loads(status_path.read_text(encoding="utf-8"))
        for item in status_data.get("artifacts", []):
            if not isinstance(item, dict):
                continue
            fmt = str(item.get("fmt") or "").strip().lower()
            if not fmt or item.get("state") != "failed" or fmt in ok_kinds:
                continue
            artifacts.append(
                {
                    "name": fmt.upper(),
                    "kind": fmt,
                    "fmt": fmt,
                    "state": "failed",
                    "engine": "failed",
                    "size_bytes": 0,
                    "download_url": None,
                    "reason": str(item.get("reason") or ""),
                }
            )
    except (OSError, ValueError):
        pass


def summarize_review(work_dir: Path, validated_id: str, lock: threading.Lock) -> dict[str, Any]:
    """Compute actionable review counts for ``get_job_detail``."""
    review_path = default_review_path(work_dir)
    empty: dict[str, Any] = {
        "exists": False,
        "actionable_count": 0,
        "flagged_count": 0,
        "noted_count": 0,
    }
    with lock:
        if not review_path.is_file():
            return empty
        try:
            parsed = json.loads(review_path.read_text(encoding="utf-8-sig"))
            if not isinstance(parsed, dict) or has_unsafe_json_keys(parsed):
                return empty
            doc = ReviewDocument.model_validate(parsed)
            if doc.job_id != validated_id:
                return empty
            actionable = extract_actionable_items(doc)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
            return empty
    return {
        "exists": True,
        "actionable_count": len(actionable),
        "flagged_count": sum(1 for item in actionable if item.status == "flagged"),
        "noted_count": sum(1 for item in actionable if item.note.strip()),
    }


def read_review_payload(
    work_root: Path, output_root: Path, job_id: str, lock: threading.Lock
) -> dict[str, Any]:
    """Read and validate ``review.json`` for a job."""
    work_dir, _so, _eo = resolve_job_dirs(work_root, output_root, job_id)
    validated_id = work_dir.name
    if not work_dir.is_dir():
        raise FileNotFoundError(f"Job {validated_id!r} not found")
    review_path = default_review_path(work_dir)

    def _err(message: str) -> dict[str, Any]:
        return {"exists": False, "review": None, "mtime_ns": None, "error": message}

    with lock:
        if not review_path.is_file():
            return {"exists": False, "review": None, "mtime_ns": None}
        try:
            mtime_ns = review_path.stat().st_mtime_ns
            parsed = json.loads(review_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _err(f"Failed to read review.json: {exc}")
        if not isinstance(parsed, dict):
            return _err("review.json root must be a JSON object")
        if has_unsafe_json_keys(parsed):
            return _err("review.json contains unsafe object keys")
        try:
            doc = ReviewDocument.model_validate(parsed)
        except ValidationError as exc:
            msg = exc.errors()[0].get("msg", "validation failed")
            return _err(f"Invalid review schema: {msg}")
        if doc.job_id != validated_id:
            return _err(f"review.json job_id {doc.job_id!r} does not match job {validated_id!r}")
        return {"exists": True, "review": parsed, "mtime_ns": mtime_ns}


def save_review_payload(
    work_root: Path,
    output_root: Path,
    job_id: str,
    payload: dict[str, Any],
    lock: threading.Lock,
) -> dict[str, Any]:
    """Validate and atomically write ``review.json`` for a job."""
    work_dir, _so, _eo = resolve_job_dirs(work_root, output_root, job_id)
    validated_id = work_dir.name
    if not work_dir.is_dir():
        raise FileNotFoundError(f"Job {validated_id!r} not found")
    if not isinstance(payload, dict):
        raise ValueError("invalid_review_payload")
    if has_unsafe_json_keys(payload):
        raise ValueError("unsafe_review_keys")
    try:
        doc = ReviewDocument.model_validate(payload)
    except ValidationError as exc:
        msg = exc.errors()[0].get("msg", "validation failed")
        raise ValueError(f"invalid_review_schema:{msg}") from exc
    for item in (*doc.items, *doc.actionable_items):
        if item.block_id in PROTO_POLLUTION_KEYS:
            raise ValueError("unsafe_review_keys")
    if doc.job_id != validated_id:
        raise ValueError("job_id_mismatch")

    review_path = default_review_path(work_dir)
    with lock:
        mtime_ns = atomic_write_json(review_path, payload, prefix=".review")
    summary = payload.get("summary")
    return {
        "ok": True,
        "saved_at": datetime.now(UTC).isoformat(),
        "review_path": str(review_path),
        "mtime_ns": mtime_ns,
        "summary": summary if isinstance(summary, dict) else {},
    }


def read_report_status_payload(
    work_root: Path, output_root: Path, job_id: str
) -> dict[str, Any]:
    """Return mtime and revision-history status for live report polling."""
    work_dir, _so, eff_out = resolve_job_dirs(work_root, output_root, job_id)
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


def resolve_artifact_path(
    work_root: Path, output_root: Path, job_id: str, raw_name: str
) -> tuple[int, Path | None]:
    """Resolve an exported artifact strictly from ``job_output_dir``."""
    try:
        _wd, _so, eff_out = resolve_job_dirs(work_root, output_root, job_id)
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


def resolve_report_asset(
    work_root: Path, output_root: Path, job_id: str, raw_relpath: str
) -> tuple[int, Path | None]:
    """Resolve ``inspection_report.html`` or allowlisted static assets."""
    try:
        _wd, _so, eff_out = resolve_job_dirs(work_root, output_root, job_id)
    except PipelineError:
        return HTTPStatus.FORBIDDEN, None
    return resolve_allowlisted_static_path(
        eff_out,
        raw_relpath,
        allowed_dirs=ALLOWED_STATIC_DIRS,
        allowed_root_files={"inspection_report.html"},
        forbidden_top_names=_FORBIDDEN_JOB_FILES,
        require_leading_slash=False,
    )


def _source_err(code: str, message_key: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message_key": message_key}


def _source_ok(name: str, total_bytes: int, kind: str, count: int) -> dict[str, Any]:
    est = (
        max(total_bytes * 3, 16 * 1024 * 1024)
        if kind == "images"
        else max(total_bytes * 2, 64 * 1024 * 1024)
    )
    return {
        "ok": True,
        "name": name,
        "bytes": total_bytes,
        "duration_s": None,
        "kind": kind,
        "count": count,
        "estimated_work_bytes": est,
    }


def _check_source_directory(src_dir: Path) -> dict[str, Any]:
    if not os.access(src_dir, os.R_OK):
        return _source_err("unreadable", "err.file.unreadable")
    videos: list[Path] = []
    images: list[Path] = []
    try:
        for entry in sorted(src_dir.iterdir(), key=lambda item: _natural_key(item.name)):
            if not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if ext in SUPPORTED_VIDEO_EXTENSIONS:
                videos.append(entry)
            elif ext in ALL_IMAGE_EXTENSIONS:
                images.append(entry)
    except OSError:
        return _source_err("unreadable", "err.file.unreadable")

    if len(videos) > 1 or (videos and images):
        all_files = videos + images
        total_bytes = sum(f.stat().st_size for f in all_files if f.is_file())
        return _source_ok(src_dir.name, total_bytes, "batch_collection", len(all_files))
    if len(videos) == 1 and not images:
        return _source_ok(videos[0].name, videos[0].stat().st_size, "video", 1)
    if images:
        total_bytes = sum(f.stat().st_size for f in images)
        return _source_ok(src_dir.name, total_bytes, "images", len(images))
    return _source_err("unsupported", "err.file.unreadable")


def _check_source_files(resolved_paths: list[Path]) -> dict[str, Any]:
    videos: list[Path] = []
    images: list[Path] = []
    total_bytes = 0
    for p in resolved_paths:
        if not p.is_file():
            return _source_err("unsupported", "err.file.unreadable")
        try:
            with p.open("rb") as fh:
                fh.read(1)
            total_bytes += p.stat().st_size
        except OSError:
            return _source_err("unreadable", "err.file.unreadable")
        ext = p.suffix.lower()
        if ext in SUPPORTED_VIDEO_EXTENSIONS:
            videos.append(p)
        elif ext in ALL_IMAGE_EXTENSIONS:
            images.append(p)
        else:
            return _source_err("unsupported", "err.file.unreadable")

    if videos and images:
        return _source_err("unsupported", "err.file.unreadable")
    if len(videos) > 1:
        return _source_ok(f"{len(videos)} videos", total_bytes, "batch_collection", len(videos))
    if len(videos) == 1:
        return _source_ok(videos[0].name, total_bytes, "video", 1)
    name = images[0].name if len(images) == 1 else f"{len(images)} images"
    return _source_ok(name, total_bytes, "images", len(images))


def check_source_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a local path or list of paths without mutating job state."""
    if not isinstance(payload, dict):
        raise ValueError("Source check payload must be a JSON object")
    raw_paths = payload.get("paths")
    raw_path = payload.get("path")
    candidates: list[str] = []
    if isinstance(raw_paths, list):
        for item in raw_paths:
            if not isinstance(item, str) or not item.strip():
                return _source_err("not_found", "err.path.notfound")
            candidates.append(item.strip())
    elif isinstance(raw_path, str) and raw_path.strip():
        candidates = [raw_path.strip()]
    else:
        return _source_err("not_found", "err.path.notfound")

    if not candidates or any(_CONTROL_CHARS_RE.search(c) for c in candidates):
        return _source_err("not_found", "err.path.notfound")
    resolved_paths = [Path(c) for c in candidates]
    for p in resolved_paths:
        if not p.exists():
            return _source_err("not_found", "err.path.notfound")
    if len(resolved_paths) == 1 and resolved_paths[0].is_dir():
        return _check_source_directory(resolved_paths[0])
    return _check_source_files(resolved_paths)


def format_frame_label(kf: KeyframeRecord, is_images: bool) -> str:
    """Format a human-readable frame badge label for the frame picker."""
    if is_images:
        return f"#{kf.seq_index + 1:02d} · {Path(kf.image_path).name}"
    total_s = max(0, int(round(kf.timestamp_sec)))
    hours, rem = divmod(total_s, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _classify_keyframe_items(
    validated_id: str, keyframes: Sequence[KeyframeRecord], is_images: bool
) -> tuple[list[dict[str, Any]], str | None]:
    sharp_vals = sorted(kf.sharpness for kf in keyframes if kf.sharpness > 0.0)
    median_sharp = sharp_vals[len(sharp_vals) // 2] if sharp_vals else 0.0
    all_items: list[dict[str, Any]] = []
    encoded_job = quote(validated_id, safe="")
    for kf in keyframes:
        quality, keep = "sharp", True
        if median_sharp > 0.0 and kf.sharpness < 0.35 * median_sharp:
            quality, keep = "blur", False
        elif kf.overlap_ratio_est >= 0.92 and kf.seq_index > 0:
            quality, keep = "dup", False
        elif kf.trigger_kind == FrameTriggerKind.SCENE_JUMP or (
            kf.height > 0 and abs(kf.scroll_dy_from_prev) > 0.8 * kf.height
        ):
            quality, keep = "motion", True
        encoded_fid = quote(kf.frame_id, safe="")
        all_items.append(
            {
                "id": kf.frame_id,
                "idx": kf.seq_index,
                "t_ms": int(round(kf.timestamp_sec * 1000)),
                "label": format_frame_label(kf, is_images),
                "chapter": None,
                "source_name": Path(kf.image_path).name if is_images else None,
                "thumb_url": f"/api/jobs/{encoded_job}/frames/{encoded_fid}/thumb?w=320",
                "full_url": f"/api/jobs/{encoded_job}/frames/{encoded_fid}/full",
                "width": kf.width,
                "height": kf.height,
                "sharpness": kf.sharpness,
                "motion": kf.scroll_dy_from_prev,
                "quality": quality,
                "dup_of": None,
                "recommended_keep": keep,
            }
        )
    if all_items and not any(item["recommended_keep"] for item in all_items):
        all_items[0]["recommended_keep"] = True

    kept_items = [item for item in all_items if item["recommended_keep"]]
    rep_frame_id = (
        str(kept_items[len(kept_items) // 2]["id"])
        if kept_items
        else (str(all_items[0]["id"]) if all_items else None)
    )
    return all_items, rep_frame_id


def _resolve_frame_roi_metadata(
    work_dir: Path, manifest: JobManifest | None
) -> tuple[list[float], list[float]]:
    suggested_trim = [0.0, 0.06, 1.0, 0.94]
    if (
        manifest
        and manifest.roi is not None
        and manifest.video_meta.width > 0
        and manifest.video_meta.height > 0
    ):
        roi = manifest.roi
        vw, vh = float(manifest.video_meta.width), float(manifest.video_meta.height)
        cand = [
            round(max(0.0, min(1.0, roi.content_x / vw)), 4),
            round(max(0.0, min(1.0, roi.content_y / vh)), 4),
            round(max(0.0, min(1.0, (roi.content_x + roi.content_width) / vw)), 4),
            round(max(0.0, min(1.0, (roi.content_y + roi.content_height) / vh)), 4),
        ]
        if (cand[2] - cand[0]) >= 0.05 and (cand[3] - cand[1]) >= 0.05 and not _is_full_roi(cand):
            suggested_trim = cand

    current_roi = [0.0, 0.0, 1.0, 1.0]
    sel_path = work_dir / "frame_selection.json"
    if sel_path.is_file():
        try:
            sel_raw = json.loads(sel_path.read_text(encoding="utf-8-sig"))
            if (
                isinstance(sel_raw, dict)
                and isinstance(sel_raw.get("roi_norm"), list)
                and len(sel_raw["roi_norm"]) == 4
            ):
                current_roi = [float(x) for x in sel_raw["roi_norm"]]
        except (OSError, ValueError, TypeError):
            pass
    return current_roi, suggested_trim


def build_job_frames_payload(
    work_root: Path,
    output_root: Path,
    job_id: str,
    *,
    default_batch_page: int,
    default_batch_scroll: int,
    default_formats: Sequence[ExportFormat],
    job_formats: Sequence[ExportFormat] | None,
    offset: int = 0,
    limit: int = 500,
) -> dict[str, Any]:
    """Assemble paginated keyframe picker metadata and ROI suggestions."""
    work_dir, _so, _eo = resolve_job_dirs(work_root, output_root, job_id)
    validated_id = work_dir.name
    if not work_dir.is_dir() or not (work_dir / "state.db").is_file():
        raise FileNotFoundError(f"Job {validated_id!r} not found")

    store = JobStore(work_dir)
    manifest = store.load_manifest()
    keyframes = store.load_keyframes()
    is_images = bool(manifest and manifest.video_meta.codec == "image_sequence")
    all_items, rep_frame_id = _classify_keyframe_items(validated_id, keyframes, is_images)
    if _privacy_views.is_private_job_dir(work_root, validated_id):
        for item in all_items:
            item["source_name"] = "privacy-protected-source"
    detected_mode = manifest.detected_mode if manifest else MotionMode.AUTO
    batch_size = (
        default_batch_page
        if detected_mode == MotionMode.PAGE_FLIP
        else default_batch_scroll
    )
    current_roi, suggested_trim = _resolve_frame_roi_metadata(work_dir, manifest)
    formats = [fmt.value for fmt in (job_formats or default_formats)]
    return {
        "job_id": validated_id,
        "mode": "photos" if is_images else "single",
        "total": len(all_items),
        "offset": offset,
        "limit": limit,
        "summary": {
            "recommended_keep": sum(1 for item in all_items if item["recommended_keep"]),
            "batch_size": batch_size,
        },
        "frames": all_items[offset : offset + limit],
        "chapters": [],
        "roi": {
            "current": current_roi,
            "suggested_trim": suggested_trim,
            "representative_frame_id": rep_frame_id,
        },
        "formats": formats,
    }


def resolve_frame_image_path(
    work_root: Path,
    output_root: Path,
    job_id: str,
    frame_id: str,
    *,
    width: int | None = None,
) -> tuple[int, Path | None, str]:
    """Resolve a keyframe image or lazily generate a cached JPEG thumbnail."""
    try:
        work_dir, _so, _eo = resolve_job_dirs(work_root, output_root, job_id)
    except PipelineError:
        return HTTPStatus.FORBIDDEN, None, ""
    if not work_dir.is_dir() or not (work_dir / "state.db").is_file():
        return HTTPStatus.NOT_FOUND, None, ""

    clean_fid = (frame_id or "").strip()
    if (
        not clean_fid
        or "/" in clean_fid
        or "\\" in clean_fid
        or "\x00" in clean_fid
        or clean_fid in {".", ".."}
    ):
        return HTTPStatus.FORBIDDEN, None, ""

    keyframes = JobStore(work_dir).load_keyframes()
    target_kf = next((kf for kf in keyframes if kf.frame_id == clean_fid), None)
    if target_kf is None:
        return HTTPStatus.NOT_FOUND, None, ""

    work_base = work_dir.resolve()
    try:
        src_path = Path(target_kf.image_path).resolve()
    except (OSError, RuntimeError, ValueError):
        return HTTPStatus.FORBIDDEN, None, ""
    if not src_path.is_relative_to(work_base):
        return HTTPStatus.FORBIDDEN, None, ""
    if not src_path.is_file():
        return HTTPStatus.NOT_FOUND, None, ""
    if width is None:
        return HTTPStatus.OK, src_path, guess_mime_type(src_path)

    clamped_w = max(64, min(640, int(width)))
    thumbs_dir = (work_base / "thumbs").resolve()
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    thumb_path = (thumbs_dir / f"{clean_fid}_w{clamped_w}.jpg").resolve()
    if not thumb_path.is_relative_to(thumbs_dir):
        return HTTPStatus.FORBIDDEN, None, ""

    if not thumb_path.is_file():
        tid = threading.get_ident()
        tmp_thumb = thumbs_dir / f".{clean_fid}_w{clamped_w}.{os.getpid()}.{tid}.tmp.jpg"
        try:
            with Image.open(src_path) as opened:
                rgb = opened.convert("RGB")
                orig_w, orig_h = rgb.size
                target_h = max(1, int(round(orig_h * (clamped_w / max(1, orig_w)))))
                resized = rgb.resize((clamped_w, target_h), Image.Resampling.LANCZOS)
                resized.save(tmp_thumb, format="JPEG", quality=82)
            for attempt in range(3):
                try:
                    os.replace(tmp_thumb, thumb_path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.05)
        finally:
            tmp_thumb.unlink(missing_ok=True)

    return HTTPStatus.OK, thumb_path, "image/jpeg"


def build_job_artifacts_payload(
    work_root: Path, output_root: Path, job_id: str
) -> dict[str, Any]:
    """Return exported artifact statuses for the Studio downloads grid."""
    work_dir, _so, eff_out = resolve_job_dirs(work_root, output_root, job_id)
    validated_id = work_dir.name
    if not work_dir.is_dir() and eff_out is None:
        raise FileNotFoundError(f"Job {validated_id!r} not found")

    raw_artifacts, _report_url, _preview = collect_artifacts_and_preview(validated_id, eff_out)
    by_fmt: dict[str, dict[str, Any]] = {}
    for art in raw_artifacts:
        kind = str(art.get("kind") or "")
        if not kind or kind == "provenance":
            continue
        by_fmt[kind] = {
            "fmt": kind,
            "state": "ok",
            "bytes": int(art.get("size_bytes") or 0),
            "url": art.get("download_url"),
            "filename": art.get("name"),
        }

    status_path = work_dir / "export_artifacts.json"
    if status_path.is_file():
        try:
            status_data = json.loads(status_path.read_text(encoding="utf-8"))
            for item in status_data.get("artifacts", []):
                if not isinstance(item, dict):
                    continue
                fmt = str(item.get("fmt") or "")
                if fmt and item.get("state") == "failed" and fmt not in by_fmt:
                    entry: dict[str, Any] = {
                        "fmt": fmt,
                        "state": "failed",
                        "bytes": 0,
                        "url": None,
                        "filename": "",
                    }
                    if item.get("reason"):
                        entry["reason"] = item["reason"]
                    by_fmt[fmt] = entry
        except (OSError, ValueError):
            pass

    return {"job_id": validated_id, "artifacts": list(by_fmt.values())}


def _empty_detail_snapshot(
    job_id: str,
    *,
    source_kind: str = "video",
    source_display: str = "",
    status: str = "completed",
    stage: str = "done",
    created_at: str = "",
    updated_at: str = "",
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "source_kind": source_kind,
        "source_display": source_display or job_id,
        "status": status,
        "stage": stage,
        "created_at": created_at,
        "updated_at": updated_at,
        "logs": [],
        "error": error,
    }


def build_job_detail_payload(
    *,
    work_root: Path,
    output_root: Path,
    job_id: str,
    active_snapshot: dict[str, Any] | None,
    base_api_key: str,
    review_io_lock: threading.Lock,
) -> dict[str, Any] | None:
    """Assemble full Studio job detail payload from active record or historical manifests."""
    work_dir, _so, eff_out = resolve_job_dirs(work_root, output_root, job_id)
    validated_id = work_dir.name
    snapshot = active_snapshot
    if snapshot is None:
        historical = scan_historical_jobs(work_root, output_root, base_api_key).get(validated_id)
        if historical is None and eff_out is None:
            return None
        if historical is not None:
            snapshot = _empty_detail_snapshot(
                historical["job_id"],
                source_kind=historical["source_kind"],
                source_display=historical["source_display"],
                status=historical["status"],
                stage=historical["stage"],
                created_at=historical["created_at"],
                updated_at=historical["updated_at"],
                error=historical["error"],
            )
        else:
            snapshot = _empty_detail_snapshot(validated_id)
    artifacts, report_url, markdown_preview = collect_artifacts_and_preview(validated_id, eff_out)
    append_failed_export_statuses(work_dir, artifacts)
    is_batch = snapshot.get("source_kind") == "batch_collection" or (
        (work_dir / "batch_manifest.json").is_file()
        and not (work_dir / "merged_document.json").is_file()
    )
    snapshot["artifacts"] = artifacts
    snapshot["report_url"] = report_url
    snapshot["markdown_preview"] = markdown_preview
    snapshot["is_batch_collection"] = bool(is_batch)
    snapshot["review_summary"] = summarize_review(work_dir, validated_id, review_io_lock)
    if _privacy_views.should_hide_job_preview(work_root, validated_id):
        snapshot["source_display"] = "privacy-protected-source"
        snapshot.pop("markdown_preview", None)
    return snapshot


def merge_job_summaries(
    historical: dict[str, dict[str, Any]],
    active_records: Sequence[StudioJobRecord],
    work_root: Path,
    output_root: Path,
) -> list[dict[str, Any]]:
    """Merge historical manifest summaries with live in-memory records."""
    merged: dict[str, dict[str, Any]] = dict(historical)
    for record in active_records:
        summary = record.to_summary_dict()
        wd, _so, eff_out = resolve_job_dirs(work_root, output_root, record.job_id)
        summary["source_display"] = _sanitize_source(wd, str(summary.get("source_display") or ""))
        summary["has_report"] = bool(eff_out and (eff_out / "inspection_report.html").is_file())
        summary["is_batch_collection"] = record.source_kind == "batch_collection"
        merged[record.job_id] = summary
    return sorted(
        merged.values(),
        key=lambda item: (str(item.get("updated_at") or ""), str(item.get("job_id") or "")),
        reverse=True,
    )

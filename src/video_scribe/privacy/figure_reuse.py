"""Pure figure re-crop and clean Z1 reuse helpers.

These helpers never perform network I/O. They only resolve verified Z1
artifacts inside a job work root and re-crop figure assets for export, so they
live under ``privacy`` where the egress AST guard applies to every module.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from PIL import Image

from video_scribe.ingest.enhance import EnhanceMode, enhance_pil_image
from video_scribe.schemas.document_ir import BlockType, MergedDocument
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.state.store import JobStore


def z1_frame_paths_from_store(store: JobStore, job_id: str) -> dict[str, Path]:
    """Map frame ids to persisted Z1 sanitized artifacts (never Z0 keyframes)."""
    paths: dict[str, Path] = {}
    work_root = Path(store.work_dir).resolve()
    keyframes_dir = (work_root / "keyframes").resolve()
    selected_dir = (work_root / "selected_frames").resolve()
    for row in store.list_privacy_artifact_refs(job_id):
        if str(row.get("zone") or "").upper() != "Z1":
            continue
        frame_id = str(row.get("frame_id") or "")
        rel_path = str(row.get("rel_path") or "")
        if not frame_id or not rel_path:
            continue
        path = Path(rel_path)
        if not path.is_absolute():
            path = work_root / path
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if not resolved.is_relative_to(work_root):
            continue
        if resolved.is_relative_to(keyframes_dir) or resolved.is_relative_to(selected_dir):
            continue
        paths[frame_id] = resolved
    return paths


def resolve_verified_z1_frame_paths(store: JobStore, job_id: str) -> dict[str, Path]:
    """Return integrity- and metadata-verified Z1 paths safe for figure reuse."""
    from video_scribe.privacy.engine import load_verified_z1_artifacts
    from video_scribe.privacy.metadata import verify_image_metadata_clean
    from video_scribe.privacy.models import PrivacyValidationError

    work_root = Path(store.work_dir).resolve()
    keyframes_dir = (work_root / "keyframes").resolve()
    selected_dir = (work_root / "selected_frames").resolve()
    pjob = store.load_privacy_job(job_id)
    if pjob is not None and str(pjob.get("policy_fingerprint") or "").strip():
        _boxes, boxes_sha = store.load_privacy_manual_boxes(job_id)
        verified = load_verified_z1_artifacts(
            store,
            job_id,
            policy_fingerprint=str(pjob["policy_fingerprint"]),
            expected_manual_boxes_sha256=boxes_sha,
        )
        return {
            frame_id: art.output_path
            for frame_id, art in verified.items()
            if art.output_path.is_relative_to(work_root)
            and not art.output_path.is_relative_to(keyframes_dir)
            and not art.output_path.is_relative_to(selected_dir)
        }

    # Fallback when artifact refs exist without a privacy_jobs row: still verify
    # containment, non-Z0 zone, SHA-256, byte size, and clean metadata.
    paths: dict[str, Path] = {}
    for row in store.list_privacy_artifact_refs(job_id):
        if str(row.get("zone") or "").upper() != "Z1":
            continue
        frame_id = str(row.get("frame_id") or "")
        rel_path = str(row.get("rel_path") or "").strip()
        expected_sha = str(row.get("sha256") or "")
        if not frame_id or not rel_path or not expected_sha:
            continue
        try:
            candidate = (work_root / rel_path).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if (
            not candidate.is_relative_to(work_root)
            or candidate.is_relative_to(keyframes_dir)
            or candidate.is_relative_to(selected_dir)
            or not candidate.is_file()
        ):
            continue
        try:
            raw = candidate.read_bytes()
        except OSError:
            continue
        if len(raw) != int(row.get("size_bytes") or -1):
            continue
        if hashlib.sha256(raw).hexdigest() != expected_sha:
            continue
        try:
            if verify_image_metadata_clean(raw):
                continue
        except PrivacyValidationError:
            # Unreadable metadata is untrusted, never fatal for one frame.
            continue
        paths[frame_id] = candidate
    return paths


def resolve_job_watermark_attenuation(
    store: JobStore,
    job_id: str,
    config_privacy: Any | None = None,
) -> str:
    """Resolve the tightest watermark attenuation mode (off < auto < on) for a job."""
    order = {"off": 0, "auto": 1, "on": 2}
    chosen = "off"
    raw_cfg = str(getattr(config_privacy, "watermark_attenuation", "off") or "off").strip().lower()
    if raw_cfg in order and order[raw_cfg] > order[chosen]:
        chosen = raw_cfg
    pjob = store.load_privacy_job(job_id)
    if isinstance(pjob, Mapping):
        snap = pjob.get("policy_snapshot")
        if isinstance(snap, Mapping):
            raw_snap = str(snap.get("watermark_attenuation") or "off").strip().lower()
            if raw_snap in order and order[raw_snap] > order[chosen]:
                chosen = raw_snap
    return chosen


def has_croppable_figures(document: MergedDocument) -> bool:
    return any(
        block.block_type == BlockType.FIGURE
        and block.figure_bbox is not None
        and bool(block.figure_asset_path)
        for block in document.blocks
    )


def is_contained_z1_file(
    candidate: Path | str,
    *,
    work_root: Path,
    keyframes_dir: Path,
    selected_frames_dir: Path,
) -> Path | None:
    try:
        resolved = Path(candidate).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if (
        not resolved.is_file()
        or not resolved.is_relative_to(work_root)
        or resolved.is_relative_to(keyframes_dir)
        or resolved.is_relative_to(selected_frames_dir)
    ):
        return None
    return resolved


def _opaque_source_id(job_id: str, source_video: str) -> str:
    digest = hashlib.sha256(f"{job_id}|{source_video}".encode()).hexdigest()
    return f"opaque_{digest[:16]}"


_UNMATCHED_DESTINATION_ID = "unmatched_destination"


def _resolve_privacy_destination_id(
    policy: Any,
    endpoint: str | None,
    model_id: str,
    purpose: Any,
) -> str:
    """Resolve the configured endpoint to an approved destination id, or fail closed."""
    from video_scribe.privacy.models import PrivacyError

    text = (endpoint or "").strip()
    if not text:
        return _UNMATCHED_DESTINATION_ID
    try:
        _url, destination = policy.normalize_and_check_destination(
            text,
            model_id=model_id or "default",
            purpose=purpose,
        )
    except PrivacyError:
        return _UNMATCHED_DESTINATION_ID
    return str(destination.destination_id)


def _bbox_pixel_box(bbox: Any, width: int, height: int) -> tuple[int, int, int, int]:
    left = max(0, min(width - 1, int(round(bbox.x1 * width))))
    top = max(0, min(height - 1, int(round(bbox.y1 * height))))
    right = max(left + 1, min(width, int(round(bbox.x2 * width))))
    bottom = max(top + 1, min(height, int(round(bbox.y2 * height))))
    return left, top, right, bottom


def _crop_figure_image(
    source: Path,
    bbox: Any,
    *,
    frame_id: str | None,
    sanitized: bool,
    prefer_clean_z1: bool,
    used_z1: bool,
    wm_mode: str,
    attenuated_frames: dict[str, Image.Image],
) -> Image.Image | None:
    needs_wm = not sanitized and prefer_clean_z1 and not used_z1 and wm_mode in {"auto", "on"}
    try:
        if needs_wm and frame_id:
            src_img = attenuated_frames.get(frame_id)
            if src_img is None:
                from video_scribe.privacy.watermark_cleaner import (
                    attenuate_faint_watermarks_pil,
                )

                with Image.open(source) as opened:
                    rgb_img = opened.convert("RGB")
                cleaned_img, _wm_res = attenuate_faint_watermarks_pil(rgb_img, mode=wm_mode)
                if cleaned_img is not rgb_img:
                    rgb_img.close()
                src_img = attenuated_frames[frame_id] = cleaned_img
            width, height = src_img.size
            return src_img.crop(_bbox_pixel_box(bbox, width, height)).convert("RGB")
        with Image.open(source) as opened:
            image = opened.convert("RGB")
            width, height = image.size
            return image.crop(_bbox_pixel_box(bbox, width, height))
    except (OSError, ValueError):
        return None


def _resolve_recrop_z1_paths(
    document: MergedDocument,
    work: Path,
    z1_frame_paths: Mapping[str, Path] | None,
    *,
    sanitized: bool,
    prefer_clean_z1: bool,
) -> Mapping[str, Path] | None:
    if sanitized and z1_frame_paths is None:
        store = JobStore(work)
        verified_paths = resolve_verified_z1_frame_paths(store, document.job_id)
        if verified_paths:
            return verified_paths
        # Legacy fixtures may predate the SHA-256/size contract; any integrity
        # metadata present makes verification failure authoritative.
        refs = store.list_privacy_artifact_refs(document.job_id)
        has_integrity_metadata = any(str(row.get("sha256") or "").strip() for row in refs)
        if has_integrity_metadata:
            return {}
        return z1_frame_paths_from_store(store, document.job_id)
    if not sanitized and prefer_clean_z1 and z1_frame_paths is None:
        if (work / "state.db").is_file():
            return resolve_verified_z1_frame_paths(JobStore(work), document.job_id)
    return z1_frame_paths


def _recrop_block(
    block: Any,
    *,
    sanitized: bool,
    prefer_clean_z1: bool,
    z1_frame_paths: Mapping[str, Path],
    by_id: Mapping[str, KeyframeRecord],
    work: Path,
    keyframes_dir: Path,
    selected_frames_dir: Path,
    assets_root: Path,
    staging_root: Path,
    wm_mode: str,
    attenuated_frames: dict[str, Image.Image],
) -> tuple[Path, Image.Image] | None:
    if (
        block.block_type != BlockType.FIGURE
        or block.figure_bbox is None
        or not block.figure_asset_path
    ):
        return None
    relative = Path(str(block.figure_asset_path).replace("\\", "/"))
    name = relative.name
    if relative.is_absolute() or relative.parts != ("assets", name):
        return None
    if name in {"", ".", ".."} or "/" in name or "\\" in name:
        return None
    try:
        if not (assets_root / name).resolve().is_relative_to(assets_root):
            return None
        destination = (staging_root / name).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not destination.is_relative_to(staging_root):
        return None
    frame_id = block.figure_frame_id
    if not frame_id and block.provenance and block.provenance.frame_ids:
        frame_id = block.provenance.frame_ids[0]
    frame_id = frame_id or None
    source: Path | None = None
    if sanitized or (prefer_clean_z1 and frame_id):
        z1_source = z1_frame_paths.get(frame_id) if frame_id else None
        if z1_source is not None:
            source = is_contained_z1_file(
                z1_source,
                work_root=work,
                keyframes_dir=keyframes_dir,
                selected_frames_dir=selected_frames_dir,
            )
    used_z1 = source is not None
    if source is None:
        if sanitized:
            return None
        record = by_id.get(frame_id) if frame_id else None
        if record is None or not record.image_path or "\x00" in record.image_path:
            return None
        try:
            candidate = Path(record.image_path).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if not candidate.is_file() or not (
            candidate.is_relative_to(keyframes_dir)
            or candidate.is_relative_to(selected_frames_dir)
        ):
            return None
        source = candidate
    cropped = _crop_figure_image(
        source,
        block.figure_bbox,
        frame_id=frame_id,
        sanitized=sanitized,
        prefer_clean_z1=prefer_clean_z1,
        used_z1=used_z1,
        wm_mode=wm_mode,
        attenuated_frames=attenuated_frames,
    )
    return None if cropped is None else (destination, cropped)


def recrop_figures_for_export(
    document: MergedDocument,
    keyframes: list[KeyframeRecord],
    work_dir: Path,
    staging_dir: Path,
    mode: EnhanceMode,
    z1_frame_paths: Mapping[str, Path] | None = None,
    *,
    prefer_clean_z1: bool = True,
    watermark_attenuation: str = "off",
) -> int:
    """Re-crop valid figure blocks into ``staging_dir``.

    Sanitized documents strictly use Z1 frames only (never Z0). Local exports
    reuse verified clean Z1 frames (or attenuate faint watermarks in memory)
    unless ``prefer_clean_z1=False``. Saved PNGs carry no EXIF/GPS/ICC.
    """
    work = Path(work_dir).resolve()
    keyframes_dir = (work / "keyframes").resolve()
    selected_frames_dir = (work / "selected_frames").resolve()
    assets_root = (work / "assets").resolve()
    staging_root = Path(staging_dir).resolve()
    by_id = {record.frame_id: record for record in keyframes}
    sanitized = (
        document.privacy_view is not None
        and document.privacy_view.view_kind == "sanitized"
    )
    wm_mode = str(watermark_attenuation or "off").strip().lower()
    z1_frame_paths = _resolve_recrop_z1_paths(
        document,
        work,
        z1_frame_paths,
        sanitized=sanitized,
        prefer_clean_z1=prefer_clean_z1,
    )
    attenuated_frames: dict[str, Image.Image] = {}
    recropped = 0
    try:
        for block in document.blocks:
            outcome = _recrop_block(
                block,
                sanitized=sanitized,
                prefer_clean_z1=prefer_clean_z1,
                z1_frame_paths=z1_frame_paths or {},
                by_id=by_id,
                work=work,
                keyframes_dir=keyframes_dir,
                selected_frames_dir=selected_frames_dir,
                assets_root=assets_root,
                staging_root=staging_root,
                wm_mode=wm_mode,
                attenuated_frames=attenuated_frames,
            )
            if outcome is None:
                continue
            destination, cropped = outcome
            cropped, _ = enhance_pil_image(cropped, mode=mode)
            cropped.info.clear()
            destination.parent.mkdir(parents=True, exist_ok=True)
            cropped.save(destination, format="PNG")
            cropped.close()
            recropped += 1
    finally:
        for cached_img in attenuated_frames.values():
            cached_img.close()
    return recropped


def build_local_clean_stitch_kwargs(
    store: JobStore,
    job_id: str,
    config_privacy: Any | None,
    stitch_fn: Callable[..., Any],
    *,
    prefer_clean_z1: bool,
    accepts_keyword_fn: Callable[[Callable[..., Any], str], bool],
) -> dict[str, Any]:
    """Collect local clean-Z1 stitching kwargs shared by scan and import paths."""
    kwargs: dict[str, Any] = {}
    if accepts_keyword_fn(stitch_fn, "prefer_clean_z1_figures"):
        kwargs["prefer_clean_z1_figures"] = prefer_clean_z1
    if prefer_clean_z1:
        verified_z1 = resolve_verified_z1_frame_paths(store, job_id)
        if verified_z1 and accepts_keyword_fn(stitch_fn, "z1_frame_paths"):
            kwargs["z1_frame_paths"] = verified_z1
        wm_mode = resolve_job_watermark_attenuation(store, job_id, config_privacy)
        if wm_mode != "off" and accepts_keyword_fn(stitch_fn, "watermark_attenuation"):
            kwargs["watermark_attenuation"] = wm_mode
    return kwargs


class ExportFigureStagingPlan(NamedTuple):
    """Resolved figure staging inputs for a local re-export."""

    verified_z1: dict[str, Path]
    wm_mode: str
    needs_clean_staging: bool
    needs_original_staging: bool


def compute_export_figure_staging_plan(
    store: JobStore | None,
    document: MergedDocument,
    config_privacy: Any | None,
    *,
    prefer_clean_z1: bool,
) -> ExportFigureStagingPlan:
    """Compute verified Z1 paths and staging needs without touching job state."""
    sanitized = (
        document.privacy_view is not None
        and document.privacy_view.view_kind == "sanitized"
    )
    croppable = has_croppable_figures(document)
    verified_z1: dict[str, Path] = {}
    if store is None:
        wm_mode = str(getattr(config_privacy, "watermark_attenuation", "off") or "off")
    else:
        wm_mode = "off"
        if not sanitized and croppable:
            verified_z1 = resolve_verified_z1_frame_paths(store, document.job_id)
            wm_mode = resolve_job_watermark_attenuation(store, document.job_id, config_privacy)
    active = bool(verified_z1) or wm_mode in {"auto", "on"}
    needs_clean = not sanitized and prefer_clean_z1 and croppable and active
    needs_original = not sanitized and not prefer_clean_z1 and croppable and active
    return ExportFigureStagingPlan(
        verified_z1, wm_mode, needs_clean, needs_original
    )

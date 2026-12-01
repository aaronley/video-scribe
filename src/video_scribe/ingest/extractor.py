"""Segmented keyframe extraction orchestration and inspection."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from video_scribe.cancellation import CancelToken, raise_if_cancelled
from video_scribe.config import AppConfig, IngestConfig, RecognitionConfig
from video_scribe.ingest.probe import probe_video
from video_scribe.ingest.stream import (
    capture_full_res_frame,
    capture_full_res_frames_batch,
    sample_gray_frames,
    scan_frame_size,
    stream_gray_frames,
)
from video_scribe.schemas.pipeline import InspectReport
from video_scribe.schemas.video import (
    DetectorCheckpoint,
    KeyframeRecord,
    MotionMode,
    ROIBox,
    VideoMeta,
)
from video_scribe.state.store import JobStore

RoiDetectorFn = Callable[..., ROIBox]


@dataclass(frozen=True, slots=True)
class SegmentPlan:
    index: int
    start_sec: float
    end_sec: float
    emit_from_sec: float
    core_start_sec: float
    core_end_sec: float

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


@dataclass(slots=True)
class ExtractionOutcome:
    keyframes: list[KeyframeRecord]
    roi: ROIBox
    detected_mode: MotionMode
    last_segment_index: int
    scan_size: tuple[int, int]


def plan_segments(
    duration_sec: float,
    *,
    segment_duration_sec: float,
    segment_overlap_sec: float,
) -> list[SegmentPlan]:
    """Plan overlapping scan windows.

    Each segment's *core* tile is ``segment_duration_sec - segment_overlap_sec``
    long; it additionally re-decodes ``segment_overlap_sec`` before the core as
    warm-up. Those warm-up frames are passed with ``min_emit_timestamp_sec`` so
    the detector can rebuild anchor state without emitting duplicates.
    """
    if segment_duration_sec <= 0.0:
        raise ValueError("segment_duration_sec must be strictly positive")
    if segment_overlap_sec < 0.0 or segment_overlap_sec >= segment_duration_sec:
        raise ValueError("segment_overlap_sec must be in [0, segment_duration_sec)")
    if duration_sec <= 0.0:
        return []
    chunk = segment_duration_sec - segment_overlap_sec
    plans: list[SegmentPlan] = []
    index = 0
    while True:
        core_start = index * chunk
        if core_start >= duration_sec - 1e-9:
            break
        core_end = min(core_start + chunk, duration_sec)
        read_start = 0.0 if index == 0 else max(0.0, core_start - segment_overlap_sec)
        plans.append(
            SegmentPlan(
                index=index,
                start_sec=read_start,
                end_sec=core_end,
                emit_from_sec=core_start,
                core_start_sec=core_start,
                core_end_sec=core_end,
            )
        )
        if core_end >= duration_sec - 1e-9:
            break
        index += 1
    return plans


def _default_detector_factory(**kwargs: Any) -> Any:
    from video_scribe.ingest.motion import StreamKeyframeDetector

    return StreamKeyframeDetector(**kwargs)


def _default_roi_detector(
    frames: Sequence[np.ndarray],
    frame_width: int,
    frame_height: int,
    *,
    auto_roi: bool = True,
) -> ROIBox:
    from video_scribe.ingest.roi import detect_content_roi

    return detect_content_roi(frames, frame_width, frame_height, auto_roi=auto_roi)


def _detect_roi(
    frames: Sequence[np.ndarray],
    meta: VideoMeta,
    ingest: IngestConfig,
    roi_detector: RoiDetectorFn | None,
) -> ROIBox:
    detector = roi_detector or _default_roi_detector
    try:
        roi = detector(frames, meta.width, meta.height, auto_roi=ingest.auto_roi)
        if isinstance(roi, ROIBox):
            return roi
    except Exception:
        pass
    return ROIBox(x=0, y=0, width=meta.width, height=meta.height, confidence=0.0)


def _safe_mode(value: Any) -> MotionMode:
    try:
        return MotionMode(value)
    except (TypeError, ValueError):
        return MotionMode.AUTO


def extract_keyframes(
    video_path: Path,
    work_dir: Path,
    store: JobStore,
    *,
    config: IngestConfig,
    meta: VideoMeta | None = None,
    roi: ROIBox | None = None,
    requested_mode: MotionMode = MotionMode.AUTO,
    detector_factory: Callable[..., Any] | None = None,
    roi_detector: RoiDetectorFn | None = None,
    progress: Callable[[str], None] | None = None,
    cancel_token: CancelToken | None = None,
) -> ExtractionOutcome:
    """Run segmented Pass-1 scanning and on-demand Pass-2 full-res capture."""
    raise_if_cancelled(cancel_token)
    path = Path(video_path)
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    notify = progress or (lambda _message: None)
    video_meta = meta or probe_video(path)

    if roi is None:
        samples = sample_gray_frames(
            path,
            video_meta,
            num_samples=config.roi_sample_frames,
            width=config.scan_width,
            **({"cancel_token": cancel_token} if cancel_token is not None else {}),
        )
        roi = _detect_roi(samples, video_meta, config, roi_detector)
        notify(
            f"Auto-ROI: {roi.width}x{roi.height} at ({roi.x},{roi.y}) "
            f"confidence={roi.confidence:.2f}"
        )
        # Persist before the first segment so a crash mid-scan never repeats the
        # expensive multi-sample Auto-ROI pass on resume.
        store.update_manifest(roi=roi)

    scan_w, scan_h = scan_frame_size(video_meta, config.scan_width)
    roi_scan = roi.scale(
        scan_w / float(video_meta.width),
        scan_h / float(video_meta.height),
        scan_w,
        scan_h,
    )

    keyframes = store.load_keyframes()
    manifest = store.load_manifest()
    last_completed = manifest.last_completed_segment if manifest is not None else -1
    checkpoint = store.load_detector_checkpoint_at_or_before(last_completed)
    if checkpoint is None:
        checkpoint = DetectorCheckpoint(segment_index=max(last_completed, 0))
    detected_mode = (
        manifest.detected_mode if manifest is not None else MotionMode.AUTO
    )
    if detected_mode == MotionMode.AUTO:
        detected_mode = _safe_mode(checkpoint.detected_mode)

    plans = plan_segments(
        video_meta.duration_sec,
        segment_duration_sec=config.segment_duration_sec,
        segment_overlap_sec=config.segment_overlap_sec,
    )
    factory = detector_factory or _default_detector_factory
    extension = config.keyframe_format
    next_seq = max((record.seq_index for record in keyframes), default=-1) + 1

    for plan in plans:
        raise_if_cancelled(cancel_token)
        if plan.index <= last_completed:
            continue

        removed = store.delete_keyframes_for_segment(plan.index)
        if removed:
            keyframes = [record for record in keyframes if record.segment_index != plan.index]
            next_seq = max((record.seq_index for record in keyframes), default=-1) + 1

        detector = factory(
            roi_scan=roi_scan,
            mode=requested_mode,
            config=config,
            checkpoint=checkpoint,
            min_emit_timestamp_sec=plan.emit_from_sec,
        )
        candidates: list[Any] = []
        for frame_index, timestamp, frame in stream_gray_frames(
            path,
            start_sec=plan.start_sec,
            duration_sec=plan.duration_sec,
            fps=config.scan_fps,
            width=config.scan_width,
            meta=video_meta,
            **({"cancel_token": cancel_token} if cancel_token is not None else {}),
        ):
            candidates.extend(detector.process_frame(frame_index, timestamp, frame))

        if plan.index == plans[-1].index:
            candidates.extend(detector.flush())

        pending_captures: list[tuple[int, str, Path, Any]] = []
        for candidate in candidates:
            sequence = next_seq
            next_seq += 1
            frame_id = f"kf_{sequence:05d}"
            image_path = store.keyframes_dir / f"{frame_id}.{extension}"
            pending_captures.append((sequence, frame_id, image_path, candidate))

        roi_crop = roi if config.crop_keyframes_to_roi else None
        if len(pending_captures) >= config.batch_capture_min_frames:
            captured_sizes = capture_full_res_frames_batch(
                path,
                [
                    (float(candidate.timestamp_sec), image_path)
                    for _sequence, _frame_id, image_path, candidate in pending_captures
                ],
                roi_crop=roi_crop,
                image_format=extension,
                chunk_size=config.batch_capture_chunk_size,
                **({"cancel_token": cancel_token} if cancel_token is not None else {}),
            )
        else:
            captured_sizes = [
                capture_full_res_frame(
                    path,
                    float(candidate.timestamp_sec),
                    image_path,
                    roi_crop=roi_crop,
                    image_format=extension,
                    **({"cancel_token": cancel_token} if cancel_token is not None else {}),
                )
                for _sequence, _frame_id, image_path, candidate in pending_captures
            ]

        segment_records: list[KeyframeRecord] = []
        for (sequence, frame_id, image_path, candidate), (width, height) in zip(
            pending_captures, captured_sizes, strict=True
        ):
            segment_records.append(
                KeyframeRecord(
                    frame_id=frame_id,
                    seq_index=sequence,
                    timestamp_sec=float(candidate.timestamp_sec),
                    trigger_kind=candidate.trigger_kind,
                    image_path=str(image_path),
                    width=width,
                    height=height,
                    sharpness=float(getattr(candidate, "sharpness", 0.0)),
                    scroll_dy_from_prev=float(getattr(candidate, "scroll_dy_from_prev", 0.0)),
                    virtual_y=float(getattr(candidate, "virtual_y", 0.0)),
                    overlap_ratio_est=float(getattr(candidate, "overlap_ratio_est", 0.0)),
                    dhash_hex=str(getattr(candidate, "dhash_hex", "")),
                    segment_index=plan.index,
                )
            )

        store.upsert_keyframes(segment_records)
        keyframes.extend(segment_records)
        checkpoint = detector.export_checkpoint(segment_index=plan.index)
        store.save_detector_checkpoint(checkpoint)
        last_completed = plan.index
        observed = _safe_mode(getattr(detector, "detected_mode", MotionMode.AUTO))
        if requested_mode != MotionMode.AUTO:
            observed = requested_mode
        if observed != MotionMode.AUTO:
            detected_mode = observed
        store.mark_segment_completed(
            plan.index,
            detected_mode=detected_mode,
            keyframe_count=len(keyframes),
        )
        notify(
            f"Segment {plan.index + 1}/{len(plans)} "
            f"[{plan.start_sec:.1f}s-{plan.end_sec:.1f}s]: "
            f"{len(segment_records)} keyframes captured"
        )

    keyframes.sort(key=lambda record: record.seq_index)
    return ExtractionOutcome(
        keyframes=keyframes,
        roi=roi,
        detected_mode=detected_mode,
        last_segment_index=last_completed,
        scan_size=(scan_w, scan_h),
    )


def _naive_changed_ratio(prev: np.ndarray, curr: np.ndarray, threshold: int) -> float:
    if prev.shape != curr.shape:
        return 1.0
    delta = np.abs(curr.astype(np.int16) - prev.astype(np.int16))
    return float((delta > threshold).mean())


def _changed_ratios(
    frames: Sequence[np.ndarray],
    ingest: IngestConfig,
) -> tuple[list[float], bool]:
    try:
        from video_scribe.ingest.roi import compute_denoised_diff_ratio
    except ImportError:
        return (
            [
                _naive_changed_ratio(prev, curr, ingest.pixel_diff_threshold)
                for prev, curr in zip(frames[:-1], frames[1:], strict=False)
            ],
            False,
        )
    ratios: list[float] = []
    for prev, curr in zip(frames[:-1], frames[1:], strict=False):
        try:
            ratios.append(
                float(
                    compute_denoised_diff_ratio(
                        prev,
                        curr,
                        pixel_diff_threshold=ingest.pixel_diff_threshold,
                        cursor_blob_max_area_ratio=ingest.cursor_blob_max_area_ratio,
                    )
                )
            )
        except Exception:
            ratios.append(_naive_changed_ratio(prev, curr, ingest.pixel_diff_threshold))
    return ratios, True


def _vertical_shifts(frames: Sequence[np.ndarray]) -> tuple[list[tuple[float, float, float]], bool]:
    try:
        from video_scribe.ingest.motion import estimate_vertical_scroll
    except ImportError:
        return [(0.0, 0.0, 0.0) for _ in range(max(0, len(frames) - 1))], False
    shifts: list[tuple[float, float, float]] = []
    for prev, curr in zip(frames[:-1], frames[1:], strict=False):
        try:
            dx, dy, confidence = estimate_vertical_scroll(prev, curr)
            shifts.append((float(dx), float(dy), float(confidence)))
        except Exception:
            shifts.append((0.0, 0.0, 0.0))
    return shifts, True


def _estimate_mode(
    ratios: Sequence[float],
    shifts: Sequence[tuple[float, float, float]],
    ingest: IngestConfig,
    *,
    shift_available: bool,
) -> MotionMode:
    scroll_votes = 0
    page_votes = 0
    for ratio, (dx, dy, confidence) in zip(ratios, shifts, strict=False):
        if (
            confidence >= ingest.scroll_phase_confidence_min
            and abs(dx) <= ingest.scroll_max_dx_px
            and abs(dy) >= ingest.scroll_min_dy_px
        ):
            scroll_votes += 1
        elif ratio >= ingest.page_flip_ssim_diff_min:
            page_votes += 1
    if scroll_votes > page_votes:
        return MotionMode.SCROLL
    if page_votes > 0:
        return MotionMode.PAGE_FLIP
    if not shift_available and ratios:
        active = [ratio for ratio in ratios if ratio >= ingest.static_area_ratio_threshold]
        if active and len(active) >= max(2, len(ratios) // 5) and max(active) < 0.5:
            return MotionMode.SCROLL
    return MotionMode.AUTO


def _estimate_keyframes(
    mode: MotionMode,
    duration_sec: float,
    active_ratio: float,
    *,
    num_samples: int,
    scroll_px: float,
    content_height_scan: float,
    stride_ratio: float,
) -> int:
    if duration_sec <= 0.0:
        return 0
    if mode == MotionMode.PAGE_FLIP:
        return max(1, 1 + int(round(active_ratio * num_samples)))
    if mode == MotionMode.SCROLL:
        stride_px = max(1.0, stride_ratio * content_height_scan)
        if scroll_px > 0.0 and content_height_scan > 0.0:
            return max(1, 1 + int(math.ceil(scroll_px / stride_px)))
        return max(1, int(math.ceil(duration_sec / 6.0)))
    return max(1, int(math.ceil(duration_sec / 10.0)))


def _scaled_image_size(meta: VideoMeta, max_long_edge: int) -> tuple[int, int]:
    longest = max(meta.width, meta.height)
    scale = min(1.0, max_long_edge / float(longest))
    return max(1, int(round(meta.width * scale))), max(1, int(round(meta.height * scale)))


def inspect_video(
    video_path: Path,
    config: AppConfig | IngestConfig | None = None,
    *,
    save_roi_preview_path: Path | None = None,
    roi_detector: RoiDetectorFn | None = None,
    progress: Callable[[str], None] | None = None,
) -> InspectReport:
    """Probe, Auto-ROI, and cost-estimate a recording without extracting frames."""
    if isinstance(config, AppConfig):
        ingest = config.ingest
        recognition = config.recognition
    elif isinstance(config, IngestConfig):
        ingest = config
        recognition = RecognitionConfig()
    else:
        ingest = IngestConfig()
        recognition = RecognitionConfig()
    notify = progress or (lambda _message: None)
    path = Path(video_path)
    meta = probe_video(path)
    frames = sample_gray_frames(
        path,
        meta,
        num_samples=ingest.roi_sample_frames,
        width=ingest.scan_width,
    )
    roi = _detect_roi(frames, meta, ingest, roi_detector)
    ratios, denoised = _changed_ratios(frames, ingest)
    shifts, shift_available = _vertical_shifts(frames)
    mode = _estimate_mode(ratios, shifts, ingest, shift_available=shift_available)
    active_ratio = (
        sum(1 for ratio in ratios if ratio >= ingest.static_area_ratio_threshold) / len(ratios)
        if ratios
        else 0.0
    )
    scan_frame_height = frames[0].shape[0] if frames else 0
    content_height_scan = roi.content_height * (
        scan_frame_height / float(meta.height) if scan_frame_height else 0.0
    )
    scroll_px = float(sum(max(0.0, dy) for _dx, dy, _confidence in shifts))
    estimated_keyframes = _estimate_keyframes(
        mode,
        meta.duration_sec,
        active_ratio,
        num_samples=len(frames),
        scroll_px=scroll_px,
        content_height_scan=content_height_scan,
        stride_ratio=ingest.scroll_stride_ratio,
    )
    batch_size = (
        recognition.batch_size_page
        if mode == MotionMode.PAGE_FLIP
        else recognition.batch_size_scroll
    )
    estimated_batches = (
        int(math.ceil(estimated_keyframes / batch_size)) if estimated_keyframes else 0
    )
    scaled_w, scaled_h = _scaled_image_size(meta, recognition.max_image_long_edge)
    tiles = max(1, int(math.ceil(scaled_w / 512))) * max(1, int(math.ceil(scaled_h / 512)))
    tokens_per_image = int(85 + 170 * tiles)
    images_per_batch = min(batch_size, max(1, estimated_keyframes))
    estimated_prompt_tokens = estimated_batches * (
        350 + tokens_per_image * images_per_batch
    )

    preview_path: str | None = None
    if save_roi_preview_path is not None and frames:
        canvas = cv2.cvtColor(frames[0], cv2.COLOR_GRAY2BGR)
        frame_h, frame_w = frames[0].shape
        scan_roi = roi.scale(
            frame_w / float(meta.width),
            frame_h / float(meta.height),
            frame_w,
            frame_h,
        )
        cv2.rectangle(
            canvas,
            (scan_roi.x, scan_roi.y),
            (scan_roi.x + scan_roi.width - 1, scan_roi.y + scan_roi.height - 1),
            (0, 0, 255),
            2,
        )
        top_y = scan_roi.y + scan_roi.sticky_top_px
        bottom_y = scan_roi.y + scan_roi.height - scan_roi.sticky_bottom_px
        cv2.line(canvas, (scan_roi.x, top_y), (scan_roi.x + scan_roi.width, top_y), (255, 0, 0), 1)
        cv2.line(
            canvas,
            (scan_roi.x, bottom_y),
            (scan_roi.x + scan_roi.width, bottom_y),
            (255, 0, 0),
            1,
        )
        scroll_x = scan_roi.x + scan_roi.width - scan_roi.scrollbar_right_px
        cv2.line(
            canvas,
            (scroll_x, scan_roi.y),
            (scroll_x, scan_roi.y + scan_roi.height),
            (0, 255, 0),
            1,
        )
        target = Path(save_roi_preview_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)).save(target)
            preview_path = str(target)
        except Exception:
            preview_path = None
        if preview_path is not None:
            notify(f"ROI preview written to {target}")

    statistics = {
        "num_samples": len(frames),
        "denoised_diff_available": denoised,
        "scroll_estimator_available": shift_available,
        "mean_changed_area_ratio": round(float(np.mean(ratios)), 6) if ratios else 0.0,
        "max_changed_area_ratio": round(float(np.max(ratios)), 6) if ratios else 0.0,
        "active_transition_ratio": round(active_ratio, 6),
        "mean_abs_shift_dy": (
            round(float(np.mean([abs(dy) for _, dy, _ in shifts])), 4) if shifts else 0.0
        ),
        "estimated_scroll_px": round(scroll_px, 2),
        "content_height_scan_px": round(content_height_scan, 2),
        "scan_size": list(frames[0].shape[::-1]) if frames else [0, 0],
        "estimated_cost_hint_usd": 0.0,
    }

    return InspectReport(
        video_meta=meta,
        roi=roi,
        detected_mode=mode,
        estimated_keyframes=estimated_keyframes,
        estimated_batches=estimated_batches,
        estimated_prompt_tokens=estimated_prompt_tokens,
        roi_preview_path=preview_path,
        sample_frame_stats=statistics,
    )

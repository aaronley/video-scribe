"""Offline, self-contained interactive inspection report for merged documents.

The report is a single HTML workbench driven by a frozen JSON payload
(``window.__VIDEO_SCRIBE_REPORT__``).  It performs zero network access, zero VLM
calls, and never trusts document text: the template only ever assigns untrusted
values through ``textContent``/``createTextNode``.
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import statistics
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from PIL import Image

from video_scribe.export.markdown import format_heading_text
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, MergedDocument
from video_scribe.schemas.pipeline import JobManifest, StitchDecision, StitchDecisionKind
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.stitching.validators import (
    detect_reading_order_anomalies,
    validate_latex_syntax,
)

_TEMPLATE_PATH = Path(__file__).with_name("templates") / "inspection_report.html"
_MERMAID_VENDOR_PATH = Path(__file__).with_name("templates") / "vendor" / "mermaid.min.js"
_DATA_TAG = '<script id="vs-report-data" type="application/json">/*__REPORT_DATA_JSON__*/</script>'
_DATA_TAG_PREFIX = '<script id="vs-report-data" type="application/json">'
_MERMAID_TAG = "<!--__MERMAID_SCRIPT_TAG__-->"
_MERMAID_SCRIPT_HTML = '<script src="report_vendor/mermaid.min.js"></script>'
_MERMAID_VENDOR_DIRNAME = "report_vendor"
_MERMAID_VENDOR_FILENAME = "mermaid.min.js"

#: UI locales supported by the offline inspection report.
SUPPORTED_REPORT_LOCALES: tuple[str, ...] = ("zh", "en")

#: Above this many keyframes, base64 inlining would bloat the single HTML file
#: into the hundreds of megabytes, so ``embed_keyframes=True`` degrades to the
#: sidecar directories instead (see :func:`export_inspection_report`).
EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD: int = 200

#: Risk tags in the order the blueprint renders them.
_RISK_TAG_ORDER = (
    "healed_split",
    "fuzzy_dedup",
    "llm_arbitrated",
    "low_confidence",
    "figure_fallback",
    "empty_provenance",
    "latex_syntax",
    "reading_order",
)
_RISK_KINDS = {
    StitchDecisionKind.HEALED_SPLIT,
    StitchDecisionKind.FUZZY_DEDUP,
    StitchDecisionKind.LLM_ARBITRATED,
}
_SEAM_RISK_TAGS = {
    StitchDecisionKind.HEALED_SPLIT.value,
    StitchDecisionKind.FUZZY_DEDUP.value,
    StitchDecisionKind.LLM_ARBITRATED.value,
}
_LOW_CONFIDENCE_THRESHOLD = 0.85
_GAP_FLOOR_SEC = 15.0
_GAP_MEDIAN_FACTOR = 2.5

#: Pillow can raise any of these while decoding hostile or truncated images.
_IMAGE_ERRORS = (
    OSError,
    ValueError,
    SyntaxError,
    EOFError,
    RuntimeError,
    Image.DecompressionBombError,
)


def _quote_segment(name: str) -> str:
    """Percent-encode one relative path segment so ``#``/``?``/``%`` never break URLs."""
    return quote(name, safe="")


def _validate_locale(locale: str) -> str:
    """Normalize a report locale (``zh-CN``/``zh_cn`` -> ``zh``) or raise."""
    if not isinstance(locale, str):
        raise ValueError(
            f"Unsupported report locale {locale!r}; supported locales: "
            f"{', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
    normalized = locale.strip().lower().replace("_", "-")
    base = normalized.split("-", 1)[0]
    if base not in SUPPORTED_REPORT_LOCALES:
        raise ValueError(
            f"Unsupported report locale {locale!r}; supported locales: "
            f"{', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
    return base


def _validate_report_filename(report_filename: str) -> str:
    """Reject any report filename that could escape the output directory."""
    if not isinstance(report_filename, str) or not report_filename:
        raise ValueError("report_filename must be a non-empty plain filename")
    if "\x00" in report_filename:
        raise ValueError("report_filename must not contain null bytes")
    if "/" in report_filename or "\\" in report_filename:
        raise ValueError(
            f"report_filename must not contain path separators: {report_filename!r}"
        )
    if report_filename in {".", ".."}:
        raise ValueError(f"report_filename must be a plain filename: {report_filename!r}")
    candidate = Path(report_filename)
    if candidate.name != report_filename or candidate.drive or candidate.anchor:
        raise ValueError(f"report_filename must be a plain filename: {report_filename!r}")
    return report_filename


def _safe_thumbnail_name(frame_id: str, thumbs_dir: Path) -> str | None:
    """Return a containment-safe ``<frame_id>.jpg`` name, or ``None`` when unsafe."""
    if not frame_id or "\x00" in frame_id or ".." in frame_id:
        return None
    if "/" in frame_id or "\\" in frame_id:
        return None
    name = f"{frame_id}.jpg"
    if Path(name).name != name:
        return None
    try:
        if not (thumbs_dir / name).resolve().is_relative_to(thumbs_dir.resolve()):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return name


@dataclass(slots=True)
class ReportArtifact:
    """Summary of a rendered inspection report and its sidecar assets."""

    path: Path
    size_bytes: int
    keyframe_count: int
    block_count: int
    seam_count: int
    warning_count: int
    thumbs_dir: Path | None = None
    embedded_keyframes: bool = False
    warnings: list[str] = field(default_factory=list)
    mermaid_script_path: Path | None = None


def format_timestamp_label(seconds: float) -> str:
    """Format seconds as ``MM:SS.d`` (or ``H:MM:SS.d`` when >= 3600s)."""
    total = round(max(0.0, float(seconds)), 1)
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    secs = total - hours * 3600 - minutes * 60
    if hours:
        return f"{hours}:{minutes:02d}:{secs:04.1f}"
    return f"{minutes:02d}:{secs:04.1f}"


def _block_frames(block: DocumentBlock) -> list[str]:
    provenance = block.provenance
    return list(provenance.frame_ids) if provenance is not None else []


def _block_batch_id(block: DocumentBlock) -> str | None:
    provenance = block.provenance
    return provenance.batch_id if provenance is not None else None


def _resolve_seam_anchor(
    decision: StitchDecision,
    blocks: Sequence[DocumentBlock],
) -> str | None:
    """Map a stitch decision to the most informative block id in the document."""
    right_blocks = [b for b in blocks if _block_batch_id(b) == decision.right_batch_id]
    left_blocks = [b for b in blocks if _block_batch_id(b) == decision.left_batch_id]
    if decision.merged_boundary_block:
        # The healed tail lives on the left batch; right-batch blocks may be gone.
        if left_blocks:
            return left_blocks[-1].block_id
        if right_blocks:
            return right_blocks[0].block_id
        return None
    if right_blocks:
        return right_blocks[0].block_id
    if left_blocks:
        return left_blocks[-1].block_id
    return None


def _is_anomalous_gaps(gaps: Sequence[float]) -> list[bool]:
    """Deterministic outlier pass over positive inter-keyframe gaps."""
    positive = [gap for gap in gaps if gap > 0.0]
    if len(positive) < 3:
        return [False] * len(gaps)
    threshold = max(_GAP_FLOOR_SEC, _GAP_MEDIAN_FACTOR * statistics.median(positive))
    return [gap > threshold for gap in gaps]


def _build_keyframes(
    keyframes: Sequence[KeyframeRecord],
    thumb_srcs: Mapping[str, str | None],
    frame_block_ids: Mapping[str, list[str]],
) -> list[dict[str, Any]]:
    ordered = sorted(keyframes, key=lambda kf: (kf.seq_index, kf.timestamp_sec))
    gaps: list[float] = []
    previous: KeyframeRecord | None = None
    for index, keyframe in enumerate(ordered):
        if index == 0 or previous is None:
            gaps.append(0.0)
        else:
            gaps.append(max(0.0, float(keyframe.timestamp_sec) - float(previous.timestamp_sec)))
        previous = keyframe
    anomalous = _is_anomalous_gaps(gaps)

    payload: list[dict[str, Any]] = []
    for index, keyframe in enumerate(ordered):
        payload.append(
            {
                "frame_id": keyframe.frame_id,
                "seq_index": keyframe.seq_index,
                "timestamp_sec": float(keyframe.timestamp_sec),
                "timestamp_label": format_timestamp_label(keyframe.timestamp_sec),
                "trigger_kind": keyframe.trigger_kind.value,
                "sharpness": float(keyframe.sharpness),
                "scroll_dy_from_prev": float(keyframe.scroll_dy_from_prev),
                "virtual_y": float(keyframe.virtual_y),
                "width": int(keyframe.width),
                "height": int(keyframe.height),
                "thumb_src": thumb_srcs.get(keyframe.frame_id),
                "block_ids": list(frame_block_ids.get(keyframe.frame_id, [])),
                "gap_sec_from_prev": gaps[index],
                "is_anomalous_gap": anomalous[index],
            }
        )
    return payload


def _index_revisions(
    revision_history: Any,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Normalize revision history into (latest per block, sanitized records)."""
    if revision_history is None:
        return {}, []
    if hasattr(revision_history, "model_dump"):
        raw = revision_history.model_dump(mode="json")
    elif isinstance(revision_history, Mapping):
        raw = dict(revision_history)
    else:
        return {}, []
    records = raw.get("revisions")
    if not isinstance(records, list):
        return {}, []

    latest: dict[str, dict[str, Any]] = {}
    normalized: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for record in records:
        if not isinstance(record, Mapping):
            continue
        revision_id = str(record.get("revision_id") or "")
        applied_at = str(record.get("applied_at") or "")
        source = str(record.get("source") or "")
        clean_entries: list[dict[str, Any]] = []
        entries = record.get("entries")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                block_id = str(entry.get("block_id") or "")
                if not block_id:
                    continue
                changed = entry.get("changed_fields")
                fields = (
                    [str(name) for name in changed]
                    if isinstance(changed, list)
                    else []
                )
                reason = str(entry.get("reason") or "")
                review_note = str(entry.get("review_note") or "")
                before_raw = entry.get("before")
                after_raw = entry.get("after")
                before = dict(before_raw) if isinstance(before_raw, Mapping) else {}
                after = dict(after_raw) if isinstance(after_raw, Mapping) else {}
                counts[block_id] += 1
                clean_entries.append(
                    {
                        "block_id": block_id,
                        "action": str(entry.get("action") or ""),
                        "changed_fields": fields,
                        "reason": reason,
                        "review_note": review_note,
                        "before": before,
                        "after": after,
                    }
                )
                latest[block_id] = {
                    "revision_id": revision_id,
                    "applied_at": applied_at,
                    "source": source,
                    "changed_fields": fields,
                    "reason": reason,
                    "review_note": review_note,
                    "before": before,
                    "after": after,
                    "history_count": 0,
                }
        review_path = record.get("review_path")
        normalized.append(
            {
                "revision_id": revision_id,
                "applied_at": applied_at,
                "source": source,
                "review_path": None if review_path is None else str(review_path),
                "entries": clean_entries,
            }
        )
    for block_id, item in latest.items():
        item["history_count"] = counts[block_id]
    return latest, normalized


def _build_blocks(
    doc: MergedDocument,
    decisions: Sequence[StitchDecision],
    figure_srcs: Mapping[str, str | None],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ro_anomaly_indices = {a.block_index for a in detect_reading_order_anomalies(doc.blocks)}
    blocks: list[dict[str, Any]] = []
    for order, block in enumerate(doc.blocks):
        provenance = block.provenance
        block_type = block.block_type
        is_figure = block_type == BlockType.FIGURE
        risk_tags: list[str] = []
        latex_error: str | None = None
        if (
            is_figure
            and not block.mermaid_code
            and block.figure_asset_path
        ):
            risk_tags.append("figure_fallback")
        if block.confidence < _LOW_CONFIDENCE_THRESHOLD:
            risk_tags.append("low_confidence")
        if not _block_frames(block):
            risk_tags.append("empty_provenance")
        if block_type == BlockType.EQUATION:
            ok, reason = validate_latex_syntax(block.text)
            if not ok:
                risk_tags.append("latex_syntax")
                latex_error = reason
        if order in ro_anomaly_indices:
            risk_tags.append("reading_order")
        rendered_text = (
            format_heading_text(block)
            if block_type == BlockType.HEADING and block.heading_numbering
            else block.text
        )
        blocks.append(
            {
                "block_id": block.block_id,
                "order": order,
                "block_type": block_type.value,
                "heading_level": block.heading_level,
                "text": rendered_text,
                "code_language": block.code_language,
                "table_headers": list(block.table_headers),
                "table_rows": [list(row) for row in block.table_rows],
                "figure_caption": block.text if is_figure and block.text else None,
                "figure_asset_src": figure_srcs.get(block.block_id),
                "mermaid_code": block.mermaid_code,
                "latex_error": latex_error,
                "confidence": float(block.confidence),
                "frame_ids": _block_frames(block),
                "timestamp_start": float(provenance.timestamp_start) if provenance else 0.0,
                "timestamp_end": float(provenance.timestamp_end) if provenance else 0.0,
                "timestamp_label": format_timestamp_label(
                    provenance.timestamp_start if provenance else 0.0
                ),
                "batch_id": _block_batch_id(block),
                "seam_indices": [],
                "risk_tags": risk_tags,
                "revision": None,
            }
        )

    index_by_id = {entry["block_id"]: entry for entry in blocks}
    seams: list[dict[str, Any]] = []
    for seam_index, decision in enumerate(decisions):
        is_risk = decision.kind in _RISK_KINDS or decision.dropped_right_blocks > 0
        anchor_id = _resolve_seam_anchor(decision, doc.blocks)
        seams.append(
            {
                "seam_index": seam_index,
                "left_batch_id": decision.left_batch_id,
                "right_batch_id": decision.right_batch_id,
                "kind": decision.kind.value,
                "similarity_score": float(decision.similarity_score),
                "dropped_right_blocks": int(decision.dropped_right_blocks),
                "merged_boundary_block": bool(decision.merged_boundary_block),
                "detail": decision.detail,
                "anchor_block_id": anchor_id,
                "is_risk": is_risk,
            }
        )
        anchored = index_by_id.get(anchor_id) if anchor_id else None
        if anchored is None:
            continue
        anchored["seam_indices"].append(seam_index)
        if is_risk and decision.kind.value in _SEAM_RISK_TAGS:
            anchor_tags: list[str] = anchored["risk_tags"]
            if decision.kind.value not in anchor_tags:
                anchor_tags.append(decision.kind.value)

    for entry in blocks:
        tags = set(entry["risk_tags"])
        entry["risk_tags"] = [tag for tag in _RISK_TAG_ORDER if tag in tags]
    return blocks, seams


def _job_metadata(
    doc: MergedDocument,
    manifest: JobManifest | None,
    keyframes: Sequence[KeyframeRecord],
    blocks: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    mode = doc.detected_mode
    if mode == MotionMode.AUTO and manifest is not None:
        mode = manifest.detected_mode

    duration = 0.0
    width = 0
    height = 0
    fps = 0.0
    roi: dict[str, Any] | None = None
    if manifest is not None:
        video_meta = manifest.video_meta
        duration = float(video_meta.duration_sec)
        width = int(video_meta.width)
        height = int(video_meta.height)
        fps = float(video_meta.fps)
        if manifest.roi is not None:
            roi = manifest.roi.model_dump(mode="json")
    if duration <= 0.0:
        timestamps = [float(entry["timestamp_end"]) for entry in blocks]
        timestamps.extend(float(kf.timestamp_sec) for kf in keyframes)
        duration = max(timestamps, default=0.0)
    if width <= 0 and keyframes:
        width = int(keyframes[0].width)
        height = int(keyframes[0].height)

    return {
        "job_id": doc.job_id,
        "title": doc.title or doc.job_id,
        "source_video": doc.source_video,
        "duration_sec": round(duration, 3),
        "resolution": f"{width}x{height}" if width and height else "",
        "fps": round(fps, 3),
        "detected_mode": mode.value,
        "roi": roi,
    }


def build_report_payload(
    doc: MergedDocument,
    *,
    manifest: JobManifest | None = None,
    keyframes: Sequence[KeyframeRecord] | None = None,
    stitch_decisions: Sequence[StitchDecision] | None = None,
    thumb_srcs: Mapping[str, str | None] | None = None,
    figure_srcs: Mapping[str, str | None] | None = None,
    generated_at: str | None = None,
    locale: str = "zh",
    revision_history: Any = None,
) -> dict[str, Any]:
    """Assemble the JSON payload matching the frozen ``window.__VIDEO_SCRIBE_REPORT__``."""
    normalized_locale = _validate_locale(locale)
    keyframe_list = list(keyframes) if keyframes is not None else []
    decisions = list(stitch_decisions) if stitch_decisions is not None else []
    blocks, seams = _build_blocks(doc, decisions, figure_srcs or {})
    latest_revisions, revisions = _index_revisions(revision_history)
    for entry in blocks:
        entry["revision"] = latest_revisions.get(entry["block_id"])

    frame_block_ids: dict[str, list[str]] = {}
    for entry in blocks:
        for frame_id in entry["frame_ids"]:
            frame_block_ids.setdefault(frame_id, []).append(entry["block_id"])

    keyframe_payload = _build_keyframes(keyframe_list, thumb_srcs or {}, frame_block_ids)
    type_counts = Counter(block.block_type for block in doc.blocks)
    risk_count = sum(
        1 for entry in blocks if entry["risk_tags"] or entry["seam_indices"]
    )
    warnings = list(doc.warnings)

    stats = {
        "total_keyframes": len(keyframe_list) if keyframes is not None else doc.total_keyframes,
        "total_batches": doc.total_batches,
        "total_blocks": len(blocks),
        "deduplicated_blocks": doc.deduplicated_blocks,
        "healed_boundaries": doc.healed_boundaries,
        "llm_arbitrated_boundaries": doc.llm_arbitrated_boundaries,
        "seam_count": len(seams),
        "risk_count": risk_count,
        "warning_count": len(warnings),
        "figure_count": type_counts.get(BlockType.FIGURE, 0),
        "table_count": type_counts.get(BlockType.TABLE, 0),
        "code_count": type_counts.get(BlockType.CODE, 0),
        "equation_count": type_counts.get(BlockType.EQUATION, 0),
        "footnote_count": type_counts.get(BlockType.FOOTNOTE, 0),
        "revised_count": sum(1 for entry in blocks if entry["revision"] is not None),
    }

    return {
        "schema_version": "1.0",
        "generated_at": generated_at or datetime.now(UTC).isoformat(timespec="seconds"),
        "locale": normalized_locale,
        "job": _job_metadata(doc, manifest, keyframe_list, blocks),
        "stats": stats,
        "warnings": warnings,
        "keyframes": keyframe_payload,
        "seams": seams,
        "blocks": blocks,
        "revisions": revisions,
    }


def _safe_json_for_script(payload: Mapping[str, Any]) -> str:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Escape every "<" so "</script>" and "<!--" can never terminate the tag.
    return (
        text.replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _encode_jpeg(img: Image.Image, max_width: int, quality: int) -> bytes:
    frame = img.convert("RGB")
    try:
        if frame.width > max_width > 0:
            height = max(1, round(frame.height * (max_width / frame.width)))
            frame = frame.resize((max_width, height), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        frame.save(buffer, format="JPEG", quality=quality, optimize=True)
        return buffer.getvalue()
    finally:
        frame.close()


def _render_thumbnails(
    keyframes: Sequence[KeyframeRecord],
    output_dir: Path,
    *,
    embed: bool,
    max_width: int,
    quality: int,
    warnings: list[str],
) -> tuple[dict[str, str | None], Path | None]:
    thumbs_dir = None if embed else output_dir / "report_thumbs"
    if thumbs_dir is not None:
        thumbs_dir.mkdir(parents=True, exist_ok=True)

    thumb_srcs: dict[str, str | None] = {}
    for keyframe in keyframes:
        frame_id = keyframe.frame_id
        thumb_name: str | None = None
        if thumbs_dir is not None:
            thumb_name = _safe_thumbnail_name(frame_id, thumbs_dir)
            if thumb_name is None:
                thumb_srcs[frame_id] = None
                warnings.append(
                    f"Rejected unsafe keyframe id for thumbnail: {frame_id!r}"
                )
                continue
        image_path = Path(keyframe.image_path)
        try:
            with Image.open(image_path) as image:
                jpeg = _encode_jpeg(image, max_width, quality)
        except _IMAGE_ERRORS as exc:
            thumb_srcs[frame_id] = None
            warnings.append(f"Keyframe thumbnail unavailable for {frame_id}: {exc}")
            continue
        if embed:
            encoded = base64.b64encode(jpeg).decode("ascii")
            thumb_srcs[frame_id] = f"data:image/jpeg;base64,{encoded}"
            continue
        assert thumbs_dir is not None and thumb_name is not None
        destination = thumbs_dir / thumb_name
        try:
            if destination.exists():
                destination.unlink()
            destination.write_bytes(jpeg)
        except _IMAGE_ERRORS as exc:
            thumb_srcs[frame_id] = None
            warnings.append(f"Could not write thumbnail for {frame_id}: {exc}")
            continue
        thumb_srcs[frame_id] = f"report_thumbs/{_quote_segment(thumb_name)}"
    return thumb_srcs, thumbs_dir


def _allowed_assets_root(
    output_dir: Path,
    source_assets_dir: Path | None,
) -> Path:
    """The only directory figure assets may be read from, resolved once."""
    if source_assets_dir is not None:
        return Path(source_assets_dir).resolve()
    return (Path(output_dir) / "assets").resolve()


def _find_figure_source(
    block: DocumentBlock,
    output_dir: Path,
    source_assets_dir: Path | None,
) -> Path | None:
    """Resolve a figure path only inside the trusted assets root.

    Never trusts ``..`` components, drive/UNC anchors, or absolute paths that
    escape ``allowed_root``; a rejected path is treated as missing.
    """
    if not block.figure_asset_path:
        return None
    try:
        raw = Path(block.figure_asset_path)
        parts = raw.parts
    except (OSError, ValueError):
        return None
    if ".." in parts:
        return None
    allowed_root = _allowed_assets_root(output_dir, source_assets_dir)
    if raw.is_absolute() or raw.drive or raw.anchor:
        candidates = [raw]
    else:
        candidates = [allowed_root / raw, allowed_root / raw.name]
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        try:
            if not resolved.is_relative_to(allowed_root):
                continue
            if resolved.is_file():
                return resolved
        except OSError:
            continue
    return None


def _prepare_figures(
    doc: MergedDocument,
    output_dir: Path,
    *,
    embed: bool,
    source_assets_dir: Path | None,
    warnings: list[str],
) -> dict[str, str | None]:
    figure_srcs: dict[str, str | None] = {}
    assets_dir: Path | None = None
    assets_root = (Path(output_dir) / "assets").resolve()
    for block in doc.blocks:
        if block.block_type != BlockType.FIGURE or not block.figure_asset_path:
            continue
        source = _find_figure_source(block, output_dir, source_assets_dir)
        if source is None:
            figure_srcs[block.block_id] = None
            warnings.append(
                f"Figure asset missing or rejected for "
                f"{block.block_id}: {block.figure_asset_path}"
            )
            continue
        try:
            if embed:
                suffix = source.suffix.lower()
                mime = "image/jpeg" if suffix in {".jpg", ".jpeg"} else "image/png"
                encoded = base64.b64encode(source.read_bytes()).decode("ascii")
                figure_srcs[block.block_id] = f"data:{mime};base64,{encoded}"
                continue
            if assets_dir is None:
                assets_dir = Path(output_dir) / "assets"
                assets_dir.mkdir(parents=True, exist_ok=True)
            destination = assets_dir / source.name
            if not destination.resolve().is_relative_to(assets_root):
                figure_srcs[block.block_id] = None
                warnings.append(
                    f"Rejected figure destination for {block.block_id}: {source.name!r}"
                )
                continue
            if not (destination.exists() and destination.resolve() == source.resolve()):
                destination.write_bytes(source.read_bytes())
            figure_srcs[block.block_id] = f"assets/{_quote_segment(source.name)}"
        except _IMAGE_ERRORS as exc:
            figure_srcs[block.block_id] = None
            warnings.append(f"Could not copy figure for {block.block_id}: {exc}")
    return figure_srcs


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{id(text)}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8", newline="")
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)


def _prepare_mermaid_runtime(
    doc: MergedDocument,
    output_dir: Path,
    *,
    render_mermaid: bool,
    warnings: list[str],
) -> tuple[Path | None, str]:
    """Copy the bundled Mermaid runtime beside the report when it is needed.

    Returns ``(sidecar_path, script_html)``; both degrade to ``(None, "")`` so
    the report still renders (with an amber in-page notice) when Mermaid is
    disabled, unused, or missing from the installation.
    """
    needs_mermaid = render_mermaid and any(
        (block.mermaid_code or "").strip() for block in doc.blocks
    )
    if not needs_mermaid:
        return None, ""
    if not _MERMAID_VENDOR_PATH.is_file():
        warnings.append(
            "Mermaid runtime not bundled at "
            f"{_MERMAID_VENDOR_PATH}; offline Mermaid rendering disabled "
            "(crop and source are still shown)"
        )
        return None, ""
    vendor_dir = Path(output_dir) / _MERMAID_VENDOR_DIRNAME
    vendor_dest = vendor_dir / _MERMAID_VENDOR_FILENAME
    try:
        vendor_dir.mkdir(parents=True, exist_ok=True)
        # Containment is verified *before* any bytes are written: a destination
        # that resolves outside ``vendor_dir`` must never be created.
        if not vendor_dest.resolve().is_relative_to(vendor_dir.resolve()):
            warnings.append(
                f"Rejected Mermaid runtime destination: {vendor_dest}"
            )
            return None, ""
        same_file = vendor_dest.resolve() == _MERMAID_VENDOR_PATH.resolve()
        if not same_file:
            shutil.copyfile(_MERMAID_VENDOR_PATH, vendor_dest)
    except OSError as exc:
        warnings.append(f"Could not copy the Mermaid runtime: {exc}")
        return None, ""
    return vendor_dest, _MERMAID_SCRIPT_HTML


def _render_html(payload: Mapping[str, Any], *, mermaid_tag: str = "") -> str:
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    if template.count(_DATA_TAG) != 1:
        raise RuntimeError(
            "inspection report template is missing its unique data injection hook"
        )
    if template.count(_MERMAID_TAG) != 1:
        raise RuntimeError(
            "inspection report template is missing its unique Mermaid script hook"
        )
    lang = "zh-CN" if payload.get("locale") == "zh" else "en"
    template = template.replace('<html lang="en">', f'<html lang="{lang}">', 1)
    template = template.replace(_MERMAID_TAG, mermaid_tag, 1)
    json_text = _safe_json_for_script(payload)
    return template.replace(
        _DATA_TAG,
        _DATA_TAG_PREFIX + json_text + "</script>",
        1,
    )


def export_inspection_report(
    doc: MergedDocument,
    output_dir: Path,
    *,
    manifest: JobManifest | None = None,
    keyframes: Sequence[KeyframeRecord] | None = None,
    stitch_decisions: Sequence[StitchDecision] | None = None,
    source_assets_dir: Path | None = None,
    embed_keyframes: bool = False,
    thumb_max_width: int = 480,
    thumb_quality: int = 78,
    report_filename: str = "inspection_report.html",
    locale: str = "zh",
    render_mermaid: bool = True,
    revision_history: Any = None,
) -> ReportArtifact:
    """Render ``inspection_report.html`` plus lightweight JPEG thumbnails (or data URIs)."""
    output = Path(output_dir)
    report_filename = _validate_report_filename(report_filename)
    normalized_locale = _validate_locale(locale)
    output_resolved = output.resolve()
    report_path = output / report_filename
    try:
        contained = report_path.resolve().is_relative_to(output_resolved)
    except (OSError, RuntimeError, ValueError):
        contained = False
    if not contained:
        raise ValueError(
            f"report_filename escapes output directory: {report_filename!r}"
        )
    output.mkdir(parents=True, exist_ok=True)
    keyframe_list = list(keyframes) if keyframes is not None else []
    warnings: list[str] = []

    effective_embed = embed_keyframes
    if embed_keyframes and len(keyframe_list) > EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD:
        effective_embed = False
        warnings.append(
            f"Keyframe embedding auto-disabled: {len(keyframe_list)} keyframes exceed "
            f"the inline threshold of {EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD}; "
            "thumbnails and figures were written to the sidecar directories "
            "'report_thumbs/' and 'assets/' instead."
        )

    thumb_srcs, thumbs_dir = _render_thumbnails(
        keyframe_list,
        output,
        embed=effective_embed,
        max_width=thumb_max_width,
        quality=thumb_quality,
        warnings=warnings,
    )
    figure_srcs = _prepare_figures(
        doc,
        output,
        embed=effective_embed,
        source_assets_dir=source_assets_dir,
        warnings=warnings,
    )
    mermaid_script_path, mermaid_html = _prepare_mermaid_runtime(
        doc,
        output,
        render_mermaid=render_mermaid,
        warnings=warnings,
    )

    payload = build_report_payload(
        doc,
        manifest=manifest,
        keyframes=keyframe_list,
        stitch_decisions=stitch_decisions,
        thumb_srcs=thumb_srcs,
        figure_srcs=figure_srcs,
        locale=normalized_locale,
        revision_history=revision_history,
    )
    if warnings:
        payload["warnings"] = list(payload["warnings"]) + warnings
        payload["stats"]["warning_count"] = len(payload["warnings"])

    html = _render_html(payload, mermaid_tag=mermaid_html)
    _atomic_write_text(report_path, html)

    return ReportArtifact(
        path=report_path,
        size_bytes=report_path.stat().st_size,
        keyframe_count=len(payload["keyframes"]),
        block_count=len(payload["blocks"]),
        seam_count=len(payload["seams"]),
        warning_count=len(payload["warnings"]),
        thumbs_dir=thumbs_dir,
        embedded_keyframes=effective_embed,
        warnings=warnings,
        mermaid_script_path=mermaid_script_path,
    )


__all__ = [
    "EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD",
    "SUPPORTED_REPORT_LOCALES",
    "ReportArtifact",
    "build_report_payload",
    "export_inspection_report",
    "format_timestamp_label",
]

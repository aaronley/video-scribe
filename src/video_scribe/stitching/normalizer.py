"""Global normalization, heading hierarchy cleanup, Mermaid validation, and figure cropping."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from PIL import Image

from video_scribe.ingest.enhance import EnhanceMode, enhance_pil_image
from video_scribe.schemas.document_ir import BatchRecognitionResult, BlockType, DocumentBlock
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.stitching.validators import (
    detect_reading_order_anomalies,
    validate_latex_syntax,
)

_MERMAID_HEADERS = {
    "flowchart",
    "graph",
    "sequencediagram",
    "classdiagram",
    "statediagram",
    "statediagram-v2",
    "erdiagram",
    "gantt",
    "pie",
    "mindmap",
    "journey",
    "gitgraph",
    "timeline",
    "quadrantchart",
    "requirementdiagram",
    "c4context",
    "c4container",
    "c4component",
    "c4dynamic",
    "c4deployment",
    "sankey-beta",
    "xychart-beta",
    "block-beta",
}

_FENCE_RE = re.compile(r"^\s*```")
_RUNNING_HEADER_MIN_RUNS = 3
_RUNNING_HEADER_MIN_CHARS = 3
_RUNNING_HEADER_MAX_CHARS = 80
_RUNNING_HEADER_EDGE_RATIO = 0.75
_HEADER_SECTION_NUM_RE = re.compile(r"^(\d+(?:\.\d+)+)(?=[\s、:：\-—–)）]|$)")


def _parse_section_tuple(text: str) -> tuple[int, ...] | None:
    match = _HEADER_SECTION_NUM_RE.match(text.strip())
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def _canonical_header_key(block: DocumentBlock) -> str | None:
    """Return a normalized single-line key if ``block`` can be a running page header/footer."""
    if block.block_type not in {BlockType.HEADING, BlockType.PARAGRAPH}:
        return None
    if block.truncated_top or block.truncated_bottom or block.continued_from_prev:
        return None
    raw_text = block.text.strip()
    if not raw_text or "\n" in raw_text or "\r" in raw_text:
        return None

    collapsed = " ".join(raw_text.split())
    numbering = " ".join((block.heading_numbering or "").split())
    if block.block_type == BlockType.HEADING and numbering:
        folded = collapsed.casefold()
        folded_num = numbering.casefold()
        already_prefixed = False
        if folded.startswith(folded_num):
            rest = collapsed[len(numbering) :]
            if not rest:
                already_prefixed = True
            elif rest[0].isspace() or rest[0] in {"、", ":", "：", "-", "—", "–", ")", "）"}:
                already_prefixed = True
            elif rest[0] == "." and (len(rest) == 1 or not rest[1].isalnum()):
                already_prefixed = True
        display = collapsed if already_prefixed else f"{numbering} {collapsed}"
    else:
        display = collapsed

    if not (_RUNNING_HEADER_MIN_CHARS <= len(display) <= _RUNNING_HEADER_MAX_CHARS):
        return None
    return display.casefold()


def filter_running_headers(
    batches: Sequence[BatchRecognitionResult],
) -> tuple[list[list[DocumentBlock]], int]:
    """Strip repeated running page headers/footers before seam stitching.

    A short single-line heading/paragraph is treated as a running page header or
    footer only when it recurs across at least ``_RUNNING_HEADER_MIN_RUNS`` (3)
    non-consecutive batch runs and at least 75% of its occurrences sit at a
    batch boundary (first or last block).  If the first run opens the document
    at ``batch 0, index 0``, that initial title block is preserved and only
    later repetitions are removed.
    """
    copied: list[list[DocumentBlock]] = [
        [block.model_copy(deep=True) for block in batch.blocks] for batch in batches
    ]
    if len(copied) < 2:
        return copied, 0

    occurrences: dict[str, list[tuple[int, int, bool]]] = defaultdict(list)
    for batch_pos, blocks in enumerate(copied):
        last_idx = len(blocks) - 1
        for block_idx, block in enumerate(blocks):
            key = _canonical_header_key(block)
            if key is None:
                continue
            is_edge = block_idx == 0 or block_idx == last_idx
            occurrences[key].append((batch_pos, block_idx, is_edge))

    drop_positions: set[tuple[int, int]] = set()
    if len(copied) >= _RUNNING_HEADER_MIN_RUNS:
        for hits in occurrences.values():
            distinct_batches = sorted({batch_pos for batch_pos, _, _ in hits})
            if len(distinct_batches) < _RUNNING_HEADER_MIN_RUNS:
                continue

            # Count non-consecutive batch runs so a real heading visible across
            # adjacent scroll frames counts as a single run, never a running header.
            run_count = 1
            for prev_pos, cur_pos in zip(distinct_batches, distinct_batches[1:], strict=False):
                if cur_pos > prev_pos + 1:
                    run_count += 1
            if run_count < _RUNNING_HEADER_MIN_RUNS:
                continue

            edge_hits = sum(1 for _, _, is_edge in hits if is_edge)
            if edge_hits / len(hits) < _RUNNING_HEADER_EDGE_RATIO:
                continue

            preserve_opening = any(
                batch_pos == 0 and block_idx == 0 for batch_pos, block_idx, _ in hits
            )
            for batch_pos, block_idx, _ in hits:
                if preserve_opening and batch_pos == 0 and block_idx == 0:
                    continue
                drop_positions.add((batch_pos, block_idx))

    # Secondary pass: drop stray running chapter headers that reappear mid-document
    # with a regressed ancestor section number (e.g., "1.1 ..." reappearing after
    # "1.1.2" or "1.1.5" has already been entered). Only HEADING blocks or
    # batch-edge blocks qualify so mid-page prose cross-references stay intact.
    max_section_seen: tuple[int, ...] | None = None
    seen_heading_keys: set[str] = set()
    for batch_pos, blocks in enumerate(copied):
        last_idx = len(blocks) - 1
        for block_idx, block in enumerate(blocks):
            if (batch_pos, block_idx) in drop_positions:
                continue
            key = _canonical_header_key(block)
            if key is None:
                continue
            sec = _parse_section_tuple(key)
            if sec is None:
                if block.block_type == BlockType.HEADING:
                    seen_heading_keys.add(key)
                continue
            is_edge = block_idx == 0 or block_idx == last_idx
            is_ancestor_regression = (
                max_section_seen is not None
                and len(sec) < len(max_section_seen)
                and max_section_seen[: len(sec)] == sec
            )
            repeats_known_header = key in seen_heading_keys or len(occurrences.get(key, ())) >= 2
            if (
                is_ancestor_regression
                and repeats_known_header
                and (block.block_type == BlockType.HEADING or is_edge)
            ):
                drop_positions.add((batch_pos, block_idx))
                continue
            if block.block_type == BlockType.HEADING:
                seen_heading_keys.add(key)
                if max_section_seen is None or sec > max_section_seen:
                    max_section_seen = sec

    if not drop_positions:
        return copied, 0

    filtered: list[list[DocumentBlock]] = []
    for batch_pos, blocks in enumerate(copied):
        filtered.append(
            [
                block
                for block_idx, block in enumerate(blocks)
                if (batch_pos, block_idx) not in drop_positions
            ]
        )
    return filtered, len(drop_positions)


def normalize_heading_hierarchy(
    blocks: list[DocumentBlock],
    *,
    enabled: bool = True,
) -> None:
    """Normalize heading levels in-place to eliminate illegal depth jumps (e.g., H1 -> H4)."""
    if not enabled:
        return

    stack: list[tuple[int, int]] = []  # (raw_level, normalized_level)
    for block in blocks:
        if block.block_type != BlockType.HEADING:
            continue
        raw = block.heading_level if block.heading_level is not None else 2
        while stack and stack[-1][0] >= raw:
            stack.pop()
        if not stack:
            norm = max(1, min(6, raw))
        else:
            norm = min(6, stack[-1][1] + 1)
        block.heading_level = norm
        stack.append((raw, norm))


def validate_mermaid_syntax(code: str) -> tuple[bool, str]:
    """Perform lightweight structural validation on Mermaid diagram source."""
    stripped = code.strip()
    if not stripped:
        return False, "Empty mermaid code"

    raw_lines = stripped.splitlines()
    content_lines: list[str] = []
    for line in raw_lines:
        if _FENCE_RE.match(line):
            return False, "Unexpected markdown code fence inside mermaid_code"
        s = line.strip()
        if not s or s.startswith("%%"):
            continue
        content_lines.append(s)

    if len(content_lines) < 2:
        return False, "Mermaid diagram missing body statements"

    header_token = content_lines[0].split()[0].rstrip(":").lower()
    if header_token not in _MERMAID_HEADERS:
        return False, f"Unrecognized Mermaid diagram header: {content_lines[0].split()[0]!r}"

    # Check quote and bracket balance outside quoted literals.
    open_to_close = {"(": ")", "[": "]", "{": "}"}
    close_to_open = {v: k for k, v in open_to_close.items()}
    bracket_stack: list[str] = []

    for line_no, line in enumerate(content_lines, start=1):
        in_quote = False
        escaped = False
        i = 0
        while i < len(line):
            ch = line[i]
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\" and in_quote:
                escaped = True
                i += 1
                continue
            if ch == '"':
                in_quote = not in_quote
                i += 1
                continue
            if not in_quote:
                if ch in open_to_close:
                    bracket_stack.append(ch)
                elif ch in close_to_open:
                    expected_open = close_to_open[ch]
                    if not bracket_stack or bracket_stack[-1] != expected_open:
                        return (
                            False,
                            f"Unmatched closing bracket {ch!r} on line {line_no}",
                        )
                    bracket_stack.pop()
            i += 1
        if in_quote:
            return False, f"Unclosed double quote on line {line_no}"

    if bracket_stack:
        return False, f"Unclosed bracket {bracket_stack[-1]!r} in Mermaid code"

    return True, ""


def crop_figure_assets(
    blocks: list[DocumentBlock],
    *,
    keyframes_by_id: Mapping[str, KeyframeRecord] | None,
    assets_dir: Path | None,
    warnings: list[str],
    photo_enhance: str = "auto",
    watermark_attenuation: str = "off",
    skip_watermark_frame_ids: Collection[str] | None = None,
) -> None:
    """Always-crop valid figure bounding boxes into assets_dir as PNGs when assets_dir is set.

    When ``photo_enhance`` is not ``"off"`` each derived crop is passed through
    the pure in-memory screen-photo enhancer before saving.  When
    ``watermark_attenuation`` is ``"auto"`` or ``"on"`` and a source frame is
    not already a clean Z1 artifact (``skip_watermark_frame_ids``), faint
    watermarks are attenuated in-memory on the full frame prior to cropping.
    The source keyframe is only ever read, never modified, and saved PNGs carry
    no EXIF/GPS/ICC metadata.
    """
    if assets_dir is None:
        return

    enhance_mode = EnhanceMode(photo_enhance)
    wm_mode = str(watermark_attenuation or "off").strip().lower()
    skip_wm = set(skip_watermark_frame_ids or ())
    attenuated_frames: dict[str, Image.Image] = {}
    assets_dir.mkdir(parents=True, exist_ok=True)
    fig_idx = 1
    try:
        for block in blocks:
            if block.block_type != BlockType.FIGURE or block.figure_bbox is None:
                continue

            frame_id = block.figure_frame_id
            if not frame_id and block.provenance and block.provenance.frame_ids:
                frame_id = block.provenance.frame_ids[0]

            if not frame_id:
                warnings.append(
                    "Figure block missing figure_frame_id and provenance frame_ids; skipped crop"
                )
                continue

            kf = keyframes_by_id.get(frame_id) if keyframes_by_id is not None else None
            if kf is None:
                warnings.append(f"Keyframe {frame_id!r} not found for figure crop; skipped")
                continue

            src_path = Path(kf.image_path)
            if not src_path.exists():
                warnings.append(f"Keyframe image missing on disk: {src_path}; skipped figure crop")
                continue

            bbox = block.figure_bbox
            needs_wm = wm_mode in {"auto", "on"} and frame_id not in skip_wm
            if needs_wm:
                source_img = attenuated_frames.get(frame_id)
                if source_img is None:
                    from video_scribe.privacy.watermark_cleaner import (
                        attenuate_faint_watermarks_pil,
                    )

                    with Image.open(src_path) as opened:
                        rgb_img = opened.convert("RGB")
                    cleaned_img, _wm_res = attenuate_faint_watermarks_pil(
                        rgb_img, mode=wm_mode
                    )
                    if cleaned_img is not rgb_img:
                        rgb_img.close()
                    attenuated_frames[frame_id] = cleaned_img
                    source_img = cleaned_img
                img_w, img_h = source_img.size
                px1 = max(0, min(img_w - 1, int(round(bbox.x1 * img_w))))
                py1 = max(0, min(img_h - 1, int(round(bbox.y1 * img_h))))
                px2 = max(px1 + 1, min(img_w, int(round(bbox.x2 * img_w))))
                py2 = max(py1 + 1, min(img_h, int(round(bbox.y2 * img_h))))
                cropped = source_img.crop((px1, py1, px2, py2)).convert("RGB")
            else:
                with Image.open(src_path) as img:
                    rgb = img.convert("RGB")
                    img_w, img_h = rgb.size
                    px1 = max(0, min(img_w - 1, int(round(bbox.x1 * img_w))))
                    py1 = max(0, min(img_h - 1, int(round(bbox.y1 * img_h))))
                    px2 = max(px1 + 1, min(img_w, int(round(bbox.x2 * img_w))))
                    py2 = max(py1 + 1, min(img_h, int(round(bbox.y2 * img_h))))
                    cropped = rgb.crop((px1, py1, px2, py2))

            cropped, _ = enhance_pil_image(cropped, mode=enhance_mode)
            cropped.info.clear()
            filename = f"fig_{fig_idx:03d}.png"
            out_path = assets_dir / filename
            cropped.save(out_path, format="PNG")
            cropped.close()

            block.figure_asset_path = f"assets/{filename}"
            fig_idx += 1
    finally:
        for cached_img in attenuated_frames.values():
            cached_img.close()


def normalize_document_blocks(
    blocks: list[DocumentBlock],
    *,
    normalize_headings: bool = True,
    validate_latex: bool = True,
    check_reading_order: bool = True,
    keyframes_by_id: Mapping[str, KeyframeRecord] | None = None,
    assets_dir: Path | None = None,
    warnings: list[str] | None = None,
    photo_enhance: str = "auto",
    watermark_attenuation: str = "off",
    skip_watermark_frame_ids: Collection[str] | None = None,
) -> list[str]:
    """Normalize headings, validate Mermaid/LaTeX/reading-order, crop figures, assign IDs."""
    local_warnings = warnings if warnings is not None else []
    normalize_heading_hierarchy(blocks, enabled=normalize_headings)

    for idx, block in enumerate(blocks, start=1):
        block.block_id = f"blk_{idx:05d}"
        if block.block_type == BlockType.FIGURE and block.mermaid_code is not None:
            ok, reason = validate_mermaid_syntax(block.mermaid_code)
            if not ok:
                local_warnings.append(
                    f"Cleared invalid mermaid_code on {block.block_id}: {reason}"
                )
                block.mermaid_code = None
        if validate_latex and block.block_type == BlockType.EQUATION:
            ok, reason = validate_latex_syntax(block.text)
            if not ok:
                local_warnings.append(
                    f"Invalid LaTeX syntax on {block.block_id}: {reason}"
                )

    if check_reading_order:
        for anomaly in detect_reading_order_anomalies(blocks):
            local_warnings.append(
                f"Possible reading-order anomaly on {anomaly.block_id}: {anomaly.detail}"
            )

    crop_figure_assets(
        blocks,
        keyframes_by_id=keyframes_by_id,
        assets_dir=assets_dir,
        warnings=local_warnings,
        photo_enhance=photo_enhance,
        watermark_attenuation=watermark_attenuation,
        skip_watermark_frame_ids=skip_watermark_frame_ids,
    )
    return local_warnings

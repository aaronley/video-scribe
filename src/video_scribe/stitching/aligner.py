"""Level 2 deterministic suffix-prefix block alignment using rapidfuzz."""

from __future__ import annotations

import re

from rapidfuzz import fuzz

from video_scribe.config import StitchingConfig
from video_scribe.schemas.document_ir import BlockType, DocumentBlock
from video_scribe.schemas.pipeline import StitchDecision, StitchDecisionKind
from video_scribe.stitching.healer import merge_provenance

_TEXT_NUMERIC_GUARD_TYPES = frozenset(
    {
        BlockType.PARAGRAPH,
        BlockType.HEADING,
        BlockType.LIST,
        BlockType.CALLOUT,
        BlockType.FOOTNOTE,
        BlockType.CODE,
        BlockType.EQUATION,
    }
)
_NUMERIC_ID_TOKEN_RE = re.compile(r"[a-z0-9_]+(?:[._-][a-z0-9_]+)*")


def _extract_numeric_id_tokens(text: str) -> list[str]:
    return [
        tok
        for tok in _NUMERIC_ID_TOKEN_RE.findall(text.lower())
        if any(ch.isdigit() for ch in tok)
    ]


def _block_canonical_text(block: DocumentBlock) -> str:
    if block.block_type == BlockType.TABLE:
        rows_str = "\n".join(" | ".join(r) for r in block.table_rows)
        hdr_str = " | ".join(block.table_headers)
        combined = "\n".join(part for part in (hdr_str, rows_str) if part)
        return " ".join((combined or block.text).split())
    if block.block_type == BlockType.FIGURE:
        parts = [block.text.strip(), (block.mermaid_code or "").strip()]
        return " ".join(" ".join(p for p in parts if p).split())
    return " ".join(block.text.split())


def _bbox_iou(a: DocumentBlock, b: DocumentBlock) -> float:
    if a.figure_bbox is None or b.figure_bbox is None:
        return 0.0
    ix1 = max(a.figure_bbox.x1, b.figure_bbox.x1)
    iy1 = max(a.figure_bbox.y1, b.figure_bbox.y1)
    ix2 = min(a.figure_bbox.x2, b.figure_bbox.x2)
    iy2 = min(a.figure_bbox.y2, b.figure_bbox.y2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = (a.figure_bbox.x2 - a.figure_bbox.x1) * (a.figure_bbox.y2 - a.figure_bbox.y1)
    area_b = (b.figure_bbox.x2 - b.figure_bbox.x1) * (b.figure_bbox.y2 - b.figure_bbox.y1)
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _block_similarity(
    left: DocumentBlock,
    right: DocumentBlock,
    *,
    low_threshold: float = 0.55,
) -> float:
    if left.block_type != right.block_type:
        if {left.block_type, right.block_type} != {BlockType.PARAGRAPH, BlockType.CALLOUT}:
            return 0.0

    canon_a = _block_canonical_text(left)
    canon_b = _block_canonical_text(right)

    if not canon_a and not canon_b:
        if left.block_type == BlockType.FIGURE:
            if (
                left.figure_frame_id
                and right.figure_frame_id
                and left.figure_frame_id == right.figure_frame_id
                and _bbox_iou(left, right) >= 0.7
            ):
                return 1.0
            return 0.0
        return 1.0

    if not canon_a or not canon_b:
        return 0.0

    ratio = fuzz.ratio(canon_a, canon_b) / 100.0
    is_truncated = (
        left.truncated_top
        or left.truncated_bottom
        or right.truncated_top
        or right.truncated_bottom
    )
    if is_truncated and min(len(canon_a), len(canon_b)) >= 12:
        len_ratio = min(len(canon_a), len(canon_b)) / max(len(canon_a), len(canon_b))
        if len_ratio >= 0.30:
            partial = (fuzz.partial_ratio(canon_a, canon_b) / 100.0) * 0.96
            return max(ratio, partial)

    if (
        not is_truncated
        and not right.continued_from_prev
        and left.block_type in _TEXT_NUMERIC_GUARD_TYPES
        and right.block_type in _TEXT_NUMERIC_GUARD_TYPES
        and canon_a.lower() != canon_b.lower()
    ):
        tokens_a = _extract_numeric_id_tokens(canon_a)
        tokens_b = _extract_numeric_id_tokens(canon_b)
        if tokens_a and tokens_b and tokens_a != tokens_b:
            return min(ratio, max(0.0, low_threshold * 0.65))

    return ratio


def _prefer_right_block(left: DocumentBlock, right: DocumentBlock) -> bool:
    left_truncs = int(left.truncated_top) + int(left.truncated_bottom)
    right_truncs = int(right.truncated_top) + int(right.truncated_bottom)
    if right_truncs < left_truncs:
        return True
    if right_truncs > left_truncs:
        return False
    return len(_block_canonical_text(right)) > len(_block_canonical_text(left)) * 1.05


def align_overlap(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
    *,
    left_batch_id: str,
    right_batch_id: str,
    config: StitchingConfig | None = None,
) -> tuple[list[DocumentBlock], StitchDecision, bool]:
    """Perform Level 2 deterministic suffix-prefix alignment over window_size_blocks.

    When high-confidence overlap is found, upgrades any truncated/shorter boundary block in
    ``left_blocks`` in-place with a fuller non-truncated counterpart from ``right_blocks``
    and returns ``(remaining_right_blocks, decision, gray_zone_flag)``.
    """
    cfg = config or StitchingConfig()
    max_k = min(cfg.window_size_blocks, len(left_blocks), len(right_blocks))
    if max_k == 0:
        return (
            list(right_blocks),
            StitchDecision(
                left_batch_id=left_batch_id,
                right_batch_id=right_batch_id,
                kind=StitchDecisionKind.NO_OVERLAP,
                similarity_score=0.0,
                dropped_right_blocks=0,
                detail="No blocks to compare",
            ),
            False,
        )

    best_k = 0
    best_avg = 0.0
    best_high_k = 0
    best_high_avg = 0.0

    for k in range(max_k, 0, -1):
        scores = [
            _block_similarity(
                left_blocks[-k + i],
                right_blocks[i],
                low_threshold=cfg.dedup_low_threshold,
            )
            for i in range(k)
        ]
        avg_score = sum(scores) / k
        min_score = min(scores)

        if k >= 2 and min_score < cfg.dedup_low_threshold * 0.7:
            continue

        if avg_score >= cfg.dedup_high_threshold:
            if k > best_high_k or (k == best_high_k and avg_score > best_high_avg):
                best_high_k = k
                best_high_avg = avg_score

        if avg_score > best_avg or (abs(avg_score - best_avg) < 1e-6 and k > best_k):
            best_k = k
            best_avg = avg_score

    if best_high_k > 0:
        for i in range(best_high_k):
            left_idx = len(left_blocks) - best_high_k + i
            left_blk = left_blocks[left_idx]
            right_blk = right_blocks[i]
            merged_prov = merge_provenance(left_blk.provenance, right_blk.provenance)
            if _prefer_right_block(left_blk, right_blk):
                upgraded = right_blk.model_copy(deep=True)
                upgraded.block_id = left_blk.block_id
                upgraded.provenance = merged_prov
                upgraded.redaction_uncertain = (
                    left_blk.redaction_uncertain or right_blk.redaction_uncertain
                )
                left_blocks[left_idx] = upgraded
            else:
                left_blk.provenance = merged_prov
                left_blk.redaction_uncertain = (
                    left_blk.redaction_uncertain or right_blk.redaction_uncertain
                )

        kind = (
            StitchDecisionKind.EXACT_DEDUP
            if best_high_avg >= 0.98
            else StitchDecisionKind.FUZZY_DEDUP
        )
        return (
            list(right_blocks[best_high_k:]),
            StitchDecision(
                left_batch_id=left_batch_id,
                right_batch_id=right_batch_id,
                kind=kind,
                similarity_score=round(best_high_avg, 4),
                dropped_right_blocks=best_high_k,
                detail=f"Deduplicated {best_high_k} overlapping block(s)",
            ),
            False,
        )

    if best_k > 0 and best_avg >= cfg.dedup_low_threshold:
        return (
            list(right_blocks),
            StitchDecision(
                left_batch_id=left_batch_id,
                right_batch_id=right_batch_id,
                kind=StitchDecisionKind.NO_OVERLAP,
                similarity_score=round(best_avg, 4),
                dropped_right_blocks=0,
                detail=f"Ambiguous gray-zone overlap (k={best_k}, score={best_avg:.3f})",
            ),
            True,
        )

    return (
        list(right_blocks),
        StitchDecision(
            left_batch_id=left_batch_id,
            right_batch_id=right_batch_id,
            kind=StitchDecisionKind.NO_OVERLAP,
            similarity_score=round(best_avg, 4),
            dropped_right_blocks=0,
            detail="No overlap above threshold",
        ),
        False,
    )

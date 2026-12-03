"""3-stage Document Block IR stitching pipeline (Healer -> Aligner -> Arbiter -> Normalizer)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from video_scribe.cancellation import JobCancelledError
from video_scribe.config import StitchingConfig
from video_scribe.privacy.models import PrivacyError
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.pipeline import StitchDecision, StitchDecisionKind
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.stitching.aligner import align_overlap
from video_scribe.stitching.healer import heal_boundary, merge_adjacent_tables
from video_scribe.stitching.normalizer import filter_running_headers, normalize_document_blocks

# Synchronous boundary arbiter (must be called outside any active asyncio event loop,
# or backed by a synchronous httpx.Client — never asyncio.run inside a running loop).
BoundaryArbiterFn = Callable[
    [list[DocumentBlock], list[DocumentBlock]],
    tuple[list[DocumentBlock], str],
]


class DocumentStitcher:
    """Merge sliding-window batch recognition outputs into a single deduplicated MergedDocument."""

    def __init__(
        self,
        config: StitchingConfig | None = None,
        *,
        arbiter_fn: BoundaryArbiterFn | None = None,
    ) -> None:
        self.config = config or StitchingConfig()
        self.arbiter_fn = arbiter_fn

    def stitch(
        self,
        batches: Sequence[BatchRecognitionResult],
        *,
        job_id: str,
        source_video: str,
        detected_mode: MotionMode = MotionMode.AUTO,
        keyframes_by_id: Mapping[str, KeyframeRecord] | None = None,
        assets_dir: Path | None = None,
        diagram_mode: DiagramMode = DiagramMode.HYBRID,
        photo_enhance: str = "auto",
        z1_frame_paths: Mapping[str, Path] | None = None,
        privacy_view: PrivacyViewMetadata | None = None,
        opaque_source_id: str | None = None,
    ) -> tuple[MergedDocument, list[StitchDecision]]:
        """Run Level 1 Healing -> Level 2 Deterministic Suffix-Prefix Dedup ->
        Level 3 Optional Sync Arbiter -> Global Heading Normalization & Always-Crop Figures."""
        _ = diagram_mode  # Always crop when assets_dir is set; export chooses final mode.
        sanitized = privacy_view is not None and privacy_view.view_kind == "sanitized"
        crop_keyframes = keyframes_by_id
        if sanitized:
            z1_paths = z1_frame_paths or {}
            crop_keyframes = {
                frame_id: record.model_copy(
                    update={"image_path": str(z1_paths[frame_id])}
                )
                for frame_id, record in (keyframes_by_id or {}).items()
                if frame_id in z1_paths
            }
        effective_source = source_video
        if sanitized:
            effective_source = opaque_source_id or (
                f"src_{hashlib.sha256(source_video.encode('utf-8')).hexdigest()[:16]}"
            )
        sorted_batches = sorted(batches, key=lambda b: b.batch_index)
        unique_frame_ids = {fid for b in sorted_batches for fid in b.frame_ids}
        warnings: list[str] = []
        for batch in sorted_batches:
            warnings.extend(batch.warnings)

        if not sorted_batches:
            return (
                MergedDocument(
                    job_id=job_id,
                    source_video=effective_source,
                    detected_mode=detected_mode,
                    total_keyframes=0,
                    total_batches=0,
                    warnings=warnings,
                    privacy_view=privacy_view,
                ),
                [],
            )

        if self.config.filter_running_headers:
            batch_blocks, stripped_headers = filter_running_headers(sorted_batches)
        else:
            batch_blocks = [
                [b.model_copy(deep=True) for b in batch.blocks] for batch in sorted_batches
            ]
            stripped_headers = 0

        merged_blocks = list(batch_blocks[0])
        decisions: list[StitchDecision] = []
        deduplicated_blocks = stripped_headers
        healed_boundaries = 0
        llm_arbitrated_boundaries = 0

        for idx in range(1, len(sorted_batches)):
            left_batch_id = sorted_batches[idx - 1].batch_id
            right_batch = sorted_batches[idx]
            right_blocks = list(batch_blocks[idx])

            if not right_blocks:
                decisions.append(
                    StitchDecision(
                        left_batch_id=left_batch_id,
                        right_batch_id=right_batch.batch_id,
                        kind=StitchDecisionKind.NO_OVERLAP,
                        similarity_score=0.0,
                        dropped_right_blocks=0,
                        detail="Empty right batch",
                    )
                )
                continue

            if not merged_blocks:
                merged_blocks.extend(right_blocks)
                decisions.append(
                    StitchDecision(
                        left_batch_id=left_batch_id,
                        right_batch_id=right_batch.batch_id,
                        kind=StitchDecisionKind.NO_OVERLAP,
                        similarity_score=0.0,
                        dropped_right_blocks=0,
                        detail="Empty left context; appended right batch directly",
                    )
                )
                continue

            # Level 1: Truncation healing (and implicit cross-batch continuation tables)
            heal_res = heal_boundary(
                merged_blocks,
                right_blocks,
                allow_implicit_table_merge=self.config.merge_multipage_tables,
            )
            if heal_res.healed and heal_res.healed_block is not None:
                merged_blocks[-1] = heal_res.healed_block
                merged_blocks.extend(heal_res.remaining_right_blocks)
                healed_boundaries += 1
                decisions.append(
                    StitchDecision(
                        left_batch_id=left_batch_id,
                        right_batch_id=right_batch.batch_id,
                        kind=StitchDecisionKind.HEALED_SPLIT,
                        similarity_score=1.0,
                        dropped_right_blocks=1,
                        merged_boundary_block=True,
                        detail=heal_res.detail,
                    )
                )
                continue

            # Level 2: Deterministic suffix-prefix alignment
            remaining_right, decision, in_gray_zone = align_overlap(
                merged_blocks,
                right_blocks,
                left_batch_id=left_batch_id,
                right_batch_id=right_batch.batch_id,
                config=self.config,
            )

            # Level 3: Optional synchronous LLM arbiter for gray-zone boundaries
            if in_gray_zone and self.config.enable_llm_arbiter and self.arbiter_fn is not None:
                left_tail = [b.model_copy(deep=True) for b in merged_blocks[-3:]]
                right_head = [b.model_copy(deep=True) for b in right_blocks[:3]]
                try:
                    stitched_seam, arbiter_detail = self.arbiter_fn(left_tail, right_head)
                except JobCancelledError:
                    raise
                except PrivacyError:
                    raise
                except Exception as exc:
                    warnings.append(
                        f"LLM arbiter failed at {left_batch_id} -> {right_batch.batch_id} "
                        f"({type(exc).__name__}: {exc}); falling back to conservative merge"
                    )
                else:
                    seam_copies = [b.model_copy(deep=True) for b in stitched_seam]
                    del merged_blocks[-len(left_tail) :]
                    merged_blocks.extend(seam_copies)
                    merged_blocks.extend(right_blocks[len(right_head) :])
                    dropped = max(0, (len(left_tail) + len(right_head)) - len(seam_copies))
                    deduplicated_blocks += dropped
                    llm_arbitrated_boundaries += 1
                    decisions.append(
                        StitchDecision(
                            left_batch_id=left_batch_id,
                            right_batch_id=right_batch.batch_id,
                            kind=StitchDecisionKind.LLM_ARBITRATED,
                            similarity_score=decision.similarity_score,
                            dropped_right_blocks=dropped,
                            merged_boundary_block=True,
                            detail=arbiter_detail or "LLM arbiter resolved gray-zone seam",
                        )
                    )
                    continue

            deduplicated_blocks += decision.dropped_right_blocks
            merged_blocks.extend(remaining_right)
            decisions.append(decision)

        if self.config.merge_multipage_tables:
            merged_blocks, table_merges = merge_adjacent_tables(merged_blocks)
            healed_boundaries += table_merges

        normalize_document_blocks(
            merged_blocks,
            normalize_headings=self.config.normalize_headings,
            validate_latex=self.config.validate_latex,
            check_reading_order=self.config.check_reading_order,
            keyframes_by_id=crop_keyframes,
            assets_dir=assets_dir,
            warnings=warnings,
            photo_enhance=photo_enhance,
        )

        title = ""
        for blk in merged_blocks:
            if blk.block_type == BlockType.HEADING and blk.text.strip():
                title = blk.text.strip()
                break

        doc = MergedDocument(
            job_id=job_id,
            title=title,
            source_video=effective_source,
            detected_mode=detected_mode,
            blocks=merged_blocks,
            total_keyframes=len(unique_frame_ids),
            total_batches=len(sorted_batches),
            deduplicated_blocks=deduplicated_blocks,
            healed_boundaries=healed_boundaries,
            llm_arbitrated_boundaries=llm_arbitrated_boundaries,
            warnings=warnings,
            privacy_view=privacy_view,
        )
        return doc, decisions

"""3-stage Document Block IR stitching pipeline (Healer -> Aligner -> Arbiter -> Normalizer)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from video_scribe.cancellation import JobCancelledError
from video_scribe.config import StitchingConfig
from video_scribe.privacy.models import PrivacyError, VisualDetectionConfig
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
)
from video_scribe.schemas.pipeline import StitchDecision, StitchDecisionKind
from video_scribe.schemas.privacy import SourceRef
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.stitching.aligner import align_overlap
from video_scribe.stitching.healer import (
    heal_boundary,
    heal_implicit_paragraph_overlap,
    merge_adjacent_tables,
)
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
        frame_unreadable_regions: Mapping[str, Sequence[NormBBox]] | None = None,
        content_loss_frame_ids: Collection[str] | None = None,
        semantic_policy: Any | None = None,
        visual_config: VisualDetectionConfig | None = None,
        prefer_clean_z1_figures: bool = True,
        watermark_attenuation: str = "off",
    ) -> tuple[MergedDocument, list[StitchDecision]]:
        """Run Level 1 Healing -> Level 2 Deterministic Suffix-Prefix Dedup ->
        Level 3 Optional Sync Arbiter -> Global Heading Normalization & Always-Crop Figures."""
        _ = diagram_mode  # Always crop when assets_dir is set; export chooses final mode.
        sanitized = privacy_view is not None and privacy_view.view_kind == "sanitized"
        crop_keyframes = keyframes_by_id
        z1_used_frame_ids: set[str] = set()
        if sanitized:
            # Hard security invariant: sanitized views strictly use Z1 only, never Z0,
            # regardless of prefer_clean_z1_figures.
            z1_paths = z1_frame_paths or {}
            crop_keyframes = {
                frame_id: record.model_copy(
                    update={"image_path": str(z1_paths[frame_id])}
                )
                for frame_id, record in (keyframes_by_id or {}).items()
                if frame_id in z1_paths
            }
            z1_used_frame_ids = set(crop_keyframes.keys())
        elif prefer_clean_z1_figures and z1_frame_paths:
            merged_kfs: dict[str, KeyframeRecord] = {}
            for frame_id, record in (keyframes_by_id or {}).items():
                z1_candidate = z1_frame_paths.get(frame_id)
                if z1_candidate is not None and Path(z1_candidate).is_file():
                    merged_kfs[frame_id] = record.model_copy(
                        update={"image_path": str(z1_candidate)}
                    )
                    z1_used_frame_ids.add(frame_id)
                else:
                    merged_kfs[frame_id] = record
            crop_keyframes = merged_kfs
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

            if decision.kind == StitchDecisionKind.NO_OVERLAP and remaining_right:
                implicit_heal = heal_implicit_paragraph_overlap(merged_blocks, remaining_right)
                if implicit_heal.healed and (
                    implicit_heal.replacement_left_blocks is not None
                    or implicit_heal.healed_block is not None
                ):
                    if implicit_heal.replacement_left_blocks is not None:
                        del merged_blocks[-implicit_heal.replaced_left_count :]
                        merged_blocks.extend(implicit_heal.replacement_left_blocks)
                    else:
                        assert implicit_heal.healed_block is not None
                        merged_blocks[-1] = implicit_heal.healed_block
                    merged_blocks.extend(implicit_heal.remaining_right_blocks)
                    healed_boundaries += 1
                    decisions.append(
                        StitchDecision(
                            left_batch_id=left_batch_id,
                            right_batch_id=right_batch.batch_id,
                            kind=StitchDecisionKind.HEALED_SPLIT,
                            similarity_score=1.0,
                            dropped_right_blocks=implicit_heal.dropped_right_blocks,
                            merged_boundary_block=True,
                            detail=implicit_heal.detail,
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
            watermark_attenuation=(
                watermark_attenuation
                if (not sanitized and prefer_clean_z1_figures)
                else "off"
            ),
            skip_watermark_frame_ids=z1_used_frame_ids,
        )

        privacy_view = _apply_privacy_postprocessing(
            merged_blocks,
            job_id=job_id,
            effective_source=effective_source,
            assets_dir=assets_dir,
            sanitized=sanitized,
            keyframes_by_id=crop_keyframes,
            frame_unreadable_regions=frame_unreadable_regions,
            content_loss_frame_ids=content_loss_frame_ids,
            semantic_policy=semantic_policy,
            visual_config=visual_config,
            warnings=warnings,
            privacy_view=privacy_view,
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


def _apply_privacy_postprocessing(
    merged_blocks: list[DocumentBlock],
    *,
    job_id: str,
    effective_source: str,
    assets_dir: Path | None,
    sanitized: bool,
    keyframes_by_id: Mapping[str, KeyframeRecord] | None,
    frame_unreadable_regions: Mapping[str, Sequence[NormBBox]] | None,
    content_loss_frame_ids: Collection[str] | None,
    semantic_policy: Any | None,
    visual_config: VisualDetectionConfig | None,
    warnings: list[str],
    privacy_view: PrivacyViewMetadata | None,
) -> PrivacyViewMetadata | None:
    """Quarantine unsafe figure crops and propagate PR-009 uncertainty across all blocks."""
    from video_scribe.privacy.visual_detector import inspect_cropped_figure_z1

    if sanitized and assets_dir is not None:
        assets_root = assets_dir.resolve()
        regions_by_frame = frame_unreadable_regions or {}
        for block in merged_blocks:
            if (
                block.block_type != BlockType.FIGURE
                or not block.figure_asset_path
                or block.figure_bbox is None
            ):
                continue
            crop_path = Path(block.figure_asset_path)
            if not crop_path.is_absolute():
                if crop_path.parts and crop_path.parts[0] == assets_dir.name:
                    crop_path = assets_dir.parent / crop_path
                else:
                    crop_path = assets_dir / crop_path
            try:
                resolved = crop_path.resolve()
                resolved.relative_to(assets_root)
            except (OSError, ValueError):
                continue
            if not resolved.is_file():
                continue
            frame_ids = block.provenance.frame_ids if block.provenance else []
            frame_id = block.figure_frame_id or (frame_ids[-1] if frame_ids else "")
            if not frame_id:
                continue
            record = (keyframes_by_id or {}).get(frame_id)
            frame_size = (
                (record.width, record.height)
                if record is not None
                else (1, 1)
            )
            try:
                crop_bytes = resolved.read_bytes()
                crop_res = inspect_cropped_figure_z1(
                    crop_bytes,
                    frame_source=SourceRef(
                        job_id=job_id,
                        source_id=effective_source,
                        frame_id=frame_id,
                    ),
                    figure_bbox=block.figure_bbox,
                    frame_size=frame_size,
                    frame_unreadable_regions=tuple(regions_by_frame.get(frame_id, ())),
                    visual_config=visual_config,
                    semantic_policy=semantic_policy,
                )
            except Exception as exc:
                block.redaction_uncertain = True
                warnings.append(
                    f"Figure crop inspection failed for frame {frame_id} "
                    f"({type(exc).__name__}); marked redaction_uncertain"
                )
                continue
            if not crop_res.safe_to_emit:
                try:
                    resolved.unlink()
                except OSError as exc:
                    warnings.append(
                        f"Quarantined figure crop for frame {frame_id} but could not "
                        f"delete it ({type(exc).__name__}); marked redaction_uncertain"
                    )
                else:
                    warnings.append(
                        f"Quarantined figure crop for frame {frame_id}: protected "
                        "content detected inside crop; marked redaction_uncertain"
                    )
                block.figure_asset_path = None
                block.redaction_uncertain = True
            elif crop_res.redaction_uncertain:
                block.redaction_uncertain = True

    loss_ids = set(content_loss_frame_ids or ())
    for block in merged_blocks:
        text_hit = "[REDACTED" in (block.text or "")
        if not text_hit:
            text_hit = any("[REDACTED" in cell for cell in block.table_headers)
        if not text_hit:
            text_hit = any(
                "[REDACTED" in cell
                for row in block.table_rows
                for cell in row
            )
        frame_hit = bool(
            loss_ids
            and block.provenance is not None
            and loss_ids.intersection(block.provenance.frame_ids)
        )
        if text_hit or frame_hit:
            block.redaction_uncertain = True

    if privacy_view is None:
        return None
    existing = list(privacy_view.unverified_block_ids)
    uncertain_ids = [
        block.block_id
        for block in merged_blocks
        if block.redaction_uncertain and block.block_id
    ]
    merged_ids = tuple(dict.fromkeys((*existing, *uncertain_ids)))
    if merged_ids != privacy_view.unverified_block_ids:
        return privacy_view.model_copy(update={"unverified_block_ids": merged_ids})
    return privacy_view

"""Recognizer backend protocol and deterministic offline mock implementation."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.video import KeyframeRecord


@runtime_checkable
class RecognizerBackend(Protocol):
    """Frozen recognition contract (see docs/architecture/02-ir-schema-contract.md §2.4)."""

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult: ...


class MockRecognizer:
    """Deterministic offline backend used by tests and dry-run pipelines."""

    def __init__(
        self,
        *,
        blocks_per_frame: int = 1,
        cost_per_batch: float = 0.0,
        delay_sec: float = 0.0,
    ) -> None:
        if blocks_per_frame < 0:
            raise ValueError("blocks_per_frame must be non-negative")
        self.blocks_per_frame = blocks_per_frame
        self.cost_per_batch = cost_per_batch
        self.delay_sec = delay_sec
        self.calls: list[str] = []
        self.anchors: list[BatchAnchorContext | None] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append(batch_id)
        self.anchors.append(anchor)
        if self.delay_sec > 0.0:
            await asyncio.sleep(self.delay_sec)

        timestamps = [record.timestamp_sec for record in keyframes]
        frame_ids = [record.frame_id for record in keyframes]
        blocks: list[DocumentBlock] = []
        if batch_index == 0:
            blocks.append(
                DocumentBlock(
                    block_type=BlockType.HEADING,
                    text="Mock Document",
                    heading_level=1,
                    provenance=ProvenanceRef(
                        frame_ids=frame_ids[:1],
                        timestamp_start=timestamps[0] if timestamps else 0.0,
                        timestamp_end=timestamps[0] if timestamps else 0.0,
                        batch_id=batch_id,
                    ),
                )
            )
        for record in keyframes:
            for offset in range(self.blocks_per_frame):
                blocks.append(
                    DocumentBlock(
                        block_type=BlockType.PARAGRAPH,
                        text=(
                            f"Mock text for {record.frame_id} "
                            f"({batch_id}, paragraph {offset + 1}) at {record.timestamp_sec:.1f}s."
                        ),
                        provenance=ProvenanceRef(
                            frame_ids=[record.frame_id],
                            timestamp_start=record.timestamp_sec,
                            timestamp_end=record.timestamp_sec,
                            batch_id=batch_id,
                        ),
                    )
                )
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=frame_ids,
            timestamp_start=min(timestamps) if timestamps else 0.0,
            timestamp_end=max(timestamps) if timestamps else 0.0,
            blocks=blocks,
            model_name="mock",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=self.cost_per_batch if keyframes else 0.0,
            raw_response_excerpt="",
            warnings=[],
        )

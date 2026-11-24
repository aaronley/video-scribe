"""Unit tests for M1.0 schemas and configuration invariants."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from video_scribe.config import IngestConfig, StitchingConfig, load_config
from video_scribe.schemas import (
    BatchRecognitionResult,
    BlockType,
    DetectorCheckpoint,
    DocumentBlock,
    ExportFormat,
    NormBBox,
    ROIBox,
)


def test_roi_box_scale_and_guards() -> None:
    roi = ROIBox(
        x=100,
        y=50,
        width=1600,
        height=900,
        sticky_top_px=40,
        sticky_bottom_px=20,
        scrollbar_right_px=16,
    )
    scaled = roi.scale(0.25, 0.25, 480, 270)
    assert scaled.x == 25
    assert scaled.content_height > 0
    assert scaled.content_width > 0

    with pytest.raises(ValueError):
        roi.scale(0.0, 0.25, 480, 270)
    with pytest.raises(ValueError):
        roi.scale(0.25, 0.25, 0, 270)


def test_norm_bbox_from_raw_clamping() -> None:
    box = NormBBox.from_raw(-0.05, 0.1, 1.05, 0.9)
    assert box is not None
    assert box.x1 == 0.0
    assert box.x2 == 1.0
    assert NormBBox.from_raw(0.5, 0.5, 0.5, 0.8) is None
    assert NormBBox.from_raw(0.8, 0.1, 0.2, 0.9) is None


def test_detector_checkpoint_roundtrip() -> None:
    ckpt = DetectorCheckpoint(
        last_emitted_timestamp_sec=120.5,
        virtual_y=1400.0,
        max_covered_y=1400.0,
        acc_dy=45.0,
        anchor_dhash=123456789,
        scroll_events=12,
        segment_index=1,
    )
    restored = DetectorCheckpoint.model_validate_json(ckpt.model_dump_json())
    assert restored == ckpt


def test_batch_result_timestamp_and_cost() -> None:
    res = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        timestamp_start=10.0,
        timestamp_end=5.0,
        cost_usd=0.012,
        blocks=[DocumentBlock(block_type=BlockType.HEADING, text="Intro")],
    )
    assert res.timestamp_end == 10.0
    assert res.blocks[0].heading_level == 2


def test_config_validators_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        IngestConfig(segment_duration_sec=10.0, segment_overlap_sec=10.0)
    with pytest.raises(ValidationError):
        StitchingConfig(dedup_low_threshold=0.85, dedup_high_threshold=0.85)
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "does_not_exist.yaml")

    cfg = load_config()
    assert cfg.export.formats == [ExportFormat.MARKDOWN]

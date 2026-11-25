"""Adversarial regressions for the Phase 2 offline loop and export hardening.

Covers currency amounts that must not swallow footnote superscripts, unclosed
display-math delimiters, multi-paragraph footnotes, and the offline
``scan`` / ``import-batches`` contract (plan integrity, idempotency, and stale
cache rejection/overwrite).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import pytest
from tests.fixtures.synthetic_video import generate_page_flip_video
from typer.testing import CliRunner

from video_scribe.benchmark import (
    BENCHMARK_SCENARIOS,
    measure_peak_rss_mb,
    run_synthetic_benchmarks,
)
from video_scribe.cli import app as cli_app
from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.export.docx import _prepare_pandoc_markdown
from video_scribe.export.markdown import render_markdown
from video_scribe.ingest.motion import StreamKeyframeDetector, _is_cursor_only_change
from video_scribe.pipeline import PipelineError, PipelineResult, VideoScribePipeline
from video_scribe.schemas import (
    BatchRecognitionResult,
    BenchmarkMetrics,
    BlockType,
    DetectorCheckpoint,
    DiagramMode,
    DocumentBlock,
    ExportFormat,
    ExportOptions,
    FrameTriggerKind,
    JobManifest,
    JobStatus,
    KeyframeRecord,
    MergedDocument,
    MotionMode,
    ROIBox,
    StageName,
    VideoMeta,
)
from video_scribe.state.store import JobStore, utc_now_iso

# --------------------------------------------------------------------------- #
# Export hardening: math masking and footnotes
# --------------------------------------------------------------------------- #


def test_currency_amounts_do_not_swallow_superscript_footnotes() -> None:
    text = (
        "Price is $5-$10 for item¹ and bulk $100 to $200 for unit¹⁰.\n\n"
        "Genuine math $x^{2}$ and $a¹ + b²$ stays intact.\n\n"
        "[^1]: item note\n\n"
        "[^10]: unit note\n"
    )

    prepared = _prepare_pandoc_markdown(text)

    assert "item[^1]" in prepared
    assert "unit[^10]" in prepared
    assert "item¹" not in prepared
    assert "unit¹⁰" not in prepared
    assert "$x^{2}$" in prepared
    assert "$a¹ + b²$" in prepared
    assert "[^1]: item note" in prepared
    assert "[^10]: unit note" in prepared


def test_unclosed_display_math_does_not_mask_following_footnote() -> None:
    text = (
        "Broken block starts $$ but never closes here.\n\n"
        "Reference point¹ stays a footnote.\n\n"
        "[^1]: footnote one\n"
    )

    prepared = _prepare_pandoc_markdown(text)

    assert "Reference point[^1] stays a footnote." in prepared
    assert "$$" in prepared
    assert "[^1]: footnote one" in prepared


def test_docx_stray_display_math_does_not_pair_across_blank_line() -> None:
    text = (
        "Broken block starts $$ but never closes here.\n\n"
        "Reference point¹ stays a footnote.\n\n"
        "Genuine math $$a^2 + b^2$$ stays protected.\n\n"
        "[^1]: footnote one\n"
    )

    prepared = _prepare_pandoc_markdown(text)

    # The stray ``$$`` must not pair across the blank line with the real block,
    # so the footnote marker in between still converts.
    assert "Reference point[^1] stays a footnote." in prepared
    assert "$$a^2 + b^2$$" in prepared
    assert "a[^2]" not in prepared
    assert "[^1]: footnote one" in prepared


def test_render_markdown_preserves_multi_paragraph_footnote_layout() -> None:
    document = MergedDocument(
        job_id="job_footnote",
        source_video="demo.mp4",
        blocks=[
            DocumentBlock(
                block_type=BlockType.FOOTNOTE,
                text=(
                    "First paragraph.\n\n"
                    "Second paragraph line one.\n"
                    "Second paragraph line two."
                ),
            )
        ],
    )

    text, _warnings = render_markdown(document, ExportOptions(formats=[ExportFormat.MARKDOWN]))

    assert (
        "[^1]: First paragraph.\n\n"
        "    Second paragraph line one.\n"
        "    Second paragraph line two.\n"
    ) in text
    assert "    \n" not in text


def test_prepare_keeps_blank_line_inside_referenced_multiparagraph_footnote() -> None:
    text = "See note¹.\n\n[^1]: first para\n\n    second para\n"

    prepared = _prepare_pandoc_markdown(text)

    assert "See note[^1]." in prepared
    assert "[^1]: first para\n\n    second para" in prepared


def test_prepare_fallbacks_unreferenced_multiparagraph_footnote() -> None:
    text = "Body text without a marker.\n\n[^1]: first para\n\n    second para\n"

    prepared = _prepare_pandoc_markdown(text)

    assert "[1] first para second para" in prepared
    assert "[^1]:" not in prepared


# --------------------------------------------------------------------------- #
# Offline scan / import-batches contract
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Candidate:
    frame_index: int
    timestamp_sec: float
    trigger_kind: FrameTriggerKind
    sharpness: float = 50.0
    scroll_dy_from_prev: float = 0.0
    virtual_y: float = 0.0
    overlap_ratio_est: float = 0.3
    dhash_hex: str = "0123456789abcdef"


class _StaticDetector:
    """Emit one initial and one final keyframe; always report scroll mode."""

    def __init__(
        self,
        *,
        roi_scan: ROIBox,
        mode: MotionMode,
        config: IngestConfig,
        checkpoint: DetectorCheckpoint | None = None,
        min_emit_timestamp_sec: float = 0.0,
    ) -> None:
        self.roi_scan = roi_scan
        self.mode = mode
        self.detected_mode = MotionMode.SCROLL
        self._initial = False
        self._flushed = False
        self._last_index = 0
        self._last_timestamp = 0.0

    def _candidate(self, kind: FrameTriggerKind) -> _Candidate:
        return _Candidate(
            frame_index=self._last_index,
            timestamp_sec=self._last_timestamp,
            trigger_kind=kind,
        )

    def process_frame(
        self,
        frame_index: int,
        timestamp_sec: float,
        frame_gray: np.ndarray,
    ) -> list[_Candidate]:
        self._last_index = frame_index
        self._last_timestamp = timestamp_sec
        if not self._initial:
            self._initial = True
            return [self._candidate(FrameTriggerKind.INITIAL)]
        return []

    def flush(self) -> list[_Candidate]:
        if self._flushed:
            return []
        self._flushed = True
        return [self._candidate(FrameTriggerKind.FINAL)]

    def export_checkpoint(self, *, segment_index: int = 0) -> DetectorCheckpoint:
        return DetectorCheckpoint(
            last_emitted_timestamp_sec=self._last_timestamp,
            virtual_y=self._last_timestamp * 100.0,
            detected_mode=MotionMode.SCROLL,
            scroll_events=1,
            segment_index=segment_index,
        )


class _CopyStitcher:
    def __init__(self, config: StitchingConfig, *, arbiter_fn=None) -> None:
        self.config = config
        self.arbiter_fn = arbiter_fn

    def stitch(
        self,
        batches: list[BatchRecognitionResult],
        *,
        job_id: str,
        source_video: str,
        detected_mode: MotionMode = MotionMode.AUTO,
        keyframes_by_id=None,
        assets_dir: Path | None = None,
        diagram_mode: DiagramMode = DiagramMode.HYBRID,
    ) -> tuple[MergedDocument, list]:
        blocks: list[DocumentBlock] = []
        for batch in batches:
            for block in batch.blocks:
                blocks.append(
                    block.model_copy(update={"block_id": f"blk_{len(blocks) + 1:05d}"})
                )
        document = MergedDocument(
            job_id=job_id,
            title="Phase 2 Adversarial",
            source_video=source_video,
            detected_mode=detected_mode,
            blocks=blocks,
            total_keyframes=len(keyframes_by_id or {}),
            total_batches=len(batches),
        )
        return document, []


def _offline_config() -> AppConfig:
    return AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=320,
            segment_duration_sec=60.0,
            segment_overlap_sec=1.0,
            roi_sample_frames=5,
        ),
        recognition=RecognitionConfig(batch_size_scroll=1, batch_size_page=1),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(
            formats=[ExportFormat.MARKDOWN],
            prefer_pandoc=False,
            include_provenance_json=False,
        ),
    )


@pytest.fixture(scope="module")
def page_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("phase2_media") / "page_flip.mp4"
    return generate_page_flip_video(target, pages=3, fps=4)


def test_scan_is_idempotent_and_plan_is_integrity_checked(
    page_video: Path,
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    pipeline = VideoScribePipeline(
        _offline_config(),
        work_root=work_root,
        detector_factory=lambda **kwargs: _StaticDetector(**kwargs),
    )
    work_dir = work_root / "job_adv_scan"

    scan = pipeline.scan(page_video, job_id="job_adv_scan", work_dir=work_dir)
    assert scan.manifest.current_stage == StageName.EXTRACT_FRAMES
    assert scan.manifest.status == JobStatus.PAUSED
    assert scan.manifest.detected_mode == MotionMode.SCROLL
    assert len(scan.keyframes) >= 2

    first_payload = scan.plan_path.read_text(encoding="utf-8")
    plan = json.loads(first_payload)
    assert plan["job_id"] == "job_adv_scan"
    assert plan["detected_mode"] == "scroll"
    assert plan["total_keyframes"] == len(scan.keyframes)
    assert [batch["batch_index"] for batch in plan["batches"]] == list(range(len(plan["batches"])))
    assert len({batch["batch_id"] for batch in plan["batches"]}) == len(plan["batches"])
    flattened = [frame_id for batch in plan["batches"] for frame_id in batch["frame_ids"]]
    assert flattened == [record.frame_id for record in scan.keyframes]
    for batch in plan["batches"]:
        assert len(batch["frame_ids"]) == len(batch["image_paths"])
        assert len(batch["frame_ids"]) == len(batch["timestamps_sec"])
        assert all(Path(path).is_file() for path in batch["image_paths"])

    rescan = pipeline.scan(page_video, job_id="job_adv_scan", work_dir=work_dir)
    assert [record.frame_id for record in rescan.keyframes] == [
        record.frame_id for record in scan.keyframes
    ]
    assert rescan.plan_path.read_text(encoding="utf-8") == first_payload


def _seed_job(
    tmp_path: Path, *, keyframe_count: int = 2
) -> tuple[Path, JobStore, list[KeyframeRecord]]:
    work_dir = tmp_path / "job"
    store = JobStore(work_dir)
    now = utc_now_iso()
    meta = VideoMeta(
        path=str(tmp_path / "demo.mp4"),
        duration_sec=4.0,
        width=640,
        height=360,
        fps=30.0,
        avg_fps=30.0,
    )
    store.save_manifest(
        JobManifest(
            job_id="job_adv",
            video_meta=meta,
            current_stage=StageName.EXTRACT_FRAMES,
            status=JobStatus.PAUSED,
            total_keyframes=keyframe_count,
            created_at=now,
            updated_at=now,
        )
    )
    keyframes: list[KeyframeRecord] = []
    for index in range(keyframe_count):
        image = work_dir / "keyframes" / f"kf_{index:05d}.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        keyframes.append(
            KeyframeRecord(
                frame_id=f"kf_{index:05d}",
                seq_index=index,
                timestamp_sec=float(index),
                trigger_kind=FrameTriggerKind.PAGE_FLIP,
                image_path=str(image),
                width=640,
                height=360,
            )
        )
    store.upsert_keyframes(keyframes)
    return work_dir, store, keyframes


def _batch_payload(
    index: int,
    frame_ids: list[str],
    *,
    batch_id: str | None = None,
    text: str | None = None,
) -> dict:
    return {
        "batch_id": batch_id or f"batch_{index:04d}",
        "batch_index": index,
        "frame_ids": frame_ids,
        "timestamp_start": 0.0,
        "timestamp_end": 1.0,
        "blocks": [
            {
                "block_type": "paragraph",
                "text": text or f"imported batch {index}",
            }
        ],
    }


def _write_payload(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_import_batches_rejects_invalid_sources(tmp_path: Path) -> None:
    work_dir, _store, keyframes = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(_offline_config(), work_root=tmp_path / "work")

    with pytest.raises(PipelineError, match="unknown frame_ids"):
        pipeline.import_batches(
            _write_payload(
                tmp_path / "unknown.json",
                [_batch_payload(0, ["kf_99999"])],
            ),
            work_dir=work_dir,
        )

    with pytest.raises(PipelineError, match="contiguous"):
        pipeline.import_batches(
            _write_payload(tmp_path / "gap.json", [_batch_payload(1, [keyframes[0].frame_id])]),
            work_dir=work_dir,
        )

    with pytest.raises(PipelineError, match="Duplicate batch_id"):
        pipeline.import_batches(
            _write_payload(
                tmp_path / "dupe.json",
                [
                    _batch_payload(0, [keyframes[0].frame_id]),
                    _batch_payload(1, [keyframes[1].frame_id], batch_id="batch_0000"),
                ],
            ),
            work_dir=work_dir,
        )

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(PipelineError, match="No batch JSON files"):
        pipeline.import_batches(empty, work_dir=work_dir)

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(PipelineError, match="Malformed JSON"):
        pipeline.import_batches(malformed, work_dir=work_dir)

    with pytest.raises(PipelineError, match="Invalid batch payload"):
        pipeline.import_batches(
            _write_payload(tmp_path / "invalid.json", {"batch_index": 0}),
            work_dir=work_dir,
        )


def test_import_batches_overwrites_stale_merged_document_without_video(
    tmp_path: Path,
) -> None:
    work_dir, store, keyframes = _seed_job(tmp_path)
    store.save_merged_document(
        MergedDocument(
            job_id="job_adv",
            source_video="stale.mp4",
            blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text="stale text")],
        )
    )
    store.save_batch(
        BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text="stale batch")],
        )
    )
    assert (work_dir / "stitch_decisions.json").is_file() is False

    pipeline = VideoScribePipeline(
        _offline_config(),
        work_root=tmp_path / "work",
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: _CopyStitcher(
            stitching_config, arbiter_fn=arbiter_fn
        ),
    )
    source = _write_payload(
        tmp_path / "fresh.json",
        [
            _batch_payload(0, [keyframes[0].frame_id], text="fresh first"),
            _batch_payload(1, [keyframes[1].frame_id], text="fresh second"),
        ],
    )

    output_dir = tmp_path / "out"
    result = pipeline.import_batches(source, work_dir=work_dir, output_dir=output_dir)

    assert isinstance(result, PipelineResult)
    assert result.manifest.current_stage == StageName.DONE
    assert result.manifest.status == JobStatus.COMPLETED
    assert {block.text for block in result.document.blocks} == {"fresh first", "fresh second"}
    stored = store.load_merged_document()
    assert stored is not None
    assert {block.text for block in stored.blocks} == {"fresh first", "fresh second"}
    assert [batch.batch_id for batch in store.load_batches()] == ["batch_0000", "batch_0001"]
    decisions = json.loads((work_dir / "stitch_decisions.json").read_text(encoding="utf-8"))
    assert decisions == []
    assert (output_dir / "phase-2-adversarial.md").is_file()


def test_import_batches_sorts_lexically_unordered_directory_by_batch_index(
    tmp_path: Path,
) -> None:
    work_dir, store, keyframes = _seed_job(tmp_path, keyframe_count=12)
    assert len(keyframes) == 12

    source = tmp_path / "batches_lexical"
    source.mkdir()
    for index in range(12):
        _write_payload(
            source / f"batch_{index}.json",
            _batch_payload(
                index,
                [keyframes[index].frame_id],
                text=f"ordered batch {index}",
            ),
        )
    lexical = sorted(path.name for path in source.glob("*.json"))
    assert lexical.index("batch_10.json") < lexical.index("batch_2.json"), (
        f"directory fixture is not lexically adversarial: {lexical}"
    )

    pipeline = VideoScribePipeline(
        _offline_config(),
        work_root=tmp_path / "work",
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: _CopyStitcher(
            stitching_config, arbiter_fn=arbiter_fn
        ),
    )

    output_dir = tmp_path / "out"
    result = pipeline.import_batches(source, work_dir=work_dir, output_dir=output_dir)

    assert isinstance(result, PipelineResult)
    assert [batch.batch_index for batch in result.batches] == list(range(12))
    assert [block.text for block in result.document.blocks] == [
        f"ordered batch {index}" for index in range(12)
    ]
    assert [batch.batch_index for batch in store.load_batches()] == list(range(12))


def test_import_batches_no_export_invalidates_re_export_until_restitched(
    tmp_path: Path,
) -> None:
    work_dir, store, keyframes = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(
        _offline_config(),
        work_root=tmp_path / "work",
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: _CopyStitcher(
            stitching_config, arbiter_fn=arbiter_fn
        ),
    )

    initial_source = _write_payload(
        tmp_path / "initial.json",
        [
            _batch_payload(0, [keyframes[0].frame_id], text="initial first"),
            _batch_payload(1, [keyframes[1].frame_id], text="initial second"),
        ],
    )
    initial = pipeline.import_batches(
        initial_source, work_dir=work_dir, output_dir=tmp_path / "out"
    )
    assert isinstance(initial, PipelineResult)
    assert initial.manifest.current_stage == StageName.DONE
    assert initial.manifest.status == JobStatus.COMPLETED

    replacement = _write_payload(
        tmp_path / "replacement.json",
        [
            _batch_payload(0, [keyframes[0].frame_id], text="paused fresh first"),
            _batch_payload(1, [keyframes[1].frame_id], text="paused fresh second"),
        ],
    )
    paused = pipeline.import_batches(replacement, work_dir=work_dir, run_stitch_export=False)
    assert isinstance(paused, list)
    manifest = store.load_manifest()
    assert manifest is not None
    assert manifest.current_stage == StageName.RECOGNIZE
    assert manifest.status == JobStatus.PAUSED

    # A half-replaced cache must never be exported as if it were the finished job.
    with pytest.raises(PipelineError, match="stale"):
        pipeline.re_export(work_dir=work_dir, output_dir=tmp_path / "stale-out")

    finished = pipeline.import_batches(
        replacement, work_dir=work_dir, output_dir=tmp_path / "out"
    )
    assert isinstance(finished, PipelineResult)
    assert finished.manifest.current_stage == StageName.DONE
    assert {block.text for block in finished.document.blocks} == {
        "paused fresh first",
        "paused fresh second",
    }

    exported = pipeline.re_export(work_dir=work_dir, output_dir=tmp_path / "re-export")
    markdown = Path(exported.artifacts[0].path).read_text(encoding="utf-8")
    assert "paused fresh first" in markdown
    assert "initial first" not in markdown


# --------------------------------------------------------------------------- #
# Phase 2 Track 1 independent adversarial tests (Hydrogen: motion.py / benchmark.py)
# --------------------------------------------------------------------------- #

_SLIDE_W, _SLIDE_H = 480, 300
_SLIDE_BG = 245
_SLIDE_INK = 18
_SLIDE_LINES = [
    "Streaming ingest scans decoded grayscale frames",
    "in constant memory without buffering entire",
    "video streams. Phase correlation tracks the",
    "vertical scroll displacement while sticky",
    "headers and clock digits are suppressed.",
    "Deterministic overlap alignment heals any",
    "boundary split and removes duplicate text.",
    "Cursor noise must never create keyframes.",
]


def _phase2_text_slide() -> np.ndarray:
    """Static, text-heavy grayscale slide used as the immutable page background."""
    img = np.full((_SLIDE_H, _SLIDE_W), _SLIDE_BG, dtype=np.uint8)
    for row, line in enumerate(_SLIDE_LINES):
        cv2.putText(
            img,
            line,
            (24, 34 + row * 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            _SLIDE_INK,
            1,
            cv2.LINE_AA,
        )
    return img


def _solid_cursor(img: np.ndarray, x: int, y: int) -> np.ndarray:
    """20x20 solid pointer (worst case: fully opaque block over text)."""
    out = img.copy()
    cv2.rectangle(out, (x, y), (x + 19, y + 19), 40, -1)
    cv2.rectangle(out, (x, y), (x + 19, y + 19), 0, 1)
    return out


def _arrow_cursor(img: np.ndarray, x: int, y: int) -> np.ndarray:
    """24x24 arrow pointer silhouette."""
    out = img.copy()
    points = np.array(
        [
            [x, y],
            [x + 2, y + 23],
            [x + 7, y + 17],
            [x + 11, y + 25],
            [x + 15, y + 23],
            [x + 11, y + 15],
            [x + 20, y + 15],
        ],
        dtype=np.int32,
    )
    cv2.fillPoly(out, [points], 30)
    cv2.polylines(out, [points], True, 255, 1)
    return out


def _shake(img: np.ndarray, dx: int, dy: int) -> np.ndarray:
    """Integer sub-pixel-free translation simulating handheld capture jitter."""
    matrix = np.float32([[1, 0, dx], [0, 1, dy]])
    return cv2.warpAffine(img, matrix, (img.shape[1], img.shape[0]), borderValue=_SLIDE_BG)


def _cursor_only(a: np.ndarray, b: np.ndarray, threshold: int = 18) -> bool:
    diff = np.abs(a.astype(np.int16) - b.astype(np.int16))
    return _is_cursor_only_change(diff, threshold)


def _run_phase2_detector(
    frames: list[np.ndarray],
    *,
    mode: MotionMode = MotionMode.PAGE_FLIP,
    settle_sec: float = 0.0,
) -> list:
    detector = StreamKeyframeDetector(
        roi_scan=ROIBox(x=0, y=0, width=_SLIDE_W, height=_SLIDE_H),
        mode=mode,
        config=IngestConfig(
            scan_fps=2.0,
            page_flip_settle_sec=settle_sec,
            segment_duration_sec=60.0,
            segment_overlap_sec=1.0,
        ),
    )
    emitted: list = []
    for index, frame in enumerate(frames):
        emitted.extend(detector.process_frame(index, index * 0.5, frame))
    emitted.extend(detector.flush())
    return emitted


def test_cursor_only_change_recognizes_solid_and_arrow_pointer_blobs() -> None:
    slide = _phase2_text_slide()
    for draw in (_solid_cursor, _arrow_cursor):
        origin = draw(slide, 100, 120)
        assert _cursor_only(origin, draw(slide, 100, 120)) is True
        assert _cursor_only(origin, draw(slide, 101, 120)) is True
        assert _cursor_only(origin, draw(slide, 110, 120)) is True
        assert _cursor_only(origin, draw(slide, 160, 190)) is True

        # A 2px diagonal overlap of the arrow silhouette can merge into a
        # three-sub-component shape that the blob classifier no longer labels
        # cursor-only; the detector's aligned phase-correlation guard must still
        # suppress it end-to-end (no spurious keyframe).
        diagonal = draw(slide, 102, 122)
        emitted = _run_phase2_detector([origin, diagonal, diagonal])
        assert [c.trigger_kind for c in emitted] == [FrameTriggerKind.INITIAL], (
            f"{draw.__name__} diagonal overlap produced spurious keyframes: "
            f"{[(c.timestamp_sec, c.trigger_kind) for c in emitted]}"
        )


def test_static_slide_cursor_sweep_0px_shift_emits_no_extra_keyframe() -> None:
    slide = _phase2_text_slide()
    for draw in (_solid_cursor, _arrow_cursor):
        frames = [draw(slide, 40 + 40 * step, 80 + 26 * step) for step in range(6)]
        emitted = _run_phase2_detector(frames)
        assert [c.trigger_kind for c in emitted] == [FrameTriggerKind.INITIAL], (
            f"{draw.__name__} sweep produced spurious keyframes: "
            f"{[(c.timestamp_sec, c.trigger_kind) for c in emitted]}"
        )


def test_static_slide_cursor_with_micro_jitter_emits_no_extra_keyframe() -> None:
    slide = _phase2_text_slide()
    jitter = [(0, 0), (1, 0), (2, 1), (1, 2), (0, 1), (2, 0)]
    for draw in (_solid_cursor, _arrow_cursor):
        frames = [
            _shake(draw(slide, 60 + 24 * step, 200), dx, dy)
            for step, (dx, dy) in enumerate(jitter)
        ]
        emitted = _run_phase2_detector(frames)
        assert [c.trigger_kind for c in emitted] == [FrameTriggerKind.INITIAL], (
            f"{draw.__name__} micro-jitter produced spurious keyframes: "
            f"{[(c.timestamp_sec, c.trigger_kind) for c in emitted]}"
        )


def test_cursor_twitch_bridging_old_and_new_blobs_emits_no_extra_keyframe() -> None:
    slide = _phase2_text_slide()
    for draw in (_solid_cursor, _arrow_cursor):
        frames = [draw(slide, 100 + offset, 210) for offset in (0, 10, 0, 10, 0)]
        emitted = _run_phase2_detector(frames)
        assert [c.trigger_kind for c in emitted] == [FrameTriggerKind.INITIAL], (
            f"{draw.__name__} horizontal twitch produced spurious keyframes: "
            f"{[(c.timestamp_sec, c.trigger_kind) for c in emitted]}"
        )


def test_cursor_jump_between_scan_frames_emits_no_extra_keyframe() -> None:
    slide = _phase2_text_slide()
    sweeps = (
        [_solid_cursor(slide, 100 + 30 * step, 210) for step in range(4)],
        [_solid_cursor(slide, 100, 100 + 18 * step) for step in range(4)],
        [_arrow_cursor(slide, 100, 100 + 10 * step) for step in range(4)],
    )
    for frames in sweeps:
        emitted = _run_phase2_detector(frames)
        assert [c.trigger_kind for c in emitted] == [FrameTriggerKind.INITIAL], (
            "solid cursor jump produced spurious keyframes: "
            f"{[(c.timestamp_sec, c.trigger_kind) for c in emitted]}"
        )


def test_thin_one_pixel_text_edit_is_not_suppressed_as_cursor() -> None:
    slide = _phase2_text_slide()
    edited = slide.copy()
    cv2.putText(
        edited,
        "Updated: 42",
        (250, 274),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.45,
        _SLIDE_INK,
        1,
        cv2.LINE_AA,
    )
    assert _cursor_only(slide, edited) is False

    for dx, dy in ((0, 0), (1, 0)):
        base = _shake(slide, dx, dy)
        frames = [base, _shake(edited, dx, dy), _shake(edited, dx, dy)]
        emitted = _run_phase2_detector(frames)
        captured = [c for c in emitted if c.frame_index == 1]
        assert captured, (
            f"thin 1px text edit (shake {dx},{dy}) was suppressed as cursor noise: "
            f"{[(c.frame_index, c.trigger_kind) for c in emitted]}"
        )
        assert captured[0].trigger_kind in {
            FrameTriggerKind.PAGE_FLIP,
            FrameTriggerKind.SCENE_JUMP,
        }


def test_small_inserted_box_is_not_suppressed_as_cursor() -> None:
    slide = _phase2_text_slide()
    boxed = slide.copy()
    cv2.rectangle(boxed, (200, 246), (330, 292), 20, 2)
    cv2.putText(
        boxed,
        "Note",
        (214, 276),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.5,
        _SLIDE_INK,
        1,
        cv2.LINE_AA,
    )
    assert _cursor_only(slide, boxed) is False

    for dx, dy in ((0, 0), (1, 1)):
        frames = [_shake(slide, dx, dy), _shake(boxed, dx, dy), _shake(boxed, dx, dy)]
        emitted = _run_phase2_detector(frames)
        captured = [c for c in emitted if c.frame_index == 1]
        assert captured, (
            f"inserted box (shake {dx},{dy}) was suppressed as cursor noise: "
            f"{[(c.frame_index, c.trigger_kind) for c in emitted]}"
        )


def test_benchmark_scenarios_contract_lists_all_four() -> None:
    assert set(BENCHMARK_SCENARIOS) >= {
        "page_flip_cursor",
        "scroll_sticky_chrome",
        "scroll_backtrack",
        "segmented_resume_long",
    }


def test_measure_peak_rss_mb_returns_finite_positive_float() -> None:
    rss = measure_peak_rss_mb()
    assert isinstance(rss, float)
    assert math.isfinite(rss)
    assert rss > 0.0


def test_run_synthetic_benchmarks_rejects_unknown_scenario(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as error:
        run_synthetic_benchmarks(tmp_path / "benchmarks", scenarios=["nonexistent"])
    message = str(error.value)
    assert "nonexistent" in message
    for name in BENCHMARK_SCENARIOS:
        assert name in message


def test_run_page_flip_cursor_benchmark_meets_quality_gates(tmp_path: Path) -> None:
    metrics = run_synthetic_benchmarks(tmp_path / "benchmarks", scenarios=["page_flip_cursor"])
    assert len(metrics) == 1
    metric = metrics[0]
    assert isinstance(metric, BenchmarkMetrics)
    assert metric.scenario_name == "page_flip_cursor"
    assert metric.passed is True
    assert metric.expected_section_coverage >= 0.95
    assert metric.duplication_rate <= 0.05
    assert metric.peak_rss_mb > 0.0
    assert metric.keyframe_count > 0


def test_small_incremental_edit_and_checkboxes_are_not_suppressed() -> None:
    slide = _phase2_text_slide()

    def _token_frame(token: str) -> np.ndarray:
        edited = slide.copy()
        cv2.putText(
            edited,
            token,
            (250, 274),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            _SLIDE_INK,
            1,
            cv2.LINE_AA,
        )
        return edited

    for token in ("99%", "New", "[x]"):
        edited = _token_frame(token)
        assert _cursor_only(slide, edited) is False, (
            f"short 3-char token {token!r} was misclassified as cursor-only"
        )
        for dx, dy in ((0, 0), (1, 0)):
            frames = [_shake(slide, dx, dy), _shake(edited, dx, dy), _shake(edited, dx, dy)]
            emitted = _run_phase2_detector(frames)
            captured = [c for c in emitted if c.frame_index == 1]
            assert captured, (
                f"short 3-char token edit {token!r} (shake {dx},{dy}) was suppressed "
                f"as cursor noise: {[(c.frame_index, c.trigger_kind) for c in emitted]}"
            )
            assert captured[0].trigger_kind in {
                FrameTriggerKind.PAGE_FLIP,
                FrameTriggerKind.SCENE_JUMP,
            }

    checkbox_positions = ((60, 250), (200, 250), (340, 250))
    unchecked = slide.copy()
    checked = slide.copy()
    for x, y in checkbox_positions:
        # Empty box -> filled toggle, the densest possible "checked" state.
        cv2.rectangle(unchecked, (x, y), (x + 19, y + 19), _SLIDE_INK, 1)
        cv2.rectangle(checked, (x, y), (x + 19, y + 19), _SLIDE_INK, -1)

    assert _cursor_only(unchecked, checked) is False, (
        "three simultaneous checkbox toggles were misclassified as cursor-only"
    )
    for dx, dy in ((0, 0), (1, 1)):
        frames = [
            _shake(unchecked, dx, dy),
            _shake(checked, dx, dy),
            _shake(checked, dx, dy),
        ]
        emitted = _run_phase2_detector(frames)
        captured = [c for c in emitted if c.frame_index == 1]
        assert captured, (
            f"three simultaneous checkbox toggles (shake {dx},{dy}) were suppressed "
            f"as cursor noise: {[(c.frame_index, c.trigger_kind) for c in emitted]}"
        )


# --------------------------------------------------------------------------- #
# CLI: error text must never pollute JSON stdout
# --------------------------------------------------------------------------- #


def test_cli_json_errors_go_to_stderr_only(tmp_path: Path) -> None:
    video = tmp_path / "stub.mp4"
    video.write_bytes(b"stub")
    runner = CliRunner()

    invalid_mode = runner.invoke(
        cli_app, ["scan", str(video), "--mode", "bogus", "--json"]
    )
    assert invalid_mode.exit_code == 2
    assert "invalid mode" in invalid_mode.stderr
    assert "invalid mode" not in invalid_mode.stdout

    unknown_scenario = runner.invoke(
        cli_app, ["benchmark", "--scenario", "does_not_exist", "--json"]
    )
    assert unknown_scenario.exit_code == 2
    assert "unknown scenario" in unknown_scenario.stderr
    assert "unknown scenario" not in unknown_scenario.stdout

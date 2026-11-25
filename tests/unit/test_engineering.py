"""Unit tests for the Track B engineering backbone."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import types
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np
import pytest
from docx import Document as DocxDocument
from PIL import Image
from tests.fixtures.synthetic_video import (
    generate_hybrid_video,
    generate_page_flip_video,
    generate_scroll_video,
)
from typer.testing import CliRunner

from video_scribe.cli import app as cli_app
from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.export import export_document
from video_scribe.export.docx import _write_pandoc_input
from video_scribe.export.markdown import export_json_ir, export_markdown, render_markdown
from video_scribe.ingest.extractor import extract_keyframes, inspect_video, plan_segments
from video_scribe.ingest.probe import compute_partial_sha256, probe_video
from video_scribe.ingest.stream import (
    FFmpegStreamError,
    capture_full_res_frame,
    sample_gray_frames,
    stream_gray_frames,
)
from video_scribe.pipeline import PipelineError, PipelineResult, ScanResult, VideoScribePipeline
from video_scribe.recognition.base import MockRecognizer
from video_scribe.recognition.batcher import BatchRecognizer, BudgetExceededError
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    SyncOpenAIBoundaryArbiter,
    VLMResponseError,
    _decode_json_object,
    parse_blocks_payload,
)
from video_scribe.recognition.prompts import build_anchor_context, build_user_prompt
from video_scribe.schemas import (
    BatchRecognitionResult,
    BenchmarkMetrics,
    BlockType,
    DetectorCheckpoint,
    DiagramMode,
    DocumentBlock,
    ExportFormat,
    ExportOptions,
    FigureType,
    FrameTriggerKind,
    InspectReport,
    JobManifest,
    JobStatus,
    KeyframeRecord,
    MergedDocument,
    MotionMode,
    NormBBox,
    ProvenanceRef,
    ROIBox,
    StageName,
    VideoMeta,
)
from video_scribe.state.store import JobStore


@pytest.fixture(scope="module")
def page_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("media") / "page_flip.mp4"
    return generate_page_flip_video(target, pages=4, fps=6)


@pytest.fixture(scope="module")
def scroll_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("media") / "scroll.mp4"
    return generate_scroll_video(target, total_height=1800, fps=6, include_backtrack=True)


@pytest.fixture(scope="module")
def hybrid_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("media") / "hybrid.mp4"
    return generate_hybrid_video(target, pages=2, fps=6, scroll_total_height=1200)


def _sample_video_meta(path: Path) -> VideoMeta:
    return VideoMeta(
        path=str(path),
        duration_sec=5.0,
        width=960,
        height=540,
        fps=30.0,
        avg_fps=30.0,
    )


def _keyframes(count: int, folder: Path) -> list[KeyframeRecord]:
    folder.mkdir(parents=True, exist_ok=True)
    records: list[KeyframeRecord] = []
    for index in range(count):
        records.append(
            KeyframeRecord(
                frame_id=f"kf_{index:05d}",
                seq_index=index,
                timestamp_sec=index * 1.0,
                trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
                image_path=str(folder / f"kf_{index:05d}.png"),
                width=320,
                height=180,
            )
        )
    return records


def _batch_result(batch_id: str, index: int) -> BatchRecognitionResult:
    return BatchRecognitionResult(
        batch_id=batch_id,
        batch_index=index,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"text {batch_id}")],
        cost_usd=0.01,
    )


# --------------------------------------------------------------------- fixtures


def test_synthetic_fixtures_are_probeable(
    page_video: Path,
    scroll_video: Path,
    hybrid_video: Path,
) -> None:
    for path in (page_video, scroll_video, hybrid_video):
        assert path.is_file() and path.stat().st_size > 1000
        meta = probe_video(path)
        assert meta.width == 960
        assert meta.height == 540
        assert meta.duration_sec > 1.0


# --------------------------------------------------------------------- probe


def test_probe_video_metadata(page_video: Path) -> None:
    meta = probe_video(page_video)
    assert meta.width == 960 and meta.height == 540
    assert 3.0 <= meta.duration_sec <= 5.0
    assert 5.5 <= meta.fps <= 6.5
    assert meta.is_vfr is False
    assert meta.codec in {"h264", "mpeg4"}
    assert meta.file_size_bytes > 0
    assert len(meta.sha256_head) == 64
    assert meta.sha256_head == compute_partial_sha256(page_video)


def test_probe_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        probe_video(tmp_path / "missing.mp4")


# --------------------------------------------------------------------- streaming


def test_stream_gray_frames(page_video: Path) -> None:
    frames = list(stream_gray_frames(page_video, fps=2.0, width=480))
    assert 6 <= len(frames) <= 10
    assert frames[0][0] == 0
    assert frames[0][1] == pytest.approx(0.0)
    for _index, _timestamp, frame in frames:
        assert frame.shape == (270, 480)
        assert frame.dtype == np.uint8
    timestamps = [timestamp for _index, timestamp, _frame in frames]
    assert timestamps == sorted(timestamps)
    assert frames[1][1] - frames[0][1] == pytest.approx(0.5, abs=1e-6)


def test_stream_start_offset_and_duration(page_video: Path) -> None:
    frames = list(
        stream_gray_frames(page_video, start_sec=1.0, duration_sec=1.0, fps=2.0, width=320)
    )
    assert 1 <= len(frames) <= 3
    assert frames[0][1] >= 0.95
    assert frames[0][2].shape == (180, 320)


def test_sample_gray_frames(page_video: Path) -> None:
    meta = probe_video(page_video)
    frames = sample_gray_frames(page_video, meta, num_samples=5, width=320)
    assert len(frames) == 5
    assert all(frame.shape == (180, 320) for frame in frames)


def test_capture_full_res_frame(page_video: Path, tmp_path: Path) -> None:
    full = tmp_path / "full.png"
    width, height = capture_full_res_frame(page_video, 0.5, full)
    assert (width, height) == (960, 540)
    assert full.is_file()

    crop = tmp_path / "crop.png"
    roi = ROIBox(x=100, y=50, width=400, height=300)
    width, height = capture_full_res_frame(page_video, 0.5, crop, roi_crop=roi)
    assert (width, height) == (400, 300)
    with Image.open(crop) as image:
        assert image.size == (400, 300)


def test_plan_segments() -> None:
    plans = plan_segments(25.0, segment_duration_sec=10.0, segment_overlap_sec=2.0)
    assert [plan.emit_from_sec for plan in plans] == [0.0, 8.0, 16.0, 24.0]
    assert plans[0].start_sec == 0.0
    assert plans[1].start_sec == 6.0
    assert plans[1].end_sec == 16.0
    assert all(plan.emit_from_sec < plan.end_sec for plan in plans)
    assert plan_segments(0.0, segment_duration_sec=10.0, segment_overlap_sec=2.0) == []
    with pytest.raises(ValueError):
        plan_segments(10.0, segment_duration_sec=10.0, segment_overlap_sec=10.0)


def test_inspect_video_with_injected_roi(page_video: Path, tmp_path: Path) -> None:
    def fake_roi(
        frames: list[np.ndarray],
        frame_width: int,
        frame_height: int,
        *,
        auto_roi: bool = True,
    ) -> ROIBox:
        assert frames and frame_width == 960 and frame_height == 540
        return ROIBox(
            x=0,
            y=0,
            width=frame_width,
            height=frame_height,
            sticky_top_px=40,
            sticky_bottom_px=20,
            scrollbar_right_px=10,
            confidence=0.9,
        )

    preview = tmp_path / "roi.png"
    report = inspect_video(
        page_video,
        IngestConfig(roi_sample_frames=5, scan_width=320),
        save_roi_preview_path=preview,
        roi_detector=fake_roi,
    )
    assert report.video_meta.width == 960
    assert report.roi.sticky_top_px == 40
    assert report.estimated_keyframes >= 1
    assert report.estimated_batches >= 1
    assert report.estimated_prompt_tokens > 0
    assert report.sample_frame_stats["num_samples"] == 5
    assert report.roi_preview_path == str(preview)
    with Image.open(preview) as image:
        assert image.size == (320, 180)


# --------------------------------------------------------------------- store


def test_job_store_roundtrip(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    meta = _sample_video_meta(tmp_path / "video.mp4")
    manifest = JobManifest(
        job_id="job_1",
        video_meta=meta,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    store.save_manifest(manifest)
    assert store.load_manifest() == manifest

    checkpoint = DetectorCheckpoint(
        last_emitted_timestamp_sec=12.5,
        virtual_y=800.0,
        detected_mode=MotionMode.SCROLL,
        segment_index=1,
    )
    first_checkpoint = checkpoint.model_copy(
        update={"segment_index": 0, "last_emitted_timestamp_sec": 5.0}
    )
    store.save_detector_checkpoint(first_checkpoint, segment_index=0)
    store.save_detector_checkpoint(checkpoint, segment_index=1)
    assert store.load_detector_checkpoint() == checkpoint
    assert store.load_detector_checkpoint(segment_index=1) == checkpoint
    assert store.load_detector_checkpoint_at_or_before(0) == first_checkpoint
    assert store.load_detector_checkpoint_at_or_before(-1) is None

    records = _keyframes(2, tmp_path / "kf")
    store.upsert_keyframes(records)
    store.upsert_keyframes(records)
    assert [record.frame_id for record in store.load_keyframes()] == ["kf_00000", "kf_00001"]
    assert store.next_keyframe_seq() == 2
    assert store.delete_keyframes_for_segment(0) == 2
    assert store.load_keyframes() == []

    batch = _batch_result("batch_0000", 0)
    store.save_batch(batch)
    assert store.load_batch("batch_0000") == batch
    mirror = tmp_path / "job" / "batches" / "batch_0000.json"
    assert mirror.is_file()
    assert json.loads(mirror.read_text(encoding="utf-8"))["batch_id"] == "batch_0000"

    merged = MergedDocument(job_id="job_1", source_video=str(tmp_path / "video.mp4"))
    store.save_merged_document(merged)
    assert store.load_merged_document() == merged
    assert store.summary()["batches"] == 1

    reopened = JobStore(tmp_path / "job")
    assert reopened.load_manifest() is not None
    assert reopened.load_batches()[0].batch_id == "batch_0000"


# --------------------------------------------------------------------- prompts


def test_anchor_context_and_prompt() -> None:
    records = _keyframes(2, Path("unused"))
    previous = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.HEADING, text="Guide", heading_level=1),
            DocumentBlock(block_type=BlockType.HEADING, text="Install", heading_level=2),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="tail paragraph"),
            DocumentBlock(
                block_type=BlockType.CODE,
                text="print(1)",
                code_language="python",
                truncated_bottom=True,
            ),
        ],
    )
    anchor = build_anchor_context(previous)
    assert anchor.prev_batch_id == "batch_0000"
    assert anchor.active_heading_path == ["Guide", "Install"]
    assert anchor.open_code_language == "python"
    assert any("tail paragraph" in preview for preview in anchor.tail_blocks_preview)

    prompt = build_user_prompt(1, records, anchor)
    assert "BATCH 1" in prompt
    assert "kf_00001" in prompt
    assert "Guide > Install" in prompt

    table_previous = BatchRecognitionResult(
        batch_id="batch_0001",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.TABLE,
                table_headers=["A", "B"],
                table_rows=[["1", "2"]],
                truncated_bottom=True,
            )
        ],
    )
    table_anchor = build_anchor_context(table_previous)
    assert table_anchor.open_table_headers == ["A", "B"]


def test_parse_blocks_payload_clamps_and_normalizes() -> None:
    records = _keyframes(2, Path("unused"))
    warnings: list[str] = []
    payload = {
        "blocks": [
            {"type": "heading", "text": "Intro", "level": 7, "numbering": "1.2"},
            {"type": "code", "text": "```python\nprint(1)\n```", "language": "Python"},
            {"type": "equation", "latex": "$$x^2$$"},
            {"type": "table", "headers": ["A", "B"], "rows": [["1", "2"], ["3"]]},
            {
                "type": "figure",
                "figure_type": "flowchart",
                "description": "Flow",
                "bbox": [-0.2, 0.1, 1.4, 0.9],
                "frame_index": 1,
                "mermaid_code": "flowchart TD\n  A --> B",
            },
            {"type": "figure", "description": "bad", "bbox": [0.5, 0.5, 0.5, 0.6]},
            {"type": "paragraph", "text": "   "},
        ]
    }
    blocks = parse_blocks_payload(
        payload,
        keyframes=records,
        batch_id="batch_0000",
        warnings=warnings,
    )
    assert len(blocks) == 6
    assert blocks[0].heading_level == 6
    assert blocks[0].heading_numbering == "1.2"
    assert blocks[1].text == "print(1)"
    assert blocks[1].code_language == "python"
    assert blocks[2].text == "x^2"
    assert blocks[3].table_rows == [["1", "2"], ["3"]]
    assert blocks[4].figure_bbox == NormBBox(x1=0.0, y1=0.1, x2=1.0, y2=0.9)
    assert blocks[4].figure_frame_id == "kf_00001"
    assert blocks[4].figure_type == FigureType.FLOWCHART
    assert blocks[5].text == "bad"
    assert blocks[5].figure_bbox is None
    assert warnings


def test_decode_json_object_with_fences_and_prose() -> None:
    assert _decode_json_object('```json\n{"blocks": []}\n```') == {"blocks": []}
    assert _decode_json_object('Here you go:\n{"blocks": [1]}\nDone.') == {"blocks": [1]}
    with pytest.raises(VLMResponseError):
        _decode_json_object("no json here")


# --------------------------------------------------------------------- batcher


def test_batcher_sequential_anchor_and_cache(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    config = RecognitionConfig(
        batch_size_scroll=2,
        batch_size_page=2,
        concurrency=1,
        use_sequential_anchor=True,
    )
    records = _keyframes(5, tmp_path / "kf")
    backend = MockRecognizer(blocks_per_frame=1)
    batcher = BatchRecognizer(backend, store, config, detected_mode=MotionMode.SCROLL)
    results = batcher.run(records)
    assert len(results) == 3
    assert backend.calls == ["batch_0000", "batch_0001", "batch_0002"]
    assert backend.anchors[0] is None
    assert backend.anchors[1] is not None
    assert backend.anchors[1].prev_batch_id == "batch_0000"
    assert len(store.load_batches()) == 3

    cached_backend = MockRecognizer(blocks_per_frame=1)
    cached_results = BatchRecognizer(
        cached_backend, store, config, detected_mode=MotionMode.SCROLL
    ).run(records)
    assert cached_backend.calls == []
    assert [result.blocks for result in cached_results] == [result.blocks for result in results]


def test_batcher_concurrency_and_budget(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    records = _keyframes(4, tmp_path / "kf")
    concurrent = RecognitionConfig(
        batch_size_scroll=1,
        batch_size_page=1,
        concurrency=4,
        use_sequential_anchor=False,
    )
    backend = MockRecognizer(blocks_per_frame=1, delay_sec=0.01)
    results = BatchRecognizer(
        backend, store, concurrent, detected_mode=MotionMode.SCROLL
    ).run(records)
    assert len(results) == 4
    assert backend.anchors == [None, None, None, None]

    budget_store = JobStore(tmp_path / "budget_job")
    budget_config = RecognitionConfig(
        batch_size_scroll=1,
        batch_size_page=1,
        concurrency=1,
        use_sequential_anchor=True,
        max_cost_usd=0.03,
    )
    budget_backend = MockRecognizer(blocks_per_frame=0, cost_per_batch=0.02)
    with pytest.raises(BudgetExceededError):
        BatchRecognizer(
            budget_backend, budget_store, budget_config, detected_mode=MotionMode.SCROLL
        ).run(records[:3])
    assert len(budget_store.load_batches()) == 2


async def test_openai_recognizer_mock_transport(tmp_path: Path) -> None:
    image_path = tmp_path / "kf.png"
    Image.new("RGB", (64, 48), (240, 240, 240)).save(image_path)
    record = KeyframeRecord(
        frame_id="kf_00000",
        seq_index=0,
        timestamp_sec=2.0,
        trigger_kind=FrameTriggerKind.PAGE_FLIP,
        image_path=str(image_path),
        width=64,
        height=48,
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == "Bearer sk-test-secret"
        body = json.loads(request.content)
        assert body["model"] == "vision-test"
        assert body["messages"][0]["role"] == "system"
        content = body["messages"][1]["content"]
        assert content[0]["type"] == "text"
        assert sum(1 for part in content if part["type"] == "image_url") == 1
        reply = {
            "blocks": [
                {"type": "heading", "text": "Intro", "level": 2},
                {"type": "table", "headers": ["A"], "rows": [["1"]]},
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": f"```json\n{json.dumps(reply)}\n```"}}
                ],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
            },
        )

    config = RecognitionConfig(
        base_url="https://mock.example/v1",
        api_key="sk-test-secret",
        model="vision-test",
        max_retries=0,
    )
    recognizer = OpenAIVLMRecognizer(
        config,
        transport=httpx.MockTransport(handler),
        price_input_per_mtok=1.0,
        price_output_per_mtok=2.0,
    )
    try:
        result = await recognizer.recognize_batch("batch_0000", 0, [record], None)
    finally:
        await recognizer.aclose()
    assert len(requests) == 1
    assert result.model_name == "vision-test"
    assert result.frame_ids == ["kf_00000"]
    assert result.timestamp_start == 2.0
    assert result.prompt_tokens == 1000
    assert result.completion_tokens == 200
    assert result.cost_usd == pytest.approx(0.0014)
    assert [block.block_type for block in result.blocks] == [
        BlockType.HEADING,
        BlockType.TABLE,
    ]
    assert result.blocks[0].heading_level == 2
    assert result.blocks[1].table_rows == [["1"]]


async def test_openai_recognizer_retries_and_redacts_key(tmp_path: Path) -> None:
    image_path = tmp_path / "kf.png"
    Image.new("RGB", (32, 32), (255, 255, 255)).save(image_path)
    record = KeyframeRecord(
        frame_id="kf_00000",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(image_path),
        width=32,
        height=32,
    )
    attempts = {"count": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(500, text="temporary outage")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"blocks": []}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    config = RecognitionConfig(
        base_url="https://mock.example/v1",
        api_key="sk-retry-secret",
        max_retries=1,
    )
    recognizer = OpenAIVLMRecognizer(config, transport=httpx.MockTransport(flaky))
    try:
        result = await recognizer.recognize_batch("batch_0000", 0, [record], None)
    finally:
        await recognizer.aclose()
    assert attempts["count"] == 2
    assert result.blocks == []

    always_fail = RecognitionConfig(
        base_url="https://mock.example/v1",
        api_key="sk-retry-secret",
        max_retries=0,
    )
    failing = OpenAIVLMRecognizer(
        always_fail,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(500, text="down for good")
        ),
    )
    try:
        with pytest.raises(VLMResponseError) as error:
            await failing.recognize_batch("batch_0000", 0, [record], None)
    finally:
        await failing.aclose()
    assert "sk-retry-secret" not in str(error.value)


def test_sync_boundary_arbiter_mock_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "stitch-test"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "blocks": [
                                        {"type": "paragraph", "text": "merged boundary"}
                                    ],
                                    "detail": "ok",
                                }
                            )
                        }
                    }
                ]
            },
        )

    provenance_left = ProvenanceRef(
        frame_ids=["kf_00000"], timestamp_start=1.0, timestamp_end=1.0
    )
    provenance_right = ProvenanceRef(
        frame_ids=["kf_00001"], timestamp_start=2.0, timestamp_end=2.0
    )
    left = [
        DocumentBlock(
            block_type=BlockType.PARAGRAPH, text="left tail", provenance=provenance_left
        )
    ]
    right = [
        DocumentBlock(
            block_type=BlockType.PARAGRAPH, text="right head", provenance=provenance_right
        )
    ]
    config = RecognitionConfig(
        base_url="https://mock.example/v1",
        api_key="sk-arbiter-secret",
        stitch_model="stitch-test",
        max_retries=0,
    )
    arbiter = SyncOpenAIBoundaryArbiter(config, transport=httpx.MockTransport(handler))
    try:
        merged, detail = arbiter(left, right)
    finally:
        arbiter.close()
    assert [block.text for block in merged] == ["merged boundary"]
    assert detail == "ok"
    assert merged[0].provenance is not None
    assert merged[0].provenance.frame_ids == ["kf_00000", "kf_00001"]

    no_key_arbiter = SyncOpenAIBoundaryArbiter(
        RecognitionConfig(base_url="https://mock.example/v1", api_key="")
    )
    combined, reason = no_key_arbiter(left, right)
    assert combined == left + right
    assert "no API key" in reason


# --------------------------------------------------------------------- export


def _sample_document(tmp_path: Path) -> tuple[MergedDocument, Path]:
    assets = tmp_path / "source_assets"
    assets.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 80), (200, 30, 30)).save(assets / "fig_001.png")
    provenance = ProvenanceRef(
        frame_ids=["kf_00000", "kf_00001"],
        timestamp_start=1.5,
        timestamp_end=4.0,
        batch_id="batch_0000",
    )
    blocks = [
        DocumentBlock(block_type=BlockType.HEADING, text="Sample Doc", heading_level=1),
        DocumentBlock(
            block_type=BlockType.HEADING,
            text="Architecture",
            heading_level=2,
            heading_numbering="2.1",
        ),
        DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text="A paragraph with **markdown** content.",
            provenance=provenance,
        ),
        DocumentBlock(block_type=BlockType.LIST, text="- alpha\n- beta"),
        DocumentBlock(
            block_type=BlockType.TABLE,
            table_headers=["Metric", "Value"],
            table_rows=[["Speed", "fast"], ["Memory", "low"]],
        ),
        DocumentBlock(
            block_type=BlockType.CODE,
            text='def hello():\n    print("hi")',
            code_language="python",
        ),
        DocumentBlock(block_type=BlockType.EQUATION, text="E = mc^2"),
        DocumentBlock(
            block_type=BlockType.FIGURE,
            text="Architecture flow",
            figure_type=FigureType.FLOWCHART,
            figure_bbox=NormBBox(x1=0.1, y1=0.2, x2=0.9, y2=0.8),
            figure_asset_path="assets/fig_001.png",
            mermaid_code="flowchart TD\n  A --> B",
            provenance=provenance,
        ),
        DocumentBlock(block_type=BlockType.CALLOUT, text="Important note"),
        DocumentBlock(block_type=BlockType.FOOTNOTE, text="Footnote text"),
    ]
    document = MergedDocument(
        job_id="job_test",
        title="Sample Doc",
        source_video=str(tmp_path / "recording.mp4"),
        detected_mode=MotionMode.SCROLL,
        blocks=blocks,
        total_keyframes=2,
        total_batches=1,
    )
    return document, assets


def test_markdown_export_and_assets(tmp_path: Path) -> None:
    document, assets = _sample_document(tmp_path)
    output = tmp_path / "out"
    options = ExportOptions(
        formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR],
        include_timestamps=True,
    )
    result = export_document(document, output, options, source_assets_dir=assets)
    assert len(result.artifacts) == 2
    markdown = (output / "sample-doc.md").read_text(encoding="utf-8")
    assert "# Sample Doc" in markdown
    assert "## 2.1 Architecture" in markdown
    assert "| Metric | Value |" in markdown
    assert '```python\ndef hello():\n    print("hi")\n```' in markdown
    assert "$$\nE = mc^2\n$$" in markdown
    assert "```mermaid\nflowchart TD" in markdown
    assert "](assets/fig_001.png)" in markdown
    assert "<!-- t=1.50s" in markdown
    assert "> Important note" in markdown
    assert "[^1]: Footnote text" in markdown
    assert (output / "assets" / "fig_001.png").is_file()
    assert result.provenance_path is not None
    provenance = json.loads(Path(result.provenance_path).read_text(encoding="utf-8"))
    assert provenance["job_id"] == "job_test"
    assert provenance["blocks"][7]["figure"]["bbox"]["x2"] == 0.9
    assert (output / "sample-doc.ir.json").is_file()


def test_markdown_diagram_modes(tmp_path: Path) -> None:
    document, assets = _sample_document(tmp_path)
    output = tmp_path / "out"
    export_markdown(
        document,
        output,
        ExportOptions(diagram_mode=DiagramMode.CROP),
        source_assets_dir=assets,
    )
    crop_text = (output / "sample-doc.md").read_text(encoding="utf-8")
    assert "](assets/fig_001.png)" in crop_text
    assert "```mermaid" not in crop_text

    mermaid_text, warnings = render_markdown(
        document,
        ExportOptions(diagram_mode=DiagramMode.MERMAID),
        asset_names={"fig_001.png": "assets/fig_001.png"},
    )
    assert "```mermaid" in mermaid_text
    assert warnings == []

    invalid = document.model_copy(deep=True)
    invalid.blocks[7].mermaid_code = "not valid mermaid"
    fallback_text, fallback_warnings = render_markdown(
        invalid,
        ExportOptions(diagram_mode=DiagramMode.MERMAID),
        asset_names={"fig_001.png": "assets/fig_001.png"},
    )
    assert "](assets/fig_001.png)" in fallback_text
    assert fallback_warnings


def test_json_ir_export(tmp_path: Path) -> None:
    document, _assets = _sample_document(tmp_path)
    artifact = export_json_ir(document, tmp_path / "ir")
    payload = json.loads(Path(artifact.path).read_text(encoding="utf-8"))
    assert payload["job_id"] == "job_test"
    assert artifact.format == ExportFormat.JSON_IR


def test_docx_python_docx_fallback(tmp_path: Path) -> None:
    document, assets = _sample_document(tmp_path)
    output = tmp_path / "docx"
    options = ExportOptions(formats=[ExportFormat.DOCX], prefer_pandoc=False)
    result = export_document(document, output, options, source_assets_dir=assets)
    artifact = result.artifacts[0]
    assert artifact.engine == "python-docx"
    document_path = output / "sample-doc.docx"
    assert document_path.is_file()
    rendered = DocxDocument(str(document_path))
    paragraphs = [paragraph.text for paragraph in rendered.paragraphs]
    assert "Sample Doc" in paragraphs
    assert any("def hello" in text for text in paragraphs)
    assert any("Important note" in text for text in paragraphs)
    assert rendered.tables and rendered.tables[0].cell(0, 0).text == "Metric"
    assert len(rendered.inline_shapes) >= 1


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc not installed")
def test_docx_pandoc_path(tmp_path: Path) -> None:
    document, assets = _sample_document(tmp_path)
    output = tmp_path / "docx_pandoc"
    options = ExportOptions(formats=[ExportFormat.DOCX], prefer_pandoc=True)
    result = export_document(document, output, options, source_assets_dir=assets)
    artifact = result.artifacts[0]
    assert artifact.engine == "pandoc"
    document_path = output / "sample-doc.docx"
    assert document_path.is_file()
    rendered = DocxDocument(str(document_path))
    assert any("Architecture" in paragraph.text for paragraph in rendered.paragraphs)


# --------------------------------------------------------------------- pipeline


@dataclass(slots=True)
class _FakeCandidate:
    frame_index: int
    timestamp_sec: float
    trigger_kind: FrameTriggerKind
    sharpness: float = 50.0
    scroll_dy_from_prev: float = 0.0
    virtual_y: float = 0.0
    overlap_ratio_est: float = 0.3
    dhash_hex: str = "0123456789abcdef"


class _FakeDetector:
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
        self.min_emit = min_emit_timestamp_sec
        self.detected_mode = MotionMode.SCROLL
        self._initial = False
        self._second = False
        self._flushed = False
        self._last_index = 0
        self._last_timestamp = 0.0

    def _candidate(self, kind: FrameTriggerKind) -> _FakeCandidate:
        return _FakeCandidate(
            frame_index=self._last_index,
            timestamp_sec=self._last_timestamp,
            trigger_kind=kind,
        )

    def process_frame(
        self,
        frame_index: int,
        timestamp_sec: float,
        frame_gray: np.ndarray,
    ) -> list[_FakeCandidate]:
        self._last_index = frame_index
        self._last_timestamp = timestamp_sec
        if timestamp_sec < self.min_emit:
            return []
        if not self._initial:
            self._initial = True
            return [self._candidate(FrameTriggerKind.INITIAL)]
        if not self._second and timestamp_sec >= 1.5:
            self._second = True
            return [self._candidate(FrameTriggerKind.SCROLL_STRIDE)]
        return []

    def flush(self) -> list[_FakeCandidate]:
        if self._flushed:
            return []
        self._flushed = True
        return [self._candidate(FrameTriggerKind.FINAL)]

    def export_checkpoint(self, *, segment_index: int = 0) -> DetectorCheckpoint:
        return DetectorCheckpoint(
            last_emitted_timestamp_sec=self._last_timestamp,
            virtual_y=self._last_timestamp * 100.0,
            detected_mode=MotionMode.SCROLL,
            scroll_events=3,
            segment_index=segment_index,
        )


class _FakeStitcher:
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
            title="Synthetic Pipeline Document",
            source_video=source_video,
            detected_mode=detected_mode,
            blocks=blocks,
            total_keyframes=len(keyframes_by_id or {}),
            total_batches=len(batches),
        )
        return document, []


class _CrashOnSecondSegmentDetector(_FakeDetector):
    def __init__(self, **kwargs) -> None:
        if float(kwargs.get("min_emit_timestamp_sec", 0.0)) >= 8.0:
            raise RuntimeError("simulated crash before segment 1")
        super().__init__(**kwargs)


def test_extract_resume_from_segment_checkpoint(tmp_path: Path) -> None:
    video = generate_page_flip_video(tmp_path / "long.mp4", pages=12, fps=4)
    meta = probe_video(video)
    store = JobStore(tmp_path / "job")
    store.save_manifest(
        JobManifest(
            job_id="resume_test",
            video_meta=meta,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
            status=JobStatus.RUNNING,
        )
    )
    config = IngestConfig(
        scan_fps=2.0,
        scan_width=320,
        roi_sample_frames=5,
        segment_duration_sec=10.0,
        segment_overlap_sec=2.0,
    )
    roi = ROIBox(x=0, y=0, width=meta.width, height=meta.height)
    first_calls: list[float] = []

    def crashing_factory(**kwargs):
        first_calls.append(float(kwargs["min_emit_timestamp_sec"]))
        return _CrashOnSecondSegmentDetector(**kwargs)

    with pytest.raises(RuntimeError, match="simulated crash"):
        extract_keyframes(
            video,
            tmp_path / "job",
            store,
            config=config,
            meta=meta,
            roi=roi,
            detector_factory=crashing_factory,
        )
    partial = store.load_keyframes()
    assert partial
    assert store.load_manifest().last_completed_segment == 0
    assert first_calls == [0.0, 8.0]
    assert store.load_detector_checkpoint().segment_index == 0

    resume_calls: list[float] = []

    def resuming_factory(**kwargs):
        resume_calls.append(float(kwargs["min_emit_timestamp_sec"]))
        return _FakeDetector(**kwargs)

    outcome = extract_keyframes(
        video,
        tmp_path / "job",
        store,
        config=config,
        meta=meta,
        roi=roi,
        detector_factory=resuming_factory,
    )
    assert resume_calls == [8.0]
    assert outcome.last_segment_index == 1
    assert store.load_manifest().last_completed_segment == 1
    assert len(outcome.keyframes) > len(partial)
    assert {record.segment_index for record in outcome.keyframes} == {0, 1}


def test_pipeline_end_to_end_and_resume(page_video: Path, tmp_path: Path) -> None:
    config = AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=320,
            segment_duration_sec=10.0,
            segment_overlap_sec=1.0,
            roi_sample_frames=5,
        ),
        recognition=RecognitionConfig(
            batch_size_scroll=2,
            batch_size_page=2,
            concurrency=2,
            use_sequential_anchor=True,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(
            formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX],
            prefer_pandoc=False,
            include_provenance_json=True,
        ),
    )
    recognizer = MockRecognizer(blocks_per_frame=1)
    pipeline = VideoScribePipeline(
        config,
        work_root=tmp_path / "work",
        recognizer=recognizer,
        detector_factory=lambda **kwargs: _FakeDetector(**kwargs),
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: _FakeStitcher(
            stitching_config, arbiter_fn=arbiter_fn
        ),
    )
    work_dir = tmp_path / "work" / "job_test"
    result = pipeline.extract(page_video, job_id="job_test", work_dir=work_dir)
    assert result.manifest.current_stage == StageName.DONE
    assert result.manifest.status == JobStatus.COMPLETED
    assert len(result.keyframes) >= 2
    assert len(result.batches) >= 1
    assert len(result.document.blocks) >= 2
    assert (work_dir / "state.db").is_file()
    assert (work_dir / "manifest.json").is_file()
    assert (work_dir / "merged_document.json").is_file()
    assert (work_dir / "batches" / "batch_0000.json").is_file()
    assert (work_dir / "output" / "synthetic-pipeline-document.md").is_file()
    assert (work_dir / "output" / "synthetic-pipeline-document.docx").is_file()
    assert (work_dir / "output" / "provenance.json").is_file()

    calls_before = len(recognizer.calls)
    resumed = pipeline.resume(work_dir=work_dir)
    assert resumed.manifest.current_stage == StageName.DONE
    assert len(recognizer.calls) == calls_before
    assert len(resumed.document.blocks) == len(result.document.blocks)

    offline = VideoScribePipeline(config, work_root=tmp_path / "work")
    offline_resumed = offline.resume(work_dir=work_dir)
    assert offline_resumed.manifest.current_stage == StageName.DONE
    assert len(offline_resumed.batches) == len(result.batches)
    assert (work_dir / "output" / "synthetic-pipeline-document.md").is_file()


def _offline_config() -> AppConfig:
    return AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=320,
            segment_duration_sec=10.0,
            segment_overlap_sec=1.0,
            roi_sample_frames=5,
        ),
        recognition=RecognitionConfig(
            batch_size_scroll=2,
            batch_size_page=2,
            concurrency=1,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(
            formats=[ExportFormat.MARKDOWN],
            prefer_pandoc=False,
            include_provenance_json=False,
        ),
    )


def _offline_pipeline(config: AppConfig, work_root: Path) -> VideoScribePipeline:
    return VideoScribePipeline(
        config,
        work_root=work_root,
        detector_factory=lambda **kwargs: _FakeDetector(**kwargs),
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: _FakeStitcher(
            stitching_config, arbiter_fn=arbiter_fn
        ),
    )


def test_pipeline_scan_plan_import_and_reimport(page_video: Path, tmp_path: Path) -> None:
    config = _offline_config()
    work_dir = tmp_path / "work" / "job_scan"
    pipeline = _offline_pipeline(config, tmp_path / "work")

    scan = pipeline.scan(
        page_video,
        job_id="job_scan",
        mode=MotionMode.PAGE_FLIP,
        work_dir=work_dir,
    )
    assert isinstance(scan, ScanResult)
    assert scan.job_id == "job_scan"
    assert scan.plan_path == work_dir / "batches_plan.json"
    assert scan.manifest.current_stage == StageName.EXTRACT_FRAMES
    assert scan.manifest.status == JobStatus.PAUSED
    assert scan.manifest.detected_mode == MotionMode.PAGE_FLIP
    assert scan.manifest.total_batches >= 1
    assert scan.manifest.total_keyframes == len(scan.keyframes)

    plan = json.loads(scan.plan_path.read_text(encoding="utf-8"))
    assert plan["job_id"] == "job_scan"
    assert plan["source_video"] == str(page_video)
    assert plan["detected_mode"] == "page"
    assert plan["total_keyframes"] == len(scan.keyframes)
    assert [batch["batch_index"] for batch in plan["batches"]] == list(range(len(plan["batches"])))
    assert len({batch["batch_id"] for batch in plan["batches"]}) == len(plan["batches"])
    flattened = [frame_id for batch in plan["batches"] for frame_id in batch["frame_ids"]]
    assert flattened == [record.frame_id for record in scan.keyframes]
    for batch in plan["batches"]:
        assert set(batch) == {
            "batch_id",
            "batch_index",
            "frame_ids",
            "image_paths",
            "timestamps_sec",
        }
        assert len(batch["frame_ids"]) == len(batch["image_paths"]) == len(batch["timestamps_sec"])
        assert all(Path(path).is_file() for path in batch["image_paths"])

    rescan = pipeline.scan(
        page_video,
        job_id="job_scan",
        mode=MotionMode.PAGE_FLIP,
        work_dir=work_dir,
    )
    assert [record.frame_id for record in rescan.keyframes] == [
        record.frame_id for record in scan.keyframes
    ]
    assert json.loads(rescan.plan_path.read_text(encoding="utf-8"))["batches"] == plan["batches"]

    keyframes = {record.frame_id: record for record in scan.keyframes}
    external = tmp_path / "external"
    external.mkdir()
    for batch in plan["batches"]:
        record = BatchRecognitionResult(
            batch_id=batch["batch_id"],
            batch_index=batch["batch_index"],
            frame_ids=list(batch["frame_ids"]),
            timestamp_start=batch["timestamps_sec"][0],
            timestamp_end=batch["timestamps_sec"][-1],
            blocks=[
                DocumentBlock(
                    block_type=BlockType.PARAGRAPH,
                    text=f"imported {batch['batch_id']}",
                )
            ],
            model_name="offline-fixture",
        )
        assert all(frame_id in keyframes for frame_id in record.frame_ids)
        (external / f"{batch['batch_id']}.json").write_text(
            record.model_dump_json(indent=2), encoding="utf-8"
        )

    output_dir = tmp_path / "out"
    imported = pipeline.import_batches(external, job_id="job_scan", output_dir=output_dir)
    assert isinstance(imported, PipelineResult)
    assert imported.manifest.current_stage == StageName.DONE
    assert imported.manifest.status == JobStatus.COMPLETED
    assert imported.manifest.total_batches == len(plan["batches"])
    assert imported.manifest.completed_batches == len(plan["batches"])
    assert imported.document.total_batches == len(plan["batches"])
    assert {block.text for block in imported.document.blocks} == {
        f"imported {batch['batch_id']}" for batch in plan["batches"]
    }
    markdown_path = output_dir / "synthetic-pipeline-document.md"
    assert markdown_path.is_file()
    assert "imported batch_0000" in markdown_path.read_text(encoding="utf-8")
    assert (work_dir / "stitch_decisions.json").is_file()

    store = JobStore(work_dir)
    manifest = store.load_manifest()
    assert manifest is not None
    store.update_manifest(
        video_meta=manifest.video_meta.model_copy(update={"path": str(tmp_path / "gone.mp4")})
    )

    replacement = tmp_path / "replacement.json"
    replacement_payload = {
        "batches": [
            {
                "batch_id": batch["batch_id"],
                "batch_index": batch["batch_index"],
                "frame_ids": batch["frame_ids"],
                "timestamp_start": batch["timestamps_sec"][0],
                "timestamp_end": batch["timestamps_sec"][-1],
                "blocks": [
                    {"block_type": "paragraph", "text": f"fresh {batch['batch_id']}"}
                ],
            }
            for batch in plan["batches"]
        ]
    }
    replacement.write_text(
        json.dumps(replacement_payload, ensure_ascii=False), encoding="utf-8"
    )

    refreshed = pipeline.import_batches(replacement, job_id="job_scan", output_dir=output_dir)
    assert isinstance(refreshed, PipelineResult)
    assert refreshed.manifest.current_stage == StageName.DONE
    fresh_texts = {block.text for block in refreshed.document.blocks}
    assert fresh_texts == {f"fresh {batch['batch_id']}" for batch in plan["batches"]}
    stored = store.load_merged_document()
    assert stored is not None
    assert {block.text for block in stored.blocks} == fresh_texts


def test_pipeline_import_batches_rejects_bad_payloads(page_video: Path, tmp_path: Path) -> None:
    config = _offline_config()
    work_dir = tmp_path / "work" / "job_bad"
    pipeline = _offline_pipeline(config, tmp_path / "work")
    scan = pipeline.scan(page_video, job_id="job_bad", work_dir=work_dir)
    keyframes = scan.keyframes
    first_id = keyframes[0].frame_id
    second_id = keyframes[1].frame_id if len(keyframes) > 1 else first_id

    def _write(name: str, payload: object) -> Path:
        target = tmp_path / name
        target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return target

    def _batch(index: int, frame_ids: list[str], *, batch_id: str | None = None) -> dict:
        return {
            "batch_id": batch_id or f"batch_{index:04d}",
            "batch_index": index,
            "frame_ids": frame_ids,
            "timestamp_start": 0.0,
            "timestamp_end": 1.0,
            "blocks": [{"block_type": "paragraph", "text": f"batch {index}"}],
        }

    with pytest.raises(PipelineError, match="unknown frame_ids"):
        pipeline.import_batches(_write("unknown.json", [_batch(0, ["kf_99999"])]), job_id="job_bad")
    with pytest.raises(PipelineError, match="contiguous"):
        pipeline.import_batches(_write("gap.json", [_batch(1, [first_id])]), job_id="job_bad")
    with pytest.raises(PipelineError, match="Duplicate batch_id"):
        pipeline.import_batches(
            _write(
                "dupe.json",
                [_batch(0, [first_id]), _batch(1, [second_id], batch_id="batch_0000")],
            ),
            job_id="job_bad",
        )
    with pytest.raises(PipelineError, match="Malformed JSON"):
        bad = tmp_path / "malformed.json"
        bad.write_text("{not json", encoding="utf-8")
        pipeline.import_batches(bad, job_id="job_bad")
    with pytest.raises(PipelineError, match="Invalid batch payload"):
        pipeline.import_batches(_write("invalid.json", {"batch_index": 0}), job_id="job_bad")
    empty = tmp_path / "empty-dir"
    empty.mkdir()
    with pytest.raises(PipelineError, match="No batch JSON files"):
        pipeline.import_batches(empty, job_id="job_bad")

    paused = pipeline.import_batches(
        _write("no-export.json", [_batch(0, [first_id])]),
        job_id="job_bad",
        run_stitch_export=False,
    )
    assert isinstance(paused, list)
    assert paused[0].batch_id == "batch_0000"
    assert JobStore(work_dir).load_manifest().status == JobStatus.PAUSED


def test_cli_scan_and_import_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"stub")
    frames = _keyframes(2, tmp_path / "frames")
    manifest = JobManifest(
        job_id="job_scan",
        video_meta=_sample_video_meta(video),
        current_stage=StageName.EXTRACT_FRAMES,
        status=JobStatus.PAUSED,
        total_keyframes=len(frames),
        total_batches=1,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    plan_path = tmp_path / "batches_plan.json"
    plan_path.write_text("{}", encoding="utf-8")

    def fake_scan(
        self: VideoScribePipeline,
        video_path: Path,
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.AUTO,
        work_dir: Path | None = None,
    ) -> ScanResult:
        assert Path(video_path) == video
        self._progress("Stage 1-2: probing / scanning keyframes")
        self._progress("Scan complete: 2 keyframes")
        return ScanResult(
            job_id="job_scan",
            work_dir=tmp_path / "work" / "job_scan",
            manifest=manifest,
            keyframes=frames,
            plan_path=plan_path,
        )

    monkeypatch.setattr(VideoScribePipeline, "scan", fake_scan)
    runner = CliRunner()
    scan_result = runner.invoke(cli_app, ["scan", str(video), "--job-id", "job_scan", "--json"])
    assert scan_result.exit_code == 0, scan_result.stdout
    # stdout must be pure JSON even though the pipeline emitted progress messages.
    assert json.loads(scan_result.stdout)["job_id"] == "job_scan"
    assert "Scan complete: 2 keyframes" in scan_result.stderr
    assert "Scan complete" not in scan_result.stdout

    batches_dir = tmp_path / "batches"
    batches_dir.mkdir()
    (batches_dir / "batch_0000.json").write_text("[]", encoding="utf-8")
    imported = [_batch_result("batch_0000", 0)]

    def fake_import(
        self: VideoScribePipeline,
        batches_source: Path,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        run_stitch_export: bool = True,
    ) -> list[BatchRecognitionResult]:
        assert Path(batches_source) == batches_dir
        assert job_id == "job_scan"
        assert run_stitch_export is False
        return imported

    monkeypatch.setattr(VideoScribePipeline, "import_batches", fake_import)
    import_result = runner.invoke(
        cli_app, ["import-batches", str(batches_dir), "job_scan", "--no-export"]
    )
    assert import_result.exit_code == 0, import_result.stdout
    assert "Imported 1 batches" in import_result.stdout


def test_cli_inspect_json_stdout_is_pure_despite_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"stub")
    report = InspectReport(
        video_meta=_sample_video_meta(video),
        roi=ROIBox(x=0, y=0, width=960, height=540, confidence=0.9),
        detected_mode=MotionMode.PAGE_FLIP,
        estimated_keyframes=4,
        estimated_batches=1,
        estimated_prompt_tokens=1234,
    )

    def fake_inspect(
        self: VideoScribePipeline,
        video_path: Path,
        *,
        roi_preview_path: Path | None = None,
    ) -> InspectReport:
        assert Path(video_path) == video
        assert roi_preview_path is None
        self._progress("Stage 1-2: probing / scanning keyframes")
        self._progress("Auto-ROI: detected content area (confidence 0.90)")
        return report

    monkeypatch.setattr(VideoScribePipeline, "inspect", fake_inspect)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["inspect", str(video), "--json"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["estimated_keyframes"] == 4
    assert payload["video_meta"]["path"] == str(video)
    assert "Auto-ROI" in result.stderr
    assert "Auto-ROI" not in result.stdout


def test_cli_benchmark_json_stdout_is_pure_despite_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = types.ModuleType("video_scribe.benchmark")
    module.BENCHMARK_SCENARIOS = ("page_flip_cursor",)

    def run_synthetic_benchmarks(work_root: Path, *, scenarios=None):
        del work_root, scenarios
        print("Stage 3: running synthetic scenario page_flip_cursor", file=sys.stderr)
        return [_benchmark_metric(passed=True)]

    module.run_synthetic_benchmarks = run_synthetic_benchmarks
    monkeypatch.setitem(sys.modules, "video_scribe.benchmark", module)
    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        [
            "benchmark",
            "--work-dir",
            str(tmp_path / "benchmarks"),
            "--scenario",
            "page_flip_cursor",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload[0]["scenario_name"] == "page-flip"
    assert "Stage 3" in result.stderr
    assert "Stage 3" not in result.stdout


def _benchmark_metric(*, passed: bool) -> BenchmarkMetrics:
    return BenchmarkMetrics(
        scenario_name="page-flip",
        keyframe_count=4,
        expected_section_coverage=1.0,
        text_recall=1.0,
        duplication_rate=0.0,
        heading_accuracy=1.0,
        table_fidelity=1.0,
        code_fidelity=1.0,
        latex_fidelity=1.0,
        peak_rss_mb=64.0,
        elapsed_sec=1.5,
        passed=passed,
    )


def test_cli_benchmark_lazy_module_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, list[str] | None]] = []
    state = {"passed": True}

    module = types.ModuleType("video_scribe.benchmark")
    module.BENCHMARK_SCENARIOS = ("page-flip",)

    def run_synthetic_benchmarks(work_root: Path, *, scenarios=None):
        calls.append((Path(work_root), list(scenarios) if scenarios else None))
        return [_benchmark_metric(passed=state["passed"])]

    module.run_synthetic_benchmarks = run_synthetic_benchmarks
    monkeypatch.setitem(sys.modules, "video_scribe.benchmark", module)
    runner = CliRunner()

    work_root = tmp_path / "benchmarks"
    ok = runner.invoke(
        cli_app,
        ["benchmark", "--work-dir", str(work_root), "--scenario", "page-flip", "--json"],
    )
    assert ok.exit_code == 0, ok.stdout
    assert json.loads(ok.stdout)[0]["scenario_name"] == "page-flip"
    assert calls == [(work_root, ["page-flip"])]

    unknown = runner.invoke(cli_app, ["benchmark", "--scenario", "nope"])
    assert unknown.exit_code == 2
    assert "unknown scenario" in unknown.stderr
    assert "unknown scenario" not in unknown.stdout

    state["passed"] = False
    failed = runner.invoke(cli_app, ["benchmark", "--scenario", "page-flip"])
    assert failed.exit_code == 1, failed.stdout


def test_cli_version() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["version"])
    assert result.exit_code == 0
    assert "video-scribe" in result.stdout


# --------------------------------------------------------------------- helpers


def test_render_markdown_without_assets_placeholder() -> None:
    document = MergedDocument(
        job_id="job_missing",
        title="Missing Assets",
        source_video="missing.mp4",
        blocks=[
            DocumentBlock(
                block_type=BlockType.FIGURE,
                text="Orphan figure",
                figure_type=FigureType.CHART,
                figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.5, y2=0.5),
            )
        ],
    )
    text, warnings = render_markdown(document, ExportOptions(diagram_mode=DiagramMode.CROP))
    assert "Figure unavailable" in text
    assert warnings == []

# --------------------------------------------------------------------- red-team regressions


def test_capture_full_res_frame_backoff(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from video_scribe.ingest import stream as stream_module

    target = tmp_path / "frame.png"
    attempts: list[float] = []
    state = {"count": 0}

    def flaky_run(command, **_kwargs):
        attempts.append(float(command[command.index("-ss") + 1]))
        state["count"] += 1
        if state["count"] < 3:
            return subprocess.CompletedProcess(command, 1, b"", b"near EOF")
        Image.new("RGB", (64, 48), (10, 10, 10)).save(target)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(stream_module, "_ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(stream_module.subprocess, "run", flaky_run)
    assert capture_full_res_frame(tmp_path / "v.mp4", 0.5, target) == (64, 48)
    assert attempts == [0.5, 0.45, 0.35]

    exhausted: list[float] = []

    def failing_run(command, **_kwargs):
        exhausted.append(float(command[command.index("-ss") + 1]))
        return subprocess.CompletedProcess(command, 1, b"", b"still near EOF")

    monkeypatch.setattr(stream_module.subprocess, "run", failing_run)
    with pytest.raises(FFmpegStreamError, match="after 5 attempts"):
        capture_full_res_frame(tmp_path / "v.mp4", 0.2, target)
    assert exhausted == [0.2, 0.15, 0.05, 0.0, 0.0]


def test_stream_gray_frames_early_iterator_close(page_video: Path) -> None:
    stream = stream_gray_frames(page_video, fps=2.0, width=320)
    _index, _timestamp, frame = next(stream)
    assert frame.shape == (180, 320)
    stream.close()
    assert len(list(stream_gray_frames(page_video, fps=2.0, width=320))) >= 1


def test_decode_json_object_prefers_inner_fence_and_trailing_prose() -> None:
    content = (
        "Sure, here is the payload:\n"
        '```json\n{"blocks": [{"type": "paragraph", "text": "hi"}]}\n```\n'
        'Schema reminder: {"blocks": [...]} with an ellipsis.\n'
    )
    assert _decode_json_object(content)["blocks"][0]["text"] == "hi"
    prose_tail = '{"blocks": []}\n\nAnchors look like {"a": 1} in docs.'
    assert _decode_json_object(prose_tail) == {"blocks": []}
    assert _decode_json_object('[{"type": "paragraph", "text": "arr"}]') == {
        "blocks": [{"type": "paragraph", "text": "arr"}]
    }


def test_parse_blocks_payload_null_latex_and_empty_blocks() -> None:
    records = _keyframes(2, Path("unused"))
    issues: list[str] = []
    payload = {
        "blocks": [
            {"type": "equation", "latex": None},
            {"type": "equation", "text": "", "latex": None},
            {"type": "code", "text": ""},
            {"type": "code", "text": "```python\n```"},
            {"type": "equation", "latex": "$$E = mc^2$$"},
            {
                "type": "figure",
                "description": "chart",
                "bbox": [0.1, 0.1, 0.9, 0.9],
                "frame_index": True,
            },
        ]
    }
    blocks = parse_blocks_payload(
        payload, keyframes=records, batch_id="batch_0000", warnings=issues
    )
    assert [block.block_type for block in blocks] == [BlockType.EQUATION, BlockType.FIGURE]
    assert blocks[0].text == "E = mc^2"
    assert blocks[0].text != str(None)
    assert blocks[1].figure_frame_id is None
    assert sum("empty" in issue for issue in issues) == 4
    assert all("str object" not in issue for issue in issues)


def test_anchor_context_empty_equation_has_no_dollar_preview() -> None:
    previous = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.EQUATION, text="E = mc^2"),
            DocumentBlock(block_type=BlockType.EQUATION, text=""),
        ],
    )
    anchor = build_anchor_context(previous)
    assert anchor.tail_blocks_preview == ["E = mc^2"]


def test_openai_recognizer_reused_across_batch_runs(tmp_path: Path) -> None:
    records = _keyframes(2, tmp_path / "kf")
    for record in records:
        path = Path(record.image_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 24), (250, 250, 250)).save(path)
    closed = {"count": 0}

    class _TrackingTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            closed["count"] += 1
            await super().aclose()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": '{"blocks": [{"type": "paragraph", "text": "ok"}]}'}}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    config = RecognitionConfig(
        base_url="https://mock.example/v1",
        api_key="sk-reuse-secret",
        model="vision-test",
        batch_size_scroll=2,
        batch_size_page=2,
        concurrency=1,
        use_sequential_anchor=True,
        max_retries=0,
    )
    recognizer = OpenAIVLMRecognizer(config, transport=_TrackingTransport(handler))
    for run in range(2):
        store = JobStore(tmp_path / f"job_{run}")
        results = BatchRecognizer(
            recognizer, store, config, detected_mode=MotionMode.SCROLL
        ).run(records)
        assert len(results) == 1
        assert recognizer._client is None
    assert closed["count"] == 2
    assert recognizer._ensure_api_key() == "sk-reuse-secret"


async def test_openai_recognizer_aclose_resets_client_on_error() -> None:
    recognizer = OpenAIVLMRecognizer(
        RecognitionConfig(base_url="https://mock.example/v1", api_key="sk-test-secret")
    )

    class _BrokenClient:
        async def aclose(self) -> None:
            raise RuntimeError("socket already gone")

    recognizer._client = _BrokenClient()
    with pytest.raises(RuntimeError, match="socket already gone"):
        await recognizer.aclose()
    assert recognizer._client is None


def test_batcher_prunes_superseded_batches_on_replan(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    meta = _sample_video_meta(tmp_path / "video.mp4")
    store.save_manifest(
        JobManifest(
            job_id="replan",
            video_meta=meta,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        )
    )
    for index in range(5):
        store.save_batch(_batch_result(f"batch_{index:04d}", index))
    assert len(store.load_batches()) == 5

    records = _keyframes(6, tmp_path / "kf")
    config = RecognitionConfig(
        batch_size_scroll=2,
        batch_size_page=2,
        concurrency=1,
        use_sequential_anchor=True,
    )
    backend = MockRecognizer(blocks_per_frame=0, cost_per_batch=0.01)
    results = BatchRecognizer(backend, store, config, detected_mode=MotionMode.SCROLL).run(records)
    assert len(results) == 3
    assert [batch.batch_index for batch in store.load_batches()] == [0, 1, 2]
    assert not (store.batches_dir / "batch_0003.json").exists()
    manifest = store.load_manifest()
    assert manifest is not None
    assert manifest.total_batches == 3
    assert manifest.cost_usd_total == pytest.approx(0.03)


def test_store_concurrent_batch_writes(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    store.save_manifest(
        JobManifest(
            job_id="threads",
            video_meta=_sample_video_meta(tmp_path / "video.mp4"),
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        )
    )

    def writer(offset: int) -> None:
        for index in range(3):
            store.save_batch(_batch_result(f"batch_{offset + index:04d}", offset + index))

    threads = [threading.Thread(target=writer, args=(bucket * 3,)) for bucket in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(store.load_batches()) == 9
    assert not list(store.work_dir.glob("*.tmp"))
    assert not list(store.batches_dir.glob("*.tmp"))
    for mirror in store.batches_dir.glob("*.json"):
        json.loads(mirror.read_text(encoding="utf-8"))
    manifest = store.load_manifest()
    assert manifest is not None
    assert manifest.cost_usd_total == pytest.approx(0.09)


def test_docx_list_continuation_keeps_first_word(tmp_path: Path) -> None:
    document = MergedDocument(
        job_id="job_list",
        title="List Doc",
        source_video=str(tmp_path / "video.mp4"),
        blocks=[
            DocumentBlock(block_type=BlockType.LIST, text="- alpha\nbeta continues here\n- gamma"),
            DocumentBlock(block_type=BlockType.LIST, text="1. first\nsecond line stays"),
        ],
    )
    output = tmp_path / "docx_list"
    export_document(
        document,
        output,
        ExportOptions(formats=[ExportFormat.DOCX], prefer_pandoc=False),
    )
    rendered = DocxDocument(str(output / "list-doc.docx"))
    paragraphs = [paragraph.text for paragraph in rendered.paragraphs if paragraph.text]
    assert "alpha" in paragraphs
    assert "beta continues here" in paragraphs
    assert "gamma" in paragraphs
    assert "first" in paragraphs
    assert "second line stays" in paragraphs


def test_write_pandoc_input_collects_render_warnings(tmp_path: Path) -> None:
    document = MergedDocument(
        job_id="job_warn",
        title="Warn Doc",
        source_video=str(tmp_path / "video.mp4"),
        blocks=[
            DocumentBlock(
                block_type=BlockType.FIGURE,
                text="diagram",
                figure_type=FigureType.FLOWCHART,
                mermaid_code="flowchart TD\n  A --> B",
            )
        ],
    )
    output = tmp_path / "pandoc_input"
    output.mkdir()
    collected: list[str] = []
    path = _write_pandoc_input(
        document, ExportOptions(diagram_mode=DiagramMode.CROP), output, collected
    )
    assert path.is_file()
    assert any("crop missing" in warning for warning in collected)


def test_cli_export_respects_yaml_diagram_mode(tmp_path: Path) -> None:
    work_dir = tmp_path / "work" / "job_cli"
    store = JobStore(work_dir)
    Image.new("RGB", (40, 30), (10, 20, 30)).save(store.assets_dir / "fig_001.png")
    store.save_merged_document(
        MergedDocument(
            job_id="job_cli",
            title="CLI Doc",
            source_video=str(tmp_path / "video.mp4"),
            blocks=[
                DocumentBlock(
                    block_type=BlockType.FIGURE,
                    text="Diagram",
                    figure_type=FigureType.FLOWCHART,
                    mermaid_code="flowchart TD\n  A --> B",
                    figure_asset_path="assets/fig_001.png",
                )
            ],
        )
    )
    config_path = tmp_path / "export.yaml"
    config_path.write_text(
        'export:\n  diagram_mode: "crop"\n  formats: ["md"]\n', encoding="utf-8"
    )
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["export", "--config", str(config_path), "--work-dir", str(work_dir)]
    )
    assert result.exit_code == 0, result.stdout
    text = (work_dir / "output" / "cli-doc.md").read_text(encoding="utf-8")
    assert "](assets/fig_001.png)" in text
    assert "```mermaid" not in text


def test_pipeline_env_base_url_shares_with_stitcher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_VLM_API_KEY", "sk-env-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example/v1")
    monkeypatch.delenv("VIDEO_SCRIBE_VLM_BASE_URL", raising=False)
    config = AppConfig(
        recognition=RecognitionConfig(base_url="", api_key=""),
        stitching=StitchingConfig(enable_llm_arbiter=True),
    )
    pipeline = VideoScribePipeline(
        config,
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: arbiter_fn,
    )
    recognizer = pipeline._build_recognizer()
    assert recognizer.config.base_url == "https://proxy.example/v1"
    assert recognizer.config.api_key == "sk-env-secret"
    arbiter = pipeline._build_stitcher()
    assert arbiter is pipeline._active_arbiter
    assert arbiter.config.base_url == "https://proxy.example/v1"
    arbiter.close()


def test_pipeline_resume_skips_auto_roi_after_crash(tmp_path: Path) -> None:
    video = generate_page_flip_video(tmp_path / "roi.mp4", pages=12, fps=4)
    config = AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=320,
            segment_duration_sec=10.0,
            segment_overlap_sec=2.0,
            roi_sample_frames=5,
        ),
        recognition=RecognitionConfig(batch_size_scroll=2, batch_size_page=2, concurrency=1),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN], prefer_pandoc=False),
    )
    roi_calls: list[int] = []

    def counting_roi(frames, frame_width: int, frame_height: int, *, auto_roi: bool = True):
        roi_calls.append(len(frames))
        return ROIBox(
            x=0, y=0, width=frame_width, height=frame_height, confidence=0.83
        )

    crash_state = {"crashed": False}

    def crashing_factory(**kwargs):
        if not crash_state["crashed"] and float(kwargs.get("min_emit_timestamp_sec", 0.0)) >= 8.0:
            crash_state["crashed"] = True
            raise RuntimeError("simulated crash before segment 1")
        return _FakeDetector(**kwargs)

    pipeline = VideoScribePipeline(
        config,
        work_root=tmp_path / "work",
        recognizer=MockRecognizer(blocks_per_frame=1),
        roi_detector=counting_roi,
        detector_factory=crashing_factory,
        stitcher_factory=lambda stitching_config, *, arbiter_fn=None: _FakeStitcher(
            stitching_config, arbiter_fn=arbiter_fn
        ),
    )
    work_dir = tmp_path / "work" / "job_roi"
    with pytest.raises(RuntimeError, match="simulated crash"):
        pipeline.extract(video, job_id="job_roi", work_dir=work_dir)
    assert roi_calls == [5]
    stored = JobStore(work_dir).load_manifest()
    assert stored is not None and stored.roi is not None
    assert stored.roi.confidence == pytest.approx(0.83)
    assert stored.status == JobStatus.FAILED

    resumed = pipeline.resume(work_dir=work_dir)
    assert roi_calls == [5]
    assert resumed.manifest.current_stage == StageName.DONE
    assert resumed.manifest.roi is not None


def test_output_stem_preserves_cjk_and_guards_reserved_names() -> None:
    from video_scribe.export.markdown import output_stem

    cjk_doc = MergedDocument(
        job_id="j1",
        title="现代 Agent = LLM + 上下文 + 工具",
        source_video="demo.mp4",
    )
    assert output_stem(cjk_doc) == "现代-agent-llm-上下文-工具"

    pure_cjk = MergedDocument(job_id="j2", title="第一章：系统架构设计", source_video="demo.mp4")
    assert output_stem(pure_cjk) == "第一章-系统架构设计"

    reserved = MergedDocument(job_id="j3", title="CON", source_video="demo.mp4")
    assert output_stem(reserved) == "con_doc"


def test_render_markdown_and_docx_avoid_duplicate_h1_for_matching_h2(tmp_path: Path) -> None:
    document = MergedDocument(
        job_id="j_h2",
        title="现代 Agent = LLM + 上下文 + 工具",
        source_video=str(tmp_path / "demo.mp4"),
        blocks=[
            DocumentBlock(
                block_type=BlockType.HEADING,
                text="现代 Agent = LLM + 上下文 + 工具",
                heading_level=2,
                heading_numbering="1.1",
            ),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="正文内容。"),
        ],
    )
    markdown, _ = render_markdown(document, ExportOptions())
    assert markdown.startswith("## 1.1 现代 Agent = LLM + 上下文 + 工具\n")
    assert "# 现代 Agent = LLM + 上下文 + 工具" not in markdown

    out_dir = tmp_path / "docx_h2"
    result = export_document(
        document,
        out_dir,
        ExportOptions(formats=[ExportFormat.DOCX], prefer_pandoc=False),
    )
    rendered = DocxDocument(result.artifacts[0].path)
    texts = [p.text for p in rendered.paragraphs if p.text.strip()]
    assert texts == ["1.1 现代 Agent = LLM + 上下文 + 工具", "正文内容。"]


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc not installed")
def test_docx_pandoc_preserves_superscript_and_unreferenced_footnotes(tmp_path: Path) -> None:
    import zipfile

    # Case 1: body uses Unicode superscript '¹' -> linked into native Word footnote
    linked_doc = MergedDocument(
        job_id="j_fn_linked",
        title="脚注测试",
        source_video=str(tmp_path / "demo.mp4"),
        blocks=[
            DocumentBlock(block_type=BlockType.HEADING, text="脚注测试", heading_level=2),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="产品能力的演进就是接口的演进¹。"),
            DocumentBlock(block_type=BlockType.FOOTNOTE, text="¹ 官方说明与参考链接。"),
        ],
    )
    out_linked = tmp_path / "out_linked"
    res_linked = export_document(
        linked_doc,
        out_linked,
        ExportOptions(formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX], prefer_pandoc=True),
    )
    docx_linked = next(a.path for a in res_linked.artifacts if a.format == ExportFormat.DOCX)
    with zipfile.ZipFile(docx_linked) as zf:
        assert "word/footnotes.xml" in zf.namelist()
        fn_xml = zf.read("word/footnotes.xml").decode("utf-8")
        assert "官方说明与参考链接。" in fn_xml
        assert "¹ 官方说明" not in fn_xml  # no duplicated superscript inside native footnote

    # Case 2: body has NO citation marker -> fallback visible note survives in docx body
    unlinked_doc = MergedDocument(
        job_id="j_fn_unlinked",
        title="Unlinked Note",
        source_video=str(tmp_path / "demo.mp4"),
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="Body without marker."),
            DocumentBlock(block_type=BlockType.FOOTNOTE, text="Standalone footnote text."),
        ],
    )
    out_unlinked = tmp_path / "out_unlinked"
    res_unlinked = export_document(
        unlinked_doc,
        out_unlinked,
        ExportOptions(formats=[ExportFormat.DOCX], prefer_pandoc=True),
    )
    rendered = DocxDocument(res_unlinked.artifacts[0].path)
    assert any("Standalone footnote text." in p.text for p in rendered.paragraphs)

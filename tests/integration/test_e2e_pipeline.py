"""End-to-end integration tests for the real Video-Scribe pipeline.

Every test in this module drives the production :class:`VideoScribePipeline`:
real FFmpeg probing/extraction, real Track A ROI and motion detection, the
real SQLite job store, the real deterministic stitcher, and the real Markdown,
Pandoc/python-docx and JSON exporters.  Only the VLM is simulated, by feeding
scripted batches through the public ``RecognizerBackend`` protocol.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from docx import Document as DocxDocument
from tests.fixtures.synthetic_video import (
    generate_hybrid_video,
    generate_page_flip_video,
    generate_scroll_video,
)

from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.pipeline import PipelineResult, VideoScribePipeline
from video_scribe.schemas import (
    BatchRecognitionResult,
    BlockType,
    DiagramMode,
    DocumentBlock,
    ExportFormat,
    ExportOptions,
    FigureType,
    FrameTriggerKind,
    JobStatus,
    KeyframeRecord,
    MotionMode,
    NormBBox,
    ProvenanceRef,
    StageName,
)
from video_scribe.state.store import JobStore
from video_scribe.stitching.pipeline import DocumentStitcher

# --------------------------------------------------------------------------- #
# Scripted VLM backends
# --------------------------------------------------------------------------- #

PAGE_SECTIONS = [
    ("Scope and Goals", "The ingestion pipeline samples screen frames at two hertz."),
    ("Architecture", "Workers exchange messages through bounded queues."),
    ("Algorithms", "Phase correlation estimates vertical displacement per crop."),
    ("Validation", "Synthetic recordings cover page flips and smooth scrolling."),
    ("Export", "Markdown and Word artifacts share a single normalized document."),
    ("Delivery", "Operators resume interrupted jobs from persisted checkpoints."),
]

PARAGRAPHS = [
    "Opening paragraph explains the scope and the target audience.",
    "Installation requires a compiler toolchain and codec libraries.",
    "Configuration values are stored in a versioned settings file.",
    "The runtime scheduler balances work across worker processes.",
    "Observability combines structured logs metrics and traces.",
    "Security review covers secret handling and transport encryption.",
    "Performance tuning targets latency throughput and peak memory.",
    "Deployment rolls out gradually behind a feature flag.",
    "Appendix lists glossary terms and reference material.",
    "Closing notes summarize follow-up work and owners.",
]

TABLE_HEADERS = ["Metric", "Value"]
TABLE_ROWS = [["Latency", "12 ms"], ["Memory", "340 MB"], ["Cost", "0.02 USD"]]
CODE_TEXT = 'def handler(request):\n    payload = {\n        "alpha": 1,\n    }\n    return payload'
EQUATION_TEXT = r"E = mc^2 + \frac{1}{2}mv^2 + \gamma"
MERMAID_TEXT = "flowchart TD\n  A[Capture] --> B[Stitch]\n  B --> C[Export]"

HYBRID_PARAGRAPHS = [
    "Architecture overview introduces the capture and stitching components.",
    "Operators configure retention windows through the versioned settings file.",
    "Performance benchmarks measure latency throughput and peak resident memory.",
    "Release notes describe migration steps for existing deployments.",
    "Security guidance covers credential rotation and audit retention.",
    "Contributors follow the review checklist before merging changes.",
    "Support engineers triage incidents with structured diagnostic bundles.",
    "Roadmap items capture follow-up experiments and owners.",
]


def _provenance(frame: KeyframeRecord | None, *, batch_id: str) -> ProvenanceRef:
    if frame is None:
        return ProvenanceRef(
            frame_ids=[],
            timestamp_start=0.0,
            timestamp_end=0.0,
            batch_id=batch_id,
        )
    return ProvenanceRef(
        frame_ids=[frame.frame_id],
        timestamp_start=frame.timestamp_sec,
        timestamp_end=frame.timestamp_sec,
        batch_id=batch_id,
    )


def _block(
    block_type: BlockType,
    *,
    batch_id: str,
    frame: KeyframeRecord | None = None,
    text: str = "",
    **kwargs: object,
) -> DocumentBlock:
    return DocumentBlock(
        block_type=block_type,
        text=text,
        provenance=_provenance(frame, batch_id=batch_id),
        **kwargs,
    )


def _result(
    *,
    batch_id: str,
    batch_index: int,
    keyframes: tuple[KeyframeRecord, ...],
    blocks: list[DocumentBlock],
    model_name: str,
) -> BatchRecognitionResult:
    timestamps = [frame.timestamp_sec for frame in keyframes]
    return BatchRecognitionResult(
        batch_id=batch_id,
        batch_index=batch_index,
        frame_ids=[frame.frame_id for frame in keyframes],
        timestamp_start=min(timestamps),
        timestamp_end=max(timestamps),
        blocks=blocks,
        model_name=model_name,
    )


class ScriptedPageRecognizer:
    """Emit one heading + paragraph per page, repeating two prior pages.

    The repeated blocks simulate a real VLM that sees a ~30% overlap between
    consecutive batches.  They must be removed by the deterministic stitcher.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.anchors: list[object] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: tuple[KeyframeRecord, ...],
        anchor: object | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append(batch_id)
        self.anchors.append(anchor)
        pages = [int(frame.timestamp_sec) for frame in keyframes]
        blocks: list[DocumentBlock] = []
        if batch_index == 0:
            blocks.append(
                _block(
                    BlockType.HEADING,
                    batch_id=batch_id,
                    frame=keyframes[0],
                    text="Page Flip Document",
                    heading_level=1,
                )
            )
        else:
            # Repeat the page immediately before this batch (~33% block overlap).
            page = pages[0] - 1
            title, body = PAGE_SECTIONS[page]
            blocks.append(
                _block(
                    BlockType.HEADING,
                    batch_id=batch_id,
                    text=title,
                    heading_level=2,
                )
            )
            blocks.append(_block(BlockType.PARAGRAPH, batch_id=batch_id, text=body))
        for frame, page in zip(keyframes, pages, strict=True):
            title, body = PAGE_SECTIONS[page]
            blocks.append(
                _block(
                    BlockType.HEADING,
                    batch_id=batch_id,
                    frame=frame,
                    text=title,
                    heading_level=2,
                )
            )
            blocks.append(
                _block(BlockType.PARAGRAPH, batch_id=batch_id, frame=frame, text=body)
            )
        return _result(
            batch_id=batch_id,
            batch_index=batch_index,
            keyframes=keyframes,
            blocks=blocks,
            model_name="scripted-page",
        )


class FlakyPageRecognizer(ScriptedPageRecognizer):
    """Fail once on the third batch (index 2), after caching batches 0 and 1."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: tuple[KeyframeRecord, ...],
        anchor: object | None = None,
    ) -> BatchRecognitionResult:
        if batch_index == 2 and not self.failed:
            self.failed = True
            self.calls.append(batch_id)
            raise RuntimeError("simulated VLM crash on batch 2")
        return await super().recognize_batch(batch_id, batch_index, keyframes, anchor)


class ScriptedScrollRecognizer:
    """Eight overlapping batches that split a table, code block and equation."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: tuple[KeyframeRecord, ...],
        anchor: object | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append(batch_id)
        frame = keyframes[0]
        frame_id = frame.frame_id

        def paragraph(number: int) -> DocumentBlock:
            return _block(
                BlockType.PARAGRAPH,
                batch_id=batch_id,
                frame=frame,
                text=PARAGRAPHS[number],
            )

        figure = _block(
            BlockType.FIGURE,
            batch_id=batch_id,
            frame=frame,
            text="Pipeline overview",
            figure_type=FigureType.FLOWCHART,
            figure_bbox=NormBBox.from_raw(0.1, 0.2, 0.5, 0.7),
            figure_frame_id=frame_id,
            mermaid_code=MERMAID_TEXT,
        )
        table_a = _block(
            BlockType.TABLE,
            batch_id=batch_id,
            frame=frame,
            table_headers=TABLE_HEADERS,
            table_rows=[["Latency", "12 ms"], ["Memory", "340 MB"]],
            truncated_bottom=True,
        )
        table_b = _block(
            BlockType.TABLE,
            batch_id=batch_id,
            frame=frame,
            table_headers=TABLE_HEADERS,
            table_rows=[["Memory", "340 MB"], ["Cost", "0.02 USD"]],
            truncated_top=True,
            continued_from_prev=True,
        )
        code_a = _block(
            BlockType.CODE,
            batch_id=batch_id,
            frame=frame,
            text="def handler(request):\n    payload = {",
            code_language="python",
            truncated_bottom=True,
        )
        code_b = _block(
            BlockType.CODE,
            batch_id=batch_id,
            frame=frame,
            text='    payload = {\n        "alpha": 1,\n    }\n    return payload',
            code_language="python",
            truncated_top=True,
            continued_from_prev=True,
        )
        equation_a = _block(
            BlockType.EQUATION,
            batch_id=batch_id,
            frame=frame,
            text=r"E = mc^2 + \frac{1}{2}mv^2",
            truncated_bottom=True,
        )
        equation_b = _block(
            BlockType.EQUATION,
            batch_id=batch_id,
            frame=frame,
            text=EQUATION_TEXT,
            truncated_top=True,
            continued_from_prev=True,
        )

        if batch_index == 0:
            blocks = [
                _block(
                    BlockType.HEADING,
                    batch_id=batch_id,
                    frame=frame,
                    text="Scroll Document",
                    heading_level=1,
                ),
                paragraph(0),
                table_a,
            ]
        elif batch_index == 1:
            blocks = [table_b, paragraph(1), code_a]
        elif batch_index == 2:
            blocks = [code_b, paragraph(2), equation_a]
        elif batch_index == 3:
            blocks = [equation_b, paragraph(3), figure]
        elif batch_index == 4:
            blocks = [paragraph(3), figure.model_copy(deep=True), paragraph(4)]
        elif batch_index == 5:
            blocks = [figure.model_copy(deep=True), paragraph(4), paragraph(5)]
        elif batch_index == 6:
            blocks = [
                paragraph(4),
                paragraph(5),
                paragraph(6),
                _block(
                    BlockType.HEADING,
                    batch_id=batch_id,
                    frame=frame,
                    text="Conclusion",
                    heading_level=2,
                ),
                paragraph(7),
            ]
        else:
            blocks = [paragraph(7), paragraph(8)]
        return _result(
            batch_id=batch_id,
            batch_index=batch_index,
            keyframes=keyframes,
            blocks=blocks,
            model_name="scripted-scroll",
        )


class ScriptedHybridRecognizer:
    """One distinct paragraph per hybrid batch; no cross-batch overlap."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: tuple[KeyframeRecord, ...],
        anchor: object | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append(batch_id)
        frame = keyframes[0]
        blocks: list[DocumentBlock] = []
        if batch_index == 0:
            blocks.append(
                _block(
                    BlockType.HEADING,
                    batch_id=batch_id,
                    frame=frame,
                    text="Hybrid Document",
                    heading_level=1,
                )
            )
        blocks.append(
            _block(
                BlockType.PARAGRAPH,
                batch_id=batch_id,
                frame=frame,
                text=HYBRID_PARAGRAPHS[batch_index],
            )
        )
        return _result(
            batch_id=batch_id,
            batch_index=batch_index,
            keyframes=keyframes,
            blocks=blocks,
            model_name="scripted-hybrid",
        )


class ExplodingRecognizer:
    """Any recognition call during a re-export is a hard failure."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def recognize_batch(self, *args: object, **kwargs: object) -> BatchRecognitionResult:
        self.calls.append(str(args[0]) if args else "<unknown>")
        raise AssertionError("recognizer must not be called during re_export")


# --------------------------------------------------------------------------- #
# Config, artifacts and fixtures
# --------------------------------------------------------------------------- #


def _config(*, batch_size_page: int = 3) -> AppConfig:
    return AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=480,
            roi_sample_frames=8,
            segment_duration_sec=900,
            segment_overlap_sec=5,
        ),
        recognition=RecognitionConfig(
            concurrency=1,
            use_sequential_anchor=True,
            batch_size_page=batch_size_page,
            batch_size_scroll=1,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(
            formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX, ExportFormat.JSON_IR],
            include_provenance_json=True,
        ),
    )


def _artifact(result: object, fmt: ExportFormat) -> object:
    export_result = result.export_result
    for artifact in export_result.artifacts:
        if artifact.format == fmt:
            return artifact
    raise AssertionError(f"missing {fmt.value} artifact")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical(block: DocumentBlock) -> tuple[object, ...]:
    if block.block_type == BlockType.TABLE:
        return (
            block.block_type,
            tuple(block.table_headers),
            tuple(tuple(row) for row in block.table_rows),
        )
    if block.block_type == BlockType.FIGURE:
        return (block.block_type, block.text, block.mermaid_code)
    return (block.block_type, block.text)


def _docx_text(path: str | Path) -> str:
    document = DocxDocument(str(path))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


@pytest.fixture(scope="module")
def page_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("videos") / "page-flip.mp4"
    return generate_page_flip_video(target, pages=6, fps=6)


@pytest.fixture(scope="module")
def scroll_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("videos") / "scroll.mp4"
    return generate_scroll_video(
        target,
        total_height=2400,
        duration_sec=12.0,
        fps=6,
        include_sticky_header=True,
        include_scrollbar=True,
        include_backtrack=True,
    )


@pytest.fixture(scope="module")
def hybrid_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("videos") / "hybrid.mp4"
    return generate_hybrid_video(
        target,
        pages=2,
        fps=6,
        scroll_total_height=2400,
        scroll_seconds=6.0,
    )


@pytest.fixture(scope="module")
def page_run(
    page_video: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("page-run")
    recognizer = ScriptedPageRecognizer()
    pipeline = VideoScribePipeline(_config(), work_root=root / "work", recognizer=recognizer)
    result = pipeline.extract(page_video, job_id="job_page", output_dir=root / "out")
    return SimpleNamespace(
        pipeline=pipeline,
        recognizer=recognizer,
        result=result,
        work_root=root / "work",
        work_dir=root / "work" / "job_page",
        output_dir=root / "out",
    )


@pytest.fixture(scope="module")
def scroll_run(
    scroll_video: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("scroll-run")
    recognizer = ScriptedScrollRecognizer()
    pipeline = VideoScribePipeline(_config(), work_root=root / "work", recognizer=recognizer)
    result = pipeline.extract(scroll_video, job_id="job_scroll", output_dir=root / "out")
    return SimpleNamespace(
        pipeline=pipeline,
        recognizer=recognizer,
        result=result,
        work_root=root / "work",
        work_dir=root / "work" / "job_scroll",
        output_dir=root / "out",
    )


# --------------------------------------------------------------------------- #
# Page-flip E2E
# --------------------------------------------------------------------------- #


def test_page_flip_e2e_emits_full_coverage_and_valid_artifacts(
    page_run: SimpleNamespace,
) -> None:
    result = page_run.result
    keyframes = result.keyframes
    document = result.document

    assert result.manifest.status == JobStatus.COMPLETED
    assert result.manifest.detected_mode.value == "page"
    assert len(keyframes) == 6
    assert keyframes[0].trigger_kind == FrameTriggerKind.INITIAL
    assert all(frame.trigger_kind == FrameTriggerKind.PAGE_FLIP for frame in keyframes[1:])

    for page in range(6):
        matches = [frame for frame in keyframes if page <= frame.timestamp_sec < page + 1]
        assert len(matches) == 1, f"page {page} keyframe coverage: {matches}"
    assert [int(frame.timestamp_sec) for frame in keyframes] == list(range(6))
    for frame in keyframes:
        assert Path(frame.image_path).is_file()

    assert page_run.recognizer.calls == ["batch_0000", "batch_0001"]
    assert len(result.batches) == 2
    assert [batch.batch_index for batch in result.batches] == [0, 1]

    assert document.detected_mode.value == "page"
    assert document.total_keyframes == 6
    assert document.total_batches == 2
    assert document.deduplicated_blocks == 2
    assert document.healed_boundaries == 0
    assert document.warnings == []
    assert len(document.blocks) == 13
    assert document.blocks[0].block_type == BlockType.HEADING
    assert document.blocks[0].text == "Page Flip Document"
    assert [block.block_id for block in document.blocks] == [
        f"blk_{index:05d}" for index in range(1, 14)
    ]

    headings = [block.text for block in document.blocks if block.block_type == BlockType.HEADING]
    paragraphs = [
        block.text for block in document.blocks if block.block_type == BlockType.PARAGRAPH
    ]
    assert headings == ["Page Flip Document", *(title for title, _ in PAGE_SECTIONS)]
    assert sorted(paragraphs) == sorted(body for _, body in PAGE_SECTIONS)
    assert len(set(headings)) == len(headings)
    assert len(set(paragraphs)) == len(paragraphs)

    artifacts = result.export_result.artifacts
    assert {artifact.format for artifact in artifacts} == {
        ExportFormat.MARKDOWN,
        ExportFormat.DOCX,
        ExportFormat.JSON_IR,
    }
    markdown = Path(_artifact(result, ExportFormat.MARKDOWN).path).read_text(encoding="utf-8")
    assert markdown.startswith("# Page Flip Document\n")
    for title, body in PAGE_SECTIONS:
        assert markdown.count(f"## {title}") == 1
        assert markdown.count(body) == 1
    assert markdown.count("Page Flip Document") == 1

    docx_artifact = _artifact(result, ExportFormat.DOCX)
    expected_engine = "pandoc" if shutil.which("pandoc") else "python-docx"
    assert docx_artifact.engine == expected_engine
    assert docx_artifact.size_bytes > 0
    docx_text = _docx_text(docx_artifact.path)
    assert "Page Flip Document" in docx_text
    assert all(title in docx_text for title, _ in PAGE_SECTIONS)

    assert result.export_result.provenance_path is not None
    provenance = json.loads(
        Path(result.export_result.provenance_path).read_text(encoding="utf-8")
    )
    assert provenance["job_id"] == "job_page"
    assert provenance["title"] == "Page Flip Document"
    assert provenance["stats"]["blocks"] == 13
    assert provenance["stats"]["total_keyframes"] == 6
    assert provenance["stats"]["total_batches"] == 2
    assert provenance["stats"]["deduplicated_blocks"] == 2
    assert provenance["stats"]["healed_boundaries"] == 0
    assert len(provenance["blocks"]) == 13
    assert all(entry["provenance"]["frame_ids"] for entry in provenance["blocks"])

    ir = json.loads(Path(_artifact(result, ExportFormat.JSON_IR).path).read_text(encoding="utf-8"))
    assert ir["job_id"] == "job_page"
    assert ir["title"] == "Page Flip Document"
    assert len(ir["blocks"]) == 13
    assert [block["block_id"] for block in ir["blocks"]] == [
        f"blk_{index:05d}" for index in range(1, 14)
    ]


def test_page_export_python_docx_fallback_uses_no_recognizer(
    page_run: SimpleNamespace,
    tmp_path: Path,
) -> None:
    calls_before = list(page_run.recognizer.calls)
    options = ExportOptions(
        formats=[ExportFormat.DOCX],
        include_provenance_json=False,
        prefer_pandoc=False,
    )
    exported = page_run.pipeline.re_export(
        job_id="job_page",
        work_dir=page_run.work_dir,
        output_dir=tmp_path / "python-docx",
        options=options,
    )
    assert page_run.recognizer.calls == calls_before
    artifact = _artifact(SimpleNamespace(export_result=exported), ExportFormat.DOCX)
    assert artifact.engine == "python-docx"
    text = _docx_text(artifact.path)
    assert "Page Flip Document" in text
    assert all(title in text for title, _ in PAGE_SECTIONS)


# --------------------------------------------------------------------------- #
# Smooth-scroll E2E with overlapping VLM blocks
# --------------------------------------------------------------------------- #


def test_scroll_e2e_heals_boundaries_deduplicates_and_crops_assets(
    scroll_run: SimpleNamespace,
) -> None:
    result = scroll_run.result
    keyframes = result.keyframes
    document = result.document

    assert result.manifest.status == JobStatus.COMPLETED
    assert result.manifest.detected_mode.value == "scroll"
    assert len(keyframes) == 7
    assert keyframes[0].trigger_kind == FrameTriggerKind.INITIAL
    assert keyframes[-1].trigger_kind == FrameTriggerKind.FINAL
    kinds = Counter(frame.trigger_kind for frame in keyframes)
    assert kinds[FrameTriggerKind.SCROLL_STRIDE] >= 4
    assert kinds[FrameTriggerKind.SCENE_JUMP] >= 1
    stride_ys = [
        frame.virtual_y
        for frame in keyframes
        if frame.trigger_kind == FrameTriggerKind.SCROLL_STRIDE
    ]
    assert stride_ys == sorted(stride_ys)
    assert len(set(stride_ys)) == len(stride_ys)

    assert scroll_run.recognizer.calls == [f"batch_{index:04d}" for index in range(7)]
    assert len(result.batches) == 7
    for batch, frame in zip(result.batches, keyframes, strict=True):
        assert batch.frame_ids == [frame.frame_id]

    assert document.detected_mode.value == "scroll"
    assert document.total_keyframes == 7
    assert document.total_batches == 7
    assert document.healed_boundaries == 3
    assert document.deduplicated_blocks == 6
    assert document.llm_arbitrated_boundaries == 0
    assert document.warnings == []
    assert len(document.blocks) == 14
    assert [block.block_id for block in document.blocks] == [
        f"blk_{index:05d}" for index in range(1, 15)
    ]

    tables = [block for block in document.blocks if block.block_type == BlockType.TABLE]
    codes = [block for block in document.blocks if block.block_type == BlockType.CODE]
    equations = [block for block in document.blocks if block.block_type == BlockType.EQUATION]
    figures = [block for block in document.blocks if block.block_type == BlockType.FIGURE]
    assert len(tables) == len(codes) == len(equations) == len(figures) == 1
    assert tables[0].table_headers == TABLE_HEADERS
    assert tables[0].table_rows == TABLE_ROWS
    assert tables[0].truncated_top is False
    assert tables[0].truncated_bottom is False
    assert codes[0].text == CODE_TEXT
    assert codes[0].code_language == "python"
    assert equations[0].text == EQUATION_TEXT
    assert figures[0].text == "Pipeline overview"
    assert figures[0].figure_asset_path == "assets/fig_001.png"
    assert figures[0].mermaid_code == MERMAID_TEXT
    assert (scroll_run.work_dir / "assets" / "fig_001.png").is_file()
    assert (scroll_run.output_dir / "assets" / "fig_001.png").is_file()

    paragraphs = [
        block.text for block in document.blocks if block.block_type == BlockType.PARAGRAPH
    ]
    assert paragraphs == PARAGRAPHS[:8]
    assert len(set(paragraphs)) == 8
    headings = [
        (block.text, block.heading_level)
        for block in document.blocks
        if block.block_type == BlockType.HEADING
    ]
    assert headings == [("Scroll Document", 1), ("Conclusion", 2)]
    canonical = [_canonical(block) for block in document.blocks]
    assert len(canonical) == len(set(canonical)), "duplicate blocks survived stitching"

    markdown = Path(_artifact(result, ExportFormat.MARKDOWN).path).read_text(encoding="utf-8")
    assert markdown.count("| Metric | Value |") == 1
    for row in TABLE_ROWS:
        assert markdown.count(f"| {row[0]} | {row[1]} |") == 1
    assert markdown.count("def handler(request):") == 1
    assert markdown.count("payload = {") == 1
    assert markdown.count(EQUATION_TEXT) == 1
    assert markdown.count("```mermaid") == 1
    assert MERMAID_TEXT in markdown
    assert markdown.count("![Pipeline overview](assets/fig_001.png)") == 1
    for paragraph in PARAGRAPHS[:8]:
        assert markdown.count(paragraph) == 1

    docx_text = _docx_text(_artifact(result, ExportFormat.DOCX).path)
    assert "Pipeline overview" in docx_text
    assert "Latency" in docx_text
    assert "def handler(request):" in docx_text

    provenance = json.loads(
        Path(result.export_result.provenance_path).read_text(encoding="utf-8")
    )
    figure_entry = next(
        entry
        for entry in provenance["blocks"]
        if entry["block_type"] == BlockType.FIGURE.value
    )
    assert figure_entry["figure"]["asset_path"] == "assets/fig_001.png"
    assert figure_entry["figure"]["mermaid"] is True
    assert figure_entry["figure"]["bbox"] is not None

    ir = json.loads(Path(_artifact(result, ExportFormat.JSON_IR).path).read_text(encoding="utf-8"))
    assert len(ir["blocks"]) == 14

    decisions = json.loads(
        (scroll_run.work_dir / "stitch_decisions.json").read_text(encoding="utf-8")
    )
    assert len(decisions) == 6
    decision_kinds = Counter(decision["kind"] for decision in decisions)
    assert decision_kinds["healed_split"] == 3
    assert decision_kinds["exact_dedup"] == 3


def test_hybrid_video_extracts_both_page_and_scroll_triggers(
    hybrid_video: Path,
    tmp_path: Path,
) -> None:
    recognizer = ScriptedHybridRecognizer()
    pipeline = VideoScribePipeline(
        _config(),
        work_root=tmp_path / "work",
        recognizer=recognizer,
    )
    result = pipeline.extract(hybrid_video, job_id="job_hybrid", output_dir=tmp_path / "out")

    assert result.manifest.status == JobStatus.COMPLETED
    assert result.manifest.detected_mode.value == "scroll"
    assert 4 <= len(result.keyframes) <= 8
    kinds = {frame.trigger_kind for frame in result.keyframes}
    assert FrameTriggerKind.PAGE_FLIP in kinds
    assert kinds & {
        FrameTriggerKind.SCROLL_STRIDE,
        FrameTriggerKind.SCENE_JUMP,
        FrameTriggerKind.FINAL,
    }
    assert result.document.total_keyframes == len(result.keyframes)
    headings = [
        block for block in result.document.blocks if block.block_type == BlockType.HEADING
    ]
    assert len(headings) == 1
    assert headings[0].text == "Hybrid Document"
    assert result.document.total_batches == len(result.keyframes)
    assert recognizer.calls == [
        f"batch_{index:04d}" for index in range(len(result.keyframes))
    ]
    paragraphs = [
        block.text
        for block in result.document.blocks
        if block.block_type == BlockType.PARAGRAPH
    ]
    assert paragraphs == HYBRID_PARAGRAPHS[: len(result.keyframes)]
    assert result.document.deduplicated_blocks == 0
    assert len(result.document.blocks) == 1 + len(result.keyframes)

    markdown = Path(_artifact(result, ExportFormat.MARKDOWN).path).read_text(encoding="utf-8")
    assert markdown.startswith("# Hybrid Document\n")
    assert Path(_artifact(result, ExportFormat.DOCX).path).is_file()
    assert Path(result.export_result.provenance_path).is_file()


def test_templated_paragraphs_from_adjacent_batches_are_not_falsely_deduplicated() -> None:
    left_text = "Mock text for kf_00000 (batch_0000, paragraph 1) at 0.0s."
    right_text = "Mock text for kf_00001 (batch_0001, paragraph 1) at 1.5s."
    left = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text=left_text,
        provenance=ProvenanceRef(
            frame_ids=["kf_00000"],
            timestamp_start=0.0,
            timestamp_end=0.0,
            batch_id="batch_0000",
        ),
    )
    right = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text=right_text,
        provenance=ProvenanceRef(
            frame_ids=["kf_00001"],
            timestamp_start=1.5,
            timestamp_end=1.5,
            batch_id="batch_0001",
        ),
    )
    batches = [
        BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            frame_ids=["kf_00000"],
            timestamp_start=0.0,
            timestamp_end=0.0,
            blocks=[left],
            model_name="mock",
        ),
        BatchRecognitionResult(
            batch_id="batch_0001",
            batch_index=1,
            frame_ids=["kf_00001"],
            timestamp_start=1.5,
            timestamp_end=1.5,
            blocks=[right],
            model_name="mock",
        ),
    ]
    document, _ = DocumentStitcher(StitchingConfig(enable_llm_arbiter=False)).stitch(
        batches,
        job_id="job_templated",
        source_video="synthetic.mp4",
        detected_mode=MotionMode.SCROLL,
    )
    assert len(document.blocks) == 2
    assert [block.text for block in document.blocks] == [left_text, right_text]


# --------------------------------------------------------------------------- #
# Crash / resume idempotency
# --------------------------------------------------------------------------- #


def test_crash_on_batch_three_then_resume_is_idempotent(
    page_video: Path,
    tmp_path: Path,
) -> None:
    config = _config(batch_size_page=2)

    baseline_root = tmp_path / "baseline"
    baseline_recognizer = ScriptedPageRecognizer()
    baseline_pipeline = VideoScribePipeline(
        config,
        work_root=baseline_root / "work",
        recognizer=baseline_recognizer,
    )
    baseline = baseline_pipeline.extract(
        page_video,
        job_id="job_baseline",
        output_dir=baseline_root / "out",
    )
    assert baseline_recognizer.calls == ["batch_0000", "batch_0001", "batch_0002"]
    assert len(baseline.batches) == 3
    baseline_markdown = Path(
        _artifact(baseline, ExportFormat.MARKDOWN).path
    ).read_bytes()
    baseline_hash = hashlib.sha256(baseline_markdown).hexdigest()

    crash_root = tmp_path / "crash"
    flaky = FlakyPageRecognizer()
    crash_pipeline = VideoScribePipeline(
        config,
        work_root=crash_root / "work",
        recognizer=flaky,
    )
    with pytest.raises(RuntimeError, match="simulated VLM crash"):
        crash_pipeline.extract(
            page_video,
            job_id="job_resume",
            work_dir=crash_root / "work" / "job_resume",
            output_dir=crash_root / "out",
        )
    assert flaky.calls == ["batch_0000", "batch_0001", "batch_0002"]
    failed_manifest = JobStore(crash_root / "work" / "job_resume").load_manifest()
    assert failed_manifest is not None
    assert failed_manifest.status == JobStatus.FAILED
    assert failed_manifest.completed_batches == 2
    assert "simulated VLM crash" in (failed_manifest.error_message or "")

    healthy = ScriptedPageRecognizer()
    resume_pipeline = VideoScribePipeline(
        config,
        work_root=crash_root / "work",
        recognizer=healthy,
    )
    resumed = resume_pipeline.resume(
        work_dir=crash_root / "work" / "job_resume",
        output_dir=crash_root / "out",
    )
    # Batches 0 and 1 were cached before the crash: only batch 2 is re-sent.
    assert healthy.calls == ["batch_0002"]
    assert len(resumed.batches) == 3
    assert resumed.manifest.status == JobStatus.COMPLETED
    assert resumed.manifest.error_message is None
    assert resumed.document.blocks == baseline.document.blocks
    resumed_markdown = Path(_artifact(resumed, ExportFormat.MARKDOWN).path).read_bytes()
    assert hashlib.sha256(resumed_markdown).hexdigest() == baseline_hash
    assert resumed_markdown == baseline_markdown


# --------------------------------------------------------------------------- #
# Offline re-export
# --------------------------------------------------------------------------- #


def test_offline_reexport_switches_diagram_mode_without_recognition(
    scroll_run: SimpleNamespace,
    tmp_path: Path,
) -> None:
    exploding = ExplodingRecognizer()
    pipeline = VideoScribePipeline(
        _config(),
        work_root=scroll_run.work_root,
        recognizer=exploding,
    )
    rendered: dict[DiagramMode, str] = {}
    for mode in (DiagramMode.CROP, DiagramMode.MERMAID, DiagramMode.HYBRID):
        exported = pipeline.re_export(
            job_id="job_scroll",
            work_dir=scroll_run.work_dir,
            output_dir=tmp_path / mode.value,
            options=ExportOptions(
                formats=[ExportFormat.MARKDOWN],
                diagram_mode=mode,
                include_provenance_json=False,
            ),
        )
        rendered[mode] = Path(exported.artifacts[0].path).read_text(encoding="utf-8")

    assert exploding.calls == []
    assert "![Pipeline overview](assets/fig_001.png)" in rendered[DiagramMode.CROP]
    assert "```mermaid" not in rendered[DiagramMode.CROP]
    assert "```mermaid" in rendered[DiagramMode.MERMAID]
    assert "![Pipeline overview](assets/fig_001.png)" not in rendered[DiagramMode.MERMAID]
    assert "```mermaid" in rendered[DiagramMode.HYBRID]
    assert "![Pipeline overview](assets/fig_001.png)" in rendered[DiagramMode.HYBRID]
    for mode, markdown in rendered.items():
        assert TABLE_ROWS[2][0] in markdown, f"{mode} lost healed table content"
        assert CODE_TEXT.splitlines()[0] in markdown, f"{mode} lost healed code"
        assert (tmp_path / mode.value / "assets" / "fig_001.png").is_file()


# --------------------------------------------------------------------------- #
# Streaming memory ceiling
# --------------------------------------------------------------------------- #


def test_streaming_extraction_stays_below_memory_ceiling(
    page_video: Path,
    tmp_path: Path,
) -> None:
    """Measure streaming extraction peak RSS in a clean child process.

    Running in an isolated interpreter prevents cumulative glibc malloc arena
    retention from 1,400+ prior pytest tests from inflating baseline RSS while
    keeping the strict 300 MB streaming ceiling unchanged.
    """
    cfg_path = tmp_path / "memory_cfg.json"
    cfg_path.write_text(_config().model_dump_json(), encoding="utf-8")
    out_meta = tmp_path / "memory_result.json"

    worker_script = "\n".join(
        [
            "import json, sys, psutil",
            "from pathlib import Path",
            "from video_scribe.config import AppConfig",
            "from video_scribe.pipeline import VideoScribePipeline",
            "from video_scribe.recognition.base import MockRecognizer",
            "cfg = AppConfig.model_validate_json(",
            "    Path(sys.argv[1]).read_text(encoding='utf-8')",
            ")",
            "video = Path(sys.argv[2])",
            "root = Path(sys.argv[3])",
            "meta_path = Path(sys.argv[4])",
            "proc = psutil.Process()",
            "peak = proc.memory_info().rss",
            "pipeline = VideoScribePipeline(",
            "    cfg, work_root=root / 'work', recognizer=MockRecognizer()",
            ")",
            "res = pipeline.extract(",
            "    video,",
            "    job_id='job_memory',",
            "    work_dir=root / 'work' / 'job_memory',",
            "    output_dir=root / 'out',",
            ")",
            "peak = max(peak, proc.memory_info().rss)",
            "payload = {",
            "    'status': res.manifest.status.value,",
            "    'keyframes': len(res.keyframes),",
            "    'child_peak_rss': peak,",
            "}",
            "meta_path.write_text(json.dumps(payload), encoding='utf-8')",
        ]
    )

    env = os.environ.copy()
    env["VIDEO_SCRIBE_NO_STUDIO_FALLBACK"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            worker_script,
            str(cfg_path),
            str(page_video),
            str(tmp_path),
            str(out_meta),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )

    peak_rss = 0
    stop = threading.Event()

    def sample() -> None:
        nonlocal peak_rss
        try:
            child_ps = psutil.Process(proc.pid)
        except psutil.Error:
            return
        while not stop.is_set():
            try:
                peak_rss = max(peak_rss, child_ps.memory_info().rss)
            except psutil.Error:
                break
            stop.wait(0.01)

    sampler = threading.Thread(target=sample, name="rss-sampler", daemon=True)
    sampler.start()
    try:
        stdout, stderr = proc.communicate(timeout=120)
    finally:
        stop.set()
        sampler.join(timeout=5.0)
        time.sleep(0.01)

    assert not sampler.is_alive()
    assert proc.returncode == 0, f"child failed (rc={proc.returncode}): {stderr or stdout}"
    meta = json.loads(out_meta.read_text(encoding="utf-8"))
    peak_rss = max(peak_rss, int(meta["child_peak_rss"]))

    assert meta["status"] == JobStatus.COMPLETED.value
    assert meta["keyframes"] == 6
    assert peak_rss > 0
    assert peak_rss < 300 * 1024 * 1024, f"peak RSS {peak_rss / 1024 / 1024:.1f} MB >= 300 MB"


# --------------------------------------------------------------------------- #
# Offline scan -> external batch import loop
# --------------------------------------------------------------------------- #


def test_offline_scan_and_import_batches_without_vlm(page_video: Path, tmp_path: Path) -> None:
    config = _config().model_copy(
        update={
            "export": ExportConfig(
                formats=[ExportFormat.MARKDOWN],
                include_provenance_json=False,
            )
        }
    )
    work_root = tmp_path / "work"
    work_dir = work_root / "job_offline"
    pipeline = VideoScribePipeline(config, work_root=work_root)

    scan = pipeline.scan(
        page_video,
        job_id="job_offline",
        mode=MotionMode.PAGE_FLIP,
        work_dir=work_dir,
    )
    assert scan.job_id == "job_offline"
    assert scan.manifest.current_stage == StageName.EXTRACT_FRAMES
    assert scan.manifest.status == JobStatus.PAUSED
    assert scan.manifest.detected_mode == MotionMode.PAGE_FLIP
    assert len(scan.keyframes) == 6
    assert scan.manifest.total_keyframes == 6
    assert scan.plan_path == work_dir / "batches_plan.json"

    plan = json.loads(scan.plan_path.read_text(encoding="utf-8"))
    assert plan["job_id"] == "job_offline"
    assert plan["source_video"] == str(page_video)
    assert plan["detected_mode"] == "page"
    assert plan["total_keyframes"] == 6
    assert [batch["batch_index"] for batch in plan["batches"]] == [0, 1]
    flattened = [frame_id for batch in plan["batches"] for frame_id in batch["frame_ids"]]
    assert flattened == [record.frame_id for record in scan.keyframes]
    for batch in plan["batches"]:
        assert len(batch["frame_ids"]) == 3
        assert all(Path(path).is_file() for path in batch["image_paths"])

    rescan = pipeline.scan(
        page_video,
        job_id="job_offline",
        mode=MotionMode.PAGE_FLIP,
        work_dir=work_dir,
    )
    assert [record.frame_id for record in rescan.keyframes] == [
        record.frame_id for record in scan.keyframes
    ]
    assert json.loads(rescan.plan_path.read_text(encoding="utf-8"))["batches"] == plan["batches"]

    keyframes = {record.frame_id: record for record in scan.keyframes}
    external = tmp_path / "external_batches"
    external.mkdir()
    for batch in plan["batches"]:
        frames = tuple(keyframes[frame_id] for frame_id in batch["frame_ids"])
        blocks = []
        if batch["batch_index"] == 0:
            blocks.append(
                _block(
                    BlockType.HEADING,
                    batch_id=batch["batch_id"],
                    frame=frames[0],
                    text="Offline Import",
                    heading_level=1,
                )
            )
        for offset, frame in enumerate(frames):
            blocks.append(
                _block(
                    BlockType.PARAGRAPH,
                    batch_id=batch["batch_id"],
                    frame=frame,
                    text=f"External paragraph {batch['batch_index']}-{offset}.",
                )
            )
        result = _result(
            batch_id=batch["batch_id"],
            batch_index=batch["batch_index"],
            keyframes=frames,
            blocks=blocks,
            model_name="external-json",
        )
        (external / f"{batch['batch_id']}.json").write_text(
            result.model_dump_json(indent=2), encoding="utf-8"
        )

    output_dir = tmp_path / "out"
    imported = pipeline.import_batches(
        external,
        job_id="job_offline",
        output_dir=output_dir,
    )
    assert isinstance(imported, PipelineResult)
    assert imported.manifest.current_stage == StageName.DONE
    assert imported.manifest.status == JobStatus.COMPLETED
    assert imported.manifest.total_batches == 2
    assert imported.manifest.completed_batches == 2
    imported_texts = {block.text for block in imported.document.blocks}
    assert "External paragraph 0-0." in imported_texts
    assert "External paragraph 1-2." in imported_texts
    markdown_artifact = _artifact(imported, ExportFormat.MARKDOWN)
    markdown_path = Path(markdown_artifact.path)
    assert markdown_path.is_file()
    assert "External paragraph 0-0." in markdown_path.read_text(encoding="utf-8")

    store = JobStore(work_dir)
    manifest = store.load_manifest()
    assert manifest is not None
    store.update_manifest(
        video_meta=manifest.video_meta.model_copy(update={"path": str(tmp_path / "gone.mp4")})
    )

    replacement = tmp_path / "replacement.json"
    first_batch = plan["batches"][0]
    replacement.write_text(
        json.dumps(
            {
                "batches": [
                    {
                        "batch_id": "batch_0000",
                        "batch_index": 0,
                        "frame_ids": first_batch["frame_ids"],
                        "timestamp_start": first_batch["timestamps_sec"][0],
                        "timestamp_end": first_batch["timestamps_sec"][-1],
                        "blocks": [
                            {
                                "block_type": "paragraph",
                                "text": "Freshly imported paragraph.",
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    refreshed = pipeline.import_batches(
        replacement,
        job_id="job_offline",
        output_dir=output_dir,
    )
    assert isinstance(refreshed, PipelineResult)
    assert refreshed.manifest.current_stage == StageName.DONE
    assert {block.text for block in refreshed.document.blocks} == {"Freshly imported paragraph."}
    stored = store.load_merged_document()
    assert stored is not None
    assert {block.text for block in stored.blocks} == {"Freshly imported paragraph."}
    refreshed_markdown = Path(_artifact(refreshed, ExportFormat.MARKDOWN).path)
    refreshed_text = refreshed_markdown.read_text(encoding="utf-8")
    assert "Freshly imported paragraph." in refreshed_text
    assert "External paragraph" not in refreshed_text

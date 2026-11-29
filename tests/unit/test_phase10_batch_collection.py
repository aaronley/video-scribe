"""Unit tests for Phase 10 multi-source batch extraction, TOC export, and subtitle alignment."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from typer.testing import CliRunner

from video_scribe.batch import (
    COLLECTION_MANIFEST_SCHEMA,
    COLLECTION_PROVENANCE_SCHEMA,
    CompletedSourceEntry,
    discover_batch_items,
    merge_collection_documents,
)
from video_scribe.cli import app
from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.export import export_document
from video_scribe.export.markdown import render_markdown
from video_scribe.ingest.subtitles import (
    SubtitleCue,
    align_subtitles_to_document,
    discover_sidecar_subtitles,
    load_subtitles,
    parse_srt,
    parse_vtt,
    parse_whisper_json,
    transcribe_video_audio,
)
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode


def _make_png(path: Path, color: tuple[int, int, int], label: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 200), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 300, 180], fill=(248, 248, 246), outline=(40, 40, 40), width=2)
    draw.text((36, 40), label, fill=(20, 20, 20))
    img.save(path, format="PNG")
    return path


def _make_tiny_mp4(path: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed on PATH")
    path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=320x200:r=2:d=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")[:400]
    return path


class _CountingBatchRecognizer:
    """Deterministic recognizer counting calls per batch across mixed video/photo jobs."""

    def __init__(self) -> None:
        self.call_count = 0
        self.seen_frames: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        del anchor
        self.call_count += 1
        fids = [kf.frame_id for kf in keyframes]
        self.seen_frames.extend(fids)
        ts = [kf.timestamp_sec for kf in keyframes]
        t0 = min(ts) if ts else 0.0
        t1 = max(ts) if ts else 0.0
        prov = ProvenanceRef(
            frame_ids=fids,
            timestamp_start=t0,
            timestamp_end=t1,
            batch_id=batch_id,
        )
        blocks = [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text=f"Section {batch_index + 1}",
                provenance=prov,
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=f"Extracted content from {fids[0]} covering key technical details.",
                provenance=prov,
            ),
        ]
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=fids,
            timestamp_start=t0,
            timestamp_end=t1,
            blocks=blocks,
            model_name="mock-phase10",
        )


class TestDiscovery:
    def test_mixed_natural_ordering_and_ignores_hidden_artifacts(self, tmp_path: Path) -> None:
        root = tmp_path / "course"
        root.mkdir()
        (root / "01_intro.mp4").write_bytes(b"vid1")
        (root / "10_summary.mp4").write_bytes(b"vid10")
        _make_png(root / "2_slides" / "p1.png", (230, 230, 240), "slide 1")
        _make_png(root / "03_charts" / "p1.png", (230, 240, 230), "chart 1")
        # Hidden and artifact dirs must be ignored
        _make_png(root / ".hidden" / "x.png", (200, 200, 200), "hidden")
        _make_png(root / "output" / "o.png", (200, 200, 200), "output")
        _make_png(root / "assets" / "a.png", (200, 200, 200), "asset")

        items = discover_batch_items(root, recursive=False)
        assert [it.rel_path for it in items] == [
            "01_intro.mp4",
            "2_slides",
            "03_charts",
            "10_summary.mp4",
        ]
        assert [it.kind for it in items] == ["video", "image_dir", "image_dir", "video"]
        assert [it.chapter_title for it in items] == [
            "01 intro",
            "2 slides",
            "03 charts",
            "10 summary",
        ]
        assert len({it.child_job_id for it in items}) == 4

    def test_recursive_discovery_handles_root_loose_images_and_nested_dirs(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "nested"
        _make_png(root / "00_cover.png", (240, 240, 240), "cover")
        (root / "ch01" / "01_lecture.mp4").parent.mkdir(parents=True, exist_ok=True)
        (root / "ch01" / "01_lecture.mp4").write_bytes(b"mp4data")
        _make_png(root / "ch02" / "photos" / "p1.png", (235, 235, 245), "p1")

        items = discover_batch_items(root, recursive=True)
        assert [(it.kind, it.rel_path) for it in items] == [
            ("image_files", "."),
            ("video", "ch01/01_lecture.mp4"),
            ("image_dir", "ch02/photos"),
        ]
        assert len({it.child_job_id for it in items}) == 3

    def test_empty_directory_raises(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(ValueError, match="No supported videos or image directories"):
            discover_batch_items(empty)


class TestSubtitlesAndAlignment:
    def test_parsers_srt_vtt_whisper_and_sidecar_discovery(self, tmp_path: Path) -> None:
        srt_text = (
            "\ufeff1\n00:00:01,500 --> 00:00:04,250\n"
            "<i>First line</i>\nsecond line with x < y and y > z\n\n"
            "2\n00:00:05,000 --> 00:00:07,000\nSecond cue\n"
        )
        srt_cues = parse_srt(srt_text)
        assert len(srt_cues) == 2
        assert srt_cues[0] == SubtitleCue(1.5, 4.25, "First line second line with x < y and y > z")

        vtt_text = (
            "\ufeffWEBVTT\n\n"
            "STYLE\n::cue { color: white; }\n\n"
            "REGION\nid:r1\nwidth:40%\n\n"
            "NOTE skip this comment\n\n"
            "00:02.000 --> 00:05.500 align:start position:10%\n"
            "<v Lecturer>Check <00:03.000>condition x < y and y > z</v>\n"
        )
        vtt_cues = parse_vtt(vtt_text)
        assert len(vtt_cues) == 1
        assert vtt_cues[0] == SubtitleCue(2.0, 5.5, "Check condition x < y and y > z")

        whisper_json = json.dumps(
            {
                "segments": [
                    {"start": 1.0, "end": 3.5, "text": "  Alpha insight.  "},
                    "ignored-non-dict",
                    {"start": 4.0, "end": 6.0, "text": "Beta insight."},
                ]
            }
        )
        json_cues = parse_whisper_json(whisper_json)
        assert len(json_cues) == 2
        assert json_cues[0].text == "Alpha insight."

        # Sidecar priority (.srt preferred over .zh.srt)
        vid = tmp_path / "lesson.mp4"
        vid.write_bytes(b"video")
        zh_srt = tmp_path / "lesson.zh.srt"
        zh_srt.write_text(srt_text, encoding="utf-8")
        assert discover_sidecar_subtitles(vid) == zh_srt.resolve()

        main_srt = tmp_path / "lesson.srt"
        main_srt.write_text(srt_text, encoding="utf-8")
        assert discover_sidecar_subtitles(vid) == main_srt.resolve()
        assert len(load_subtitles(main_srt)) == 2

    def test_transcribe_video_audio_caches_by_sha_model_and_language(self, tmp_path: Path) -> None:
        vid = tmp_path / "clip.mp4"
        vid.write_bytes(b"fake-video-payload-123456")
        calls: list[str] = []

        def _fake_asr(path: Path, model: str) -> list[SubtitleCue]:
            calls.append(f"{path.name}:{model}")
            return [SubtitleCue(1.0, 3.0, "Spoken explanation")]

        cues1, cached1 = transcribe_video_audio(
            vid,
            cache_dir=tmp_path / "cache",
            base_url="http://127.0.0.1:8000/v1",
            model="whisper-1",
            language="zh",
            transcriber_fn=_fake_asr,
        )
        assert cached1 is False
        assert len(cues1) == 1
        assert len(calls) == 1

        # Second call hits disk cache with 0 ASR invocations
        cues2, cached2 = transcribe_video_audio(
            vid,
            cache_dir=tmp_path / "cache",
            base_url="http://127.0.0.1:8000/v1",
            model="whisper-1",
            language="zh",
            transcriber_fn=_fake_asr,
        )
        assert cached2 is True
        assert cues2 == cues1
        assert len(calls) == 1

        # Changing language invalidates cache
        _cues3, cached3 = transcribe_video_audio(
            vid,
            cache_dir=tmp_path / "cache",
            base_url="http://127.0.0.1:8000/v1",
            model="whisper-1",
            language="en",
            transcriber_fn=_fake_asr,
        )
        assert cached3 is False
        assert len(calls) == 2

    def test_align_subtitles_filters_redundant_and_preserves_trailing_cues(self) -> None:
        p1 = ProvenanceRef(frame_ids=["kf_0001"], timestamp_start=0.0, timestamp_end=5.0)
        p2 = ProvenanceRef(frame_ids=["kf_0002"], timestamp_start=10.0, timestamp_end=15.0)
        doc = MergedDocument(
            job_id="j1",
            title="Demo",
            source_video="demo.mp4",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text="Intro Slide",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.PARAGRAPH,
                    text="Memory stays constant across hours of recording.",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00003",
                    block_type=BlockType.PARAGRAPH,
                    text="Checkpoint saves SQLite rows atomically.",
                    provenance=p2,
                ),
            ],
        )
        cues = [
            # Redundant with heading/paragraph in slot 0 -> must be filtered
            SubtitleCue(1.0, 2.0, "Intro Slide"),
            # Valuable lecturer side-note in slot 0 -> attached after blk_00002
            SubtitleCue(2.5, 4.5, "In practice we cap the sliding buffer at 480px."),
            # Trailing cue far past last block timestamp -> still attached to final slot
            SubtitleCue(90.0, 95.0, "Remember to back up your work directory before upgrading."),
        ]
        aligned, added = align_subtitles_to_document(doc, cues)
        assert added == 2
        # Original doc untouched
        assert len(doc.blocks) == 3
        assert len(aligned.blocks) == 5
        assert aligned.blocks[2].block_type == BlockType.FOOTNOTE
        assert "[讲师补充 00:02.5–00:04.5]" in aligned.blocks[2].text
        assert aligned.blocks[4].block_type == BlockType.FOOTNOTE
        assert "[讲师补充 01:30.0–01:35.0]" in aligned.blocks[4].text


class TestMergeAndTocExport:
    def test_merge_collection_avoids_asset_and_id_collisions_and_renders_toc(
        self, tmp_path: Path
    ) -> None:
        a1 = tmp_path / "c1_assets"
        a2 = tmp_path / "c2_assets"
        _make_png(a1 / "fig_001.png", (255, 200, 200), "fig ch1")
        _make_png(a2 / "fig_001.png", (200, 255, 200), "fig ch2")

        items = discover_batch_items(
            tmp_path / "src" if False else _prepare_dummy_src(tmp_path / "src")
        )
        d1 = MergedDocument(
            job_id=items[0].child_job_id,
            title="Ch1",
            source_video=str(items[0].source_path),
            detected_mode=MotionMode.PAGE_FLIP,
            total_keyframes=1,
            total_batches=1,
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text="Overview [v1]",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_0001"], timestamp_start=0.0, timestamp_end=2.0, batch_id="b0"
                    ),
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.FIGURE,
                    text="Arch Diagram",
                    figure_asset_path="assets/fig_001.png",
                    figure_frame_id="kf_0001",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_0001"], timestamp_start=1.0, timestamp_end=2.0, batch_id="b0"
                    ),
                ),
                DocumentBlock(
                    block_id="blk_00003",
                    block_type=BlockType.FOOTNOTE,
                    text="First chapter note",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_0001"], timestamp_start=2.0, timestamp_end=2.0, batch_id="b0"
                    ),
                ),
            ],
        )
        d2 = MergedDocument(
            job_id=items[1].child_job_id,
            title="Ch2",
            source_video=str(items[1].source_path),
            detected_mode=MotionMode.PAGE_FLIP,
            total_keyframes=1,
            total_batches=1,
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.PARAGRAPH,
                    text="See details[^1].",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_0001"], timestamp_start=0.0, timestamp_end=1.0, batch_id="b0"
                    ),
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.FIGURE,
                    text="Second Diagram",
                    figure_asset_path="assets/fig_001.png",
                    figure_frame_id="kf_0001",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_0001"], timestamp_start=1.0, timestamp_end=1.0, batch_id="b0"
                    ),
                ),
                DocumentBlock(
                    block_id="blk_00003",
                    block_type=BlockType.FOOTNOTE,
                    text="Second chapter note",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_0001"], timestamp_start=1.0, timestamp_end=1.0, batch_id="b0"
                    ),
                ),
            ],
        )
        kf1 = KeyframeRecord(
            frame_id="kf_0001",
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.INITIAL,
            width=320,
            height=200,
            image_path=str(a1 / "fig_001.png"),
        )
        kf2 = KeyframeRecord(
            frame_id="kf_0001",
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.INITIAL,
            width=320,
            height=200,
            image_path=str(a2 / "fig_001.png"),
        )
        merged_assets = tmp_path / "merged_assets"
        merged_doc, merged_kfs, _decs, prov_payload = merge_collection_documents(
            collection_id="col_test",
            title="Unified Course",
            root_dir=tmp_path / "src",
            entries=[
                CompletedSourceEntry(items[0], items[0].child_job_id, d1, [kf1], [], a1),
                CompletedSourceEntry(items[1], items[1].child_job_id, d2, [kf2], [], a2),
            ],
            merged_assets_dir=merged_assets,
        )
        assert [kf.frame_id for kf in merged_kfs] == ["s001_kf_0001", "s002_kf_0001"]
        assert merged_kfs[1].timestamp_sec > merged_kfs[0].timestamp_sec
        figs = [b for b in merged_doc.blocks if b.block_type == BlockType.FIGURE]
        assert [f.figure_asset_path for f in figs] == [
            "assets/s001_fig_001.png",
            "assets/s002_fig_001.png",
        ]
        assert (merged_assets / "s001_fig_001.png").is_file()
        assert (merged_assets / "s002_fig_001.png").is_file()
        # Chapter 2 footnote ref shifted from [^1] -> [^2]
        paras = [b for b in merged_doc.blocks if b.block_type == BlockType.PARAGRAPH]
        assert "[^2]" in paras[0].text
        assert prov_payload["schema_version"] == COLLECTION_PROVENANCE_SCHEMA
        assert len(prov_payload["blocks"]) == len(merged_doc.blocks)

        # Markdown TOC rendering vs default no-TOC
        md_no_toc, _ = render_markdown(merged_doc, ExportOptions())
        assert "## Table of Contents" not in md_no_toc
        md_toc, _ = render_markdown(merged_doc, ExportOptions(), include_toc=True)
        assert "## Table of Contents" in md_toc
        assert r"[Overview \[v1\]](#overview-v1)" in md_toc

        # Unified export (Markdown + python-docx fallback) with TOC
        exp = export_document(
            merged_doc,
            tmp_path / "out",
            ExportOptions(formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX], prefer_pandoc=False),
            source_assets_dir=merged_assets,
            include_toc=True,
        )
        assert len(exp.artifacts) == 2


def _prepare_dummy_src(src_dir: Path) -> Path:
    src_dir.mkdir(parents=True, exist_ok=True)
    _make_png(src_dir / "01_part" / "p1.png", (240, 240, 240), "p1")
    _make_png(src_dir / "02_part" / "p1.png", (230, 240, 240), "p2")
    return src_dir


class TestEndToEndBatchExtractAndCLI:
    def test_batch_extract_mixed_video_and_photos_resumes_zero_vlm_calls(
        self, tmp_path: Path
    ) -> None:
        collection_dir = tmp_path / "collection"
        _make_tiny_mp4(collection_dir / "01_lecture.mp4")
        (collection_dir / "01_lecture.srt").write_text(
            "1\n00:00:00,200 --> 00:00:01,500\nExtra spoken tip from instructor.\n",
            encoding="utf-8",
        )
        _make_png(collection_dir / "02_handout" / "page_1.png", (240, 240, 250), "Handout 1")
        _make_png(collection_dir / "03_appendix" / "page_1.png", (250, 240, 240), "Appendix 1")

        config = AppConfig(
            ingest=IngestConfig(
                scan_fps=2.0,
                scan_width=320,
                roi_sample_frames=5,
                photo_dewarp="off",
                photo_enhance="off",
            ),
            recognition=RecognitionConfig(
                batch_size_page=2,
                batch_size_scroll=2,
                concurrency=1,
            ),
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(
                formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX, ExportFormat.JSON_IR],
                prefer_pandoc=False,
            ),
        )
        recognizer = _CountingBatchRecognizer()
        pipeline = VideoScribePipeline(
            config,
            work_root=tmp_path / "work",
            recognizer=recognizer,
        )
        res1 = pipeline.batch_extract(
            collection_dir,
            collection_id="my_course",
            title="My Course Notes",
            subtitles="auto",
            include_toc=True,
            generate_report=True,
            report_locale="zh",
        )
        first_calls = recognizer.call_count
        assert first_calls == 3
        assert len(res1.items) == 3
        assert all(it.status == "done" for it in res1.items)
        assert res1.items[0].subtitle_footnotes_added == 1
        assert res1.provenance_path.is_file()
        assert res1.report_artifact is not None and res1.report_artifact.path.is_file()
        manifest_data = json.loads(res1.manifest_path.read_text(encoding="utf-8"))
        assert manifest_data["schema_version"] == COLLECTION_MANIFEST_SCHEMA

        md_artifact = next(
            a for a in res1.export_result.artifacts if a.format == ExportFormat.MARKDOWN
        )
        md_text = Path(md_artifact.path).read_text(encoding="utf-8")
        assert "## 目录" in md_text or "## Table of Contents" in md_text
        assert "Extra spoken tip from instructor." in md_text

        # Resume with same collection_id and subtitles="off": 0 VLM calls & footnote omitted!
        res2 = pipeline.batch_extract(
            collection_dir,
            collection_id="my_course",
            title="My Course Notes",
            subtitles="off",
            include_toc=True,
            generate_report=False,
        )
        assert recognizer.call_count == first_calls  # ZERO duplicate VLM calls!
        assert res2.items[0].subtitle_footnotes_added == 0
        md_artifact2 = next(
            a for a in res2.export_result.artifacts if a.format == ExportFormat.MARKDOWN
        )
        assert "Extra spoken tip from instructor." not in Path(md_artifact2.path).read_text(
            encoding="utf-8"
        )

    def test_cli_batch_extract_validation_and_help(self, tmp_path: Path) -> None:
        runner = CliRunner()
        res_help = runner.invoke(
            app,
            ["batch-extract", "--help"],
            env={"COLUMNS": "160", "NO_COLOR": "1"},
        )
        assert res_help.exit_code == 0
        plain_help = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res_help.output)
        assert "--subtitles" in plain_help
        assert "--asr-model" in plain_help
        assert "--continue-on-error" in plain_help

        dummy_dir = tmp_path / "d"
        dummy_dir.mkdir()
        bad_sub = runner.invoke(app, ["batch-extract", str(dummy_dir), "--subtitles", "invalid"])
        assert bad_sub.exit_code == 2
        bad_fmt = runner.invoke(app, ["batch-extract", str(dummy_dir), "-f", "epub"])
        assert bad_fmt.exit_code == 2

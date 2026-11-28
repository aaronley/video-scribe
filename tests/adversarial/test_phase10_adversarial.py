"""Adversarial regression tests for Phase 10 contract invariants (Hydrogen P0/P1 suite)."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from video_scribe.batch import (
    CompletedSourceEntry,
    discover_batch_items,
    merge_collection_documents,
)
from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.export import docx as docx_mod
from video_scribe.export import export_document
from video_scribe.export.report import build_report_payload
from video_scribe.ingest.subtitles import parse_vtt, transcribe_video_audio
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord


def _make_png(path: Path, label: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 200), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.text((20, 30), label, fill=(20, 20, 20))
    img.save(path, format="PNG")
    return path


class _FlakyRecognizer:
    """Fails once on a configured target folder, counts total calls otherwise."""

    def __init__(self, *, fail_on_call: int | None = None, always_fail: bool = False) -> None:
        self.calls = 0
        self.fail_on_call = fail_on_call
        self.always_fail = always_fail

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        del anchor
        self.calls += 1
        if self.always_fail or (self.fail_on_call is not None and self.calls == self.fail_on_call):
            raise RuntimeError("Simulated VLM failure with secret sk-live-SUPERSECRETKEY12345")
        fids = [kf.frame_id for kf in keyframes]
        prov = ProvenanceRef(
            frame_ids=fids, timestamp_start=0.0, timestamp_end=1.0, batch_id=batch_id
        )
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=fids,
            timestamp_start=0.0,
            timestamp_end=1.0,
            blocks=[
                DocumentBlock(
                    block_type=BlockType.PARAGRAPH,
                    text=f"Body for batch {batch_index} ({fids[0]})",
                    provenance=prov,
                )
            ],
            model_name="mock-flaky",
        )


class TestDocxTocDuplicationGuard:
    """Hydrogen P0-1 regression: Pandoc must never receive Markdown that already contains a TOC."""

    def test_pandoc_receives_dedicated_toc_free_input_and_toc_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        doc = MergedDocument(
            job_id="col_toc",
            title="Collection Title",
            source_video="col",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text="Collection Title",
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    text="Chapter One",
                ),
                DocumentBlock(
                    block_id="blk_00003", block_type=BlockType.PARAGRAPH, text="Hello body."
                ),
            ],
        )
        captured: dict[str, Any] = {}

        def _fake_run_pandoc(
            pandoc: str,
            markdown_path: Path,
            target: Path,
            output: Path,
            options: ExportOptions,
            warnings: list[str],
            *,
            include_toc: bool = False,
        ) -> bool:
            del pandoc, output, options, warnings
            captured["include_toc"] = include_toc
            captured["pandoc_input_text"] = markdown_path.read_text(encoding="utf-8")
            captured["pandoc_input_name"] = markdown_path.name
            target.write_bytes(b"PK\x03\x04dummy-docx")
            return True

        monkeypatch.setattr(docx_mod, "_pandoc_executable", lambda: "pandoc")
        monkeypatch.setattr(docx_mod, "_run_pandoc", _fake_run_pandoc)
        monkeypatch.setattr(docx_mod, "_apply_markdown_docx_styles", lambda _p: None)

        res = export_document(
            doc,
            tmp_path / "out",
            ExportOptions(formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX], prefer_pandoc=True),
            include_toc=True,
        )
        md_art = next(a for a in res.artifacts if a.format == ExportFormat.MARKDOWN)
        assert "## Table of Contents" in Path(md_art.path).read_text(encoding="utf-8")
        # Pandoc got include_toc=True AND a dedicated input WITHOUT the static Markdown TOC!
        assert captured["include_toc"] is True
        assert captured["pandoc_input_name"].endswith(".pandoc-input.md")
        assert "## Table of Contents" not in captured["pandoc_input_text"]
        assert "## 目录" not in captured["pandoc_input_text"]


class TestChildJobIdAndResumeAdversarial:
    """Hydrogen P0-2, P0-3, P0-4, P1-2 regressions."""

    def test_inserting_non_ascii_chapter_at_front_does_not_overwrite_prior_items(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "docs_cn"
        _make_png(root / "01_第一章" / "p1.png", "ch1")
        _make_png(root / "02_第二章" / "p1.png", "ch2")

        cfg = AppConfig(
            ingest=IngestConfig(photo_dewarp="off", photo_enhance="off"),
            recognition=RecognitionConfig(batch_size_page=2, concurrency=1),
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(formats=[ExportFormat.MARKDOWN]),
        )
        rec = _FlakyRecognizer()
        pipe = VideoScribePipeline(cfg, work_root=tmp_path / "work", recognizer=rec)

        res1 = pipe.batch_extract(root, collection_id="cn_book", generate_report=False)
        assert rec.calls == 2
        ids_before = {it.rel_path: it.child_job_id for it in res1.items}

        # Insert a NEW non-ASCII chapter at index 0!
        _make_png(root / "00_序言" / "p1.png", "preface")
        res2 = pipe.batch_extract(root, collection_id="cn_book", generate_report=False)
        # Only the 1 new chapter should invoke the recognizer; prior 2 chapters reused cleanly!
        assert rec.calls == 3
        assert len(res2.items) == 3
        assert res2.items[0].rel_path == "00_序言"
        ids_after = {it.rel_path: it.child_job_id for it in res2.items}
        assert ids_after["01_第一章"] == ids_before["01_第一章"]
        assert ids_after["02_第二章"] == ids_before["02_第二章"]
        assert ids_after["00_序言"] not in set(ids_before.values())

    def test_partial_failure_resume_continue_on_error_and_root_mismatch(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "col"
        _make_png(root / "01_a" / "p1.png", "a")
        _make_png(root / "02_b" / "p1.png", "b")
        _make_png(root / "03_c" / "p1.png", "c")

        cfg = AppConfig(
            ingest=IngestConfig(photo_dewarp="off", photo_enhance="off"),
            recognition=RecognitionConfig(batch_size_page=2, concurrency=1),
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(formats=[ExportFormat.MARKDOWN]),
        )
        # Fail on call 2 (item 2) with secret in exception -> redacted in manifest!
        flaky = _FlakyRecognizer(fail_on_call=2)
        pipe = VideoScribePipeline(
            cfg.model_copy(
                update={
                    "recognition": cfg.recognition.model_copy(
                        update={"api_key": "sk-live-SUPERSECRETKEY12345"}
                    )
                }
            ),
            work_root=tmp_path / "work",
            recognizer=flaky,
        )
        with pytest.raises(RuntimeError, match="Simulated VLM failure"):
            pipe.batch_extract(root, collection_id="resume_col", generate_report=False)

        manifest_text = (tmp_path / "work" / "resume_col" / "batch_manifest.json").read_text(
            encoding="utf-8"
        )
        assert "sk-live-SUPERSECRETKEY12345" not in manifest_text
        assert "[REDACTED]" in manifest_text
        manifest_obj = json.loads(manifest_text)
        assert [it["status"] for it in manifest_obj["items"]] == ["done", "failed", "pending"]

        # Re-run: item 1 skipped (0 calls), items 2 & 3 succeed -> total 4 calls (1+1fail+1+1)
        res = pipe.batch_extract(root, collection_id="resume_col", generate_report=False)
        assert flaky.calls == 4
        assert [it.status for it in res.items] == ["done", "done", "done"]

        # Changing photo_enhance option invalidates extract_options_fingerprint -> re-runs cleanly
        pipe.batch_extract(
            root, collection_id="resume_col", photo_enhance="on", generate_report=False
        )
        assert flaky.calls == 7

        # Re-using same collection_id against a DIFFERENT root_dir raises PipelineError
        other_root = tmp_path / "other"
        _make_png(other_root / "01_x" / "p1.png", "x")
        with pytest.raises(PipelineError, match="different collection root"):
            pipe.batch_extract(other_root, collection_id="resume_col", generate_report=False)

        # continue_on_error isolates item 2 failure and still merges items 1 & 3
        flaky2 = _FlakyRecognizer(fail_on_call=2)
        pipe2 = VideoScribePipeline(cfg, work_root=tmp_path / "work2", recognizer=flaky2)
        partial = pipe2.batch_extract(
            root, collection_id="partial_col", continue_on_error=True, generate_report=False
        )
        assert [it.status for it in partial.items] == ["done", "failed", "done"]
        assert len(partial.warnings) >= 1

        # All items failing even with continue_on_error raises PipelineError
        always_bad = _FlakyRecognizer(always_fail=True)
        pipe3 = VideoScribePipeline(cfg, work_root=tmp_path / "work3", recognizer=always_bad)
        with pytest.raises(PipelineError, match="All 3 items"):
            pipe3.batch_extract(
                root, collection_id="all_fail", continue_on_error=True, generate_report=False
            )

    def test_recursive_self_ingestion_guard_excludes_work_output_and_state_dirs(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "mixed_root"
        _make_png(root / "01_real" / "p1.png", "real")
        # Artifact / internal dirs placed directly inside input_dir!
        _make_png(root / "items" / "fake" / "p1.png", "items")
        _make_png(root / "keyframes" / "kf.png", "kf")
        _make_png(root / "batches" / "b.png", "b")
        _make_png(root / "custom_job" / "p1.png", "has_state_db")
        (root / "custom_job" / "state.db").write_bytes(b"sqlite")
        _make_png(root / "custom_work" / "p1.png", "explicit_work")
        _make_png(root / "custom_out" / "p1.png", "explicit_out")

        items = discover_batch_items(
            root,
            recursive=True,
            exclude_dirs=[root / "custom_work", root / "custom_out"],
        )
        assert [it.rel_path for it in items] == ["01_real"]


class TestMergeFootnotesAndSecurityAdversarial:
    """Hydrogen P0-5, P1-1, P1-3 regressions."""

    def test_empty_source_and_chapter_provenance_and_footnote_offset_scope(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "col"
        _make_png(root / "01_empty" / "p1.png", "e")
        _make_png(root / "02_ch" / "p1.png", "c1")
        _make_png(root / "03_ch" / "p1.png", "c2")
        items = discover_batch_items(root)

        # Source 0: empty blocks, 1 keyframe -> must NOT crash & divider gets keyframe provenance
        kf0 = KeyframeRecord(
            frame_id="kf_0001",
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.INITIAL,
            width=100,
            height=100,
            image_path="a.png",
        )
        d0 = MergedDocument(job_id=items[0].child_job_id, title="", source_video="s0", blocks=[])

        # Source 1: 1 footnote
        p1 = ProvenanceRef(
            frame_ids=["kf_0001"], timestamp_start=0.0, timestamp_end=1.0, batch_id="b0"
        )
        d1 = MergedDocument(
            job_id=items[1].child_job_id,
            title="Ch2",
            source_video="s1",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.PARAGRAPH,
                    text="Fact[^1].",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.FOOTNOTE,
                    text="Note one",
                    provenance=p1,
                ),
            ],
        )

        # Source 2: prose [^1] & superscript ¹, table [^1], plus CODE & EQUATION immunity,
        # plus traversal figure path that must be rejected!
        d2 = MergedDocument(
            job_id=items[2].child_job_id,
            title="Ch3",
            source_video="s2",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.PARAGRAPH,
                    text="Ref[^1] and super¹.",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.TABLE,
                    text="",
                    table_headers=["Col[^1]"],
                    table_rows=[["Val[^1]"]],
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00003",
                    block_type=BlockType.CODE,
                    text="pattern = r'[^1]'",
                    code_language="python",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00004",
                    block_type=BlockType.EQUATION,
                    text="x^{1} + a[^1]",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00005",
                    block_type=BlockType.FIGURE,
                    text="Bad path",
                    figure_asset_path="../secret.png",
                    provenance=p1,
                ),
                DocumentBlock(
                    block_id="blk_00006",
                    block_type=BlockType.FOOTNOTE,
                    text="Note two",
                    provenance=p1,
                ),
            ],
        )
        merged_assets = tmp_path / "merged_assets"
        merged_assets.mkdir()
        stale_file = merged_assets / "stale_old.png"
        stale_file.write_bytes(b"stale")

        merged_doc, merged_kfs, _decs, _prov = merge_collection_documents(
            collection_id="adv_col",
            title="01 empty",  # deliberately equals chapter 0 title!
            root_dir=root,
            entries=[
                CompletedSourceEntry(items[0], items[0].child_job_id, d0, [kf0], [], None),
                CompletedSourceEntry(items[1], items[1].child_job_id, d1, [kf0], [], None),
                CompletedSourceEntry(
                    items[2], items[2].child_job_id, d2, [kf0], [], tmp_path / "c2_assets"
                ),
            ],
            merged_assets_dir=merged_assets,
        )
        assert not stale_file.exists()
        assert merged_doc.blocks[0].heading_level == 1
        assert merged_doc.blocks[1].heading_level == 2
        # Report payload must NOT flag H2 divider as empty_provenance
        payload = build_report_payload(merged_doc, keyframes=merged_kfs)
        assert "empty_provenance" not in payload["blocks"][1]["risk_tags"]

        # Verify footnote offsets & code/equation immunity
        ch3_para = [b for b in merged_doc.blocks if b.text.startswith("Ref")][0]
        assert ch3_para.text == "Ref[^2] and super²."
        ch3_tbl = [b for b in merged_doc.blocks if b.block_type == BlockType.TABLE][0]
        assert ch3_tbl.table_headers == ["Col[^2]"]
        assert ch3_tbl.table_rows == [["Val[^2]"]]
        ch3_code = [b for b in merged_doc.blocks if b.block_type == BlockType.CODE][0]
        assert ch3_code.text == "pattern = r'[^1]'"
        ch3_eq = [b for b in merged_doc.blocks if b.block_type == BlockType.EQUATION][0]
        assert ch3_eq.text == "x^{1} + a[^1]"
        ch3_fig = [b for b in merged_doc.blocks if b.block_type == BlockType.FIGURE][0]
        assert ch3_fig.figure_asset_path is None
        assert any("Figure asset missing or rejected" in w for w in merged_doc.warnings)

    def test_vtt_math_preservation_and_silent_video_asr_and_multipart_headers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vtt = "WEBVTT\n\n00:00.000 --> 00:02.000\nIf a < b and c > d then <b>ok</b>.\n"
        cues = parse_vtt(vtt)
        assert cues[0].text == "If a < b and c > d then ok."

        # Silent video must return ([], False) cleanly without HTTP call
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            silent_mp4 = tmp_path / "silent.mp4"
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=white:s=160x120:r=2:d=1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(silent_mp4),
                ],
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0
            cues_silent, cached = transcribe_video_audio(
                silent_mp4,
                cache_dir=tmp_path / "silent_cache",
                base_url="https://api.example.com/v1",
                api_key="",
                model="whisper-1",
            )
            assert cues_silent == []
            assert cached is False

        # Verify multipart upload omits Content-Type: application/json & redacts secret on error
        fake_vid = tmp_path / "voiced.mp4"
        fake_vid.write_bytes(b"voiced-data")
        captured_headers: dict[str, str] = {}

        class _MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def __enter__(self) -> _MockClient:
                return self

            def __exit__(self, *args: Any) -> None:
                pass

            def post(self, url: str, *, headers: dict[str, str], **kwargs: Any) -> Any:
                del url, kwargs
                captured_headers.update(headers)
                raise RuntimeError("Upstream error with key sk-asr-SECRET99999")

        monkeypatch.setattr(
            "video_scribe.ingest.subtitles._video_has_audio_stream", lambda _p: True
        )

        def _fake_extract(_v: Path, target: Path) -> bool:
            target.write_bytes(b"ID3dummy-mp3")
            return True

        monkeypatch.setattr("video_scribe.ingest.subtitles._extract_mono_audio", _fake_extract)
        monkeypatch.setattr(httpx, "Client", _MockClient)

        with pytest.raises(RuntimeError) as exc_info:
            transcribe_video_audio(
                fake_vid,
                cache_dir=tmp_path / "asr_err_cache",
                base_url="https://api.example.com/v1",
                api_key="sk-asr-SECRET99999",
                model="whisper-1",
            )
        assert "Content-Type" not in captured_headers
        assert captured_headers.get("Authorization") == "Bearer sk-asr-SECRET99999"
        assert "sk-asr-SECRET99999" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)

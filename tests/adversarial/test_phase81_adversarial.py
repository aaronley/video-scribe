"""Adversarial crash-recovery, security, and cross-platform tests for Phase 8.1."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PIL import Image

from video_scribe.config import AppConfig, ExportConfig, RecognitionConfig, StitchingConfig
from video_scribe.ingest.images import (
    IMAGE_SEQUENCE_CODEC,
    discover_images,
    probe_image_sequence,
    resolve_source_display_path,
)
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso


def _make_photo(path: Path, fill: tuple[int, int, int] = (240, 240, 240)) -> Path:
    img = Image.new("RGB", (120, 90), color=fill)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    img.close()
    return path


class _FailOnceRecognizer(RecognizerBackend):
    """Fails on batch 1 the first time, succeeds on resume, tracks all invocations."""

    def __init__(self) -> None:
        self.fail_batch_once = True
        self.calls: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: list[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append(batch_id)
        if batch_index == 1 and self.fail_batch_once:
            self.fail_batch_once = False
            raise RuntimeError("simulated mid-VLM outage")
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=[kf.frame_id for kf in keyframes],
            blocks=[
                DocumentBlock(
                    block_type=BlockType.PARAGRAPH,
                    text=f"Recognized {batch_id}: {','.join(kf.frame_id for kf in keyframes)}",
                    provenance=ProvenanceRef(
                        frame_ids=[kf.frame_id for kf in keyframes],
                        timestamp_start=keyframes[0].timestamp_sec,
                        timestamp_end=keyframes[-1].timestamp_sec,
                        batch_id=batch_id,
                    ),
                )
            ],
        )


class TestResumeAndCrashRecovery:
    def test_mid_vlm_crash_resume_zero_duplicate_batches_even_after_source_moved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "video_scribe.pipeline.probe_video",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("probe_video called")),
        )
        monkeypatch.setattr(
            "video_scribe.pipeline.extract_keyframes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("extract_keyframes called")),
        )

        photos = tmp_path / "orig_photos"
        for i in range(4):
            _make_photo(photos / f"p{i}.png", fill=(200 + i * 10, 220, 240))

        cfg = AppConfig(
            recognition=RecognitionConfig(provider="ollama", batch_size_page=2),
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(formats=[ExportFormat.MARKDOWN]),
        )
        rec = _FailOnceRecognizer()
        work_root = tmp_path / "work"
        pipeline = VideoScribePipeline(cfg, work_root=work_root, recognizer=rec)

        with pytest.raises(RuntimeError, match="simulated mid-VLM outage"):
            pipeline.extract_images([photos], job_id="resume_img_job", output_dir=tmp_path / "out")

        # batch_0000 succeeded and cached; batch_0001 failed.
        assert rec.calls == ["batch_0000", "batch_0001"]

        # Remove source photos dir: resume must still succeed from work/keyframes!
        for p in list(photos.iterdir()):
            p.unlink()
        photos.rmdir()

        # Passing --video to resume on an image_sequence job must fail cleanly.
        with pytest.raises(PipelineError, match="Cannot pass --video"):
            pipeline.resume("resume_img_job", video_path=tmp_path / "other.mp4")

        resumed = pipeline.resume("resume_img_job", output_dir=tmp_path / "out")
        # batch_0000 MUST NOT be re-run!
        assert rec.calls == ["batch_0000", "batch_0001", "batch_0001"]
        assert len(resumed.document.blocks) == 2

    def test_mid_ingestion_crash_prevents_silent_truncation_and_recovers_cleanly(
        self, tmp_path: Path
    ) -> None:
        photos = tmp_path / "partial_photos"
        _make_photo(photos / "p1.png")
        _make_photo(photos / "p2.png")
        corrupt = photos / "p3.png"
        corrupt.write_bytes(b"not-a-valid-png")
        _make_photo(photos / "p4.png")

        cfg = AppConfig(
            recognition=RecognitionConfig(provider="ollama", batch_size_page=4),
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(formats=[ExportFormat.MARKDOWN]),
        )
        rec = _FailOnceRecognizer()
        rec.fail_batch_once = False
        work_root = tmp_path / "work"
        pipeline = VideoScribePipeline(cfg, work_root=work_root, recognizer=rec)

        # First attempt fails on corrupt p3.png after writing kf_00000 & kf_00001.
        with pytest.raises(ValueError, match="p3.png"):
            pipeline.extract_images([photos], job_id="partial_job")

        # Manifest MUST still be at SCAN with total_keyframes=0 -> resume() refuses truncation!
        store = JobStore(work_root / "partial_job")
        manifest = store.load_manifest()
        assert manifest is not None
        assert manifest.current_stage == StageName.SCAN
        assert manifest.total_keyframes == 0
        with pytest.raises(PipelineError, match="incomplete or missing"):
            pipeline.resume("partial_job")

        # Repair p3.png and re-run with a new job_id (or matching work_dir after content matches):
        # First verify repairing p3.png changes sha256_head -> refuses mixing into partial_job,
        # OR remove manifest sha mismatch test separately; simulate identical file recovering by
        # using a fresh work_dir AND testing re-ingest when manifest sha matches.
        _make_photo(corrupt)
        # Re-ingesting with same bytes after a simulated mid-ingest crash:
        ordered, eff_sort = discover_images([photos])
        meta = probe_image_sequence(
            ordered,
            source_display_path=photos,
            effective_sort=eff_sort,
            requested_mode=MotionMode.PAGE_FLIP,
        )
        # Simulate crash leaving 2 partial rows + matching sha256_head at SCAN stage.
        store.save_manifest(
            manifest.model_copy(
                update={"video_meta": meta, "current_stage": StageName.SCAN, "total_keyframes": 0}
            )
        )
        result = pipeline.extract_images(
            [photos], job_id="partial_job", output_dir=tmp_path / "out_recovered"
        )
        assert len(result.keyframes) == 4
        assert result.manifest.total_keyframes == 4


class TestFingerprintAndSecurityInvariants:
    def test_fingerprint_equivalence_and_mismatch_guards(self, tmp_path: Path) -> None:
        photos = tmp_path / "fp_photos"
        p1 = _make_photo(photos / "p1.png", fill=(210, 210, 210))
        p2 = _make_photo(photos / "p2.png", fill=(220, 220, 220))

        ordered_auto, sort_auto = discover_images([photos], sort_mode="auto")
        ordered_nat, sort_nat = discover_images([photos], sort_mode="natural")
        m_auto_page = probe_image_sequence(
            ordered_auto,
            source_display_path=photos,
            effective_sort=sort_auto,
            requested_mode=MotionMode.AUTO,
        )
        m_nat_page = probe_image_sequence(
            ordered_nat,
            source_display_path=photos,
            effective_sort=sort_nat,
            requested_mode=MotionMode.PAGE_FLIP,
        )
        assert m_auto_page.sha256_head == m_nat_page.sha256_head

        # Switching to scroll or reversing order MUST change sha256_head.
        m_scroll = probe_image_sequence(
            ordered_auto,
            source_display_path=photos,
            effective_sort=sort_auto,
            requested_mode=MotionMode.SCROLL,
        )
        m_rev = probe_image_sequence(
            [p2, p1],
            source_display_path=photos,
            effective_sort="input",
            requested_mode=MotionMode.PAGE_FLIP,
        )
        assert m_scroll.sha256_head != m_auto_page.sha256_head
        assert m_rev.sha256_head != m_auto_page.sha256_head

        # Reusing a video job work_dir for extract_images must raise PipelineError.
        work_root = tmp_path / "work"
        video_work = work_root / "vid_job"
        store = JobStore(video_work)
        now = utc_now_iso()
        store.save_manifest(
            JobManifest(
                job_id="vid_job",
                video_meta=VideoMeta(
                    path="demo.mp4",
                    duration_sec=10.0,
                    width=640,
                    height=480,
                    fps=30.0,
                    avg_fps=30.0,
                    codec="h264",
                    sha256_head="deadbeef",
                ),
                created_at=now,
                updated_at=now,
            )
        )
        pipeline = VideoScribePipeline(AppConfig(), work_root=work_root)
        with pytest.raises(PipelineError, match="belongs to a video job"):
            pipeline.scan_images([photos], job_id="vid_job")

    @pytest.mark.parametrize("bad_job_id", ["../escape", "a/b", "a\\b", "bad\x00id", "..", "  "])
    def test_unsafe_job_id_creates_no_stray_directory(
        self, tmp_path: Path, bad_job_id: str
    ) -> None:
        photos = tmp_path / "safe_photos"
        _make_photo(photos / "p1.png")
        work_root = tmp_path / "work_root"
        pipeline = VideoScribePipeline(AppConfig(), work_root=work_root)

        with pytest.raises(PipelineError):
            pipeline.scan_images([photos], job_id=bad_job_id)
        assert not work_root.exists()

    def test_empty_dir_and_null_byte_path_create_no_stray_work_dir(
        self, tmp_path: Path
    ) -> None:
        empty = tmp_path / "empty_dir"
        empty.mkdir()
        work_root = tmp_path / "work_root"
        pipeline = VideoScribePipeline(AppConfig(), work_root=work_root)

        with pytest.raises(ValueError, match="No supported image files"):
            pipeline.scan_images([empty], job_id="should_not_exist")
        with pytest.raises(ValueError, match="null byte"):
            pipeline.scan_images([Path("bad\x00path.png")], job_id="should_not_exist")
        assert not work_root.exists()

    def test_cross_drive_commonpath_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p1 = _make_photo(tmp_path / "d1" / "a.png")
        p2 = _make_photo(tmp_path / "d2" / "b.png")

        def _raise_cross_drive(_paths: list[str]) -> str:
            raise ValueError("Paths don't have the same drive")

        monkeypatch.setattr(os.path, "commonpath", _raise_cross_drive)
        display = resolve_source_display_path([p1, p2], [p1, p2])
        assert display == p1.resolve().parent

    def test_resume_rejects_escaped_keyframe_path(self, tmp_path: Path) -> None:
        outside = _make_photo(tmp_path / "outside.png")
        work_dir = tmp_path / "work" / "tampered"
        store = JobStore(work_dir)
        now = utc_now_iso()
        store.save_manifest(
            JobManifest(
                job_id="tampered",
                video_meta=VideoMeta(
                    path=str(tmp_path),
                    duration_sec=0.0,
                    width=120,
                    height=90,
                    fps=1.0,
                    avg_fps=1.0,
                    codec=IMAGE_SEQUENCE_CODEC,
                    sha256_head="0123456789abcdef",
                ),
                detected_mode=MotionMode.PAGE_FLIP,
                current_stage=StageName.EXTRACT_FRAMES,
                status=JobStatus.PAUSED,
                total_keyframes=1,
                created_at=now,
                updated_at=now,
            )
        )
        store.upsert_keyframe(
            KeyframeRecord(
                frame_id="kf_00000",
                seq_index=0,
                timestamp_sec=0.0,
                trigger_kind=FrameTriggerKind.INITIAL,
                image_path=str(outside),  # outside work_dir/keyframes!
                width=120,
                height=90,
            )
        )
        pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path / "work")
        with pytest.raises(PipelineError, match="incomplete or missing"):
            pipeline.resume("tampered")

"""Unit and end-to-end tests for Phase 8.1 native image-sequence document reconstruction."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import AppConfig, ExportConfig, RecognitionConfig, StitchingConfig
from video_scribe.ingest.images import (
    IMAGE_SEQUENCE_CODEC,
    discover_images,
    ingest_image_sequence,
    probe_image_sequence,
    resolve_source_display_path,
)
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.revision import REVISION_PATCH_SCHEMA, BlockPatch, RevisionPatch
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore

runner = CliRunner()


def _save_solid_png(
    path: Path,
    size: tuple[int, int] = (160, 120),
    color: tuple[int, int, int] = (245, 245, 245),
) -> Path:
    img = Image.new("RGB", size, color=color)
    # Draw a crisp dark rectangle so Laplacian sharpness > 0.
    for x in range(20, min(80, size[0])):
        for y in range(20, min(40, size[1])):
            img.putpixel((x, y), (20, 20, 20))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    img.close()
    return path


def _save_jpeg_with_exif(
    path: Path,
    *,
    size: tuple[int, int] = (120, 80),
    orientation: int | None = None,
    dt_original: str | None = None,
    subsec_original: str | None = None,
    dt_ifd0: str | None = None,
    corner_pixel: tuple[int, int, int] = (255, 0, 0),
) -> Path:
    img = Image.new("RGB", size, color=(255, 255, 255))
    # Mark top-left 12x12 block to verify EXIF transpose geometry.
    for x in range(12):
        for y in range(12):
            img.putpixel((x, y), corner_pixel)
    exif = Image.Exif()
    if orientation is not None:
        exif[274] = orientation
    if dt_ifd0 is not None:
        exif[306] = dt_ifd0
    if dt_original is not None or subsec_original is not None:
        exif_ifd = exif.get_ifd(0x8769)
        if dt_original is not None:
            exif_ifd[36867] = dt_original
        if subsec_original is not None:
            exif_ifd[37521] = subsec_original
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="JPEG", quality=95, exif=exif.tobytes())
    img.close()
    return path


class _StubPhotoRecognizer(RecognizerBackend):
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: list[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append((batch_id, [kf.frame_id for kf in keyframes]))
        blocks: list[DocumentBlock] = []
        for kf in keyframes:
            if kf.seq_index == 0:
                blocks.append(
                    DocumentBlock(
                        block_type=BlockType.HEADING,
                        heading_level=1,
                        heading_numbering="1",
                        text="功能需求规格说明书",
                        provenance=ProvenanceRef(
                            frame_ids=[kf.frame_id],
                            timestamp_start=kf.timestamp_sec,
                            timestamp_end=kf.timestamp_sec,
                            batch_id=batch_id,
                        ),
                    )
                )
            blocks.append(
                DocumentBlock(
                    block_type=BlockType.PARAGRAPH,
                    text=f"第 {kf.seq_index + 1} 页功能说明内容，验证照片复刻流水线。",
                    provenance=ProvenanceRef(
                        frame_ids=[kf.frame_id],
                        timestamp_start=kf.timestamp_sec,
                        timestamp_end=kf.timestamp_sec,
                        batch_id=batch_id,
                    ),
                )
            )
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=[kf.frame_id for kf in keyframes],
            blocks=blocks,
            prompt_tokens=100,
            completion_tokens=40,
            cost_usd=0.0,
        )


class TestDiscoverImages:
    def test_directory_auto_natural_sort_and_hidden_skip(self, tmp_path: Path) -> None:
        photos = tmp_path / "photos"
        for name in ("page_10.png", "page_2.png", "page_1.png", ".DS_Store", "._page_1.png"):
            if name.endswith(".png"):
                _save_solid_png(photos / name)
            else:
                (photos / name).write_bytes(b"junk")
        (photos / "notes.txt").write_text("ignore me", encoding="utf-8")
        # Nested dir ignored when recursive=False
        _save_solid_png(photos / "sub" / "page_0.png")

        ordered, effective = discover_images([photos], sort_mode="auto", recursive=False)
        assert effective == "natural"
        assert [p.name for p in ordered] == ["page_1.png", "page_2.png", "page_10.png"]

    def test_explicit_file_list_preserves_input_order_and_dedups(self, tmp_path: Path) -> None:
        p3 = _save_solid_png(tmp_path / "c.png")
        p1 = _save_solid_png(tmp_path / "a.png")
        p2 = _save_solid_png(tmp_path / "b.png")

        ordered, effective = discover_images([p3, p1, p3, p2], sort_mode="auto")
        assert effective == "input"
        assert [p.name for p in ordered] == ["c.png", "a.png", "b.png"]

    def test_recursive_natural_sort_skips_hidden_dirs(self, tmp_path: Path) -> None:
        root = tmp_path / "book"
        _save_solid_png(root / "ch2" / "p1.png")
        _save_solid_png(root / "ch1" / "p10.png")
        _save_solid_png(root / "ch1" / "p2.png")
        _save_solid_png(root / ".hidden" / "p0.png")

        ordered, effective = discover_images([root], sort_mode="auto", recursive=True)
        assert effective == "natural"
        rels = [p.relative_to(root.resolve()).as_posix() for p in ordered]
        assert rels == ["ch1/p2.png", "ch1/p10.png", "ch2/p1.png"]

    def test_sort_mtime(self, tmp_path: Path) -> None:
        a = _save_solid_png(tmp_path / "a.png")
        b = _save_solid_png(tmp_path / "b.png")
        c = _save_solid_png(tmp_path / "c.png")
        os.utime(a, (1_700_000_300, 1_700_000_300))
        os.utime(b, (1_700_000_100, 1_700_000_100))
        os.utime(c, (1_700_000_200, 1_700_000_200))

        ordered, effective = discover_images([tmp_path], sort_mode="mtime")
        assert effective == "mtime"
        assert [p.name for p in ordered] == ["b.png", "c.png", "a.png"]

    def test_sort_exif_reads_sub_ifd_datetime_original_subsec_and_fallback(
        self, tmp_path: Path
    ) -> None:
        # Written in reverse alphabetical order; EXIF DateTimeOriginal in sub-IFD 0x8769
        # plus SubSecTimeOriginal must determine order, while zero-placeholder falls back.
        f_late = _save_jpeg_with_exif(
            tmp_path / "01_late.jpg",
            dt_original="2026:11:28 10:00:02",
            subsec_original="100",
        )
        f_mid_b = _save_jpeg_with_exif(
            tmp_path / "02_mid_b.jpg",
            dt_original="2026:11:28 10:00:01",
            subsec_original="500",
        )
        f_mid_a = _save_jpeg_with_exif(
            tmp_path / "03_mid_a.jpg",
            dt_original="2026:11:28 10:00:01",
            subsec_original="200",
        )
        f_zero = _save_jpeg_with_exif(
            tmp_path / "04_zero_exif.jpg",
            dt_original="0000:00:00 00:00:00",
        )
        f_no_exif = _save_solid_png(tmp_path / "05_no_exif.png")
        os.utime(f_zero, (1_700_000_100, 1_700_000_100))
        os.utime(f_no_exif, (1_700_000_200, 1_700_000_200))

        ordered, effective = discover_images([tmp_path], sort_mode="exif")
        assert effective == "exif"
        assert [p.name for p in ordered] == [
            f_mid_a.name,
            f_mid_b.name,
            f_late.name,
            f_zero.name,
            f_no_exif.name,
        ]

    def test_heic_without_pillow_heif_raises_actionable_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        heic = tmp_path / "photo.heic"
        heic.write_bytes(b"fake-heic")
        monkeypatch.setitem(sys.modules, "pillow_heif", None)
        with pytest.raises(RuntimeError, match="pillow-heif"):
            discover_images([heic])


class TestIngestImageSequence:
    def test_exif_transpose_alpha_flattening_and_16bit_tiff(self, tmp_path: Path) -> None:
        src_dir = tmp_path / "src"
        # 1. EXIF Orientation=6 (Rotate 90 CW): 120x80 stored -> 80x120 transposed,
        #    and top-left red block moves to top-right.
        p_rot = _save_jpeg_with_exif(
            src_dir / "01_rot.jpg",
            size=(120, 80),
            orientation=6,
            dt_original="2026:11:28 10:00:00",
        )
        orig_rot_bytes = p_rot.read_bytes()

        # 2. Transparent RGBA PNG (transparent background, dark center dot) -> white bg.
        p_rgba = src_dir / "02_rgba.png"
        rgba = Image.new("RGBA", (60, 40), color=(0, 0, 0, 0))
        for x in range(25, 35):
            for y in range(15, 25):
                rgba.putpixel((x, y), (10, 20, 30, 255))
        rgba.save(p_rgba, format="PNG")
        rgba.close()

        # 3. Transparent PA / LA PNG -> white bg.
        p_la = src_dir / "03_la.png"
        la = Image.new("LA", (50, 40), color=(0, 0))
        la.putpixel((25, 20), (30, 255))
        la.save(p_la, format="PNG")
        la.close()

        # 4. Palette P with transparency -> white bg.
        p_pal = src_dir / "04_pal.png"
        pal = Image.new("P", (50, 40), color=0)
        pal.putpalette([0, 0, 0, 20, 20, 20] + [0] * (254 * 3))
        pal.putpixel((25, 20), 1)
        pal.save(p_pal, format="PNG", transparency=0)
        pal.close()

        # 5. 16-bit grayscale TIFF -> scaled >> 8 (mid-gray ~128, NOT clamped to 255).
        p_tiff = src_dir / "05_16bit.tiff"
        arr16 = np.full((40, 60), 32768, dtype=np.uint16)
        tiff_img = Image.fromarray(arr16)
        tiff_img.save(p_tiff, format="TIFF")
        tiff_img.close()

        ordered, eff_sort = discover_images([src_dir], sort_mode="auto")
        meta = probe_image_sequence(
            ordered,
            source_display_path=resolve_source_display_path([src_dir], ordered),
            effective_sort=eff_sort,
            requested_mode=MotionMode.PAGE_FLIP,
        )
        assert meta.codec == IMAGE_SEQUENCE_CODEC
        assert (meta.width, meta.height) == (80, 120)  # post-EXIF transpose!

        work_dir = tmp_path / "work"
        store = JobStore(work_dir)
        res = ingest_image_sequence(ordered, work_dir, store, meta=meta)
        assert len(res.keyframes) == 5
        assert res.keyframes[0].trigger_kind == FrameTriggerKind.INITIAL
        assert res.keyframes[1].trigger_kind == FrameTriggerKind.PAGE_FLIP
        assert (res.keyframes[0].width, res.keyframes[0].height) == (80, 120)
        assert res.keyframes[0].dhash_hex != ""
        # Source file byte-for-byte untouched.
        assert p_rot.read_bytes() == orig_rot_bytes

        # Verify transposed red corner moved to top-right (~x=75, y=4).
        with Image.open(res.keyframes[0].image_path) as im0:
            assert im0.size == (80, 120)
            r, g, b = im0.getpixel((74, 4))
            assert r > 200 and g < 60 and b < 60

        # Verify transparent backgrounds flattened onto white (255, 255, 255).
        for idx in (1, 2, 3):
            with Image.open(res.keyframes[idx].image_path) as im:
                assert im.mode == "RGB"
                assert im.getpixel((0, 0)) == (255, 255, 255)

        # Verify 16-bit mid-gray scaled cleanly (~128, not 255).
        with Image.open(res.keyframes[4].image_path) as im4:
            r4, g4, b4 = im4.getpixel((10, 10))
            assert 120 <= r4 <= 136 and r4 == g4 == b4

        # Verify image_sources.json sidecar.
        sources = json.loads(res.sources_manifest_path.read_text(encoding="utf-8"))
        assert sources["total_images"] == 5
        assert sources["images"][0]["exif_orientation"] == 6
        assert sources["images"][0]["exif_datetime"] == "2026:11:28 10:00:00"
        assert sources["images"][0]["filename"] == "01_rot.jpg"


class TestImageSequencePipelineAndCli:
    def test_full_e2e_extract_export_report_and_revise_no_ffmpeg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Guardrail: neither probe_video nor extract_keyframes may EVER be called.
        monkeypatch.setattr(
            "video_scribe.pipeline.probe_video",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("probe_video called")),
        )
        monkeypatch.setattr(
            "video_scribe.pipeline.extract_keyframes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("extract_keyframes called")),
        )

        photos = tmp_path / "spec_photos"
        for i in range(1, 4):
            _save_solid_png(photos / f"page_{i}.png", size=(180, 120))

        cfg = AppConfig(
            recognition=RecognitionConfig(
                provider="ollama",
                batch_size_page=2,
            ),
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(
                formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX, ExportFormat.JSON_IR],
                prefer_pandoc=False,
                render_mermaid_for_docx=False,
            ),
        )
        stub = _StubPhotoRecognizer()
        work_root = tmp_path / "work"
        out_dir = tmp_path / "out"
        pipeline = VideoScribePipeline(cfg, work_root=work_root, recognizer=stub)

        res = pipeline.extract_images(
            [photos],
            job_id="photo_job_1",
            mode=MotionMode.PAGE_FLIP,
            output_dir=out_dir,
        )
        assert res.manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC
        assert len(res.keyframes) == 3
        assert len(stub.calls) == 2  # 3 pages with batch_size_page=2 -> 2 batches
        assert len(res.document.blocks) == 4  # 1 heading + 3 paragraphs
        assert any(a.format == ExportFormat.MARKDOWN for a in res.export_result.artifacts)
        assert any(a.format == ExportFormat.DOCX for a in res.export_result.artifacts)

        # Report generation works out of the box on image_sequence jobs.
        report_art = pipeline.generate_report("photo_job_1", output_dir=out_dir, locale="zh")
        assert Path(report_art.path).is_file()
        assert report_art.keyframe_count == 3

        # Revision apply-patch + cascade works out of the box.
        patch = RevisionPatch(
            schema=REVISION_PATCH_SCHEMA,
            job_id="photo_job_1",
            edits=[
                BlockPatch(
                    block_id=res.document.blocks[1].block_id,
                    action="update",
                    fields={"text": "修订后的第 1 页功能说明。"},
                    reason="test polish",
                )
            ],
        )
        rev_res = pipeline.apply_revision_patch(
            patch,
            "photo_job_1",
            output_dir=out_dir,
            export_options=cfg.export,
        )
        assert len(rev_res.applied_block_ids) == 1
        assert "修订后的第 1 页功能说明" in rev_res.document.blocks[1].text

    def test_scan_images_and_import_batches_offline(self, tmp_path: Path) -> None:
        photos = tmp_path / "doc_imgs"
        _save_solid_png(photos / "1.png")
        _save_solid_png(photos / "2.png")

        cfg = AppConfig(
            stitching=StitchingConfig(enable_llm_arbiter=False),
            export=ExportConfig(formats=[ExportFormat.MARKDOWN]),
        )
        pipeline = VideoScribePipeline(cfg, work_root=tmp_path / "work")
        scan_res = pipeline.scan_images([photos], job_id="scan_img_job", mode=MotionMode.AUTO)
        assert scan_res.manifest.detected_mode == MotionMode.PAGE_FLIP
        assert scan_res.plan_path.is_file()
        plan = json.loads(scan_res.plan_path.read_text(encoding="utf-8"))
        assert plan["total_keyframes"] == 2

        imported_batch = BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            frame_ids=["kf_00000", "kf_00001"],
            blocks=[
                DocumentBlock(
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text="导入测试文档",
                    provenance=ProvenanceRef(
                        frame_ids=["kf_00000"],
                        timestamp_start=0.0,
                        timestamp_end=0.0,
                        batch_id="batch_0000",
                    ),
                )
            ],
        )
        batch_file = tmp_path / "batches.json"
        batch_file.write_text(
            json.dumps([imported_batch.model_dump(mode="json")], ensure_ascii=False),
            encoding="utf-8",
        )
        import_res = pipeline.import_batches(
            batch_file,
            "scan_img_job",
            output_dir=tmp_path / "imported_out",
        )
        assert not isinstance(import_res, list)
        assert import_res.document.title == "导入测试文档"

    def test_cli_scan_images_and_extract_images_exit_codes_and_dual_enhance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        photos = tmp_path / "cli_photos"
        _save_solid_png(photos / "p1.png")
        _save_solid_png(photos / "p2.png")

        # scan-images --json -> exit 0
        res_ok = runner.invoke(
            app,
            [
                "scan-images",
                str(photos),
                "--work-dir",
                str(tmp_path / "scan_work"),
                "--mode",
                "auto",
                "--json",
            ],
        )
        assert res_ok.exit_code == 0, res_ok.output
        payload = json.loads(res_ok.stdout)
        assert payload["keyframe_count"] == 2
        assert payload["manifest"]["video_meta"]["codec"] == IMAGE_SEQUENCE_CODEC

        # Missing input path -> exit 1 (NOT Click exit 2!)
        res_missing = runner.invoke(
            app, ["extract-images", str(tmp_path / "does_not_exist.png")]
        )
        assert res_missing.exit_code == 1

        # Invalid --sort / --mode / --enhance / --provider -> exit 2
        assert runner.invoke(app, ["scan-images", str(photos), "--sort", "bogus"]).exit_code == 2
        assert runner.invoke(app, ["scan-images", str(photos), "--mode", "bogus"]).exit_code == 2
        assert (
            runner.invoke(app, ["extract-images", str(photos), "--enhance", "bogus"]).exit_code
            == 2
        )
        assert (
            runner.invoke(app, ["extract-images", str(photos), "--provider", "bogus"]).exit_code
            == 2
        )

        # Verify dual --enhance forwarding in extract-images (both recognition override & call arg).
        captured: dict[str, Any] = {}

        class _FakePipeline:
            def extract_images(self, inputs: list[Path], **kwargs: Any) -> Any:
                captured["inputs"] = inputs
                captured["kwargs"] = kwargs
                raise PipelineError("stop-after-capture")

        def _fake_build(
            config_path: Path | None,
            *,
            recognition_overrides: dict[str, object] | None = None,
            **_kw: Any,
        ) -> _FakePipeline:
            captured["recognition_overrides"] = recognition_overrides
            return _FakePipeline()

        monkeypatch.setattr("video_scribe.cli._pipeline", _fake_build)
        res_enh = runner.invoke(
            app,
            [
                "extract-images",
                str(photos),
                "--provider",
                "ollama",
                "--enhance",
                "on",
                "--sort",
                "exif",
                "--mode",
                "scroll",
            ],
        )
        assert res_enh.exit_code == 1
        assert captured["recognition_overrides"]["photo_enhance"] == "on"
        assert captured["kwargs"]["photo_enhance"] == "on"
        assert captured["kwargs"]["sort_mode"] == "exif"
        assert captured["kwargs"]["mode"] == MotionMode.SCROLL

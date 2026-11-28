# ruff: noqa: E501
"""Phase 6 Track B adversarial suite: attacks ``enhance.py`` and the wiring.

These tests are deliberately independent of Hydrogen's unit fixtures: every
image below is synthesised with different geometry, gradients, and colours so
a false pass cannot come from a shared helper. Track B wiring (figure crops,
``re_export`` staging, revision re-crops, CLI flags, YAML inheritance) is then
attacked for path traversal and provenance mutation.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import load_config
from video_scribe.ingest.enhance import (
    EnhanceMode,
    _estimate_skew_angle,
    detect_screen_photo,
    enhance_document_image,
    enhance_pil_image,
)
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.revision import _crop_png
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    VideoMeta,
)
from video_scribe.state.store import JobStore
from video_scribe.stitching.normalizer import crop_figure_assets

JOB_ID = "job_phase6"
FRAME_ID = "kf_00000"
FIG_NAME = "fig_001.png"


# --------------------------------------------------------------------- images
def _mean_l(bgr: np.ndarray) -> float:
    return float(np.mean(cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)[:, :, 0]))


def _paper_l(bgr: np.ndarray) -> float:
    return float(np.percentile(cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)[:, :, 0], 90))


def _patch_chroma(bgr: np.ndarray, y0: int, y1: int, x0: int, x1: int) -> float:
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    patch = lab[y0:y1, x0:x1]
    return float(
        np.mean(
            np.hypot(
                patch[:, :, 1].astype(np.float32) - 128.0,
                patch[:, :, 2].astype(np.float32) - 128.0,
            )
        )
    )


def _dark_ide(width: int = 760, height: int = 560) -> np.ndarray:
    img = np.full((height, width, 3), (34, 27, 24), dtype=np.uint8)
    cv2.rectangle(img, (0, 0), (185, height), (26, 21, 19), -1)
    cv2.rectangle(img, (0, 0), (width, 30), (45, 37, 33), -1)
    palette = [
        (108, 190, 240),  # amber
        (150, 220, 150),  # green
        (240, 170, 130),  # blue
        (215, 215, 215),  # neutral
        (150, 140, 235),  # pink
    ]
    for row in range(13):
        x = 210 + (row % 3) * 18
        cv2.putText(
            img,
            f"let value_{row}: number = compute({row}) + offset * 2;",
            (x, 58 + row * 34),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            palette[row % len(palette)],
            1,
        )
    return img


def _light_doc_with_charts(width: int = 820, height: int = 620) -> np.ndarray:
    img = np.full((height, width, 3), 255, dtype=np.uint8)
    # Light-gray table header (must not be mistaken for gray fog)
    cv2.rectangle(img, (40, 40), (760, 84), (236, 236, 236), -1)
    cv2.putText(img, "Metric", (56, 70), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (40, 40, 40), 1)
    cv2.putText(img, "Value", (420, 70), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (40, 40, 40), 1)
    cv2.line(img, (40, 84), (760, 84), (190, 190, 190), 1)
    # Colourful bar chart
    bars = [(60, 250, (200, 80, 40)), (150, 180, (40, 170, 80)), (240, 300, (40, 60, 210)), (330, 220, (190, 60, 200))]
    for x, h, colour in bars:
        cv2.rectangle(img, (x, 400 - h), (x + 70, 400), colour, -1)
    cv2.line(img, (40, 400), (430, 400), (60, 60, 60), 2)
    # Code block with syntax colours on white
    cv2.rectangle(img, (470, 120), (780, 330), (248, 248, 248), -1)
    tokens = [(120, 96, 40), (40, 110, 60), (150, 70, 40), (60, 60, 60)]
    for row in range(6):
        cv2.putText(
            img,
            f"def handler_{row}(x): return x + {row}",
            (490, 155 + row * 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            tokens[row % len(tokens)],
            1,
        )
    for row in range(7):
        cv2.putText(
            img,
            f"Body paragraph {row} with neutral anti-aliased text.",
            (50, 450 + row * 24),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (55, 55, 55),
            1,
        )
    return img


def _clean_gray_card(width: int = 720, height: int = 520) -> np.ndarray:
    img = np.full((height, width, 3), 255, dtype=np.uint8)
    # Uniform subtle gray card, no moire and flat lighting
    cv2.rectangle(img, (80, 90), (640, 420), (242, 242, 242), -1)
    cv2.rectangle(img, (80, 90), (640, 420), (215, 215, 215), 1)
    cv2.putText(img, "Card title", (110, 140), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (35, 35, 35), 2)
    for row in range(6):
        cv2.putText(
            img,
            f"Uniform card row {row}: perfectly lit screenshot content",
            (110, 195 + row * 34),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (60, 60, 60),
            1,
        )
    return img


def _camera_photo(tilt_deg: float = 2.2) -> np.ndarray:
    base = np.full((600, 800, 3), 255, dtype=np.uint8)
    # Solid black title capsule (must stay black after enhancement)
    cv2.rectangle(base, (150, 25), (650, 82), (12, 12, 12), -1)
    cv2.putText(base, "CAPTURED TITLE", (280, 63), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    # Light gray card
    cv2.rectangle(base, (40, 130), (285, 320), (228, 228, 228), -1)
    cv2.rectangle(base, (40, 130), (285, 320), (60, 60, 60), 2)
    # Saturated red and blue chart bars (BGR)
    cv2.rectangle(base, (330, 140), (430, 300), (40, 40, 215), -1)
    cv2.rectangle(base, (470, 140), (570, 300), (215, 55, 30), -1)
    # Diagonal arrows
    cv2.arrowedLine(base, (610, 300), (700, 190), (30, 30, 210), 4)
    cv2.arrowedLine(base, (610, 300), (700, 380), (215, 50, 30), 4)
    for row in range(8):
        cv2.putText(
            base,
            f"Section {row}: captured document text line for alignment",
            (60, 360 + row * 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (20, 20, 20),
            2,
        )

    mat = cv2.getRotationMatrix2D((400.0, 300.0), tilt_deg, 1.0)
    tilted = cv2.warpAffine(base, mat, (800, 600), flags=cv2.INTER_LINEAR, borderValue=(250, 250, 250))

    h, w = tilted.shape[:2]
    yy, xx = np.mgrid[:h, :w].astype(np.float32)
    # Diagonal lighting field from ~110 to ~195 grey (independent of Track A's sine field)
    gradient = (xx / w) * 0.55 + (yy / h) * 0.45
    shade = (110.0 + 85.0 * gradient) / 255.0
    photo = tilted.astype(np.float32) * shade[:, :, None]
    # Heavy RGB rainbow moire (three different phases -> rainbow)
    phase = 0.21 * xx + 0.13 * yy
    photo[:, :, 0] += 14.0 * np.sin(phase)
    photo[:, :, 1] += 14.0 * np.sin(phase + 2.2)
    photo[:, :, 2] += 14.0 * np.sin(phase + 4.4)
    # Off-axis luma lattice
    photo += 6.0 * np.sin(0.47 * xx - 0.19 * yy)[:, :, None]
    return np.clip(photo, 0, 255).astype(np.uint8)


def _write_png(path: Path, image: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    assert cv2.imwrite(str(path), image)


# ------------------------------------------------------------------ job setup
def _now() -> str:
    return datetime.now(UTC).isoformat()


def _make_job(
    tmp_path: Path,
    keyframe_image: np.ndarray,
    *,
    job_id: str = JOB_ID,
    figure_asset_path: str = f"assets/{FIG_NAME}",
    keyframe_image_path: Path | str | None = None,
) -> tuple[Path, Path, MergedDocument]:
    """Create a DONE job whose figure asset is a raw (dim) crop of the keyframe."""
    work_root = tmp_path / "work"
    work = work_root / job_id
    store = JobStore(work)
    kf_path = work / "keyframes" / f"{FRAME_ID}.png"
    if keyframe_image_path is None:
        _write_png(kf_path, keyframe_image)
        image_path = str(kf_path)
    else:
        image_path = str(keyframe_image_path)
    height, width = keyframe_image.shape[:2]
    keyframes = [
        KeyframeRecord(
            frame_id=FRAME_ID,
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
            image_path=image_path,
            width=width,
            height=height,
        )
    ]
    store.upsert_keyframes(keyframes)
    # Raw crop (unenhanced) exactly what the pipeline would have stored pre-Phase 6.
    crop = keyframe_image[10 : height - 10, 10 : width - 10]
    _write_png(work / "assets" / FIG_NAME, crop)
    document = MergedDocument(
        job_id=job_id,
        title="Phase 6",
        source_video=str(tmp_path / "video.mp4"),
        detected_mode=MotionMode.SCROLL,
        total_keyframes=1,
        total_batches=1,
        blocks=[
            DocumentBlock(block_id="b1", block_type=BlockType.HEADING, text="Phase 6", heading_level=1),
            DocumentBlock(
                block_id="b2",
                block_type=BlockType.FIGURE,
                figure_type=FigureType.DIAGRAM,
                figure_bbox={"x1": 0.0125, "y1": 0.0167, "x2": 0.9875, "y2": 0.9833},
                figure_frame_id=FRAME_ID,
                figure_asset_path=figure_asset_path,
                provenance=ProvenanceRef(frame_ids=[FRAME_ID], timestamp_start=0.0, timestamp_end=1.0, batch_id="batch_0001"),
            ),
        ],
    )
    manifest = JobManifest(
        job_id=job_id,
        video_meta=VideoMeta(
            path=str(tmp_path / "video.mp4"),
            duration_sec=5.0,
            width=width,
            height=height,
            fps=30.0,
            avg_fps=30.0,
        ),
        requested_mode=MotionMode.SCROLL,
        detected_mode=MotionMode.SCROLL,
        current_stage=StageName.DONE,
        status=JobStatus.COMPLETED,
        total_keyframes=1,
        total_batches=1,
        created_at=_now(),
        updated_at=_now(),
    )
    store.save_manifest(manifest)
    store.save_merged_document(document)
    return work_root, work, document


def _markdown_only() -> ExportOptions:
    return ExportOptions(formats=[ExportFormat.MARKDOWN], prefer_pandoc=False)


def _read_png(path: Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    assert image is not None, path
    return image


# =================================================================== algorithm
def test_clean_dark_ide_auto_is_byte_identical_and_on_keeps_dark_background() -> None:
    ide = _dark_ide()
    auto = enhance_document_image(ide, mode=EnhanceMode.AUTO)
    assert auto.applied is False
    assert np.array_equal(auto.image, ide)

    forced = enhance_document_image(ide, mode=EnhanceMode.ON)
    assert forced.applied is True
    # Must not invert or bleach a dark theme into a light document
    assert _mean_l(forced.image) < 90.0
    assert float(np.median(cv2.cvtColor(forced.image, cv2.COLOR_BGR2LAB)[:, :, 0])) < 90.0


def test_clean_light_document_with_charts_and_syntax_has_zero_false_positive() -> None:
    doc = _light_doc_with_charts()
    auto = enhance_document_image(doc, mode=EnhanceMode.AUTO)
    assert auto.assessment.is_screen_photo is False
    assert auto.applied is False
    assert np.array_equal(auto.image, doc)


def test_clean_screenshot_with_subtle_gray_card_has_zero_false_positive() -> None:
    card = _clean_gray_card()
    auto = enhance_document_image(card, mode=EnhanceMode.AUTO)
    assert auto.assessment.is_screen_photo is False
    assert auto.applied is False
    assert np.array_equal(auto.image, card)


def test_synthetic_camera_photo_full_quantitative_attack() -> None:
    photo = _camera_photo(tilt_deg=2.2)
    assessment = detect_screen_photo(photo)
    assert assessment.is_screen_photo is True
    assert assessment.is_dark_theme is False

    # Warm caches (FFT plans/allocator) so the timing assertion measures the algorithm.
    enhance_document_image(photo[:120, :160], mode=EnhanceMode.AUTO)
    started = time.perf_counter()
    result = enhance_document_image(photo, mode=EnhanceMode.AUTO)
    elapsed = time.perf_counter() - started

    assert result.applied is True
    assert elapsed < 1.0, f"single-frame enhancement took {elapsed:.3f}s"
    assert result.after_paper_l >= 238.0, result.after_paper_l
    assert result.after_paper_l > result.before_paper_l + 30.0
    assert result.after_chroma_noise <= 0.5 * result.before_chroma_noise, (
        result.before_chroma_noise,
        result.after_chroma_noise,
    )

    # Solid black capsule survives the white-paper division
    lab = cv2.cvtColor(result.image, cv2.COLOR_BGR2LAB)
    capsule = lab[42:70, 250:520, 0]
    assert float(np.mean(capsule)) < 70.0

    # Colourful chart must not become grayscale
    assert _patch_chroma(result.image, 200, 270, 350, 405) >= 45.0
    assert _patch_chroma(result.image, 200, 270, 490, 545) >= 45.0

    # Residual tilt converges below 0.6 degrees
    residual = _estimate_skew_angle(
        cv2.cvtColor(result.image, cv2.COLOR_BGR2GRAY),
        max_deskew_deg=4.0,
    )
    assert abs(residual) < 0.6, residual


@pytest.mark.parametrize(
    "shape,dtype",
    [
        ((0, 0), np.uint8),
        ((0, 0, 3), np.uint8),
        ((1, 1, 3), np.uint8),
        ((15, 15, 3), np.uint8),
        ((32, 32, 3), np.uint8),
        ((4, 200, 3), np.uint8),
    ],
)
def test_degenerate_shapes_never_crash(shape: tuple[int, ...], dtype: object) -> None:
    image = np.full(shape, 128, dtype=dtype)
    assessment = detect_screen_photo(image)
    assert assessment.is_screen_photo is False
    auto = enhance_document_image(image, mode=EnhanceMode.AUTO)
    assert auto.applied is False
    assert auto.assessment.is_screen_photo is False
    assert auto.image.shape == image.shape
    result = enhance_document_image(image, mode=EnhanceMode.ON)
    assert result.image.shape == image.shape


def test_constant_black_white_and_mid_gray_are_safe() -> None:
    for value in (0, 128, 255):
        image = np.full((120, 160, 3), value, dtype=np.uint8)
        assert detect_screen_photo(image).is_screen_photo is False
        auto = enhance_document_image(image, mode=EnhanceMode.AUTO)
        assert auto.applied is False
        assert np.array_equal(auto.image, image)
        on = enhance_document_image(image, mode=EnhanceMode.ON)
        assert on.image.shape == image.shape


def test_grayscale_bgra_sliced_and_pil_modes_are_handled() -> None:
    photo = _camera_photo(tilt_deg=0.0)

    gray = cv2.cvtColor(photo, cv2.COLOR_BGR2GRAY)
    gray_res = enhance_document_image(gray, mode=EnhanceMode.ON, enable_deskew=False)
    assert gray_res.image.shape == gray.shape
    assert gray_res.image.dtype == np.uint8

    alpha = np.full((photo.shape[0], photo.shape[1], 1), 191, dtype=np.uint8)
    bgra = np.concatenate([photo, alpha], axis=2)
    bgra_res = enhance_document_image(bgra, mode=EnhanceMode.ON, enable_deskew=False)
    assert bgra_res.image.shape == bgra.shape
    assert np.array_equal(bgra_res.image[:, :, 3], alpha[:, :, 0])

    sliced = photo[::-1, ::2]
    assert not sliced.flags["C_CONTIGUOUS"]
    sliced_res = enhance_document_image(sliced, mode=EnhanceMode.AUTO)
    assert sliced_res.image.shape == sliced.shape
    assert sliced_res.applied is True

    rgb = Image.fromarray(cv2.cvtColor(photo, cv2.COLOR_BGR2RGB), mode="RGB")
    for mode in ("RGB", "RGBA", "L", "P"):
        source = rgb.convert(mode)
        output, res = enhance_pil_image(source, mode=EnhanceMode.ON, enable_deskew=False)
        assert res.applied is True
        assert output.mode == mode
        assert output.size == source.size


def test_invalid_mode_strings_raise_value_error() -> None:
    image = _clean_gray_card()
    with pytest.raises(ValueError):
        enhance_document_image(image, mode="AUTO_PLUS")
    with pytest.raises(ValueError):
        enhance_pil_image(Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)), mode="ultra")


def test_enhance_document_image_is_deterministic() -> None:
    photo = _camera_photo(tilt_deg=2.2)
    first = enhance_document_image(photo, mode=EnhanceMode.AUTO)
    second = enhance_document_image(photo, mode=EnhanceMode.AUTO)
    assert first.applied is True
    assert np.array_equal(first.image, second.image)
    assert first.skew_angle_deg == pytest.approx(second.skew_angle_deg)


# ==================================================================== wiring
def test_crop_figure_assets_honors_off_and_on_without_mutating_keyframe(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    keyframe = tmp_path / "job" / "keyframes" / f"{FRAME_ID}.png"
    _write_png(keyframe, photo)
    original_bytes = keyframe.read_bytes()
    keyframe_record = KeyframeRecord(
        frame_id=FRAME_ID,
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(keyframe),
        width=photo.shape[1],
        height=photo.shape[0],
    )

    def make_blocks() -> list[DocumentBlock]:
        return [
            DocumentBlock(
                block_id="fig",
                block_type=BlockType.FIGURE,
                figure_type=FigureType.DIAGRAM,
                figure_bbox={"x1": 0.05, "y1": 0.05, "x2": 0.95, "y2": 0.95},
                figure_frame_id=FRAME_ID,
            )
        ]

    off_dir = tmp_path / "off_assets"
    on_dir = tmp_path / "on_assets"
    warnings: list[str] = []
    crop_figure_assets(
        make_blocks(),
        keyframes_by_id={FRAME_ID: keyframe_record},
        assets_dir=off_dir,
        warnings=warnings,
        photo_enhance="off",
    )
    crop_figure_assets(
        make_blocks(),
        keyframes_by_id={FRAME_ID: keyframe_record},
        assets_dir=on_dir,
        warnings=warnings,
        photo_enhance="on",
    )

    raw = _read_png(off_dir / FIG_NAME)
    bright = _read_png(on_dir / FIG_NAME)
    assert _paper_l(raw) < 200.0
    assert _paper_l(bright) >= 240.0
    assert _paper_l(bright) > _paper_l(raw) + 40.0
    assert keyframe.read_bytes() == original_bytes
    with pytest.raises(ValueError):
        crop_figure_assets(
            make_blocks(),
            keyframes_by_id={FRAME_ID: keyframe_record},
            assets_dir=tmp_path / "bad",
            warnings=warnings,
            photo_enhance="turbo",
        )


def test_re_export_stages_enhanced_crops_without_touching_work_dirs(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    work_root, work, _ = _make_job(tmp_path, photo)
    keyframe = work / "keyframes" / f"{FRAME_ID}.png"
    asset = work / "assets" / FIG_NAME
    keyframe_bytes = keyframe.read_bytes()
    asset_bytes = asset.read_bytes()

    pipeline = VideoScribePipeline(work_root=work_root)
    out_on = tmp_path / "out_on"
    out_off = tmp_path / "out_off"
    pipeline.re_export(
        JOB_ID,
        work_dir=work,
        output_dir=out_on,
        options=_markdown_only(),
        photo_enhance="on",
    )
    pipeline.re_export(
        JOB_ID,
        work_dir=work,
        output_dir=out_off,
        options=_markdown_only(),
        photo_enhance="off",
    )

    assert keyframe.read_bytes() == keyframe_bytes
    assert asset.read_bytes() == asset_bytes

    bright = _read_png(out_on / "assets" / FIG_NAME)
    raw = _read_png(out_off / "assets" / FIG_NAME)
    assert _paper_l(bright) >= 240.0
    assert _paper_l(raw) < 200.0
    assert _paper_l(bright) > _paper_l(raw) + 40.0
    # "off" must reproduce the original raw crop pixel-for-pixel
    assert np.array_equal(raw, cv2.imread(str(asset), cv2.IMREAD_COLOR))


def test_re_export_path_traversal_and_foreign_keyframe_are_rejected(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    hostile_asset = "../../evil.png"
    work_root, work, _ = _make_job(tmp_path, photo, figure_asset_path=hostile_asset)
    consumer = tmp_path / "evil.png"
    if consumer.exists():
        consumer.unlink()

    pipeline = VideoScribePipeline(work_root=work_root)
    out_dir = tmp_path / "out"
    pipeline.re_export(
        JOB_ID, work_dir=work, output_dir=out_dir, options=_markdown_only(), photo_enhance="on"
    )
    assert not consumer.exists()
    assert not (work / "evil.png").exists()
    assert (out_dir / "artifact.md").exists() or any(out_dir.iterdir())

    # A keyframe record pointing outside work_dir/keyframes must not be read for crops.
    outside = tmp_path / "outside.png"
    _write_png(outside, photo)
    outside_bytes = outside.read_bytes()
    work_root2, work2, _ = _make_job(
        tmp_path / "second", photo, job_id="job_phase6_foreign", keyframe_image_path=outside
    )
    pipeline2 = VideoScribePipeline(work_root=work_root2)
    out2 = tmp_path / "out2"
    pipeline2.re_export(
        "job_phase6_foreign",
        work_dir=work2,
        output_dir=out2,
        options=_markdown_only(),
        photo_enhance="on",
    )
    assert outside.read_bytes() == outside_bytes
    # The synced raw asset survives gracefully (no crash, no dark crop replacement).
    exported = _read_png(out2 / "assets" / FIG_NAME)
    assert _paper_l(exported) < 200.0


def test_re_export_rejects_keyframe_path_with_embedded_null_byte(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    work_root, work, _ = _make_job(
        tmp_path, photo, keyframe_image_path="kf\x00evil.png"
    )

    pipeline = VideoScribePipeline(work_root=work_root)
    out_dir = tmp_path / "out"
    pipeline.re_export(
        JOB_ID,
        work_dir=work,
        output_dir=out_dir,
        options=_markdown_only(),
        photo_enhance="on",
    )

    # The hostile keyframe path is skipped; the raw asset survives the export.
    assert any(out_dir.iterdir())
    exported = _read_png(out_dir / "assets" / FIG_NAME)
    assert _paper_l(exported) < 200.0


def test_revision_crop_honors_photo_enhance(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    keyframe = tmp_path / "keyframes" / f"{FRAME_ID}.png"
    _write_png(keyframe, photo)
    original_bytes = keyframe.read_bytes()
    bbox = type("BBox", (), {"x1": 0.05, "y1": 0.05, "x2": 0.95, "y2": 0.95})()

    off_bytes = _crop_png(keyframe, bbox, photo_enhance="off")
    on_bytes = _crop_png(keyframe, bbox, photo_enhance="on")
    off = cv2.imdecode(np.frombuffer(off_bytes, np.uint8), cv2.IMREAD_COLOR)
    on = cv2.imdecode(np.frombuffer(on_bytes, np.uint8), cv2.IMREAD_COLOR)
    assert off is not None and on is not None
    assert _paper_l(on) >= 240.0
    assert _paper_l(off) < 200.0
    assert keyframe.read_bytes() == original_bytes


def test_apply_revision_patch_writes_enhanced_recrop(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    work_root, work, _ = _make_job(tmp_path, photo)
    keyframe_bytes = (work / "keyframes" / f"{FRAME_ID}.png").read_bytes()
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "job_id": JOB_ID,
        "edits": [
            {
                "block_id": "b2",
                "fields": {"figure_bbox": {"x1": 0.08, "y1": 0.08, "x2": 0.92, "y2": 0.92}},
                "reason": "recrop",
            }
        ],
    }
    pipeline = VideoScribePipeline(work_root=work_root)
    result = pipeline.apply_revision_patch(
        patch,
        JOB_ID,
        work_dir=work,
        run_export=False,
        generate_report=False,
        photo_enhance="on",
    )
    assert result.recropped_block_ids == ["b2"]
    produced = list((work / "assets").glob("fig_*.png"))
    assert produced
    assert max(_paper_l(_read_png(path)) for path in produced) >= 240.0
    assert (work / "keyframes" / f"{FRAME_ID}.png").read_bytes() == keyframe_bytes


# ======================================================================= CLI
def _invoke(*args: str):
    return CliRunner().invoke(app, list(args))


@pytest.mark.parametrize("command", ["extract", "import-batches", "export", "revise"])
def test_cli_invalid_enhance_exits_two(tmp_path: Path, command: str) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00")
    batches = tmp_path / "batches.json"
    batches.write_text("{}", encoding="utf-8")
    review = tmp_path / "review.json"
    review.write_text(
        json.dumps({"schema": "video-scribe-review/1.1", "job_id": JOB_ID, "items": []}),
        encoding="utf-8",
    )
    if command == "extract":
        result = _invoke("extract", str(video), "--enhance", "bogus")
    elif command == "import-batches":
        result = _invoke("import-batches", str(batches), "--work-dir", str(tmp_path), "--enhance", "BOGUS")
    elif command == "export":
        result = _invoke("export", "--work-dir", str(tmp_path), "--enhance", "turbo")
    else:
        result = _invoke("revise", "--vlm", "-r", str(review), "--enhance", "bogus")
    assert result.exit_code == 2, (command, result.output)


def test_cli_plan_only_rejects_enhance_conflict(tmp_path: Path) -> None:
    review = tmp_path / "review.json"
    review.write_text(
        json.dumps({"schema": "video-scribe-review/1.1", "job_id": JOB_ID, "items": []}),
        encoding="utf-8",
    )
    result = _invoke("revise", "--plan-only", "-r", str(review), "--enhance", "on")
    assert result.exit_code == 2, result.output


def test_cli_export_inherits_yaml_photo_enhance_without_clobbering(tmp_path: Path) -> None:
    photo = _camera_photo(tilt_deg=0.0)
    work_root, work, _ = _make_job(tmp_path, photo)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("export:\n  photo_enhance: off\n", encoding="utf-8")

    config = load_config(config_path)
    assert config.export.photo_enhance == "off"
    assert config.ingest.photo_enhance == "auto"

    out_dir = tmp_path / "cli_out"
    result = _invoke(
        "export",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "-o",
        str(out_dir),
        "-f",
        "md",
    )
    assert result.exit_code == 0, result.output
    exported = _read_png(out_dir / "assets" / FIG_NAME)
    # YAML "off" must survive an omitted --enhance: no brightening applied.
    assert _paper_l(exported) < 200.0
    assert (work / "keyframes" / f"{FRAME_ID}.png").is_file()

    out_on = tmp_path / "cli_out_on"
    forced = _invoke(
        "export",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "-o",
        str(out_on),
        "-f",
        "md",
        "--enhance",
        "ON",
    )
    assert forced.exit_code == 0, forced.output
    bright = _read_png(out_on / "assets" / FIG_NAME)
    assert _paper_l(bright) >= 240.0
    assert _paper_l(bright) > _paper_l(exported) + 40.0

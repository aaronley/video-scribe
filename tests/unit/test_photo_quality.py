"""Unit tests for Phase 8.3 photo burst dedup, 4-point dewarp, config, and prompts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import AppConfig, IngestConfig, load_config
from video_scribe.ingest.dewarp import (
    DEWARP_MODES,
    dewarp_document_image,
    dewarp_pil_image,
)
from video_scribe.ingest.images import (
    IMAGE_SEQUENCE_CODEC,
    filter_burst_duplicates,
    ingest_image_sequence,
    probe_image_sequence,
)
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.recognition.prompts import SYSTEM_PROMPT
from video_scribe.schemas.video import MotionMode
from video_scribe.state.store import JobStore

runner = CliRunner()


def _make_textured_page(
    w: int = 560,
    h: int = 720,
    *,
    seed: int = 0,
    page_variant: int = 0,
) -> np.ndarray:
    """Create a realistic document page image with distinct text/table bars and mild grain."""
    rng = np.random.default_rng(seed)
    canvas = np.full((h, w, 3), 240, dtype=np.float32)
    # Mild camera paper illumination gradient + fine sensor grain (continuous histogram)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    canvas -= (12.0 * (xx / w) + 8.0 * (yy / h))[:, :, np.newaxis]
    canvas += rng.normal(0.0, 2.5, size=(h, w, 3))
    img = np.clip(canvas, 0, 255).astype(np.uint8)

    # Heading + varied text line blocks so each page_variant has distinct structure
    y = 45 + (page_variant * 19) % 40
    cv2.rectangle(img, (40, y), (w - 80 - (page_variant * 23) % 120, y + 26), (25, 25, 25), -1)
    y += 55
    for line_idx in range(14):
        if (line_idx + page_variant) % 5 == 0:
            y += 18
            continue
        x1 = 40 + ((line_idx * 17 + page_variant * 53) % 70)
        x2 = w - 45 - ((line_idx * 31 + page_variant * 89) % 180)
        if x2 > x1 + 40:
            cv2.rectangle(img, (x1, y), (x2, y + 10), (35, 35, 35), -1)
        y += 30
        if y > h - 60:
            break
    # Add a distinct graphic block depending on page_variant
    gx = 60 + (page_variant * 97) % 240
    gy = 240 + (page_variant * 71) % 240
    cv2.rectangle(img, (gx, gy), (min(w - 40, gx + 150), min(h - 40, gy + 90)), (60, 80, 140), 3)
    return img


def _make_tilted_paper_on_desk(
    bg_w: int = 960,
    bg_h: int = 800,
    *,
    seed: int = 7,
    desk_luma: int = 48,
) -> np.ndarray:
    """Warp a realistic document page with ~15% keystone + tilt onto a dark textured desk."""
    rng = np.random.default_rng(seed)
    desk = np.full((bg_h, bg_w, 3), desk_luma, dtype=np.float32)
    desk += rng.normal(0.0, 3.0, size=(bg_h, bg_w, 3))
    bg = np.clip(desk, 0, 255).astype(np.uint8)

    page = _make_textured_page(540, 660, seed=seed + 100)
    ph, pw = page.shape[:2]
    src = np.array([[0, 0], [pw - 1, 0], [pw - 1, ph - 1], [0, ph - 1]], dtype=np.float32)
    dst = np.array(
        [[215, 70], [725, 105], [815, 725], [135, 695]],
        dtype=np.float32,
    )
    mat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(page, mat, (bg_w, bg_h))
    mask = cv2.warpPerspective(np.full((ph, pw), 255, dtype=np.uint8), mat, (bg_w, bg_h))
    bg[mask > 128] = warped[mask > 128]
    return bg


def _save_bgr(bgr: np.ndarray, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)).save(path, format="PNG")
    return path


def test_dewarp_rectifies_tilted_paper_photo_on_dark_desk() -> None:
    photo = _make_tilted_paper_on_desk()

    res_auto = dewarp_document_image(photo, mode="auto")
    assert res_auto.applied is True
    assert res_auto.mode == "auto"
    assert res_auto.corners is not None and len(res_auto.corners) == 4
    assert res_auto.max_edge_ratio >= 1.04 or res_auto.max_tilt_deg >= 2.0
    # Rectified output should be cropped closer to sheet dimensions than full 960x800 desk
    out_h, out_w = res_auto.image.shape[:2]
    assert 480 <= out_w <= 760
    assert 560 <= out_h <= 700

    res_on = dewarp_document_image(photo, mode="on")
    assert res_on.applied is True


def test_dewarp_auto_skips_clean_digital_screenshot() -> None:
    # Clean digital screenshot (discrete solid white background + crisp black bars)
    img = np.full((600, 800, 3), 255, dtype=np.uint8)
    for y in range(60, 520, 40):
        cv2.rectangle(img, (60, y), (740, y + 12), (20, 20, 20), -1)

    res = dewarp_document_image(img, mode="auto")
    assert res.applied is False
    assert res.reason == "clean_digital"
    assert np.array_equal(res.image, img)


def test_dewarp_mode_off_and_invalid_mode() -> None:
    photo = _make_tilted_paper_on_desk()
    res_off = dewarp_document_image(photo, mode="off")
    assert res_off.applied is False
    assert res_off.reason == "mode_off"
    assert np.array_equal(res_off.image, photo)

    with pytest.raises(ValueError, match="Invalid dewarp mode"):
        dewarp_document_image(photo, mode="bogus")


@pytest.mark.parametrize("pil_mode", ["RGB", "RGBA", "L", "P", "P_alpha", "LA", "1"])
def test_dewarp_pil_image_preserves_modes(pil_mode: str) -> None:
    bgr = _make_tilted_paper_on_desk()
    rgb_pil = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    if pil_mode == "P_alpha":
        src = rgb_pil.convert("RGBA").convert("P", palette=Image.Palette.ADAPTIVE)
        src.info["transparency"] = 0
        expected_mode = "P"
    else:
        src = rgb_pil.convert(pil_mode)
        expected_mode = pil_mode

    out, res = dewarp_pil_image(src, mode="on")
    try:
        assert res.applied is True
        assert out.mode == expected_mode
    finally:
        out.close()
        src.close()
        rgb_pil.close()


def test_burst_dedup_selects_sharpest_with_blurry_first_and_shifted_retakes(
    tmp_path: Path,
) -> None:
    page1 = _make_textured_page(600, 760, seed=1, page_variant=0)
    page1_blurry = cv2.GaussianBlur(page1, (15, 15), 4.0)
    # Shift sharp page 1 by (+12px, -8px) simulating handheld retake
    mat = np.float32([[1, 0, 12], [0, 1, -8]])
    page1_sharp_shifted = cv2.warpAffine(
        page1, mat, (600, 760), borderMode=cv2.BORDER_REPLICATE
    )
    page2 = _make_textured_page(600, 760, seed=2, page_variant=3)

    p1_blur = _save_bgr(page1_blurry, tmp_path / "01_blur.png")
    p1_sharp = _save_bgr(page1_sharp_shifted, tmp_path / "02_sharp.png")
    p2 = _save_bgr(page2, tmp_path / "03_page2.png")

    result = filter_burst_duplicates([p1_blur, p1_sharp, p2])
    assert result.kept_paths == [p1_sharp.resolve(), p2.resolve()]
    assert len(result.dropped) == 1
    dropped = result.dropped[0]
    assert dropped.filename == "01_blur.png"
    assert dropped.kept_frame_id == "kf_00000"
    assert dropped.kept_original_path == str(p1_sharp.resolve())
    assert dropped.kept_sharpness > dropped.sharpness


def test_burst_dedup_deterministic_earlier_tie_break(tmp_path: Path) -> None:
    page = _make_textured_page(400, 500, seed=11, page_variant=1)
    p1 = _save_bgr(page, tmp_path / "a.png")
    p2 = _save_bgr(page, tmp_path / "b.png")
    result = filter_burst_duplicates([p1, p2])
    assert result.kept_paths == [p1.resolve()]
    assert [d.filename for d in result.dropped] == ["b.png"]


def test_pipeline_scan_images_dedup_and_dewarp_and_idempotent_rerun(
    tmp_path: Path,
) -> None:
    photos = tmp_path / "photos"
    tilted = _make_tilted_paper_on_desk(seed=21)
    tilted_blur = cv2.GaussianBlur(tilted, (15, 15), 4.0)
    page2 = _make_textured_page(600, 760, seed=22, page_variant=4)

    _save_bgr(tilted_blur, photos / "01.png")
    _save_bgr(tilted, photos / "02.png")
    _save_bgr(page2, photos / "03.png")

    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path / "work")
    scan1 = pipeline.scan_images(
        [photos],
        job_id="p83_job",
        dedup_burst=True,
        dewarp="auto",
    )
    assert len(scan1.keyframes) == 2
    assert scan1.manifest.total_keyframes == 2
    assert scan1.manifest.video_meta.duration_sec == 1.0
    # First surviving keyframe (02.png) was dewarped, so width < 960
    assert scan1.keyframes[0].width < 960
    assert scan1.manifest.video_meta.width == scan1.keyframes[0].width
    assert scan1.manifest.video_meta.height == scan1.keyframes[0].height

    sources_path = scan1.work_dir / "image_sources.json"
    sources = json.loads(sources_path.read_text(encoding="utf-8"))
    assert sources["codec"] == IMAGE_SEQUENCE_CODEC
    assert sources["source_path"] == str(photos.resolve())
    assert sources["total_input_images"] == 3
    assert sources["total_images"] == 2
    assert sources["dedup_burst"] is True
    assert sources["dewarp_mode"] == "auto"
    assert sources["dewarped_count"] == 1
    assert len(sources["dropped_duplicates"]) == 1
    assert sources["dropped_duplicates"][0]["filename"] == "01.png"
    assert sources["images"][0]["dewarped"] is True
    assert sources["images"][0]["dewarp_corners"] is not None

    # Idempotent re-run must NOT wipe keyframes or overwrite post-dedup/post-dewarp video_meta
    kf0_mtime = Path(scan1.keyframes[0].image_path).stat().st_mtime_ns
    scan2 = pipeline.scan_images(
        [photos],
        job_id="p83_job",
        dedup_burst=True,
        dewarp="auto",
    )
    assert len(scan2.keyframes) == 2
    assert scan2.manifest.video_meta.duration_sec == 1.0
    assert scan2.manifest.video_meta.width == scan1.keyframes[0].width
    assert Path(scan2.keyframes[0].image_path).stat().st_mtime_ns == kf0_mtime


def test_config_yaml_1_1_bool_and_fingerprint_sensitivity(tmp_path: Path) -> None:
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        "ingest:\n"
        "  photo_dewarp: off\n"
        "  photo_dedup_burst: true\n"
        "  photo_burst_dhash_threshold: 8\n"
        "  photo_burst_ssim_threshold: 0.85\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.ingest.photo_dewarp == "off"
    assert cfg.ingest.photo_dedup_burst is True
    assert cfg.ingest.photo_burst_dhash_threshold == 8
    assert cfg.ingest.photo_burst_ssim_threshold == 0.85
    assert IngestConfig(photo_dewarp=True).photo_dewarp == "on"  # type: ignore[arg-type]

    p1 = _save_bgr(_make_textured_page(200, 200, seed=1), tmp_path / "p1.png")
    base = probe_image_sequence([p1], source_display_path=p1, effective_sort="input")
    same = probe_image_sequence(
        [p1],
        source_display_path=p1,
        effective_sort="input",
        dedup_burst=False,
        dewarp_mode="auto",
    )
    assert base.sha256_head == same.sha256_head

    m_dedup = probe_image_sequence(
        [p1],
        source_display_path=p1,
        effective_sort="input",
        dedup_burst=True,
        dewarp_mode="auto",
    )
    m_dedup_strict = probe_image_sequence(
        [p1],
        source_display_path=p1,
        effective_sort="input",
        dedup_burst=True,
        dewarp_mode="auto",
        burst_dhash_threshold=6,
    )
    m_dewarp_off = probe_image_sequence(
        [p1],
        source_display_path=p1,
        effective_sort="input",
        dedup_burst=False,
        dewarp_mode="off",
    )
    hashes = {
        base.sha256_head,
        m_dedup.sha256_head,
        m_dedup_strict.sha256_head,
        m_dewarp_off.sha256_head,
    }
    assert len(hashes) == 4


def test_system_prompt_contains_functional_spec_photo_guidance() -> None:
    assert "stateDiagram-v2" in SYSTEM_PROMPT
    assert "continued_from_prev" in SYSTEM_PROMPT
    assert "preceding paragraph block" in SYSTEM_PROMPT
    assert "camera bezels" in SYSTEM_PROMPT
    assert DEWARP_MODES == ("auto", "on", "off")


def test_cli_dewarp_and_dedup_burst_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p1 = _save_bgr(_make_textured_page(200, 200, seed=1), tmp_path / "p1.png")

    bad_scan = runner.invoke(app, ["scan-images", str(p1), "--dewarp", "invalid"])
    assert bad_scan.exit_code == 2

    bad_extract = runner.invoke(app, ["extract-images", str(p1), "--dewarp", "invalid"])
    assert bad_extract.exit_code == 2

    captured: dict[str, Any] = {}

    class _FakePipeline:
        def scan_images(self, inputs: list[Path], **kwargs: Any) -> Any:
            captured["scan"] = kwargs
            store = JobStore(tmp_path / "w")
            meta = probe_image_sequence(
                inputs, source_display_path=inputs[0], effective_sort="input"
            )
            res = ingest_image_sequence(inputs, tmp_path / "w", store, meta=meta)
            from video_scribe.pipeline import ScanResult
            from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName

            manifest = JobManifest(
                job_id="fake",
                video_meta=res.video_meta,
                requested_mode=MotionMode.PAGE_FLIP,
                detected_mode=MotionMode.PAGE_FLIP,
                current_stage=StageName.EXTRACT_FRAMES,
                status=JobStatus.PAUSED,
                total_keyframes=1,
                total_batches=1,
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            )
            return ScanResult(
                job_id="fake",
                work_dir=tmp_path / "w",
                manifest=manifest,
                keyframes=res.keyframes,
                plan_path=tmp_path / "w" / "batches_plan.json",
            )

    monkeypatch.setattr("video_scribe.cli._pipeline", lambda *a, **kw: _FakePipeline())
    ok = runner.invoke(
        app,
        ["scan-images", str(p1), "--dedup-burst", "--dewarp", "off", "--json"],
    )
    assert ok.exit_code == 0, ok.output
    assert captured["scan"]["dedup_burst"] is True
    assert captured["scan"]["dewarp"] == "off"

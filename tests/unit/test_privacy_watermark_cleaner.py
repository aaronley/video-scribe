"""Independent unit tests for FF-03 watermark attenuation (P3.1).

Written by the adversarial test engineer to stress the security-relevant
invariants of ``watermark_cleaner`` and its Z1 integration:

* attenuation modes and no-op / byte-identical guarantees,
* watermark contrast attenuation vs body-ink retention,
* PIL wrapper mode/copy/cancel semantics,
* monotonic policy configuration and fingerprinting,
* zero PROTECTED / SECRET_BODY bypass even with attenuation enabled.
"""

from __future__ import annotations

import io
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image
from pydantic import ValidationError

from video_scribe.cancellation import CancelToken, JobCancelledError
from video_scribe.config import (
    PrivacyChecksConfig,
    PrivacyConfig,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.privacy.detectors.ui_chrome_detector import (
    detect_white_page_horizontal_bounds,
)
from video_scribe.privacy.engine import PrivacyEngine
from video_scribe.privacy.metadata import verify_image_metadata_clean
from video_scribe.privacy.models import PrivacyPolicyError, SanitizationPlan
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import sanitize_frame_to_z1
from video_scribe.privacy.watermark_cleaner import (
    WatermarkAttenuationMode,
    attenuate_faint_watermarks,
    attenuate_faint_watermarks_pil,
    clean_residual_moire_watermarks,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
)

_TILE_W = 220
_TILE_H = 110
_WM_TINT = 190
_WM_ALPHA = 0.20
_WM_POSITIONS: tuple[tuple[int, int], ...] = (
    (620, 280),
    (940, 280),
    (100, 760),
    (620, 760),
    (940, 760),
)
_PAPER = 252


# --------------------------------------------------------------------------- helpers
def _source(source_id: str = "src_wm_01", frame_id: str = "f_001") -> SourceRef:
    return SourceRef(job_id="job_wm_01", source_id=source_id, frame_id=frame_id)


def _make_watermark_tile(angle: float = 24.0) -> np.ndarray:
    tile = np.zeros((_TILE_H, _TILE_W), dtype=np.uint8)
    cv2.putText(
        tile,
        "DRAFT",
        (18, 72),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.1,
        255,
        3,
        cv2.LINE_AA,
    )
    center = (_TILE_W / 2.0, _TILE_H / 2.0)
    rot = cv2.getRotationMatrix2D(center, angle, 1.0)
    return cv2.warpAffine(tile, rot, (_TILE_W, _TILE_H))


_TILE_MASK = _make_watermark_tile() > 80


def _overlay_watermark(
    bgr: np.ndarray,
    *,
    positions: tuple[tuple[int, int], ...] = _WM_POSITIONS,
) -> np.ndarray:
    out = bgr.astype(np.float32).copy()
    h, w = out.shape[:2]
    for px, py in positions:
        y2 = min(h, py + _TILE_H)
        x2 = min(w, px + _TILE_W)
        if y2 <= py or x2 <= px:
            continue
        mask = _TILE_MASK[: y2 - py, : x2 - px]
        for ch in range(3):
            region = out[py:y2, px:x2, ch]
            region[mask] = (1.0 - _WM_ALPHA) * region[mask] + _WM_ALPHA * float(_WM_TINT)
    return np.clip(out, 0, 255).astype(np.uint8)


def _draw_document() -> np.ndarray:
    """White document: dark body text, light-gray table header, vivid chart."""
    canvas = np.full((900, 1200, 3), _PAPER, dtype=np.uint8)
    cv2.putText(
        canvas,
        "Quarterly Engineering Architecture Review",
        (80, 70),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (20, 20, 20),
        2,
        cv2.LINE_AA,
    )
    lines = (
        "1. Streaming extraction keeps O(1) memory across long videos.",
        "2. Deterministic stitching preserves table structure exactly.",
        "3. Local preprocessing freezes sanitized artifacts before egress.",
        "4. All transforms record finite invertible matrices and bounds.",
    )
    for idx, line in enumerate(lines):
        cv2.putText(
            canvas,
            line,
            (80, 130 + idx * 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.62,
            (22, 22, 22),
            2,
            cv2.LINE_AA,
        )

    # Light-gray table header fill (must NOT be bleached by attenuation).
    tx1, ty1, tx2, ty2 = 80, 400, 600, 740
    cv2.rectangle(canvas, (tx1, ty1), (tx2, ty1 + 66), (226, 226, 226), -1)
    cv2.rectangle(canvas, (tx1, ty1), (tx2, ty2), (35, 35, 35), 2)
    for r in range(1, 5):
        cv2.line(canvas, (tx1, ty1 + r * 68), (tx2, ty1 + r * 68), (150, 150, 150), 1)
    for c in (250, 420):
        cv2.line(canvas, (c, ty1), (c, ty2), (150, 150, 150), 1)
    rows = (
        ("module", "18 ms"),
        ("aligner", "42 ms"),
        ("healer", "15 ms"),
        ("exporter", "9 ms"),
        ("renderer", "27 ms"),
    )
    for r_idx, (name, value) in enumerate(rows):
        y = ty1 + 66 + r_idx * 68 + 42
        cv2.putText(canvas, name, (95, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (25, 25, 25), 2)
        cv2.putText(canvas, value, (435, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (25, 25, 25), 2)

    # Vivid colored chart bars (saturation must be preserved).
    cv2.rectangle(canvas, (680, 400), (1140, 740), (40, 40, 40), 2)
    colors = ((30, 40, 220), (40, 200, 60), (200, 40, 220), (40, 180, 220))
    for idx, color in enumerate(colors):
        x = 710 + idx * 105
        cv2.rectangle(canvas, (x, 470 + idx * 20), (x + 70, 720), color, -1)
    return canvas


def _wm_document() -> np.ndarray:
    return _overlay_watermark(_draw_document())


def _clean_digital_screenshot() -> np.ndarray:
    """Clean digital doc with soft UI shading and 1px light-gray gridlines."""
    canvas = np.full((900, 1200, 3), _PAPER, dtype=np.float32)
    # Soft, very low-frequency UI shading.
    ys = np.arange(900, dtype=np.float32)[:, None, None]
    shade = 5.0 * np.cos((ys / 900.0) * np.pi)
    canvas += shade
    canvas = np.clip(canvas, 0, 255).astype(np.uint8)

    cv2.putText(
        canvas,
        "Release Notes",
        (90, 90),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (25, 25, 25),
        2,
        cv2.LINE_AA,
    )
    for idx in range(4):
        cv2.putText(
            canvas,
            f"Panel item {idx + 1}: deterministic local pipeline",
            (90, 150 + idx * 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (30, 30, 30),
            2,
            cv2.LINE_AA,
        )
    # 1px light-gray gridlines (UI chrome, not a watermark).
    for x in range(100, 1100, 40):
        canvas[420:700, x] = (203, 203, 203)
    for y in range(420, 700, 40):
        canvas[y, 100:1100] = (203, 203, 203)
    return canvas


def _dark_document() -> np.ndarray:
    canvas = np.full((900, 1200, 3), 24, dtype=np.uint8)
    cv2.putText(
        canvas,
        "Dark Mode Specification",
        (90, 90),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (225, 225, 225),
        2,
        cv2.LINE_AA,
    )
    for idx in range(4):
        cv2.putText(
            canvas,
            f"Line {idx + 1}: readable body copy on dark background",
            (90, 150 + idx * 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (215, 215, 215),
            2,
            cv2.LINE_AA,
        )
    return canvas


def _gray(bgr: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)


def _wm_region_stats(bgr: np.ndarray) -> tuple[float, float]:
    """Return (mean watermark deviation from paper, mean chroma) in a clean tile region."""
    px, py = _WM_POSITIONS[0]
    y2 = min(bgr.shape[0], py + _TILE_H)
    x2 = min(bgr.shape[1], px + _TILE_W)
    mask = _TILE_MASK[: y2 - py, : x2 - px]
    region = bgr[py:y2, px:x2]
    gray = _gray(region)
    deviation = float(np.mean(np.clip(_PAPER - gray[mask], 0, 255)))
    return deviation, 0.0


def _save_jpeg(path: Path, bgr: np.ndarray, *, exif: Image.Exif | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    kwargs: dict[str, object] = {
        "format": "JPEG",
        "quality": 95,
        "subsampling": 0,
    }
    if exif is not None:
        kwargs["exif"] = exif.tobytes()
    Image.fromarray(rgb).save(path, **kwargs)


def _engine_with_config(config: PrivacyConfig) -> PrivacyEngine:
    return PrivacyEngine(policy_engine=PrivacyPolicyEngine(config=config))


def _on_policy(**overrides: object) -> PrivacyConfig:
    base: dict[str, object] = {
        "enabled": True,
        "require_authorization": False,
        "default_decision": PrivacyDecision.ALLOW,
        "watermark_attenuation": "on",
        "checks": PrivacyChecksConfig(
            visual_repeat=False,
            visual_logo=False,
            visual_dynamic=False,
        ),
    }
    base.update(overrides)
    return PrivacyConfig(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- modes
def test_attenuation_modes_and_invalid_mode_rejection() -> None:
    src = _wm_document()

    off = attenuate_faint_watermarks(src, mode="off")
    assert off.applied is False
    assert off.detected_faint_watermark is False
    assert off.mode == WatermarkAttenuationMode.OFF
    assert np.array_equal(off.image, src)

    auto = attenuate_faint_watermarks(src, mode="auto")
    assert auto.applied is True
    assert auto.detected_faint_watermark is True
    assert auto.mode == WatermarkAttenuationMode.AUTO

    on = attenuate_faint_watermarks(src, mode=WatermarkAttenuationMode.ON)
    assert on.applied is True
    assert on.mode == WatermarkAttenuationMode.ON

    for bad in ("bogus", "", " auto!", 7, None, object()):
        with pytest.raises(ValueError):
            attenuate_faint_watermarks(src, mode=bad)  # type: ignore[arg-type]

    clean = Image.new("RGB", (64, 64), (255, 255, 255))
    for bad in ("bogus", 3):
        with pytest.raises(ValueError):
            attenuate_faint_watermarks_pil(clean, mode=bad)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- no-ops
def test_clean_digital_screenshot_auto_is_byte_identical_noop() -> None:
    src = _clean_digital_screenshot()
    res = attenuate_faint_watermarks(src, mode="auto")
    assert res.applied is False
    assert np.array_equal(res.image, src)
    assert res.image.shape == src.shape
    assert res.image.dtype == np.uint8
    assert res.ink_retention_ratio == 1.0


def test_full_white_and_clean_document_auto_noop() -> None:
    white = np.full((320, 480, 3), 255, dtype=np.uint8)
    res_white = attenuate_faint_watermarks(white, mode="auto")
    assert res_white.applied is False
    assert np.array_equal(res_white.image, white)

    clean_doc = _draw_document()
    res_doc = attenuate_faint_watermarks(clean_doc, mode="auto")
    assert res_doc.applied is False
    assert res_doc.detected_faint_watermark is False
    assert np.array_equal(res_doc.image, clean_doc)


def test_dark_theme_auto_and_on_are_noop() -> None:
    dark = _dark_document()
    for mode in ("auto", "on"):
        res = attenuate_faint_watermarks(dark, mode=mode)
        assert res.applied is False, mode
        assert res.detected_faint_watermark is False, mode
        assert np.array_equal(res.image, dark), mode


# --------------------------------------------------------------------------- attenuation quality
def test_synthetic_watermark_attenuated_with_ink_and_shading_preserved() -> None:
    src = _wm_document()
    res = attenuate_faint_watermarks(src, mode="auto")
    assert res.applied is True
    assert res.detected_faint_watermark is True

    # 1. >= 75% contrast attenuation on non-ink watermark glyph pixels.
    before_dev, _ = _wm_region_stats(src)
    after_dev, _ = _wm_region_stats(res.image)
    assert before_dev > 5.0
    assert after_dev <= 0.25 * before_dev, (
        f"watermark contrast only dropped {before_dev:.2f} -> {after_dev:.2f}"
    )

    # 2. >= 98% body ink retention and dark text stays dark.
    src_gray = _gray(src)
    out_gray = _gray(res.image)
    ink = src_gray < 80
    assert int(ink.sum()) > 5000
    kept = np.mean(out_gray[ink] < 80)
    assert kept >= 0.98
    assert res.ink_retention_ratio >= 0.98

    # 3. Vivid chart pixels keep saturation.
    src_chroma = (src.max(axis=2).astype(np.int16) - src.min(axis=2).astype(np.int16))
    out_chroma = (
        res.image.max(axis=2).astype(np.int16) - res.image.min(axis=2).astype(np.int16)
    )
    vivid = src_chroma >= 60
    assert int(vivid.sum()) > 5000
    chroma_delta = float(np.mean(np.abs(out_chroma[vivid] - src_chroma[vivid])))
    assert chroma_delta < 12.0, f"chart chroma shifted by {chroma_delta:.2f}"

    # 4. Uniform light-gray table header fill is not bleached towards 255.
    header = (slice(404, 462), slice(84, 596))
    before_header = float(np.median(src[header]))
    after_header = float(np.median(res.image[header]))
    assert abs(after_header - before_header) < 12.0


def test_on_mode_also_attenuates_without_gate() -> None:
    src = _wm_document()
    res = attenuate_faint_watermarks(src, mode="on")
    assert res.applied is True
    before_dev, _ = _wm_region_stats(src)
    after_dev, _ = _wm_region_stats(res.image)
    assert after_dev <= 0.25 * before_dev


# --------------------------------------------------------------------------- PIL wrapper
@pytest.mark.parametrize("mode", ["RGB", "RGBA", "L", "P"])
def test_pil_wrapper_supports_modes_and_copy_flag(mode: str) -> None:
    clean = Image.new("RGB", (160, 120), (250, 250, 250)).convert(mode)
    shared, shared_result = attenuate_faint_watermarks_pil(
        clean, mode="auto", copy_if_unchanged=False
    )
    assert shared is clean
    assert shared.mode == mode
    assert shared_result.applied is False

    copied, copied_result = attenuate_faint_watermarks_pil(
        clean, mode="auto", copy_if_unchanged=True
    )
    assert copied is not clean
    assert copied.mode == mode
    assert copied_result.applied is False
    assert np.array_equal(np.asarray(copied), np.asarray(clean))


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "L", "P"])
def test_pil_wrapper_applied_modes_preserve_mode(mode: str) -> None:
    base_rgb = Image.fromarray(cv2.cvtColor(_wm_document(), cv2.COLOR_BGR2RGB))
    if mode == "L":
        image = base_rgb.convert("L")
    else:
        image = base_rgb.convert(mode)

    res, res_meta = attenuate_faint_watermarks_pil(
        image, mode="on", copy_if_unchanged=True
    )
    assert res.mode == mode
    assert res_meta.applied is True
    assert not np.array_equal(np.asarray(res), np.asarray(image))


def test_pil_wrapper_pre_cancelled_raises() -> None:
    token = CancelToken()
    token.cancel("stopped", "test")
    with pytest.raises(JobCancelledError):
        attenuate_faint_watermarks_pil(
            Image.new("RGB", (64, 64), (255, 255, 255)),
            mode="auto",
            cancel_token=token,
        )
    with pytest.raises(JobCancelledError):
        attenuate_faint_watermarks(
            np.full((64, 64, 3), 255, dtype=np.uint8),
            mode="auto",
            cancel_token=token,
        )


# --------------------------------------------------------------------------- policy config
def test_privacy_config_default_and_yaml_bool_normalization() -> None:
    assert PrivacyConfig().watermark_attenuation == "off"
    assert PrivacyConfig(watermark_attenuation=True).watermark_attenuation == "on"
    assert PrivacyConfig(watermark_attenuation=False).watermark_attenuation == "off"
    assert PrivacyConfig(watermark_attenuation=" AUTO ").watermark_attenuation == "auto"
    assert PrivacyConfig(watermark_attenuation="On").watermark_attenuation == "on"
    with pytest.raises(ValidationError):
        PrivacyConfig(watermark_attenuation="sometimes")


def test_merge_and_org_policy_are_monotonic() -> None:
    # Org policy omitting the field must preserve the user's auto.
    user_auto = PrivacyConfig(watermark_attenuation="auto")
    assert merge_privacy_configs([user_auto, PrivacyConfig()]).watermark_attenuation == "auto"
    assert tighten_with_org_policy(user_auto, PrivacyConfig()).watermark_attenuation == "auto"

    # Org policy locking "on" cannot be downgraded to off/auto.
    locked_on = PrivacyConfig(watermark_attenuation="on")
    tightened_off = tighten_with_org_policy(
        PrivacyConfig(watermark_attenuation="off"), locked_on
    )
    tightened_auto = tighten_with_org_policy(
        PrivacyConfig(watermark_attenuation="auto"), locked_on
    )
    assert tightened_off.watermark_attenuation == "on"
    assert tightened_auto.watermark_attenuation == "on"
    merged_off = merge_privacy_configs([PrivacyConfig(watermark_attenuation="off"), locked_on])
    assert merged_off.watermark_attenuation == "on"

    # Org policy locking "auto" beats user off but cannot beat user on.
    locked_auto = PrivacyConfig(watermark_attenuation="auto")
    tightened_auto_locked = tighten_with_org_policy(
        PrivacyConfig(watermark_attenuation="off"), locked_auto
    )
    tightened_on = tighten_with_org_policy(
        PrivacyConfig(watermark_attenuation="on"), locked_auto
    )
    assert tightened_auto_locked.watermark_attenuation == "auto"
    assert tightened_on.watermark_attenuation == "on"
    merged_on = merge_privacy_configs([PrivacyConfig(watermark_attenuation="on"), locked_auto])
    assert merged_on.watermark_attenuation == "on"


def test_policy_fingerprint_changes_with_watermark_mode() -> None:
    fingerprints = {
        mode: PrivacyPolicyEngine(
            config=PrivacyConfig(watermark_attenuation=mode)  # type: ignore[arg-type]
        ).policy_fingerprint
        for mode in ("off", "auto", "on")
    }
    assert len(set(fingerprints.values())) == 3


# --------------------------------------------------------------------------- Z1 integration
def test_z1_rejects_protected_finding_even_with_watermark_on(tmp_path: Path) -> None:
    z0 = tmp_path / "z0.png"
    Image.fromarray(cv2.cvtColor(_wm_document(), cv2.COLOR_BGR2RGB)).save(z0)
    src = _source("prot_direct")
    protected = PrivacyFinding(
        finding_id="f_prot",
        source=src,
        category=MarkCategory.PROTECTED,
        confidence=0.99,
        detector_id="privacy.metadata.protected_keyword",
        detector_version="1.0.0",
        bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.3, y2=0.2),
        policy_reason=ReasonCode.PROTECTED_MARK,
    )
    with pytest.raises(PrivacyPolicyError):
        sanitize_frame_to_z1(
            z0,
            z1_dir=tmp_path / "z1",
            source=src,
            policy_fingerprint="fp",
            enhance_mode="off",
            watermark_attenuation="on",
            findings=(protected,),
        )

    # A plan that claims ALLOW while carrying a PROTECTED mark is rejected too.
    plan = SanitizationPlan(
        job_id=src.job_id,
        source_id=src.source_id,
        frame_id=src.frame_id,
        policy_fingerprint="fp",
        decision=PrivacyDecision.ALLOW,
        findings=(protected,),
    )
    with pytest.raises(PrivacyPolicyError):
        sanitize_frame_to_z1(
            z0,
            z1_dir=tmp_path / "z1",
            source=src,
            policy_fingerprint="fp",
            enhance_mode="off",
            watermark_attenuation="on",
            plan=plan,
        )


def test_z1_engine_blocks_protected_metadata_with_watermark_on(tmp_path: Path) -> None:
    exif = Image.Exif()
    exif[0x8298] = "Acme Corp"
    z0 = tmp_path / "protected.jpg"
    _save_jpeg(z0, _wm_document(), exif=exif)

    engine = _engine_with_config(_on_policy())
    z1_dir = tmp_path / "z1"
    with pytest.raises(PrivacyPolicyError) as excinfo:
        engine.prepare_frame(
            z0,
            z1_dir=z1_dir,
            source=_source("prot_engine"),
            enhance_mode="off",
        )
    assert ReasonCode.PROTECTED_MARK in excinfo.value.reason_codes
    assert not z1_dir.exists() or not any(z1_dir.iterdir())


def test_z1_engine_attenuates_authorized_frame_and_strips_metadata(tmp_path: Path) -> None:
    exif = Image.Exif()
    exif[0x010F] = "Canon"
    exif[0x0110] = "EOS-1D"
    z0 = tmp_path / "authorized.jpg"
    _save_jpeg(z0, _wm_document(), exif=exif)

    engine = _engine_with_config(_on_policy())
    artifact = engine.prepare_frame(
        z0,
        z1_dir=tmp_path / "z1",
        source=_source("auth_engine"),
        enhance_mode="off",
    )

    assert artifact.output_path.exists()
    assert verify_image_metadata_clean(artifact.frozen_bytes) == []

    with Image.open(io.BytesIO(artifact.frozen_bytes)) as z1_img:
        z1_bgr = cv2.cvtColor(np.asarray(z1_img.convert("RGB")), cv2.COLOR_RGB2BGR)
    z0_bgr = cv2.imread(str(z0), cv2.IMREAD_COLOR)
    assert z0_bgr is not None
    assert z1_bgr.shape == z0_bgr.shape

    before_dev, _ = _wm_region_stats(z0_bgr)
    after_dev, _ = _wm_region_stats(z1_bgr)
    assert before_dev > 5.0
    assert after_dev <= 0.25 * before_dev


def test_z1_invalid_watermark_mode_rejected(tmp_path: Path) -> None:
    z0 = tmp_path / "z0.png"
    Image.new("RGB", (64, 64), (255, 255, 255)).save(z0)
    with pytest.raises(ValueError):
        sanitize_frame_to_z1(
            z0,
            z1_dir=tmp_path / "z1",
            source=_source("bad_mode"),
            policy_fingerprint="fp",
            enhance_mode="off",
            watermark_attenuation="bogus",
        )


def test_clean_residual_moire_watermarks_removes_streaks_and_preserves_fine_details() -> None:
    canvas = np.full((320, 480, 3), 254, dtype=np.uint8)
    # 1. Isolated faint vertical LCD moire-watermark streaks (gray 215, 1px wide)
    for x in range(40, 200, 8):
        canvas[60:95, x] = (215, 215, 215)
    # 2. Thin light-gray underline (12px wide, gray 215 -> MUST stay preserved)
    canvas[150, 60:72] = (215, 215, 215)
    # 3. Thin diagonal curve/line (width >= 6px, gray 205 -> MUST stay preserved)
    cv2.line(canvas, (260, 70), (310, 120), (205, 205, 205), 1, cv2.LINE_AA)
    # 4. Light-gray shaded table header box (226 -> MUST stay preserved)
    canvas[180:230, 50:220] = (226, 226, 226)
    # 5. Thin dark text (< 196 -> MUST stay preserved)
    cv2.putText(canvas, "mABS_v1", (260, 210), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (120, 120, 120), 1)
    # 6. Vivid colored line -> MUST stay preserved
    cv2.line(canvas, (260, 250), (360, 250), (220, 80, 40), 2)

    cleaned = clean_residual_moire_watermarks(canvas)

    # Vertical moire streaks should be washed near-white
    streak_region = cleaned[65:90, 40:200, 0]
    assert float(np.mean(streak_region < 245)) < 0.02
    # Underline preserved
    assert int(np.min(cleaned[150, 60:72, 0])) <= 218
    # Diagonal thin stroke preserved
    assert int(np.min(cleaned[90:100, 280:290, 0])) <= 210
    # Light-gray shaded table header preserved
    assert float(np.mean(cleaned[190:220, 60:210, 0])) <= 230.0
    # Vivid line preserved
    assert int(cleaned[250, 310, 0]) >= 210


def test_clean_residual_moire_watermarks_noop_on_smooth_digital_shading() -> None:
    digital = _clean_digital_screenshot()
    cleaned = clean_residual_moire_watermarks(digital)
    assert np.array_equal(cleaned, digital)


def test_detect_white_page_horizontal_bounds_trims_gray_viewer_margins() -> None:
    frame = np.full((400, 1000, 3), 210, dtype=np.uint8)
    frame[:, 150:850] = 253
    bounds = detect_white_page_horizontal_bounds(frame, inner_trim_px=4)
    assert bounds == (154, 846)
    # Full-bleed white page returns None
    full_white = np.full((400, 1000, 3), 253, dtype=np.uint8)
    assert detect_white_page_horizontal_bounds(full_white) is None

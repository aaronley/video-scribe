"""Read-only implicit visual signal & steganographic risk analyzer (H-ADR-09).

Strictly read-only statistical detection & provenance-bound risk evidence.
Contains ZERO payload extraction, ZERO watermark cracking, ZERO DLP evasion,
and ZERO network imports.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Literal

import cv2
import numpy as np
import numpy.typing as npt

from video_scribe.privacy.detectors.protocol import DetectorBackend, DetectorCapability
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    ImplicitSignalCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

__all__ = [
    "ImplicitSignalRiskDetector",
    "StegoRiskAssessment",
    "StegoRiskMetrics",
]

_MIN_SIDE = 16


@dataclass(frozen=True, slots=True)
class StegoRiskMetrics:
    """Read-only statistical telemetry computed by :class:`ImplicitSignalRiskDetector`."""

    lsb_pov_score: float
    flat_lsb_entropy: float
    flat_lsb_transition_rate: float
    flat_msb_fraction: float
    jpeg_blockiness_ratio: float
    jpeg_blockiness_excess: float
    microdot_kurtosis: float
    microdot_density: float
    residual_fft_peak_snr: float
    background_hf_std: float
    chroma_noise: float
    illumination_unevenness: float
    is_clean_digital: bool


@dataclass(frozen=True, slots=True)
class StegoRiskAssessment:
    """Conservative policy outcome and provenance-bound evidence for one frame."""

    category: ImplicitSignalCategory | None
    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    evidence: tuple[DetectionEvidence, ...]
    metrics: StegoRiskMetrics


def _to_bgr_u8(
    image: np.ndarray,
    *,
    input_color_order: Literal["bgr", "rgb"] = "bgr",
) -> npt.NDArray[np.uint8]:
    arr = np.ascontiguousarray(image)
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.floating):
            max_v = float(np.max(arr)) if arr.size else 0.0
            if max_v <= 1.0 + 1e-6 and float(np.min(arr)) >= -1e-6:
                arr = arr * 255.0
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        return np.ascontiguousarray(cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR))
    if arr.ndim == 3:
        ch = arr.shape[2]
        if ch == 1:
            return np.ascontiguousarray(cv2.cvtColor(arr[:, :, 0], cv2.COLOR_GRAY2BGR))
        if ch >= 3:
            rgb_or_bgr = np.ascontiguousarray(arr[:, :, :3])
            if input_color_order == "rgb":
                return np.ascontiguousarray(cv2.cvtColor(rgb_or_bgr, cv2.COLOR_RGB2BGR))
            return rgb_or_bgr
    raise ValueError(f"Unsupported image shape {image.shape}")


def _compute_lsb_stats(bgr: npt.NDArray[np.uint8]) -> tuple[float, float, float, float]:
    """Return ``(pov_score, flat_lsb_entropy, flat_lsb_transition, flat_msb_frac)``."""
    best_pov = 0.0
    best_entropy = 0.0
    best_trans = 0.0
    best_flat_frac = 0.0

    for ch_idx in range(3):
        plane = bgr[:, :, ch_idx]
        hist = np.bincount(plane.ravel(), minlength=256).astype(np.float64)
        chi2 = 0.0
        df = 0
        for k in range(1, 127):
            even_cnt = hist[2 * k]
            odd_cnt = hist[2 * k + 1]
            pair_sum = even_cnt + odd_cnt
            if pair_sum >= 20.0:
                expected = 0.5 * pair_sum
                chi2 += ((even_cnt - expected) ** 2) / expected
                df += 1
        if df >= 16:
            reduced = chi2 / float(df)
            if reduced <= 2.2:
                pov = float(math.exp(-0.35 * max(0.0, reduced)))
                best_pov = max(best_pov, pov)

        if plane.shape[0] >= 4 and plane.shape[1] >= 4:
            msb = plane >> 1
            center_msb = msb[1:-1, 1:-1]
            flat_msb = (
                (center_msb == msb[:-2, 1:-1])
                & (center_msb == msb[2:, 1:-1])
                & (center_msb == msb[1:-1, :-2])
                & (center_msb == msb[1:-1, 2:])
            )
            flat_frac = float(np.mean(flat_msb))
            if flat_frac >= 0.05:
                lsb_center = (plane[1:-1, 1:-1] & 1)[flat_msb]
                p1 = float(np.mean(lsb_center))
                if 0.0 < p1 < 1.0:
                    entropy = float(-(p1 * math.log2(p1) + (1.0 - p1) * math.log2(1.0 - p1)))
                else:
                    entropy = 0.0

                lsb_full = plane & 1
                pair_h = flat_msb[:, :-1] & flat_msb[:, 1:]
                pair_v = flat_msb[:-1, :] & flat_msb[1:, :]
                transitions: list[np.ndarray] = []
                if np.any(pair_h):
                    diff_h = lsb_full[1:-1, 1:-2] != lsb_full[1:-1, 2:-1]
                    transitions.append(diff_h[pair_h])
                if np.any(pair_v):
                    diff_v = lsb_full[1:-2, 1:-1] != lsb_full[2:-1, 1:-1]
                    transitions.append(diff_v[pair_v])
                if transitions:
                    trans_rate = float(np.mean(np.concatenate(transitions)))
                else:
                    trans_rate = 0.0

                if entropy > best_entropy:
                    best_entropy = entropy
                    best_trans = trans_rate
                    best_flat_frac = flat_frac

    return best_pov, best_entropy, best_trans, best_flat_frac


def _compute_jpeg_blockiness(gray_f: npt.NDArray[np.float32]) -> tuple[float, float]:
    """Return ``(blockiness_ratio, blockiness_excess)`` on 8x8 DCT grid boundaries."""
    h, w = gray_f.shape
    if h < 24 or w < 24:
        return 1.0, 0.0

    dh = np.abs(gray_f[:, 1:] - gray_f[:, :-1])
    dv = np.abs(gray_f[1:, :] - gray_f[:-1, :])

    bnd_vals: list[float] = []
    int_vals: list[float] = []

    cols = np.arange(dh.shape[1])
    # Mask out sharp text/UI transitions (> 25 gray levels)
    h_valid = (dh < 25.0) & (cols[None, :] >= 1) & (cols[None, :] < dh.shape[1] - 1)
    h_bnd = h_valid & ((cols[None, :] % 8) == 7)
    h_int = h_valid & ((cols[None, :] % 8) != 7)
    if np.any(h_bnd) and np.any(h_int):
        bnd_vals.append(float(np.mean(dh[h_bnd])))
        int_vals.append(float(np.mean(dh[h_int])))

    rows = np.arange(dv.shape[0])
    v_valid = (dv < 25.0) & (rows[:, None] >= 1) & (rows[:, None] < dv.shape[0] - 1)
    v_bnd = v_valid & ((rows[:, None] % 8) == 7)
    v_int = v_valid & ((rows[:, None] % 8) != 7)
    if np.any(v_bnd) and np.any(v_int):
        bnd_vals.append(float(np.mean(dv[v_bnd])))
        int_vals.append(float(np.mean(dv[v_int])))

    if not bnd_vals or not int_vals:
        return 1.0, 0.0
    b_mean = float(np.mean(bnd_vals))
    i_mean = float(np.mean(int_vals))
    excess = max(0.0, b_mean - i_mean)
    ratio = b_mean / max(i_mean, 0.15)
    return float(ratio), float(excess)


def _excess_kurtosis(values: npt.NDArray[np.float32]) -> float:
    if values.size < 64:
        return 0.0
    centered = values.astype(np.float64) - float(np.mean(values))
    var = float(np.mean(centered * centered))
    if var < 1e-4:
        return 0.0
    m4 = float(np.mean((centered * centered) ** 2))
    return float((m4 / (var * var)) - 3.0)


def _residual_fft_peak_snr(residual: npt.NDArray[np.float32]) -> float:
    h, w = residual.shape
    scale = min(1.0, 512.0 / float(max(h, w)))
    if scale < 1.0:
        dw = max(32, int(round(w * scale)))
        dh = max(32, int(round(h * scale)))
        g = cv2.resize(residual, (dw, dh), interpolation=cv2.INTER_AREA).astype(np.float32)
    else:
        g = residual.astype(np.float32)

    fh, fw = g.shape
    if float(np.std(g)) < 1e-4:
        return 0.0
    g = g - float(np.mean(g))
    win = np.outer(np.hanning(fh), np.hanning(fw)).astype(np.float32)
    dft = cv2.dft(g * win, flags=cv2.DFT_COMPLEX_OUTPUT)
    dft_shift = np.fft.fftshift(dft, axes=(0, 1))
    mag = cv2.magnitude(dft_shift[:, :, 0], dft_shift[:, :, 1])

    cy, cx = fh // 2, fw // 2
    yy, xx = np.ogrid[:fh, :fw]
    dy = yy - cy
    dx = xx - cx
    r = np.hypot(dy / max(fh / 2.0, 1.0), dx / max(fw / 2.0, 1.0))
    ang = np.abs(np.arctan2(dy, dx))
    ex = np.deg2rad(5.5)
    on_h = (ang < ex) | (ang > (np.pi - ex))
    on_v = np.abs(ang - (np.pi / 2.0)) < ex
    mask = (r >= 0.05) & (r <= 0.95) & (~on_h) & (~on_v)
    if not np.any(mask):
        return 0.0

    local_log = cv2.GaussianBlur(np.log1p(mag), (15, 15), 4.0)
    local_floor = np.maximum(np.expm1(local_log), 0.15 * math.sqrt(float(fh * fw)))
    masked_mag = mag[mask]
    rms_ac = float(np.sqrt(np.mean(masked_mag * masked_mag)))
    floor = np.maximum(local_floor[mask], 0.04 * rms_ac + 1e-6)
    snr = masked_mag / floor
    return float(np.percentile(snr, 99.95))


def _compute_spatial_and_defect_stats(
    bgr: npt.NDArray[np.uint8],
) -> tuple[float, float, float, float, float, float, bool]:
    """Return ``(kurtosis, dot_density, fft_snr, bg_hf_std, chroma_noise, illum, is_digital)``."""
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l_u8 = lab[:, :, 0]
    a_u8 = lab[:, :, 1]
    b_u8 = lab[:, :, 2]

    l_f = l_u8.astype(np.float32)
    a_f = a_u8.astype(np.float32) - 128.0
    b_f = b_u8.astype(np.float32) - 128.0

    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8))
    edge_mask = cv2.dilate((l_grad > 20).astype(np.uint8), np.ones((5, 5), dtype=np.uint8)) > 0
    bg_mask = ~edge_mask

    res_l = l_f - cv2.medianBlur(l_u8, 5).astype(np.float32)
    res_a = a_f - (cv2.medianBlur(a_u8, 5).astype(np.float32) - 128.0)
    res_b = b_f - (cv2.medianBlur(b_u8, 5).astype(np.float32) - 128.0)

    if int(np.count_nonzero(bg_mask)) >= 256:
        kurt_l = _excess_kurtosis(res_l[bg_mask])
        kurt_b = _excess_kurtosis(res_b[bg_mask])
        kurt_a = _excess_kurtosis(res_a[bg_mask])
        microdot_kurtosis = float(max(kurt_l, kurt_b, kurt_a))
        abs_max = np.maximum(np.abs(res_l), np.maximum(np.abs(res_a), np.abs(res_b)))
        dot_mask = bg_mask & (abs_max >= 4.0)
        microdot_density = float(
            int(np.count_nonzero(dot_mask)) / int(np.count_nonzero(bg_mask))
        )
    else:
        microdot_kurtosis = 0.0
        microdot_density = 0.0

    clean_res_l = np.where(bg_mask, res_l, 0.0).astype(np.float32)
    clean_res_b = np.where(bg_mask, res_b, 0.0).astype(np.float32)
    fft_snr = max(_residual_fft_peak_snr(clean_res_l), _residual_fft_peak_snr(clean_res_b))

    # Coarse digital-vs-camera descriptors
    paper_l = float(np.percentile(l_f, 90))
    median_l = float(np.median(l_f))
    is_dark = median_l < 90.0 or paper_l < 115.0

    hist = np.bincount(l_u8.astype(np.intp, copy=False).ravel(), minlength=256).copy()
    cluster_sum = 0
    for _ in range(3):
        idx = int(np.argmax(hist))
        lo, hi = max(0, idx - 1), min(256, idx + 2)
        cluster_sum += int(hist[lo:hi].sum())
        hist[lo:hi] = 0
    discrete_frac = float(cluster_sum / max(l_f.size, 1))

    if is_dark:
        tone_bg = (l_f <= float(np.percentile(l_f, 50)) + 15.0) & bg_mask
    else:
        tone_bg = (l_f >= max(100.0, paper_l - 45.0)) & bg_mask

    if int(np.count_nonzero(tone_bg)) >= 64:
        l_blur = cv2.GaussianBlur(l_f, (5, 5), 1.0)
        bg_hf_std = float(np.std((l_f - l_blur)[tone_bg]))
        am = cv2.medianBlur(a_u8, 21).astype(np.float32) - 128.0
        bm = cv2.medianBlur(b_u8, 21).astype(np.float32) - 128.0
        c_res = np.hypot(a_f - am, b_f - bm)[tone_bg]
        chroma_hf = float(np.percentile(c_res, 90))
        chroma_disp = float(np.hypot(float(np.std(a_f[tone_bg])), float(np.std(b_f[tone_bg]))))
        chroma_noise = float(0.28 * chroma_disp + 0.80 * chroma_hf)
    else:
        bg_hf_std = 0.0
        chroma_noise = 0.0

    h, w = l_f.shape
    gh, gw = max(1, h // 4), max(1, w // 4)
    pct = 35.0 if is_dark else 90.0
    tile_vals = [
        float(
            np.percentile(
                l_f[
                    r * gh : (r + 1) * gh if r < 3 else h,
                    c * gw : (c + 1) * gw if c < 3 else w,
                ],
                pct,
            )
        )
        for r in range(4)
        for c in range(4)
    ]
    if is_dark:
        med_t = float(np.median(tile_vals))
        valid = [t for t in tile_vals if t <= med_t + 35.0]
    else:
        max_t = max(tile_vals)
        valid = [t for t in tile_vals if t >= 0.65 * max_t]
    illum_uneven = float(max(valid) - min(valid)) if len(valid) >= 2 else 0.0

    is_clean_digital = (
        discrete_frac >= 0.72
        and chroma_noise < 1.4
        and bg_hf_std < 0.85
        and illum_uneven < 18.0
    )
    return (
        microdot_kurtosis,
        microdot_density,
        fft_snr,
        bg_hf_std,
        chroma_noise,
        illum_uneven,
        is_clean_digital,
    )


def _classify_metrics(
    metrics: StegoRiskMetrics,
    *,
    privacy_mode: PrivacyMode,
) -> tuple[
    ImplicitSignalCategory | None,
    PrivacyDecision,
    tuple[ReasonCode, ...],
    ObservationStatus,
    float,
]:
    strict_like = privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
    uncertain_decision = PrivacyDecision.LOCAL_ONLY if strict_like else PrivacyDecision.REVIEW

    # 1. Tracing / periodic micro-dot lattice (highest priority security escalation)
    # Real high-resolution camera/screen photos exhibit moderate aperiodic chroma/Bayer
    # kurtosis (10-19) with low residual FFT peak SNR (< 2.0) alongside uneven lighting
    # AND physical sensor/compression noise. Require multi-cue camera evidence so a
    # smooth digital gradient alone cannot spoof camera mode, and keep fft_snr >= 2.2
    # escalated rather than ALLOW.
    is_camera_or_screen_photo = (
        (not metrics.is_clean_digital)
        and metrics.illumination_unevenness >= 10.0
        and (
            metrics.chroma_noise >= 1.2
            or metrics.background_hf_std >= 0.50
            or metrics.jpeg_blockiness_excess >= 0.15
        )
    )
    if is_camera_or_screen_photo:
        strong_microdot = metrics.microdot_density >= 0.0003 and (
            metrics.microdot_kurtosis >= 30.0
            or (metrics.microdot_kurtosis >= 8.0 and metrics.residual_fft_peak_snr >= 4.0)
        )
    else:
        strong_microdot = (
            metrics.microdot_kurtosis >= 8.0 and metrics.microdot_density >= 0.0003
        )
    periodic_dot_lattice = (
        metrics.residual_fft_peak_snr >= 6.5 and metrics.microdot_kurtosis >= 5.0
    )
    digital_hidden_periodic = (
        metrics.is_clean_digital
        and metrics.residual_fft_peak_snr >= 7.0
        and metrics.microdot_density >= 0.00015
    )
    if strong_microdot or periodic_dot_lattice or digital_hidden_periodic:
        conf = min(
            1.0,
            max(0.7, metrics.microdot_kurtosis / 20.0, metrics.residual_fft_peak_snr / 15.0),
        )
        return (
            ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING,
            PrivacyDecision.BLOCK,
            (ReasonCode.PROTECTED_MARK, ReasonCode.IMPLICIT_SIGNAL_DETECTED),
            ObservationStatus.DETECTED,
            conf,
        )

    # 2. LSB steganography statistical anomaly (PoV equalization or flat-MSB random LSB)
    flat_lsb_anomaly = (
        metrics.flat_msb_fraction >= 0.05
        and metrics.flat_lsb_entropy >= 0.72
        and 0.25 <= metrics.flat_lsb_transition_rate <= 0.75
    )
    pov_anomaly = metrics.lsb_pov_score >= 0.55
    if flat_lsb_anomaly or pov_anomaly:
        conf = min(1.0, max(0.72, metrics.lsb_pov_score, metrics.flat_lsb_entropy))
        return (
            ImplicitSignalCategory.PUBLIC_STEG_CANDIDATE,
            uncertain_decision,
            (ReasonCode.IMPLICIT_SIGNAL_DETECTED,),
            ObservationStatus.DETECTED,
            conf,
        )

    # 3. Unknown ambiguous implicit spatial/spectral anomaly
    unknown_kurt_thresh = 22.0 if is_camera_or_screen_photo else 5.5
    unknown_density_thresh = 0.0003 if is_camera_or_screen_photo else 0.0005
    camera_periodic_suspect = (
        is_camera_or_screen_photo
        and metrics.microdot_kurtosis >= 8.0
        and metrics.microdot_density >= 0.0003
        and metrics.residual_fft_peak_snr >= 2.2
    )
    if (
        (metrics.residual_fft_peak_snr >= 6.5 and metrics.is_clean_digital)
        or camera_periodic_suspect
        or (
            metrics.microdot_kurtosis >= unknown_kurt_thresh
            and metrics.microdot_density >= unknown_density_thresh
        )
    ):
        return (
            ImplicitSignalCategory.UNKNOWN_IMPLICIT_SIGNAL,
            uncertain_decision,
            (ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE, ReasonCode.UNKNOWN_MARK_RISK),
            ObservationStatus.INCONCLUSIVE,
            0.55,
        )

    # 4. Non-blocking ordinary imaging defects (never escalated to secret/protected)
    if (
        not metrics.is_clean_digital
        and (
            metrics.illumination_unevenness >= 10.0
            or metrics.chroma_noise >= 1.8
            or metrics.residual_fft_peak_snr >= 2.8
        )
    ):
        return (
            ImplicitSignalCategory.ORDINARY_MOIRE_OR_LIGHTING,
            PrivacyDecision.ALLOW,
            (),
            ObservationStatus.DETECTED,
            0.85,
        )

    if metrics.jpeg_blockiness_excess >= 0.35 and metrics.jpeg_blockiness_ratio >= 1.25:
        return (
            ImplicitSignalCategory.COMPRESSION_ARTIFACT,
            PrivacyDecision.ALLOW,
            (),
            ObservationStatus.DETECTED,
            min(1.0, 0.5 + 0.2 * metrics.jpeg_blockiness_excess),
        )

    if metrics.background_hf_std >= 0.95 and metrics.microdot_kurtosis < 4.5:
        return (
            ImplicitSignalCategory.NATURAL_SENSOR_NOISE,
            PrivacyDecision.ALLOW,
            (),
            ObservationStatus.DETECTED,
            0.80,
        )

    return None, PrivacyDecision.ALLOW, (), ObservationStatus.NOT_DETECTED, 0.0


class ImplicitSignalRiskDetector(DetectorBackend):
    """Read-only statistical detector for implicit visual signals & stego risk."""

    def __init__(
        self,
        *,
        detector_id: str = "privacy.stego.implicit_risk",
        detector_version: str = "1.0.0",
    ) -> None:
        self._capability = DetectorCapability(
            detector_id=detector_id,
            detector_version=detector_version,
            family="stego",
            supported_modalities=("image",),
            offline_capable=True,
            default_enabled=True,
            support_status=SupportStatus.SUPPORTED,
        )

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    def is_available(self) -> bool:
        return True

    def health_check(self) -> tuple[SupportStatus, str]:
        return SupportStatus.SUPPORTED, "read-only stego/implicit-signal statistical analyzer ready"

    def analyze_frame(
        self,
        image: np.ndarray,
        *,
        source_ref: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
        privacy_mode: PrivacyMode = PrivacyMode.STANDARD,
        coordinate_space: str = "z0_raw",
        input_color_order: Literal["bgr", "rgb"] = "bgr",
    ) -> StegoRiskAssessment:
        """Analyze one frame read-only and emit provenance-bound ``DetectionEvidence``."""
        strict_like = privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
        if (
            not isinstance(image, np.ndarray)
            or image.ndim < 2
            or image.size == 0
            or min(image.shape[0], image.shape[1]) < _MIN_SIDE
        ):
            empty_metrics = StegoRiskMetrics(
                0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, False
            )
            ev_id = (
                f"ev_stego_{hashlib.sha256(artifact_sha256.encode('utf-8')).hexdigest()[:16]}"
            )
            ev = DetectionEvidence(
                evidence_id=ev_id,
                source_ref=source_ref,
                artifact_sha256=artifact_sha256,
                detector_id=self._capability.detector_id,
                detector_version=self._capability.detector_version,
                policy_fingerprint=policy_fingerprint,
                implicit_category=ImplicitSignalCategory.UNKNOWN_IMPLICIT_SIGNAL,
                support_status=SupportStatus.UNSUPPORTED,
                observation=ObservationStatus.INCONCLUSIVE,
                coordinate_space=coordinate_space,
                reason_codes=(
                    ReasonCode.UNSUPPORTED_FORMAT,
                    ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE,
                ),
            )
            return StegoRiskAssessment(
                category=ImplicitSignalCategory.UNKNOWN_IMPLICIT_SIGNAL,
                decision=PrivacyDecision.LOCAL_ONLY if strict_like else PrivacyDecision.REVIEW,
                reason_codes=(
                    ReasonCode.UNSUPPORTED_FORMAT,
                    ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE,
                ),
                evidence=(ev,),
                metrics=empty_metrics,
            )

        bgr = _to_bgr_u8(image, input_color_order=input_color_order)
        pov_score, flat_entropy, flat_trans, flat_frac = _compute_lsb_stats(bgr)
        gray_f = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        block_ratio, block_excess = _compute_jpeg_blockiness(gray_f)
        (
            kurt,
            dot_density,
            fft_snr,
            bg_hf_std,
            chroma_noise,
            illum_uneven,
            is_clean_digital,
        ) = _compute_spatial_and_defect_stats(bgr)

        metrics = StegoRiskMetrics(
            lsb_pov_score=pov_score,
            flat_lsb_entropy=flat_entropy,
            flat_lsb_transition_rate=flat_trans,
            flat_msb_fraction=flat_frac,
            jpeg_blockiness_ratio=block_ratio,
            jpeg_blockiness_excess=block_excess,
            microdot_kurtosis=kurt,
            microdot_density=dot_density,
            residual_fft_peak_snr=fft_snr,
            background_hf_std=bg_hf_std,
            chroma_noise=chroma_noise,
            illumination_unevenness=illum_uneven,
            is_clean_digital=is_clean_digital,
        )

        category, decision, reason_codes, observation, confidence = _classify_metrics(
            metrics, privacy_mode=privacy_mode
        )
        ev_category = (
            category if category is not None else ImplicitSignalCategory.PUBLIC_STEG_CANDIDATE
        )
        ev_seed = (
            f"{source_ref.job_id}|{source_ref.source_id}|{artifact_sha256}|{ev_category.value}"
        )
        ev_id = f"ev_stego_{hashlib.sha256(ev_seed.encode('utf-8')).hexdigest()[:16]}"

        evidence = DetectionEvidence(
            evidence_id=ev_id,
            source_ref=source_ref,
            artifact_sha256=artifact_sha256,
            detector_id=self._capability.detector_id,
            detector_version=self._capability.detector_version,
            policy_fingerprint=policy_fingerprint,
            implicit_category=ev_category,
            support_status=SupportStatus.SUPPORTED,
            observation=observation,
            confidence=confidence if observation != ObservationStatus.NOT_DETECTED else None,
            coordinate_space=coordinate_space,
            reason_codes=reason_codes,
        )
        return StegoRiskAssessment(
            category=category,
            decision=decision,
            reason_codes=reason_codes,
            evidence=(evidence,),
            metrics=metrics,
        )

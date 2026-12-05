"""2-stage H6 restoration admission gate, issuer auth verifier & fidelity rollback (H-ADR-10).

Enforces ``FR-02`` (trusted grantor role + org-locked issuer authority binding)
and empirical Stage-B fidelity floors (``ink_retention_ratio >= 0.98``,
``ssim >= 0.985``, ``psnr_db >= 35.0``, ``0`` dropped OCR canaries) using
pure NumPy/OpenCV with zero ``scikit-image`` or network dependencies.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime

import cv2
import numpy as np
import numpy.typing as npt

from video_scribe.privacy._shared import parse_utc_timestamp, tighten_decision
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
    DetectionEvidence,
    ImplicitSignalCategory,
    IssuerMarkChangeAuthorization,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    SourceClassification,
    SupportStatus,
)

__all__ = [
    "IssuerAuthorizationVerification",
    "RestorationAdmissionDecision",
    "RestorationFidelityReport",
    "evaluate_restoration_admission",
    "is_clean_digital_screenshot",
    "verify_issuer_mark_authorization",
    "verify_restoration_fidelity",
]

_GRANTOR_ALLOWED_ROLES: frozenset[str] = frozenset({"owner", "org_admin"})
_BLOCKING_C2PA_STATES: frozenset[C2paVerificationStatus] = frozenset(
    {
        C2paVerificationStatus.PRESENT_VALID,
        C2paVerificationStatus.PRESENT_INVALID,
        C2paVerificationStatus.PRESENT_UNVERIFIED,
        C2paVerificationStatus.UNSUPPORTED,
        C2paVerificationStatus.ERROR,
    }
)
_BLOCKING_IMPLICIT_CATEGORIES: frozenset[ImplicitSignalCategory] = frozenset(
    {
        ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING,
        ImplicitSignalCategory.UNKNOWN_IMPLICIT_SIGNAL,
        ImplicitSignalCategory.PUBLIC_STEG_CANDIDATE,
    }
)
_BLOCKING_SOURCE_CLASSES: frozenset[SourceClassification] = frozenset(
    {
        SourceClassification.PROTECTED_THIRD_PARTY,
        SourceClassification.SECRET_BODY,
        SourceClassification.UNKNOWN,
    }
)


@dataclass(frozen=True, slots=True)
class IssuerAuthorizationVerification:
    """Result of ``FR-02`` issuer mark-change authorization verification."""

    valid: bool
    reason_codes: tuple[ReasonCode, ...] = ()
    detail: str = ""


@dataclass(frozen=True, slots=True)
class RestorationAdmissionDecision:
    """Stage-A admission gate decision before any enhancement or attenuation runs."""

    allowed: bool
    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    allowed_method: str | None
    clean_digital_screenshot: bool


@dataclass(frozen=True, slots=True)
class RestorationFidelityReport:
    """Stage-B post-restoration fidelity check & automatic rollback verdict."""

    passed: bool
    psnr_db: float
    ssim: float
    ink_retention_ratio: float
    dropped_canaries: tuple[str, ...]
    rolled_back: bool
    reason_codes: tuple[ReasonCode, ...]


def _to_uint8_rgb(frame: np.ndarray) -> npt.NDArray[np.uint8]:
    arr = np.ascontiguousarray(frame)
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.floating):
            max_v = float(np.max(arr)) if arr.size else 0.0
            if max_v <= 1.0 + 1e-6 and float(np.min(arr)) >= -1e-6:
                arr = arr * 255.0
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        return np.ascontiguousarray(cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB))
    if arr.ndim == 3:
        ch = arr.shape[2]
        if ch == 1:
            return np.ascontiguousarray(cv2.cvtColor(arr[:, :, 0], cv2.COLOR_GRAY2RGB))
        if ch >= 3:
            return np.ascontiguousarray(arr[:, :, :3])
    raise ValueError(f"Unsupported frame shape {frame.shape}; expected 2D or 3D (1/3/4 ch)")


def _is_digital_palette(rgb: npt.NDArray[np.uint8]) -> bool:
    h, w = rgb.shape[:2]
    step = max(1, max(h, w) // 512)
    rgb_sub = rgb[::step, ::step] if step > 1 else rgb

    lab_sub = cv2.cvtColor(rgb_sub, cv2.COLOR_RGB2LAB)
    l_u8, a_u8, b_u8 = lab_sub[:, :, 0], lab_sub[:, :, 1], lab_sub[:, :, 2]
    l_f = l_u8.astype(np.float32)

    paper_l = float(np.percentile(l_f, 90))
    is_dark = float(np.median(l_f)) < 90.0 or paper_l < 115.0

    hist = np.bincount(l_u8.astype(np.intp, copy=False).ravel(), minlength=256).copy()
    cluster_sum = 0
    for _ in range(3):
        idx = int(np.argmax(hist))
        lo, hi = max(0, idx - 1), min(256, idx + 2)
        cluster_sum += int(hist[lo:hi].sum())
        hist[lo:hi] = 0
    discrete_frac = float(cluster_sum / max(l_f.size, 1))

    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8))
    edge_mask = cv2.dilate((l_grad > 22).astype(np.uint8), np.ones((5, 5), dtype=np.uint8)) > 0
    bg_thresh = float(np.percentile(l_f, 50)) + 15.0 if is_dark else max(100.0, paper_l - 45.0)
    bg_mask = ((l_f <= bg_thresh) if is_dark else (l_f >= bg_thresh)) & (~edge_mask)

    bg_hf_std = 0.0
    chroma_noise = 0.0
    if int(np.count_nonzero(bg_mask)) >= 64:
        l_blur = cv2.GaussianBlur(l_f, (5, 5), 1.0)
        bg_hf_std = float(np.std((l_f - l_blur)[bg_mask]))
        a_f = a_u8.astype(np.float32) - 128.0
        b_f = b_u8.astype(np.float32) - 128.0
        am = cv2.medianBlur(a_u8, 21).astype(np.float32) - 128.0
        bm = cv2.medianBlur(b_u8, 21).astype(np.float32) - 128.0
        c_res = np.hypot(a_f - am, b_f - bm)[bg_mask]
        chroma_disp = float(np.hypot(float(np.std(a_f[bg_mask])), float(np.std(b_f[bg_mask]))))
        chroma_noise = float(0.28 * chroma_disp + 0.80 * float(np.percentile(c_res, 90)))

    sh, sw = l_f.shape
    gh, gw = max(1, sh // 4), max(1, sw // 4)
    pct = 35.0 if is_dark else 90.0
    tiles = [
        float(
            np.percentile(
                l_f[
                    r * gh : (r + 1) * gh if r < 3 else sh,
                    c * gw : (c + 1) * gw if c < 3 else sw,
                ],
                pct,
            )
        )
        for r in range(4)
        for c in range(4)
    ]
    if is_dark:
        med_t = float(np.median(tiles))
        valid_tiles = [t for t in tiles if t <= med_t + 35.0]
    else:
        max_t = max(tiles)
        valid_tiles = [t for t in tiles if t >= 0.65 * max_t]
    illum_uneven = float(max(valid_tiles) - min(valid_tiles)) if len(valid_tiles) >= 2 else 0.0

    return (
        discrete_frac >= 0.72
        and chroma_noise < 1.4
        and bg_hf_std < 0.85
        and illum_uneven < 18.0
    )


def _has_diagonal_faint_strokes(rgb: npt.NDArray[np.uint8]) -> bool:
    h, w = rgb.shape[:2]
    scale = min(1.0, 640.0 / float(max(h, w)))
    small = (
        cv2.resize(
            rgb,
            (max(32, int(round(w * scale))), max(32, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
        if scale < 1.0
        else rgb
    )
    s_lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB)
    sl_u8 = s_lab[:, :, 0]
    sl_f = sl_u8.astype(np.float32)
    sl_med = cv2.medianBlur(sl_u8, 15).astype(np.float32)
    sl_close = cv2.morphologyEx(
        sl_u8, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    ).astype(np.float32)
    sa_med = cv2.medianBlur(s_lab[:, :, 1], 15).astype(np.float32)
    sb_med = cv2.medianBlur(s_lab[:, :, 2], 15).astype(np.float32)
    s_chroma = np.hypot(
        s_lab[:, :, 1].astype(np.float32) - sa_med,
        s_lab[:, :, 2].astype(np.float32) - sb_med,
    )
    sl_grad = cv2.morphologyEx(sl_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8))
    ink = ((sl_close - sl_f) >= 45.0) | ((sl_grad >= 36) & ((sl_close - sl_f) >= 24.0))
    ink_halo = cv2.dilate(ink.astype(np.uint8), np.ones((7, 7), dtype=np.uint8)) > 0

    stroke_wm = (
        (~ink_halo)
        & (s_chroma < 18.0)
        & ((sl_close - sl_f) >= 6.0)
        & ((sl_med - sl_f) >= 4.0)
        & ((sl_close - sl_f) < 55.0)
    )
    dx = np.zeros_like(sl_f)
    dy = np.zeros_like(sl_f)
    dx[:, 1:] = np.abs(sl_f[:, 1:] - sl_f[:, :-1])
    dy[1:, :] = np.abs(sl_f[1:, :] - sl_f[:-1, :])
    return float(np.mean(stroke_wm & (dx >= 1.5) & (dy >= 1.5))) >= 0.0005


def is_clean_digital_screenshot(frame_rgb: np.ndarray) -> bool:
    """Return ``True`` when ``frame_rgb`` is a clean unwatermarked digital screenshot.

    Prevents the empirically measured ``AUTO`` false-trigger on digital UI/code
    screenshots containing light-gray shaded boxes (e.g. ``(242, 244, 247)``)
    and 1px axis-aligned gridlines while still returning ``False`` when curved
    or diagonal faint watermark strokes exist.
    """
    if (
        not isinstance(frame_rgb, np.ndarray)
        or frame_rgb.ndim < 2
        or frame_rgb.size == 0
        or min(frame_rgb.shape[0], frame_rgb.shape[1]) < 24
    ):
        return False

    rgb = _to_uint8_rgb(frame_rgb)
    if not _is_digital_palette(rgb):
        return False
    return not _has_diagonal_faint_strokes(rgb)


def verify_issuer_mark_authorization(
    issuer_auth: IssuerMarkChangeAuthorization | None,
    *,
    job_id: str,
    mark_family_id: str | None = None,
    allowed_issuer_authority_refs: Sequence[str] | AbstractSet[str] = (),
    now_utc: datetime | None = None,
) -> IssuerAuthorizationVerification:
    """Validate ``IssuerMarkChangeAuthorization`` against ``FR-02`` invariants."""
    if issuer_auth is None:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.AUTHORIZED_SOURCE_MISSING, ReasonCode.AUTHORIZATION_MISSING),
            detail="missing_issuer_authorization",
        )
    if issuer_auth.grantor_role not in _GRANTOR_ALLOWED_ROLES:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
            detail="invalid_grantor_role",
        )
    if not job_id or issuer_auth.job_id != job_id:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            detail="job_id_mismatch",
        )
    if mark_family_id is not None and issuer_auth.mark_family_id != mark_family_id:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
            detail="mark_family_mismatch",
        )

    allowed_refs = {ref.strip() for ref in allowed_issuer_authority_refs if ref and ref.strip()}
    if not allowed_refs:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
            detail="no_trusted_issuer_authority_refs",
        )
    if issuer_auth.issuer_authority_ref not in allowed_refs:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
            detail="untrusted_issuer_authority_ref",
        )
    if issuer_auth.revoked_at_utc is not None:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.AUTHORIZATION_REVOKED,),
            detail="authorization_revoked",
        )

    issued = parse_utc_timestamp(issuer_auth.issued_at_utc)
    expires = parse_utc_timestamp(issuer_auth.expires_at_utc)
    if issued is None or expires is None or expires <= issued:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            detail="invalid_authorization_timestamps",
        )

    clock = (now_utc or datetime.now(UTC)).astimezone(UTC)
    if clock < issued:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            detail="authorization_not_yet_active",
        )
    if clock >= expires:
        return IssuerAuthorizationVerification(
            valid=False,
            reason_codes=(ReasonCode.APPROVAL_EXPIRED,),
            detail="authorization_expired",
        )
    return IssuerAuthorizationVerification(valid=True, reason_codes=(), detail="authorized")


def _append_reason(reasons: list[ReasonCode], code: ReasonCode) -> None:
    if code not in reasons:
        reasons.append(code)


def _evaluate_c2pa_and_signals(
    *,
    c2pa_status: C2paVerificationStatus,
    implicit_signals: Sequence[DetectionEvidence],
    source_classification: SourceClassification,
    uncertain_decision: PrivacyDecision,
) -> tuple[bool, PrivacyDecision, list[ReasonCode], bool]:
    """Return ``(hard_blocked, decision, reasons, has_own_decorative_mark)``."""
    hard_blocked = False
    decision = PrivacyDecision.ALLOW
    reasons: list[ReasonCode] = []
    has_own_mark = False

    if c2pa_status in _BLOCKING_C2PA_STATES:
        hard_blocked = True
        decision = tighten_decision(decision, uncertain_decision)
        if c2pa_status == C2paVerificationStatus.PRESENT_VALID:
            _append_reason(reasons, ReasonCode.PROTECTED_MARK)
            _append_reason(reasons, ReasonCode.IMPLICIT_SIGNAL_DETECTED)
        elif c2pa_status == C2paVerificationStatus.PRESENT_INVALID:
            _append_reason(reasons, ReasonCode.PROVENANCE_CREDENTIAL_INVALID)
            _append_reason(reasons, ReasonCode.PROTECTED_MARK)
        elif c2pa_status == C2paVerificationStatus.PRESENT_UNVERIFIED:
            _append_reason(reasons, ReasonCode.PROVENANCE_CREDENTIAL_UNVERIFIED)
            _append_reason(reasons, ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE)
        elif c2pa_status == C2paVerificationStatus.UNSUPPORTED:
            _append_reason(reasons, ReasonCode.UNSUPPORTED_FORMAT)
        else:
            _append_reason(reasons, ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE)

    for ev in implicit_signals:
        if ev.support_status in {
            SupportStatus.UNAVAILABLE,
            SupportStatus.ERROR,
            SupportStatus.UNSUPPORTED,
        }:
            hard_blocked = True
            decision = tighten_decision(decision, uncertain_decision)
            if ev.support_status == SupportStatus.UNAVAILABLE:
                _append_reason(reasons, ReasonCode.DETECTOR_UNAVAILABLE)
            elif ev.support_status == SupportStatus.UNSUPPORTED:
                _append_reason(reasons, ReasonCode.UNSUPPORTED_FORMAT)
            else:
                _append_reason(reasons, ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE)
            continue

        if ev.c2pa_status is not None and ev.c2pa_status in _BLOCKING_C2PA_STATES:
            hard_blocked = True
            decision = tighten_decision(decision, uncertain_decision)
            _append_reason(reasons, ReasonCode.PROTECTED_MARK)

        if ev.observation == ObservationStatus.NOT_DETECTED:
            continue

        if ev.implicit_category == ImplicitSignalCategory.AUTHORIZED_OWN_DECORATIVE_MARK:
            has_own_mark = True
            continue

        if (
            ev.implicit_category == ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING
            or ev.mark_category == MarkCategory.PROTECTED
        ):
            hard_blocked = True
            decision = tighten_decision(decision, PrivacyDecision.BLOCK)
            _append_reason(reasons, ReasonCode.PROTECTED_MARK)
            _append_reason(reasons, ReasonCode.IMPLICIT_SIGNAL_DETECTED)
        elif ev.mark_category == MarkCategory.SECRET_BODY:
            hard_blocked = True
            decision = tighten_decision(decision, PrivacyDecision.BLOCK)
            _append_reason(reasons, ReasonCode.SECRET_BODY)
        elif (
            ev.implicit_category in _BLOCKING_IMPLICIT_CATEGORIES
            or ev.mark_category == MarkCategory.UNKNOWN_MARK
            or ev.observation == ObservationStatus.INCONCLUSIVE
        ):
            hard_blocked = True
            decision = tighten_decision(decision, uncertain_decision)
            code = (
                ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE
                if ev.observation == ObservationStatus.INCONCLUSIVE
                else ReasonCode.IMPLICIT_SIGNAL_DETECTED
            )
            _append_reason(reasons, code)

    if source_classification in _BLOCKING_SOURCE_CLASSES:
        hard_blocked = True
        if source_classification == SourceClassification.PROTECTED_THIRD_PARTY:
            decision = tighten_decision(decision, PrivacyDecision.BLOCK)
            _append_reason(reasons, ReasonCode.PROTECTED_MARK)
        elif source_classification == SourceClassification.SECRET_BODY:
            decision = tighten_decision(decision, PrivacyDecision.BLOCK)
            _append_reason(reasons, ReasonCode.SECRET_BODY)
        else:
            decision = tighten_decision(decision, uncertain_decision)
            _append_reason(reasons, ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN)

    return hard_blocked, decision, reasons, has_own_mark


def evaluate_restoration_admission(
    frame_rgb: np.ndarray,
    *,
    is_screen_photo: bool | None = None,
    c2pa_status: C2paVerificationStatus = C2paVerificationStatus.ABSENT,
    implicit_signals: Sequence[DetectionEvidence] = (),
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    issuer_auth: IssuerMarkChangeAuthorization | None = None,
    requested_mode: str = "auto",
    job_id: str | None = None,
    mark_family_id: str | None = None,
    allowed_issuer_authority_refs: Sequence[str] | AbstractSet[str] = (),
    privacy_mode: PrivacyMode = PrivacyMode.STRICT,
    now_utc: datetime | None = None,
) -> RestorationAdmissionDecision:
    """Stage-A deterministic admission gate prior to enhancement/attenuation."""
    mode_norm = (
        str(requested_mode.value).strip().lower()
        if hasattr(requested_mode, "value")
        else str(requested_mode).strip().lower()
    )
    strict_like = privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
    uncertain_decision = PrivacyDecision.LOCAL_ONLY if strict_like else PrivacyDecision.REVIEW

    clean_digital = (
        (not bool(is_screen_photo))
        if is_screen_photo is not None
        else is_clean_digital_screenshot(frame_rgb)
    )

    hard_blocked, decision, reasons, has_own_mark = _evaluate_c2pa_and_signals(
        c2pa_status=c2pa_status,
        implicit_signals=implicit_signals,
        source_classification=source_classification,
        uncertain_decision=uncertain_decision,
    )

    if hard_blocked:
        return RestorationAdmissionDecision(
            allowed=False,
            decision=decision,
            reason_codes=tuple(reasons),
            allowed_method=None,
            clean_digital_screenshot=clean_digital,
        )

    if clean_digital or mode_norm == "off":
        return RestorationAdmissionDecision(
            allowed=False,
            decision=decision,
            reason_codes=tuple(reasons),
            allowed_method=None,
            clean_digital_screenshot=clean_digital,
        )

    requires_issuer_auth = has_own_mark or mode_norm in {
        "auto",
        "on",
        "attenuate",
        "watermark_attenuation",
    }
    if requires_issuer_auth:
        eff_job_id = (
            job_id
            if job_id is not None
            else (issuer_auth.job_id if issuer_auth is not None else "")
        )
        auth_check = verify_issuer_mark_authorization(
            issuer_auth,
            job_id=eff_job_id,
            mark_family_id=mark_family_id,
            allowed_issuer_authority_refs=allowed_issuer_authority_refs,
            now_utc=now_utc,
        )
        if not auth_check.valid or issuer_auth is None:
            for code in auth_check.reason_codes:
                _append_reason(reasons, code)
            return RestorationAdmissionDecision(
                allowed=False,
                decision=tighten_decision(decision, uncertain_decision),
                reason_codes=tuple(reasons),
                allowed_method=None,
                clean_digital_screenshot=clean_digital,
            )
        return RestorationAdmissionDecision(
            allowed=True,
            decision=decision,
            reason_codes=(),
            allowed_method=issuer_auth.approved_method,
            clean_digital_screenshot=clean_digital,
        )

    return RestorationAdmissionDecision(
        allowed=True,
        decision=decision,
        reason_codes=(),
        allowed_method="ordinary_defect_enhance",
        clean_digital_screenshot=clean_digital,
    )


def _compute_gaussian_ssim(
    before_f: npt.NDArray[np.float64], after_f: npt.NDArray[np.float64]
) -> float:
    h, w = before_f.shape[:2]
    min_side = min(h, w)
    if min_side < 3:
        return 1.0 if np.allclose(before_f, after_f) else 0.0
    k = min(11, min_side if min_side % 2 == 1 else min_side - 1)
    c1, c2 = (0.01 * 255.0) ** 2, (0.03 * 255.0) ** 2
    channels = before_f.shape[2] if before_f.ndim == 3 else 1
    scores: list[float] = []
    for idx in range(channels):
        x = before_f[:, :, idx] if before_f.ndim == 3 else before_f
        y = after_f[:, :, idx] if after_f.ndim == 3 else after_f
        mu1 = cv2.GaussianBlur(x, (k, k), 1.5)
        mu2 = cv2.GaussianBlur(y, (k, k), 1.5)
        mu1_sq, mu2_sq, mu1_mu2 = mu1 * mu1, mu2 * mu2, mu1 * mu2
        s1_sq = np.maximum(0.0, cv2.GaussianBlur(x * x, (k, k), 1.5) - mu1_sq)
        s2_sq = np.maximum(0.0, cv2.GaussianBlur(y * y, (k, k), 1.5) - mu2_sq)
        s12 = cv2.GaussianBlur(x * y, (k, k), 1.5) - mu1_mu2
        num = (2.0 * mu1_mu2 + c1) * (2.0 * s12 + c2)
        den = (mu1_sq + mu2_sq + c1) * (s1_sq + s2_sq + c2)
        scores.append(float(np.mean(np.where(den > 1e-12, num / np.maximum(den, 1e-12), 1.0))))
    return float(np.clip(float(np.mean(scores)), -1.0, 1.0))


def _compute_ink_retention_ratio(
    before_rgb: npt.NDArray[np.uint8],
    after_rgb: npt.NDArray[np.uint8],
) -> float:
    l_before = cv2.cvtColor(before_rgb, cv2.COLOR_RGB2LAB)[:, :, 0].astype(np.float32)
    l_after = cv2.cvtColor(after_rgb, cv2.COLOR_RGB2LAB)[:, :, 0].astype(np.float32)
    paper_l = float(np.percentile(l_before, 90))
    if paper_l < 120.0:
        bg_l = float(np.median(l_before))
        ink_mask = (l_before - bg_l) >= 45.0
    else:
        ink_mask = (paper_l - l_before) >= 45.0
    if not np.any(ink_mask):
        return 1.0
    return float(np.mean(np.abs(l_after[ink_mask] - l_before[ink_mask]) <= 8.0))


def verify_restoration_fidelity(
    before_rgb: np.ndarray,
    after_rgb: np.ndarray,
    *,
    ocr_canaries_before: Sequence[str] = (),
    ocr_canaries_after: Sequence[str] = (),
    min_ink_retention: float = 0.98,
    min_ssim: float = 0.985,
    min_psnr_db: float = 35.0,
) -> RestorationFidelityReport:
    """Stage-B pure-NumPy/OpenCV fidelity check with fail-closed rollback verdict."""
    if (
        not isinstance(before_rgb, np.ndarray)
        or not isinstance(after_rgb, np.ndarray)
        or before_rgb.size == 0
        or after_rgb.size == 0
        or before_rgb.shape != after_rgb.shape
    ):
        return RestorationFidelityReport(
            passed=False,
            psnr_db=0.0,
            ssim=0.0,
            ink_retention_ratio=0.0,
            dropped_canaries=tuple(c for c in ocr_canaries_before if c),
            rolled_back=True,
            reason_codes=(ReasonCode.CONTENT_LOSS, ReasonCode.RESTORATION_FIDELITY_FAILED),
        )

    b_u8 = _to_uint8_rgb(before_rgb)
    a_u8 = _to_uint8_rgb(after_rgb)
    b_f = b_u8.astype(np.float64)
    a_f = a_u8.astype(np.float64)

    mse = float(np.mean((b_f - a_f) ** 2))
    psnr_db = float("inf") if mse <= 1e-12 else float(10.0 * math.log10((255.0 * 255.0) / mse))
    ssim = 1.0 if mse <= 1e-12 else _compute_gaussian_ssim(b_f, a_f)
    ink_retention = _compute_ink_retention_ratio(b_u8, a_u8)

    after_items = [str(item) for item in ocr_canaries_after if str(item).strip()]
    dropped = tuple(
        c_str
        for canary in ocr_canaries_before
        if (c_str := str(canary).strip()) and not any(c_str in item for item in after_items)
    )
    failed = (
        ink_retention < min_ink_retention
        or ssim < min_ssim
        or psnr_db < min_psnr_db
        or bool(dropped)
    )
    reasons = (
        (ReasonCode.CONTENT_LOSS, ReasonCode.RESTORATION_FIDELITY_FAILED) if failed else ()
    )
    return RestorationFidelityReport(
        passed=not failed,
        psnr_db=psnr_db,
        ssim=ssim,
        ink_retention_ratio=ink_retention,
        dropped_canaries=dropped if failed else (),
        rolled_back=failed,
        reason_codes=reasons,
    )

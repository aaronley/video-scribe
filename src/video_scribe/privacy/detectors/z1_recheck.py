"""Independent Z1 pixel/OCR/QR/UI/semantic recheck & conflict fusion (H-ADR-01 / H-ADR-04).

Never trusts Stage-2 sanitizer completion flags: decodes frozen Z1 image bytes
independently, runs layered detectors, fuses conflicts monotonically so a clean
signal from one detector can never override a hit from another, and binds the
active detector/model bundle digest. Zero network imports.
"""

from __future__ import annotations

import hashlib
import io
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from video_scribe.privacy._shared import tighten_decision
from video_scribe.privacy.detectors.protocol import (
    DetectorBackend,
    DetectorCapability,
    DetectorRegistry,
)
from video_scribe.privacy.detectors.qr_detector import QrBarcodeDetector
from video_scribe.privacy.detectors.ui_chrome_detector import UiChromeIdentityDetector
from video_scribe.privacy.metadata import verify_image_metadata_clean
from video_scribe.privacy.models import VisualDetectionConfig
from video_scribe.privacy.sanitizer import LocalOcrProvider, OcrTextBox
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.privacy.visual_detector import inspect_frame_visual
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    EvidenceCoverageStatus,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

__all__ = ["Z1RecheckResult", "run_independent_z1_recheck"]

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HIGH_RISK_BLOCK_CATEGORIES = frozenset({MarkCategory.SECRET_BODY, MarkCategory.PROTECTED})
_HIGH_RISK_BLOCK_REASONS = frozenset(
    {
        ReasonCode.CREDENTIAL_DETECTED,
        ReasonCode.SECRET_BODY,
        ReasonCode.PROTECTED_MARK,
    }
)


@dataclass(frozen=True, slots=True)
class _RecheckContext:
    policy_fingerprint: str
    visual_config: VisualDetectionConfig | None
    qr_detector: QrBarcodeDetector
    ui_chrome_detector: UiChromeIdentityDetector
    ocr_provider: LocalOcrProvider | None
    require_ocr: bool
    ocr_capability: DetectorCapability
    semantic_detector: CompositeSemanticDetector
    semantic_context: SemanticDetectionContext


@dataclass(frozen=True, slots=True)
class Z1RecheckResult:
    """Consolidated independent Z1 recheck verdict, findings, and evidence."""

    decision: PrivacyDecision
    coverage_status: EvidenceCoverageStatus
    reason_codes: tuple[ReasonCode, ...]
    findings: tuple[PrivacyFinding, ...]
    evidences: tuple[DetectionEvidence, ...]
    detector_bundle_digest: str
    artifact_sha256: str
    policy_fingerprint: str
    validator_versions: tuple[str, ...]
    model_digests: tuple[str, ...]


def _digest_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:16]}"


_VISUAL_CAPABILITY = DetectorCapability(
    detector_id="privacy.visual.pixel",
    detector_version="1.0.0",
    family="visual",
    supported_modalities=("image",),
    offline_capable=True,
    default_enabled=True,
    support_status=SupportStatus.SUPPORTED,
)
_SEMANTIC_CAPABILITY = DetectorCapability(
    detector_id="privacy.semantic.composite",
    detector_version="2.0.0",
    family="semantic",
    supported_modalities=("text",),
    offline_capable=True,
    default_enabled=True,
    support_status=SupportStatus.SUPPORTED,
)


def _resolve_ocr_capability(ocr_provider: LocalOcrProvider | None) -> DetectorCapability:
    cap = getattr(ocr_provider, "capability", None) if ocr_provider is not None else None
    if isinstance(cap, DetectorCapability):
        return cap
    model_digest = getattr(ocr_provider, "model_digest", None) if ocr_provider else None
    version = str(getattr(ocr_provider, "version", "callable-1.0")) if ocr_provider else "absent"
    status = SupportStatus.SUPPORTED if ocr_provider is not None else SupportStatus.UNAVAILABLE
    return DetectorCapability(
        detector_id="privacy.ocr.local",
        detector_version=version,
        family="ocr",
        supported_modalities=("image", "text"),
        model_digest=model_digest if isinstance(model_digest, str) and model_digest else None,
        offline_capable=True,
        default_enabled=ocr_provider is not None,
        support_status=status,
    )


class _StaticCapabilityBackend:
    """Minimal ``DetectorBackend`` wrapper for registry bundle-digest binding."""

    def __init__(self, capability: DetectorCapability) -> None:
        self._capability = capability

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    def is_available(self) -> bool:
        return self._capability.support_status is SupportStatus.SUPPORTED

    def health_check(self) -> tuple[SupportStatus, str]:
        return self._capability.support_status, self._capability.detector_id


def _build_bundle_metadata(
    *,
    registry: DetectorRegistry | None,
    qr_detector: QrBarcodeDetector,
    ui_chrome_detector: UiChromeIdentityDetector,
    ocr_capability: DetectorCapability,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    reg = DetectorRegistry()
    if registry is not None:
        for cap in registry.list_capabilities():
            reg.register_detector(_StaticCapabilityBackend(cap))
    backends: tuple[DetectorBackend, ...] = (
        _StaticCapabilityBackend(_VISUAL_CAPABILITY),
        qr_detector,
        ui_chrome_detector,
        _StaticCapabilityBackend(_SEMANTIC_CAPABILITY),
        _StaticCapabilityBackend(ocr_capability),
    )
    for backend in backends:
        try:
            reg.capability(backend.capability.detector_id)
        except KeyError:
            reg.register_detector(backend)
    caps = reg.list_capabilities()
    versions = tuple(f"{c.detector_id}@{c.detector_version}" for c in caps)
    digests = tuple(
        c.model_digest for c in caps if c.model_digest and _HEX64_RE.fullmatch(c.model_digest)
    )
    return reg.bundle_digest(only_available=True), versions, digests


def _decode_frozen_image(raw_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(raw_bytes)) as opened:
        opened.load()
        return opened.convert("RGB")


def _ocr_inconclusive_evidence(
    source: SourceRef,
    artifact_sha256: str,
    policy_fingerprint: str,
    ocr_cap: DetectorCapability,
    support_status: SupportStatus,
    tag: str,
) -> DetectionEvidence:
    return DetectionEvidence(
        evidence_id=_digest_id("ev_ocr", source.job_id, source.source_id, artifact_sha256, tag),
        source_ref=source,
        artifact_sha256=artifact_sha256,
        detector_id=ocr_cap.detector_id,
        detector_version=ocr_cap.detector_version,
        model_digest=ocr_cap.model_digest,
        policy_fingerprint=policy_fingerprint,
        mark_category=MarkCategory.VIS_TEXT,
        support_status=support_status,
        observation=ObservationStatus.INCONCLUSIVE,
        reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
    )


def _supported_text_evidence(
    prefix: str,
    source: SourceRef,
    artifact_sha256: str,
    policy_fingerprint: str,
    detector_id: str,
    detector_version: str,
    model_digest: str | None,
    hits: Sequence[PrivacyFinding],
    default_category: MarkCategory,
    confidence: float,
    coordinate_space: str | None = None,
) -> DetectionEvidence:
    return DetectionEvidence(
        evidence_id=_digest_id(
            prefix, source.job_id, source.source_id, artifact_sha256, str(len(hits))
        ),
        source_ref=source,
        artifact_sha256=artifact_sha256,
        detector_id=detector_id,
        detector_version=detector_version,
        model_digest=model_digest,
        policy_fingerprint=policy_fingerprint,
        mark_category=hits[0].category if hits else default_category,
        support_status=SupportStatus.SUPPORTED,
        observation=ObservationStatus.DETECTED if hits else ObservationStatus.NOT_DETECTED,
        confidence=confidence,
        coordinate_space=coordinate_space,
    )


def _run_ocr_and_semantic_pass(
    image: Image.Image,
    *,
    source: SourceRef,
    artifact_sha256: str,
    ctx: _RecheckContext,
    extra_text: str,
) -> tuple[list[OcrTextBox], list[PrivacyFinding], list[DetectionEvidence]]:
    findings: list[PrivacyFinding] = []
    evidences: list[DetectionEvidence] = []
    ocr_boxes: list[OcrTextBox] = []
    ocr_cap = ctx.ocr_capability

    if ctx.ocr_provider is None:
        if ctx.require_ocr:
            evidences.append(
                _ocr_inconclusive_evidence(
                    source, artifact_sha256, ctx.policy_fingerprint, ocr_cap,
                    SupportStatus.UNAVAILABLE, "missing",
                )
            )
    else:
        try:
            ocr_boxes = list(ctx.ocr_provider(image))
        except Exception:
            evidences.append(
                _ocr_inconclusive_evidence(
                    source, artifact_sha256, ctx.policy_fingerprint, ocr_cap,
                    SupportStatus.ERROR, "error",
                )
            )
        else:
            box_hits = ctx.semantic_detector.detect_ocr_boxes(
                ocr_boxes, source=source, context=ctx.semantic_context
            )
            joined_ocr = "\n".join(box.text for box in ocr_boxes if box.text)
            text_hits = (
                ctx.semantic_detector.detect_text_findings(
                    joined_ocr, source=source, context=ctx.semantic_context
                )
                if joined_ocr
                else []
            )
            ocr_hits = [*box_hits, *text_hits]
            findings.extend(ocr_hits)
            evidences.append(
                _supported_text_evidence(
                    "ev_ocr", source, artifact_sha256, ctx.policy_fingerprint,
                    ocr_cap.detector_id, ocr_cap.detector_version, ocr_cap.model_digest,
                    ocr_hits, MarkCategory.VIS_TEXT, 0.95 if ocr_hits else 0.90, "frame_norm",
                )
            )

    if extra_text:
        extra_hits = ctx.semantic_detector.detect_text_findings(
            extra_text, source=source, context=ctx.semantic_context
        )
        findings.extend(extra_hits)
        evidences.append(
            _supported_text_evidence(
                "ev_sem", source, artifact_sha256, ctx.policy_fingerprint,
                "privacy.semantic.composite", "2.0.0", None,
                extra_hits, MarkCategory.TEXT_ENTITY, 0.98,
            )
        )

    return ocr_boxes, findings, evidences


def _check_metadata_clean(
    raw_bytes: bytes,
    *,
    source: SourceRef,
    artifact_sha256: str,
    policy_fingerprint: str,
) -> tuple[list[PrivacyFinding], list[DetectionEvidence]]:
    try:
        residual_meta = list(verify_image_metadata_clean(raw_bytes))
    except Exception:
        residual_meta = ["corrupt_or_unreadable_metadata"]
    if not residual_meta:
        return [], []
    ev_id = _digest_id("ev_meta", source.job_id, source.source_id, artifact_sha256)
    return (
        [
            PrivacyFinding(
                finding_id=_digest_id("meta", source.job_id, source.source_id, artifact_sha256),
                source=source,
                category=MarkCategory.IMG_METADATA,
                confidence=1.0,
                detector_id="privacy.metadata.verifier",
                detector_version="1.0.0",
                policy_reason=ReasonCode.RESIDUAL_SENSITIVE_CONTENT,
                evidence_id=ev_id,
            )
        ],
        [
            DetectionEvidence(
                evidence_id=ev_id,
                source_ref=source,
                artifact_sha256=artifact_sha256,
                detector_id="privacy.metadata.verifier",
                detector_version="1.0.0",
                policy_fingerprint=policy_fingerprint,
                mark_category=MarkCategory.IMG_METADATA,
                support_status=SupportStatus.SUPPORTED,
                observation=ObservationStatus.DETECTED,
                confidence=1.0,
                reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
            )
        ],
    )


def _inspect_single_asset(
    raw_bytes: bytes,
    *,
    source: SourceRef,
    artifact_sha256: str,
    ctx: _RecheckContext,
    extra_text: str,
) -> tuple[list[PrivacyFinding], list[DetectionEvidence]]:
    findings, evidences = _check_metadata_clean(
        raw_bytes,
        source=source,
        artifact_sha256=artifact_sha256,
        policy_fingerprint=ctx.policy_fingerprint,
    )
    try:
        img = _decode_frozen_image(raw_bytes)
    except (UnidentifiedImageError, OSError, ValueError):
        evidences.append(
            DetectionEvidence(
                evidence_id=_digest_id("ev_dec", source.job_id, source.source_id, artifact_sha256),
                source_ref=source,
                artifact_sha256=artifact_sha256,
                detector_id="privacy.visual.decoder",
                detector_version="1.0.0",
                policy_fingerprint=ctx.policy_fingerprint,
                mark_category=MarkCategory.UNKNOWN_MARK,
                support_status=SupportStatus.ERROR,
                observation=ObservationStatus.INCONCLUSIVE,
                reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
            )
        )
        return findings, evidences

    try:
        ocr_boxes, sem_f, sem_e = _run_ocr_and_semantic_pass(
            img,
            source=source,
            artifact_sha256=artifact_sha256,
            ctx=ctx,
            extra_text=extra_text,
        )
        findings.extend(sem_f)
        evidences.extend(sem_e)

        frame_id = source.frame_id or source.source_id
        passes: tuple[
            tuple[str, Callable[[], tuple[Sequence[PrivacyFinding], Sequence[DetectionEvidence]]]],
            ...,
        ] = (
            (
                "privacy.visual.pixel",
                lambda: _run_visual_pass(
                    img, source, ocr_boxes, ctx.visual_config,
                    artifact_sha256, ctx.policy_fingerprint,
                ),
            ),
            (
                ctx.qr_detector.capability.detector_id,
                lambda: ctx.qr_detector.detect_frame(
                    img, frame_id=frame_id, artifact_sha256=artifact_sha256,
                    policy_fingerprint=ctx.policy_fingerprint, source_ref=source,
                ),
            ),
            (
                ctx.ui_chrome_detector.capability.detector_id,
                lambda: ctx.ui_chrome_detector.detect_frame(
                    img, frame_id=frame_id, artifact_sha256=artifact_sha256,
                    policy_fingerprint=ctx.policy_fingerprint, source_ref=source,
                    ocr_boxes=ocr_boxes,
                ),
            ),
        )
        for det_id, runner in passes:
            f_batch, e_batch = _safe_run_pass(
                det_id, runner, source=source, artifact_sha256=artifact_sha256,
                policy_fingerprint=ctx.policy_fingerprint,
            )
            findings.extend(f_batch)
            evidences.extend(e_batch)
    finally:
        img.close()

    return findings, evidences


def _run_visual_pass(
    image: Image.Image,
    source: SourceRef,
    ocr_boxes: Sequence[OcrTextBox],
    visual_config: VisualDetectionConfig | None,
    artifact_sha256: str,
    policy_fingerprint: str,
) -> tuple[tuple[PrivacyFinding, ...], tuple[DetectionEvidence, ...]]:
    from video_scribe.privacy.visual_detector import _base_visual_evidences

    report = inspect_frame_visual(image, source=source, ocr_boxes=ocr_boxes, config=visual_config)
    evidences = _base_visual_evidences(
        report.findings, source=source, artifact_sha256=artifact_sha256,
        policy_fingerprint=policy_fingerprint,
    )
    return report.findings, tuple(evidences)


def _safe_run_pass(
    det_id: str,
    runner: Callable[[], tuple[Sequence[PrivacyFinding], Sequence[DetectionEvidence]]],
    *,
    source: SourceRef,
    artifact_sha256: str,
    policy_fingerprint: str,
) -> tuple[Sequence[PrivacyFinding], Sequence[DetectionEvidence]]:
    try:
        return runner()
    except Exception:
        return (), (
            DetectionEvidence(
                evidence_id=_digest_id(
                    "ev_err", source.job_id, source.source_id, artifact_sha256, det_id
                ),
                source_ref=source, artifact_sha256=artifact_sha256, detector_id=det_id,
                detector_version="1.0.0", policy_fingerprint=policy_fingerprint,
                mark_category=MarkCategory.UNKNOWN_MARK, support_status=SupportStatus.ERROR,
                observation=ObservationStatus.INCONCLUSIVE,
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
            ),
        )


def _fuse_decision_and_coverage(
    findings: Sequence[PrivacyFinding],
    evidences: Sequence[DetectionEvidence],
    *,
    require_full_barcode_coverage: bool,
    strict_mode: bool,
) -> tuple[PrivacyDecision, EvidenceCoverageStatus, tuple[ReasonCode, ...]]:
    """Monotonic multi-detector conflict fusion (clean A never overrides hit B)."""
    decision = PrivacyDecision.ALLOW
    coverage = EvidenceCoverageStatus.COMPLETE
    reasons: list[ReasonCode] = []

    def _require(candidate: PrivacyDecision, *codes: ReasonCode) -> None:
        nonlocal decision
        decision = tighten_decision(decision, candidate)
        for code in codes:
            if code not in reasons:
                reasons.append(code)

    unavailable_decision = PrivacyDecision.LOCAL_ONLY if strict_mode else PrivacyDecision.REVIEW

    for finding in findings:
        cat = finding.category
        reason = finding.policy_reason
        if cat in _HIGH_RISK_BLOCK_CATEGORIES or reason in _HIGH_RISK_BLOCK_REASONS:
            default_code = (
                ReasonCode.SECRET_BODY
                if cat == MarkCategory.SECRET_BODY
                else ReasonCode.PROTECTED_MARK
            )
            _require(PrivacyDecision.BLOCK, reason or default_code)
        elif cat == MarkCategory.UNKNOWN_MARK:
            _require(PrivacyDecision.LOCAL_ONLY, reason or ReasonCode.UNKNOWN_MARK_RISK)
        elif reason == ReasonCode.DETECTOR_UNAVAILABLE:
            coverage = EvidenceCoverageStatus.INCOMPLETE
            _require(unavailable_decision, ReasonCode.DETECTOR_UNAVAILABLE)
        else:
            _require(PrivacyDecision.REVIEW, reason or ReasonCode.RESIDUAL_SENSITIVE_CONTENT)

    for ev in evidences:
        if ev.support_status in {SupportStatus.UNAVAILABLE, SupportStatus.ERROR}:
            coverage = EvidenceCoverageStatus.INCOMPLETE
            codes = ev.reason_codes or (ReasonCode.DETECTOR_UNAVAILABLE,)
            _require(unavailable_decision, *codes)
        elif ev.support_status == SupportStatus.UNSUPPORTED and require_full_barcode_coverage:
            coverage = EvidenceCoverageStatus.INCOMPLETE
            codes = ev.reason_codes or (ReasonCode.UNSUPPORTED_FORMAT,)
            _require(unavailable_decision, *codes)
        elif ev.support_status == SupportStatus.SUPPORTED:
            if ev.observation == ObservationStatus.INCONCLUSIVE:
                codes = ev.reason_codes or (ReasonCode.LOW_CONFIDENCE,)
                _require(PrivacyDecision.REVIEW, *codes)
            elif ev.observation == ObservationStatus.DETECTED:
                if ev.mark_category in _HIGH_RISK_BLOCK_CATEGORIES:
                    _require(PrivacyDecision.BLOCK, *(ev.reason_codes or ()))
                elif ev.mark_category == MarkCategory.UNKNOWN_MARK:
                    _require(PrivacyDecision.LOCAL_ONLY, *(ev.reason_codes or ()))
                else:
                    _require(
                        PrivacyDecision.REVIEW,
                        *(ev.reason_codes or (ReasonCode.RESIDUAL_SENSITIVE_CONTENT,)),
                    )

    if coverage != EvidenceCoverageStatus.COMPLETE and decision == PrivacyDecision.ALLOW:
        _require(unavailable_decision, ReasonCode.DETECTOR_UNAVAILABLE)

    return decision, coverage, tuple(reasons)


def run_independent_z1_recheck(
    z1_bytes: bytes,
    *,
    source: SourceRef,
    policy_fingerprint: str,
    artifact_sha256: str | None = None,
    cropped_figures: Sequence[bytes] = (),
    ocr_provider: LocalOcrProvider | None = None,
    require_ocr: bool = False,
    require_full_barcode_coverage: bool = False,
    visual_config: VisualDetectionConfig | None = None,
    qr_detector: QrBarcodeDetector | None = None,
    ui_chrome_detector: UiChromeIdentityDetector | None = None,
    semantic_detector: CompositeSemanticDetector | None = None,
    semantic_context: SemanticDetectionContext | None = None,
    registry: DetectorRegistry | None = None,
    extra_text: str = "",
    strict_mode: bool = True,
    extra_model_digests: Sequence[str] = (),
) -> Z1RecheckResult:
    """Re-inspect frozen Z1 bytes and cropped figures via independent detectors."""
    z1_sha = artifact_sha256 or hashlib.sha256(z1_bytes).hexdigest()
    qr = qr_detector or QrBarcodeDetector()
    ui = ui_chrome_detector or UiChromeIdentityDetector()
    sem = semantic_detector or CompositeSemanticDetector()
    sem_ctx = semantic_context or SemanticDetectionContext()
    ocr_cap = _resolve_ocr_capability(ocr_provider)

    bundle_digest, validator_versions, cap_model_digests = _build_bundle_metadata(
        registry=registry,
        qr_detector=qr,
        ui_chrome_detector=ui,
        ocr_capability=ocr_cap,
    )

    assets: list[tuple[bytes, SourceRef, str, str]] = [(z1_bytes, source, z1_sha, extra_text)]
    for idx, crop_bytes in enumerate(cropped_figures):
        crop_source = SourceRef(
            job_id=source.job_id,
            source_id=f"{source.source_id}_crop{idx:02d}",
            frame_id=source.frame_id,
            page_index=source.page_index,
            timestamp_ms=source.timestamp_ms,
            transform_id=source.transform_id,
        )
        assets.append((crop_bytes, crop_source, hashlib.sha256(crop_bytes).hexdigest(), ""))

    ctx = _RecheckContext(
        policy_fingerprint=policy_fingerprint,
        visual_config=visual_config,
        qr_detector=qr,
        ui_chrome_detector=ui,
        ocr_provider=ocr_provider,
        require_ocr=require_ocr,
        ocr_capability=ocr_cap,
        semantic_detector=sem,
        semantic_context=sem_ctx,
    )
    all_findings: list[PrivacyFinding] = []
    all_evidences: list[DetectionEvidence] = []
    for raw_bytes, asset_source, asset_sha, asset_text in assets:
        batch_f, batch_e = _inspect_single_asset(
            raw_bytes,
            source=asset_source,
            artifact_sha256=asset_sha,
            ctx=ctx,
            extra_text=asset_text,
        )
        all_findings.extend(batch_f)
        all_evidences.extend(batch_e)

    decision, coverage, reasons = _fuse_decision_and_coverage(
        all_findings,
        all_evidences,
        require_full_barcode_coverage=require_full_barcode_coverage,
        strict_mode=strict_mode,
    )
    merged_model_digests = tuple(
        dict.fromkeys(
            d for d in (*cap_model_digests, *extra_model_digests) if _HEX64_RE.fullmatch(d)
        )
    )
    return Z1RecheckResult(
        decision=decision,
        coverage_status=coverage,
        reason_codes=reasons,
        findings=tuple(all_findings),
        evidences=tuple(all_evidences),
        detector_bundle_digest=bundle_digest,
        artifact_sha256=z1_sha,
        policy_fingerprint=policy_fingerprint,
        validator_versions=validator_versions,
        model_digests=merged_model_digests,
    )

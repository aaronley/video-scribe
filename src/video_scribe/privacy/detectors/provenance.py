"""Offline C2PA / Content Credentials provenance verifier (H-ADR-12).

Zero network imports. Runs the pure-stdlib container sniffer from
:mod:`video_scribe.privacy.metadata` first so C2PA/JUMBF markers are never
silently reported as ``ABSENT`` when the optional ``[privacy-provenance]``
extra (``c2pa-python``) is not installed.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import re
from typing import Any

from video_scribe.privacy.detectors.protocol import DetectorCapability, ProvenanceVerifier
from video_scribe.privacy.metadata import (
    detect_c2pa_or_jumbf_marker,
    sniff_image_container_format,
)
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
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
    "C2paOfflineVerifier",
    "policy_floor_for_c2pa_status",
]

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_SUPPORTED_MIME_BY_FORMAT: dict[str, str] = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "isobmff": "image/heif",
}

_SUPPORTED_MIMES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
        "image/heif",
        "image/heic",
        "image/avif",
    }
)

_INVALID_CODE_TOKENS: tuple[str, ...] = (
    "mismatch",
    "invalid",
    "tamper",
    "corrupt",
    "revoked",
    "expired",
    "malformed",
    "disallowed",
)

_UNVERIFIED_CODE_TOKENS: tuple[str, ...] = (
    "untrusted",
    "ocsp",
    "inaccessible",
    "unknown",
    "timestamp",
)


def _try_import_c2pa() -> Any | None:
    try:
        import c2pa
    except ImportError:
        return None
    return c2pa


def _normalize_mime(mime_type: str) -> str:
    return mime_type.split(";", 1)[0].strip().lower()


def _verify_trust_anchor_pin(
    trust_anchor_pem: str | None,
    expected_sha256: str | None,
) -> tuple[bool, str]:
    if expected_sha256 is None:
        return True, "unpinned"
    expected = expected_sha256.strip().lower()
    if not _HEX64_RE.fullmatch(expected):
        return False, "invalid_expected_trust_anchor_sha256"
    if trust_anchor_pem is None or not trust_anchor_pem.strip():
        return False, "trust_anchor_pem_missing"
    actual = hashlib.sha256(trust_anchor_pem.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual, expected):
        return False, "trust_anchor_sha256_mismatch"
    return True, "pinned_match"


def _build_offline_settings(trust_anchor_pem: str | None) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "version": 1,
        "verify": {
            "remote_manifest_fetch": False,
            "verify_after_reading": True,
            "verify_cert_anchors": bool(trust_anchor_pem),
            "verify_timestamp_trust": False,
            "ocsp_fetch": False,
        },
    }
    if trust_anchor_pem:
        settings["trust"] = {"trust_anchors": trust_anchor_pem}
    return settings


def _read_c2pa_manifest_store(
    c2pa_mod: Any,
    data: bytes,
    mime_type: str,
    settings: dict[str, Any],
) -> dict[str, Any]:
    stream = io.BytesIO(data)
    reader: Any = None
    context_cls = getattr(c2pa_mod, "Context", None)
    reader_cls = getattr(c2pa_mod, "Reader", None)
    if reader_cls is None:
        raise RuntimeError("c2pa module missing Reader attribute")

    if context_cls is not None:
        try:
            ctx = context_cls(settings=settings)
        except TypeError:
            ctx = context_cls(json.dumps(settings))
        try:
            reader = reader_cls(mime_type, stream, context=ctx)
        except TypeError:
            stream.seek(0)
            reader = reader_cls(mime_type, stream)
    else:
        load_settings = getattr(c2pa_mod, "load_settings", None)
        if callable(load_settings):
            load_settings(json.dumps(settings))
        try:
            reader = reader_cls(mime_type, stream, settings=settings)
        except TypeError:
            stream.seek(0)
            reader = reader_cls(mime_type, stream)

    try:
        if hasattr(reader, "json") and callable(reader.json):
            raw_store = reader.json()
        elif hasattr(reader, "to_json") and callable(reader.to_json):
            raw_store = reader.to_json()
        else:
            raise RuntimeError("c2pa Reader missing json/to_json method")
    finally:
        close_fn = getattr(reader, "close", None)
        if callable(close_fn):
            close_fn()

    if isinstance(raw_store, str):
        parsed = json.loads(raw_store)
    elif isinstance(raw_store, dict):
        parsed = raw_store
    else:
        raise RuntimeError("c2pa Reader returned unsupported manifest store type")
    if not isinstance(parsed, dict):
        raise RuntimeError("c2pa manifest store must decode to a JSON object")
    return parsed


def _classify_manifest_store(
    store: dict[str, Any],
    *,
    has_marker: bool,
    has_trust_anchor: bool,
) -> tuple[C2paVerificationStatus, str]:
    manifests = store.get("manifests")
    active = store.get("active_manifest")
    if not active and not manifests:
        if has_marker:
            return C2paVerificationStatus.PRESENT_UNVERIFIED, "c2pa_marker_without_active_manifest"
        return C2paVerificationStatus.ABSENT, "no_c2pa_manifest"

    statuses = store.get("validation_status") or ()
    codes: list[str] = []
    if isinstance(statuses, list):
        for entry in statuses:
            if isinstance(entry, dict):
                code = str(entry.get("code", "")).strip()
                if code:
                    codes.append(code)

    lowered_codes = [code.lower() for code in codes]
    validation_state = str(store.get("validation_state", "")).strip().lower()

    if validation_state == "invalid" or any(
        tok in code for code in lowered_codes for tok in _INVALID_CODE_TOKENS
    ):
        return (
            C2paVerificationStatus.PRESENT_INVALID,
            f"c2pa_invalid:{','.join(codes) or validation_state}",
        )

    if any(tok in code for code in lowered_codes for tok in _UNVERIFIED_CODE_TOKENS):
        return (
            C2paVerificationStatus.PRESENT_UNVERIFIED,
            f"c2pa_unverified:{','.join(codes)}",
        )

    if validation_state == "trusted":
        return C2paVerificationStatus.PRESENT_VALID, "c2pa_trusted"

    if validation_state == "valid":
        if has_trust_anchor:
            return C2paVerificationStatus.PRESENT_VALID, "c2pa_valid_anchored"
        return C2paVerificationStatus.PRESENT_UNVERIFIED, "c2pa_valid_without_trust_anchor"

    if has_trust_anchor and not codes:
        return C2paVerificationStatus.PRESENT_VALID, "c2pa_valid_no_errors"
    return C2paVerificationStatus.PRESENT_UNVERIFIED, "c2pa_status_indeterminate"


def policy_floor_for_c2pa_status(
    status: C2paVerificationStatus,
    *,
    privacy_mode: PrivacyMode = PrivacyMode.STRICT,
) -> tuple[PrivacyDecision, tuple[ReasonCode, ...]]:
    """Map C2PA verification status to conservative policy floor (H-ADR-12).

    Neither ``PRESENT_VALID`` nor ``PRESENT_INVALID``/``PRESENT_UNVERIFIED``
    ever authorizes removal or bypasses downstream source authorization.
    """
    if status == C2paVerificationStatus.PRESENT_VALID:
        return (
            PrivacyDecision.LOCAL_ONLY
            if privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
            else PrivacyDecision.REVIEW,
            (ReasonCode.PROTECTED_MARK, ReasonCode.IMPLICIT_SIGNAL_DETECTED),
        )
    if status == C2paVerificationStatus.PRESENT_INVALID:
        return (
            PrivacyDecision.LOCAL_ONLY
            if privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
            else PrivacyDecision.REVIEW,
            (
                ReasonCode.PROVENANCE_CREDENTIAL_INVALID,
                ReasonCode.PROTECTED_MARK,
                ReasonCode.IMPLICIT_SIGNAL_DETECTED,
            ),
        )
    if status == C2paVerificationStatus.PRESENT_UNVERIFIED:
        return (
            PrivacyDecision.LOCAL_ONLY
            if privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
            else PrivacyDecision.REVIEW,
            (
                ReasonCode.PROVENANCE_CREDENTIAL_UNVERIFIED,
                ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE,
            ),
        )
    if status == C2paVerificationStatus.UNSUPPORTED:
        return (
            PrivacyDecision.LOCAL_ONLY
            if privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
            else PrivacyDecision.REVIEW,
            (ReasonCode.UNSUPPORTED_FORMAT,),
        )
    if status == C2paVerificationStatus.ERROR:
        return (
            PrivacyDecision.LOCAL_ONLY
            if privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
            else PrivacyDecision.REVIEW,
            (ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE,),
        )
    return PrivacyDecision.ALLOW, ()


class C2paOfflineVerifier(ProvenanceVerifier):
    """Offline C2PA verifier combining stdlib container sniffing and optional ``c2pa``."""

    def __init__(
        self,
        *,
        c2pa_module: Any | None = None,
        expected_trust_anchor_sha256: str | None = None,
        detector_id: str = "privacy.provenance.c2pa",
        detector_version: str = "1.0.0",
        model_digest: str | None = None,
    ) -> None:
        self._injected_c2pa = c2pa_module
        self._expected_trust_anchor_sha256 = expected_trust_anchor_sha256
        self._detector_id = detector_id
        self._detector_version = detector_version
        self._model_digest = model_digest

    def _resolve_c2pa(self) -> Any | None:
        if self._injected_c2pa is not None:
            return self._injected_c2pa
        return _try_import_c2pa()

    @property
    def capability(self) -> DetectorCapability:
        available = self._resolve_c2pa() is not None
        return DetectorCapability(
            detector_id=self._detector_id,
            detector_version=self._detector_version,
            family="provenance",
            supported_modalities=("image",),
            model_digest=self._model_digest,
            offline_capable=True,
            default_enabled=True,
            support_status=SupportStatus.SUPPORTED if available else SupportStatus.UNAVAILABLE,
        )

    def is_available(self) -> bool:
        return self._resolve_c2pa() is not None

    def health_check(self) -> tuple[SupportStatus, str]:
        if self.is_available():
            return SupportStatus.SUPPORTED, "c2pa offline verifier ready"
        return SupportStatus.UNAVAILABLE, "c2pa package not installed; stdlib sniffer active"

    def _verify_internal(
        self,
        data: bytes,
        *,
        mime_type: str,
        trust_anchor_pem: str | None = None,
        expected_trust_anchor_sha256: str | None = None,
    ) -> tuple[C2paVerificationStatus, str, bool]:
        """Return ``(status, detail, verifier_available)``."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        raw = bytes(data)

        pinned_sha256 = (
            expected_trust_anchor_sha256
            if expected_trust_anchor_sha256 is not None
            else self._expected_trust_anchor_sha256
        )
        pin_ok, pin_detail = _verify_trust_anchor_pin(trust_anchor_pem, pinned_sha256)
        if not pin_ok:
            return C2paVerificationStatus.ERROR, pin_detail, self.is_available()

        has_marker, marker_detail = detect_c2pa_or_jumbf_marker(raw)
        container_fmt = sniff_image_container_format(raw)
        norm_mime = _normalize_mime(mime_type)
        mime_ok = not norm_mime or norm_mime in _SUPPORTED_MIMES

        c2pa_mod = self._resolve_c2pa()
        available = c2pa_mod is not None

        if container_fmt == "unknown" or not mime_ok:
            return (
                C2paVerificationStatus.UNSUPPORTED,
                f"unsupported_container:{container_fmt}:{norm_mime or 'none'}",
                available,
            )

        if not available:
            if has_marker:
                return (
                    C2paVerificationStatus.PRESENT_UNVERIFIED,
                    f"c2pa_marker_detected_verifier_unavailable:{marker_detail}",
                    False,
                )
            return C2paVerificationStatus.ABSENT, f"no_c2pa_marker:{container_fmt}", False

        effective_mime = norm_mime or _SUPPORTED_MIME_BY_FORMAT[container_fmt]
        settings = _build_offline_settings(trust_anchor_pem)
        try:
            store = _read_c2pa_manifest_store(c2pa_mod, raw, effective_mime, settings)
        except Exception as exc:
            err_name = type(exc).__name__
            err_msg = str(exc).lower()
            if "manifestnotfound" in err_name.lower() or "manifest not found" in err_msg:
                if has_marker:
                    return (
                        C2paVerificationStatus.PRESENT_UNVERIFIED,
                        f"c2pa_marker_manifest_unreadable:{marker_detail}",
                        True,
                    )
                return C2paVerificationStatus.ABSENT, "no_c2pa_manifest", True
            return C2paVerificationStatus.ERROR, f"c2pa_error:{err_name}", True

        status, detail = _classify_manifest_store(
            store,
            has_marker=has_marker,
            has_trust_anchor=bool(trust_anchor_pem and trust_anchor_pem.strip()),
        )
        return status, detail, True

    def verify_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        trust_anchor_pem: str | None = None,
        expected_trust_anchor_sha256: str | None = None,
    ) -> tuple[C2paVerificationStatus, str]:
        status, detail, _available = self._verify_internal(
            data,
            mime_type=mime_type,
            trust_anchor_pem=trust_anchor_pem,
            expected_trust_anchor_sha256=expected_trust_anchor_sha256,
        )
        return status, detail

    def verify_with_evidence(
        self,
        data: bytes,
        *,
        mime_type: str,
        source_ref: SourceRef,
        policy_fingerprint: str,
        trust_anchor_pem: str | None = None,
        expected_trust_anchor_sha256: str | None = None,
        coordinate_space: str = "z0_raw",
    ) -> tuple[C2paVerificationStatus, str, DetectionEvidence]:
        raw = bytes(data)
        artifact_sha256 = hashlib.sha256(raw).hexdigest()
        status, detail, available = self._verify_internal(
            raw,
            mime_type=mime_type,
            trust_anchor_pem=trust_anchor_pem,
            expected_trust_anchor_sha256=expected_trust_anchor_sha256,
        )

        support_status, observation, reason_codes = _evidence_fields_for_status(
            status=status,
            verifier_available=available,
        )
        ev_seed = f"{source_ref.job_id}|{source_ref.source_id}|{artifact_sha256}|{status.value}"
        ev_id = f"ev_c2pa_{hashlib.sha256(ev_seed.encode('utf-8')).hexdigest()[:16]}"

        evidence = DetectionEvidence(
            evidence_id=ev_id,
            source_ref=source_ref,
            artifact_sha256=artifact_sha256,
            detector_id=self._detector_id,
            detector_version=self._detector_version,
            model_digest=self._model_digest,
            policy_fingerprint=policy_fingerprint,
            implicit_category=ImplicitSignalCategory.C2PA_CREDENTIAL,
            support_status=support_status,
            observation=observation,
            c2pa_status=status,
            confidence=1.0 if observation == ObservationStatus.DETECTED else None,
            coordinate_space=coordinate_space,
            reason_codes=reason_codes,
        )
        return status, detail, evidence


def _evidence_fields_for_status(
    *,
    status: C2paVerificationStatus,
    verifier_available: bool,
) -> tuple[SupportStatus, ObservationStatus, tuple[ReasonCode, ...]]:
    if status == C2paVerificationStatus.UNSUPPORTED:
        return (
            SupportStatus.UNSUPPORTED,
            ObservationStatus.INCONCLUSIVE,
            (ReasonCode.UNSUPPORTED_FORMAT, ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE),
        )
    if status == C2paVerificationStatus.ERROR:
        return (
            SupportStatus.ERROR,
            ObservationStatus.INCONCLUSIVE,
            (ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE,),
        )
    if status == C2paVerificationStatus.ABSENT:
        return SupportStatus.SUPPORTED, ObservationStatus.NOT_DETECTED, ()
    if status == C2paVerificationStatus.PRESENT_UNVERIFIED:
        if not verifier_available:
            return (
                SupportStatus.UNAVAILABLE,
                ObservationStatus.INCONCLUSIVE,
                (
                    ReasonCode.DETECTOR_UNAVAILABLE,
                    ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE,
                    ReasonCode.PROVENANCE_CREDENTIAL_UNVERIFIED,
                ),
            )
        return (
            SupportStatus.SUPPORTED,
            ObservationStatus.DETECTED,
            (
                ReasonCode.PROVENANCE_CREDENTIAL_UNVERIFIED,
                ReasonCode.IMPLICIT_SIGNAL_DETECTED,
                ReasonCode.PROTECTED_MARK,
            ),
        )
    if status == C2paVerificationStatus.PRESENT_INVALID:
        return (
            SupportStatus.SUPPORTED,
            ObservationStatus.DETECTED,
            (
                ReasonCode.PROVENANCE_CREDENTIAL_INVALID,
                ReasonCode.PROTECTED_MARK,
                ReasonCode.IMPLICIT_SIGNAL_DETECTED,
            ),
        )
    return (
        SupportStatus.SUPPORTED,
        ObservationStatus.DETECTED,
        (ReasonCode.PROTECTED_MARK, ReasonCode.IMPLICIT_SIGNAL_DETECTED),
    )

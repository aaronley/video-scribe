"""Pluggable detector, parser, and provenance-verifier contracts (H1-02 / H-ADR-01).

The layer is intentionally dependency-free beyond the frozen schemas and the
existing :mod:`video_scribe.privacy.models` DTOs. It performs no I/O, imports no
network libraries, and keeps registration fail-closed so two backends can never
silently share an identity in the detector bundle digest.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from video_scribe.privacy.models import (
    DetectorBundleEntry,
    compute_detector_bundle_digest,
)
from video_scribe.schemas.privacy import C2paVerificationStatus, SupportStatus

__all__ = [
    "DetectorBackend",
    "DetectorCapability",
    "DetectorFamily",
    "DetectorRegistrationError",
    "DetectorRegistry",
    "LocalParserBackend",
    "ProvenanceVerifier",
]

DetectorFamily = Literal[
    "semantic",
    "visual",
    "ocr",
    "qr",
    "audio",
    "provenance",
    "stego",
    "parser",
]

_DETECTOR_FAMILIES: frozenset[str] = frozenset(
    {
        "semantic",
        "visual",
        "ocr",
        "qr",
        "audio",
        "provenance",
        "stego",
        "parser",
    }
)


@dataclass(frozen=True, slots=True)
class DetectorCapability:
    """Immutable identity and declared state of one local detector/parser."""

    detector_id: str
    detector_version: str
    family: DetectorFamily
    supported_modalities: tuple[str, ...]
    model_digest: str | None = None
    offline_capable: bool = True
    default_enabled: bool = False
    support_status: SupportStatus = SupportStatus.SUPPORTED
    config_digest: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.detector_id, str) or not self.detector_id.strip():
            raise ValueError("detector_id must be a non-empty string")
        if (
            not isinstance(self.detector_version, str)
            or not self.detector_version.strip()
        ):
            raise ValueError("detector_version must be a non-empty string")
        if self.family not in _DETECTOR_FAMILIES:
            raise ValueError(f"unsupported detector family: {self.family!r}")
        if not isinstance(self.supported_modalities, tuple):
            raise ValueError("supported_modalities must be a tuple")
        if any(
            not isinstance(modality, str) or not modality.strip()
            for modality in self.supported_modalities
        ):
            raise ValueError("supported_modalities must contain non-empty strings")

    def to_bundle_entry(self) -> DetectorBundleEntry:
        """Convert to the frozen ``DetectorBundleEntry`` used by bundle digests.

        The frozen H0 DTO has no ``config_digest`` field, so a configuration
        digest is folded into the ``model_digest`` slot. This keeps the bundle
        digest sensitive to configuration changes without editing the frozen
        schema, and is deterministic because the fold is a pure string join.
        """
        model_digest = (self.model_digest or "").strip()
        if self.config_digest:
            config_digest = self.config_digest.strip()
            model_digest = (
                f"{model_digest}|config={config_digest}"
                if model_digest
                else f"config={config_digest}"
            )
        return DetectorBundleEntry(
            detector_id=self.detector_id.strip(),
            detector_version=self.detector_version.strip(),
            model_digest=model_digest,
            backend_kind="parser" if self.family == "parser" else "detector",
        )


@runtime_checkable
class DetectorBackend(Protocol):
    """A locally executable detector backend (semantic/visual/OCR/QR/stego/audio)."""

    @property
    def capability(self) -> DetectorCapability: ...

    def is_available(self) -> bool: ...

    def health_check(self) -> tuple[SupportStatus, str]: ...


@runtime_checkable
class LocalParserBackend(Protocol):
    """An offline document parser backend for one or more file extensions."""

    @property
    def capability(self) -> DetectorCapability: ...

    @property
    def supported_extensions(self) -> tuple[str, ...]: ...

    def is_available(self) -> bool: ...


@runtime_checkable
class ProvenanceVerifier(Protocol):
    """An offline C2PA / Content Credentials verifier."""

    @property
    def capability(self) -> DetectorCapability: ...

    def verify_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        trust_anchor_pem: str | None = None,
    ) -> tuple[C2paVerificationStatus, str]: ...


class DetectorRegistrationError(RuntimeError):
    """Raised when a registry invariant would be violated (fail-closed)."""


class DetectorRegistry:
    """Deterministic registry of detector, parser, and provenance capabilities."""

    def __init__(self) -> None:
        self._capabilities: dict[str, DetectorCapability] = {}
        self._detectors: dict[str, DetectorBackend] = {}
        self._parsers: dict[str, LocalParserBackend] = {}
        self._verifiers: dict[str, ProvenanceVerifier] = {}

    def _reserve(self, capability: DetectorCapability) -> None:
        detector_id = capability.detector_id
        if detector_id in self._capabilities:
            raise DetectorRegistrationError(
                f"duplicate detector_id already registered: {detector_id}"
            )
        self._capabilities[detector_id] = capability

    def register_detector(self, backend: DetectorBackend) -> DetectorCapability:
        capability = backend.capability
        if capability.family == "parser":
            raise DetectorRegistrationError(
                "parser capabilities must be registered with register_parser"
            )
        self._reserve(capability)
        self._detectors[capability.detector_id] = backend
        return capability

    def register_parser(self, backend: LocalParserBackend) -> DetectorCapability:
        capability = backend.capability
        if capability.family != "parser":
            raise DetectorRegistrationError(
                "register_parser requires a capability with family='parser'"
            )
        self._reserve(capability)
        self._parsers[capability.detector_id] = backend
        return capability

    def register_provenance_verifier(
        self, verifier: ProvenanceVerifier
    ) -> DetectorCapability:
        capability = verifier.capability
        if capability.family != "provenance":
            raise DetectorRegistrationError(
                "register_provenance_verifier requires family='provenance'"
            )
        self._reserve(capability)
        self._verifiers[capability.detector_id] = verifier
        return capability

    def capability(self, detector_id: str) -> DetectorCapability:
        try:
            return self._capabilities[detector_id]
        except KeyError as exc:
            raise KeyError(f"unknown detector_id: {detector_id}") from exc

    def detector(self, detector_id: str) -> DetectorBackend:
        try:
            return self._detectors[detector_id]
        except KeyError as exc:
            raise KeyError(f"unknown detector backend: {detector_id}") from exc

    def parser(self, detector_id: str) -> LocalParserBackend:
        try:
            return self._parsers[detector_id]
        except KeyError as exc:
            raise KeyError(f"unknown parser backend: {detector_id}") from exc

    def provenance_verifier(self, detector_id: str) -> ProvenanceVerifier:
        try:
            return self._verifiers[detector_id]
        except KeyError as exc:
            raise KeyError(f"unknown provenance verifier: {detector_id}") from exc

    def list_capabilities(self) -> tuple[DetectorCapability, ...]:
        """Return every capability sorted deterministically by ``detector_id``."""
        return tuple(
            sorted(self._capabilities.values(), key=lambda item: item.detector_id)
        )

    def capabilities_for_family(
        self, family: DetectorFamily
    ) -> tuple[DetectorCapability, ...]:
        return tuple(
            capability
            for capability in self.list_capabilities()
            if capability.family == family
        )

    def bundle_digest(self, only_available: bool = True) -> str:
        """Hash the registered identity bundle via the frozen H0 digest helper.

        ``only_available`` keeps only capabilities that declare
        :attr:`SupportStatus.SUPPORTED`; unavailable, unsupported, erroneous,
        and not-applicable backends are excluded so a degraded deployment can
        never masquerade as a complete one.
        """
        entries = [
            capability.to_bundle_entry()
            for capability in self.list_capabilities()
            if not only_available
            or capability.support_status is SupportStatus.SUPPORTED
        ]
        return compute_detector_bundle_digest(entries)

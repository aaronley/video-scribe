"""Pluggable detector/parser protocol layer (H1-02 / H-ADR-01)."""

from __future__ import annotations

from video_scribe.privacy.detectors.protocol import (
    DetectorBackend,
    DetectorCapability,
    DetectorFamily,
    DetectorRegistrationError,
    DetectorRegistry,
    LocalParserBackend,
    ProvenanceVerifier,
)

__all__ = [
    "DetectorBackend",
    "DetectorCapability",
    "DetectorFamily",
    "DetectorRegistrationError",
    "DetectorRegistry",
    "LocalParserBackend",
    "ProvenanceVerifier",
]

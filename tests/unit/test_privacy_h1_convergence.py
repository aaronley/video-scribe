"""Characterization tests for H1-01 shared helpers and H1-02 detector protocols."""

from __future__ import annotations

from datetime import UTC, datetime
from xml.etree import ElementTree

import pytest

from video_scribe.privacy._shared import (
    count_property_elements,
    is_link_or_reparse,
    parse_utc_timestamp,
    parse_utc_timestamp_optional,
    tighten_decision,
)
from video_scribe.privacy.detectors import (
    DetectorBackend,
    DetectorCapability,
    DetectorRegistrationError,
    DetectorRegistry,
    LocalParserBackend,
    ProvenanceVerifier,
)
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
    PrivacyDecision,
    SupportStatus,
)


class _Detector:
    def __init__(self, capability: DetectorCapability) -> None:
        self._capability = capability

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    def is_available(self) -> bool:
        return True

    def health_check(self) -> tuple[SupportStatus, str]:
        return SupportStatus.SUPPORTED, "ok"


class _Parser:
    def __init__(
        self, capability: DetectorCapability, extensions: tuple[str, ...] = (".docx",)
    ) -> None:
        self._capability = capability
        self._extensions = extensions

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    @property
    def supported_extensions(self) -> tuple[str, ...]:
        return self._extensions

    def is_available(self) -> bool:
        return True


class _Verifier:
    def __init__(self, capability: DetectorCapability) -> None:
        self._capability = capability

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    def verify_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        trust_anchor_pem: str | None = None,
    ) -> tuple[C2paVerificationStatus, str]:
        return C2paVerificationStatus.ABSENT, "no manifest"


def _capability(**overrides: object) -> DetectorCapability:
    values: dict[str, object] = {
        "detector_id": "privacy.semantic.local",
        "detector_version": "1.0.0",
        "family": "semantic",
        "supported_modalities": ("text",),
    }
    values.update(overrides)
    return DetectorCapability(**values)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# _shared helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "2024-01-01T00:00:00Z",
        "2024-01-01T00:00:00+00:00",
        "2024-01-01T00:00:00",
        " 2024-01-01T00:00:00Z ",
    ],
)
def test_parse_utc_timestamp_normalizes_to_utc(text: str) -> None:
    assert parse_utc_timestamp(text) == datetime(2024, 1, 1, tzinfo=UTC)


def test_parse_utc_timestamp_converts_offsets() -> None:
    parsed = parse_utc_timestamp("2024-01-01T05:30:00+05:30")
    assert parsed == datetime(2024, 1, 1, tzinfo=UTC)
    assert parsed is not None
    assert parsed.utcoffset() == datetime(2024, 1, 1, tzinfo=UTC).utcoffset()


@pytest.mark.parametrize("text", ["", "   ", "not-a-timestamp", "2024-13-01T00:00:00"])
def test_parse_utc_timestamp_returns_none_for_invalid(text: str) -> None:
    assert parse_utc_timestamp(text) is None


def test_parse_utc_timestamp_optional_preserves_legacy_shape() -> None:
    assert parse_utc_timestamp_optional(None) is None
    assert parse_utc_timestamp_optional("") is None
    parsed = parse_utc_timestamp_optional("2024-01-01T05:00:00+05:00")
    assert parsed is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 5 * 3600
    assert parse_utc_timestamp_optional("2024-01-01T00:00:00Z") == datetime(
        2024, 1, 1, tzinfo=UTC
    )


def test_tighten_decision_is_monotonic_and_idempotent() -> None:
    order = [
        PrivacyDecision.ALLOW,
        PrivacyDecision.REVIEW,
        PrivacyDecision.LOCAL_ONLY,
        PrivacyDecision.BLOCK,
    ]
    for index, current in enumerate(order):
        for candidate_index, candidate in enumerate(order):
            expected = order[max(index, candidate_index)]
            assert tighten_decision(current, candidate) is expected
            assert tighten_decision(current, current) is current


def test_count_property_elements_counts_only_text_leaves() -> None:
    root = ElementTree.fromstring(
        "<root><container><leaf>alpha</leaf><empty>   </empty></container>"
        "<leaf>beta</leaf><self-closing /></root>"
    )
    assert count_property_elements(root) == 2


def test_is_link_or_reparse_handles_missing_and_plain_dirs(tmp_path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert is_link_or_reparse(plain) is False
    assert is_link_or_reparse(tmp_path / "missing") is False


# ---------------------------------------------------------------------------
# Detector capability + protocol
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"detector_id": ""},
        {"detector_id": "   "},
        {"detector_version": ""},
        {"family": "unknown"},
        {"supported_modalities": ("text", "")},
        {"supported_modalities": ["text"]},
    ],
)
def test_detector_capability_rejects_invalid_identity(overrides: dict) -> None:
    with pytest.raises(ValueError):
        _capability(**overrides)


def test_capability_to_bundle_entry_maps_family_and_digests() -> None:
    detector = _capability(model_digest="ABC123")
    entry = detector.to_bundle_entry()
    assert entry.detector_id == detector.detector_id
    assert entry.detector_version == detector.detector_version
    assert entry.model_digest == "ABC123"
    assert entry.backend_kind == "detector"

    parser = _capability(
        detector_id="privacy.parser.docx",
        family="parser",
        supported_modalities=("document",),
    )
    assert parser.to_bundle_entry().backend_kind == "parser"

    configured = _capability(config_digest="CFG")
    assert configured.to_bundle_entry().model_digest == "config=CFG"
    both = _capability(model_digest="MODEL", config_digest="CFG")
    assert both.to_bundle_entry().model_digest == "MODEL|config=CFG"


def test_protocols_are_runtime_checkable() -> None:
    detector = _Detector(_capability())
    parser = _Parser(
        _capability(
            detector_id="privacy.parser.docx",
            family="parser",
            supported_modalities=("document",),
        )
    )
    verifier = _Verifier(
        _capability(
            detector_id="privacy.provenance.c2pa",
            family="provenance",
            supported_modalities=("image",),
        )
    )
    assert isinstance(detector, DetectorBackend)
    assert isinstance(parser, LocalParserBackend)
    assert isinstance(verifier, ProvenanceVerifier)
    assert not isinstance(detector, LocalParserBackend)
    assert not isinstance(parser, DetectorBackend)


def test_registry_registration_lookup_and_deterministic_order() -> None:
    registry = DetectorRegistry()
    registry.register_detector(
        _Detector(_capability(detector_id="privacy.semantic.z"))
    )
    registry.register_detector(
        _Detector(_capability(detector_id="privacy.semantic.a", family="semantic"))
    )
    parser_capability = _capability(
        detector_id="privacy.parser.docx",
        family="parser",
        supported_modalities=("document",),
    )
    registry.register_parser(_Parser(parser_capability))
    verifier_capability = _capability(
        detector_id="privacy.provenance.c2pa",
        family="provenance",
        supported_modalities=("image",),
    )
    registry.register_provenance_verifier(_Verifier(verifier_capability))

    ids = [capability.detector_id for capability in registry.list_capabilities()]
    assert ids == sorted(ids)
    assert [c.detector_id for c in registry.capabilities_for_family("parser")] == [
        "privacy.parser.docx"
    ]
    assert registry.capability("privacy.semantic.a").detector_version == "1.0.0"
    assert registry.parser("privacy.parser.docx").supported_extensions == (".docx",)
    with pytest.raises(KeyError):
        registry.capability("privacy.missing")
    with pytest.raises(KeyError):
        registry.parser("privacy.semantic.a")


def test_registry_rejects_duplicate_ids_across_families() -> None:
    registry = DetectorRegistry()
    registry.register_detector(_Detector(_capability()))
    with pytest.raises(DetectorRegistrationError):
        registry.register_detector(_Detector(_capability()))
    with pytest.raises(DetectorRegistrationError):
        registry.register_parser(
            _Parser(
                _capability(
                    family="parser", supported_modalities=("document",)
                )
            )
        )


def test_registry_rejects_mismatched_family_registration() -> None:
    registry = DetectorRegistry()
    with pytest.raises(DetectorRegistrationError):
        registry.register_detector(
            _Detector(_capability(family="parser", detector_id="privacy.parser.x"))
        )
    with pytest.raises(DetectorRegistrationError):
        registry.register_parser(
            _Parser(_capability(detector_id="privacy.semantic.x"))
        )
    with pytest.raises(DetectorRegistrationError):
        registry.register_provenance_verifier(
            _Verifier(_capability(detector_id="privacy.semantic.y"))
        )


def test_bundle_digest_is_deterministic_and_sensitive() -> None:
    def digest(**overrides: object) -> str:
        registry = DetectorRegistry()
        registry.register_detector(
            _Detector(_capability(**overrides))
        )
        return registry.bundle_digest()

    baseline = digest()
    assert digest() == baseline
    assert digest(detector_version="1.0.1") != baseline
    assert digest(model_digest="a" * 64) != baseline
    assert digest(config_digest="b" * 64) != baseline
    assert digest(supported_modalities=("text", "image")) == baseline


def test_bundle_digest_filters_unavailable_capabilities() -> None:
    available = DetectorRegistry()
    available.register_detector(_Detector(_capability(detector_id="privacy.a")))
    available_only_digest = available.bundle_digest(only_available=True)

    mixed = DetectorRegistry()
    mixed.register_detector(_Detector(_capability(detector_id="privacy.a")))
    mixed.register_detector(
        _Detector(
            _capability(
                detector_id="privacy.b",
                support_status=SupportStatus.UNAVAILABLE,
            )
        )
    )
    assert mixed.bundle_digest(only_available=True) == available_only_digest
    assert mixed.bundle_digest(only_available=False) != available_only_digest

"""Unit tests for frozen Phase 15.5 H1 schemas, config SSOT, and FR-01..FR-06 invariants."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from video_scribe.config import (
    PrivacyConfig,
    PrivacyProjectionConfig,
    _fail_closed_privacy_config,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.privacy.models import (
    DetectorBundleEntry,
    LocalTaskProjectionPlan,
    PrivacyContext,
    TaskRequestBudget,
    compute_detector_bundle_digest,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
    DetectionEvidence,
    EvidenceCoverageStatus,
    ImplicitSignalCategory,
    IssuerMarkChangeAuthorization,
    MarkCategory,
    ObservationStatus,
    OpenAIStructuredMessageAllowlist,
    OpenAIStructuredWireEnvelopeAllowlist,
    PayloadProfile,
    PrivacyDecision,
    PrivacyMode,
    ProcessingProfile,
    ProjectedTaskBlock,
    ProposedBlockChange,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
    StructuredTaskContent,
    StructuredTaskResult,
    SupportStatus,
    TaskKind,
    ValidationEvidence,
    ValidationResult,
    derive_payload_profile,
)

_HEX64 = "a" * 64
_HEX64_B = "b" * 64


def test_derive_payload_profile_ssot_and_offline_override() -> None:
    assert (
        derive_payload_profile(PrivacyMode.STRICT, ProcessingProfile.SANITIZED_MEDIA)
        == PayloadProfile.SANITIZED_MEDIA
    )
    assert (
        derive_payload_profile(PrivacyMode.STRICT, ProcessingProfile.STRUCTURED_ONLY)
        == PayloadProfile.STRUCTURED_ONLY
    )
    assert (
        derive_payload_profile(PrivacyMode.STRICT, ProcessingProfile.TASK_MINIMAL)
        == PayloadProfile.TASK_MINIMAL
    )
    assert (
        derive_payload_profile(PrivacyMode.STRICT, ProcessingProfile.LOCAL_ONLY)
        == PayloadProfile.LOCAL_ONLY_NO_EGRESS
    )
    # OFFLINE overrides A/B/C deterministically
    for prof in ProcessingProfile:
        assert (
            derive_payload_profile(PrivacyMode.OFFLINE, prof)
            == PayloadProfile.LOCAL_ONLY_NO_EGRESS
        )


def test_config_rejects_independent_payload_profile_and_conflicting_media_flags() -> None:
    # payload_profile is NOT a writable config field (FR-06)
    with pytest.raises(ValidationError):
        PrivacyConfig.model_validate(
            {"processing_profile": "structured_only", "payload_profile": "sanitized_media"}
        )

    # Explicit media flags conflict with B/C/D profiles (FR-06)
    for prof in (
        ProcessingProfile.STRUCTURED_ONLY,
        ProcessingProfile.TASK_MINIMAL,
        ProcessingProfile.LOCAL_ONLY,
    ):
        with pytest.raises(ValidationError, match="conflicts with allow_original_upload"):
            PrivacyConfig(processing_profile=prof, allow_original_upload=True)
        with pytest.raises(ValidationError, match="conflicts with allow_raw_audio_upload"):
            PrivacyConfig(processing_profile=prof, allow_raw_audio_upload=True)
        with pytest.raises(ValidationError, match="allow_authorized_figure_crops"):
            PrivacyConfig(
                processing_profile=prof,
                projection=PrivacyProjectionConfig(allow_authorized_figure_crops=True),
            )

    # Default PrivacyProjectionConfig is deterministically clamped to False for B/C/D
    cfg = PrivacyConfig(processing_profile=ProcessingProfile.STRUCTURED_ONLY)
    assert cfg.projection.allow_authorized_figure_crops is False
    assert cfg.effective_payload_profile == PayloadProfile.STRUCTURED_ONLY


def test_config_monotonic_tightening_for_processing_profile_and_fingerprint() -> None:
    base = PrivacyConfig.strict_default()
    h7 = PrivacyConfig.h7_strict_default()
    merged = merge_privacy_configs([base, h7, base])
    assert merged.processing_profile == ProcessingProfile.STRUCTURED_ONLY
    assert merged.projection.allow_authorized_figure_crops is False
    assert merged.effective_payload_profile == PayloadProfile.STRUCTURED_ONLY

    org_locked = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STRICT,
        processing_profile=ProcessingProfile.TASK_MINIMAL,
    )
    tightened = tighten_with_org_policy(base, org_locked)
    assert tightened.processing_profile == ProcessingProfile.TASK_MINIMAL
    assert tightened.projection.allow_authorized_figure_crops is False
    assert tightened.effective_payload_profile == PayloadProfile.TASK_MINIMAL

    # Fingerprint changes whenever processing_profile changes (FR-06 / H-T35)
    fp_a = PrivacyPolicyEngine(base).policy_fingerprint
    fp_b = PrivacyPolicyEngine(h7).policy_fingerprint
    fp_c = PrivacyPolicyEngine(tightened).policy_fingerprint
    assert len({fp_a, fp_b, fp_c}) == 3

    # Fail-closed config forces OFFLINE + LOCAL_ONLY
    fc = _fail_closed_privacy_config()
    assert fc.mode == PrivacyMode.OFFLINE
    assert fc.processing_profile == ProcessingProfile.LOCAL_ONLY
    assert fc.effective_payload_profile == PayloadProfile.LOCAL_ONLY_NO_EGRESS


def test_detection_and_validation_evidence_invariants_fr01() -> None:
    src = SourceRef(job_id="job1", source_id="src_001")
    # UNAVAILABLE cannot emit NOT_DETECTED (H-ADR-04)
    with pytest.raises(ValidationError, match="must not emit NOT_DETECTED"):
        DetectionEvidence(
            evidence_id="ev_001",
            source_ref=src,
            artifact_sha256=_HEX64,
            detector_id="ocr.rapidocr",
            detector_version="1.4.4",
            policy_fingerprint=_HEX64,
            mark_category=MarkCategory.VIS_TEXT,
            support_status=SupportStatus.UNAVAILABLE,
            observation=ObservationStatus.NOT_DETECTED,
            reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
        )

    # C2PA_CREDENTIAL requires c2pa_status
    with pytest.raises(ValidationError, match="requires c2pa_status"):
        DetectionEvidence(
            evidence_id="ev_002",
            source_ref=src,
            artifact_sha256=_HEX64,
            detector_id="h6.c2pa",
            detector_version="0.1",
            policy_fingerprint=_HEX64,
            implicit_category=ImplicitSignalCategory.C2PA_CREDENTIAL,
            support_status=SupportStatus.SUPPORTED,
            observation=ObservationStatus.DETECTED,
        )

    valid_ev = DetectionEvidence(
        evidence_id="ev_003",
        source_ref=src,
        artifact_sha256=_HEX64,
        detector_id="h6.c2pa",
        detector_version="0.1",
        policy_fingerprint=_HEX64,
        implicit_category=ImplicitSignalCategory.C2PA_CREDENTIAL,
        support_status=SupportStatus.SUPPORTED,
        observation=ObservationStatus.DETECTED,
        c2pa_status=C2paVerificationStatus.PRESENT_VALID,
    )
    assert valid_ev.c2pa_status == C2paVerificationStatus.PRESENT_VALID

    # ValidationEvidence with incomplete coverage cannot emit ALLOW (FR-01)
    with pytest.raises(ValidationError, match="incomplete or unknown coverage"):
        ValidationEvidence(
            request_sha256=_HEX64,
            validation_profile="h7-strict/1",
            validator_versions=("privacy-validator/1",),
            decision=PrivacyDecision.ALLOW,
            coverage_status=EvidenceCoverageStatus.INCOMPLETE,
            expires_at_utc="2026-12-31T00:00:00+00:00",
        )

    # ValidationResult verifies attached evidence parity
    ve = ValidationEvidence(
        request_sha256=_HEX64,
        validation_profile="h7-strict/1",
        validator_versions=("privacy-validator/1",),
        decision=PrivacyDecision.ALLOW,
        coverage_status=EvidenceCoverageStatus.COMPLETE,
        expires_at_utc="2026-12-31T00:00:00+00:00",
        processing_profile=ProcessingProfile.STRUCTURED_ONLY,
        payload_profile=PayloadProfile.STRUCTURED_ONLY,
    )
    vr = ValidationResult(
        validation_id="val1",
        decision=PrivacyDecision.ALLOW,
        policy_fingerprint=_HEX64,
        request_sha256=_HEX64,
        reason_codes=(),
        validator_version="privacy-validator/1",
        checked_at_utc="2026-12-04T00:00:00+00:00",
        evidence=ve,
    )
    assert vr.evidence is not None
    with pytest.raises(ValidationError, match="request_sha256 mismatch"):
        ValidationResult(
            validation_id="val2",
            decision=PrivacyDecision.ALLOW,
            policy_fingerprint=_HEX64,
            request_sha256=_HEX64_B,
            reason_codes=(),
            validator_version="privacy-validator/1",
            checked_at_utc="2026-12-04T00:00:00+00:00",
            evidence=ve,
        )


def test_issuer_mark_authorization_fr02() -> None:
    # user_confirmed forbidden; clean_source_substitution requires digest + ref
    with pytest.raises(ValidationError):
        IssuerMarkChangeAuthorization.model_validate(
            {
                "auth_id": "auth_1",
                "job_id": "job1",
                "issuer_id": "acme",
                "issuer_authority_ref": "org_lock_01",
                "mark_family_id": "decor_v1",
                "mark_purpose": "decorative",
                "approved_method": "authorized_lab_attenuation",
                "grantor_role": "user_confirmed",
                "issued_at_utc": "2026-12-04T00:00:00Z",
                "expires_at_utc": "2026-12-05T00:00:00Z",
            }
        )
    with pytest.raises(ValidationError, match="clean_source_sha256"):
        IssuerMarkChangeAuthorization(
            auth_id="auth_2",
            job_id="job1",
            issuer_id="acme",
            issuer_authority_ref="org_lock_01",
            mark_family_id="decor_v1",
            mark_purpose="decorative",
            approved_method="clean_source_substitution",
            grantor_role="org_admin",
            issued_at_utc="2026-12-04T00:00:00Z",
            expires_at_utc="2026-12-05T00:00:00Z",
        )


def test_h7_task_dto_and_positive_wire_envelope_allowlist_fr04() -> None:
    dto = StructuredTaskContent(
        task_id="task_001",
        task_kind=TaskKind.TABLE_REBUILD,
        blocks=(
            ProjectedTaskBlock(
                block_id="blk_001",
                block_type=BlockType.TABLE,
                table_headers=("Metric", "Value"),
                table_rows=(("Latency", "12ms"),),
            ),
        ),
    )
    envelope = OpenAIStructuredWireEnvelopeAllowlist(
        model="gpt-4o",
        messages=(
            OpenAIStructuredMessageAllowlist(role="system", content="Repair table structure."),
            OpenAIStructuredMessageAllowlist(role="user", content=dto.model_dump_json()),
        ),
    )
    assert len(envelope.messages) == 2

    # Positive allowlist rejects extra keys, multimodal list content, tools, attachments (FR-04)
    with pytest.raises(ValidationError):
        OpenAIStructuredWireEnvelopeAllowlist.model_validate(
            {
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function"}],
            }
        )
    with pytest.raises(ValidationError):
        OpenAIStructuredWireEnvelopeAllowlist.model_validate(
            {
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,iVBOR"},
                            }
                        ],
                    }
                ],
            }
        )

    # TaskKind allowlist rejects wrong block type / extra chart fields
    with pytest.raises(ValidationError, match="TABLE_REBUILD primary blocks"):
        StructuredTaskContent(
            task_id="task_002",
            task_kind=TaskKind.TABLE_REBUILD,
            blocks=(
                ProjectedTaskBlock(
                    block_id="blk_001",
                    block_type=BlockType.PARAGRAPH,
                    text="x",
                ),
            ),
        )

    res = StructuredTaskResult(
        task_id="task_001",
        task_kind=TaskKind.TABLE_REBUILD,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="blk_001",
                expected_baseline_sha256=_HEX64,
                change_kind="table_structure_fix",
                proposed_table_headers=("Metric", "Value"),
                proposed_table_rows=(("Latency", "12ms"),),
            ),
        ),
    )
    assert res.schema_version == "h7.result.v1"

    # P1-1: OpenAIStructuredWireEnvelopeAllowlist requires exactly one user message
    with pytest.raises(ValidationError, match="exactly one user message"):
        OpenAIStructuredWireEnvelopeAllowlist(
            model="gpt-4o",
            messages=(OpenAIStructuredMessageAllowlist(role="system", content="system only"),),
        )
    with pytest.raises(ValidationError, match="exactly one user message"):
        OpenAIStructuredWireEnvelopeAllowlist(
            model="gpt-4o",
            messages=(
                OpenAIStructuredMessageAllowlist(role="user", content=dto.model_dump_json()),
                OpenAIStructuredMessageAllowlist(role="user", content=dto.model_dump_json()),
            ),
        )
    with pytest.raises(ValidationError, match="local filesystem paths"):
        OpenAIStructuredMessageAllowlist(role="system", content="Read C:/secret/doc.pdf")
    with pytest.raises(ValidationError, match="local filesystem paths"):
        OpenAIStructuredMessageAllowlist(role="system", content=r"Read \\fileserver\share\a.txt")
    with pytest.raises(ValidationError):
        OpenAIStructuredWireEnvelopeAllowlist(
            model="gpt-4o",
            messages=(OpenAIStructuredMessageAllowlist(role="user", content="not json"),),
        )
    with pytest.raises(ValidationError, match="data:image/"):
        OpenAIStructuredMessageAllowlist(
            role="system", content="data:image/png;base64,iVBORw0KGgo="
        )

    # P1-2: All-neighbor FIGURE smuggling, wrong block_type, and oversized nested table cells
    with pytest.raises(ValidationError, match="context neighbor blocks"):
        StructuredTaskContent(
            task_id="task_003",
            task_kind=TaskKind.TABLE_REBUILD,
            blocks=(
                ProjectedTaskBlock(
                    block_id="blk_001",
                    block_type=BlockType.FIGURE,
                    is_context_neighbor=True,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="at least one non-neighbor block"):
        StructuredTaskContent(
            task_id="task_004",
            task_kind=TaskKind.LAYOUT_POLISH,
            blocks=(
                ProjectedTaskBlock(
                    block_id="blk_001",
                    block_type=BlockType.PARAGRAPH,
                    text="ctx",
                    is_context_neighbor=True,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="FIGURE"):
        StructuredTaskContent(
            task_id="task_005",
            task_kind=TaskKind.SUMMARIZE_TRANSLATE,
            blocks=(
                ProjectedTaskBlock(
                    block_id="blk_001",
                    block_type=BlockType.FIGURE,
                    text="diagram",
                ),
            ),
        )
    with pytest.raises(ValidationError, match="table_rows cell exceeds"):
        ProjectedTaskBlock(
            block_id="blk_001",
            block_type=BlockType.TABLE,
            table_rows=(("x" * 1025,),),
        )

    # P2-3: TaskKind <-> change_kind & is_model_derived enforcement
    with pytest.raises(ValidationError, match="not allowed for task_kind"):
        StructuredTaskResult(
            task_id="task_001",
            task_kind=TaskKind.TABLE_REBUILD,
            proposed_changes=(
                ProposedBlockChange(
                    target_block_id="blk_001",
                    expected_baseline_sha256=_HEX64,
                    change_kind="ocr_text_suggestion",
                ),
            ),
        )
    with pytest.raises(ValidationError, match="is_model_derived=True"):
        ProposedBlockChange(
            target_block_id="blk_001",
            expected_baseline_sha256=_HEX64,
            change_kind="summary_or_translation",
            is_model_derived=False,
        )


def test_h1_r1_review_hardening_offline_timestamps_and_context_validation() -> None:
    # P1-3: mode=OFFLINE rejects explicit media flags even when processing_profile defaults to A
    with pytest.raises(ValidationError, match="allow_original_upload=True"):
        PrivacyConfig(mode=PrivacyMode.OFFLINE, allow_original_upload=True)
    with pytest.raises(ValidationError, match="allow_authorized_figure_crops=True"):
        PrivacyConfig(
            mode=PrivacyMode.OFFLINE,
            projection=PrivacyProjectionConfig(allow_authorized_figure_crops=True),
        )
    cfg_off = PrivacyConfig(mode=PrivacyMode.OFFLINE)
    assert cfg_off.effective_processing_profile == ProcessingProfile.LOCAL_ONLY
    assert cfg_off.projection.allow_authorized_figure_crops is False

    # P2-4: structured_first=False conflicts with STRUCTURED_ONLY / TASK_MINIMAL
    with pytest.raises(ValidationError, match="structured_first=False"):
        PrivacyConfig(
            processing_profile=ProcessingProfile.STRUCTURED_ONLY,
            projection=PrivacyProjectionConfig(structured_first=False),
        )
    # P2-1 (R2): Layered merge from A (structured_first=False) -> B clamps structured_first=True
    layer_a = PrivacyConfig(
        processing_profile=ProcessingProfile.SANITIZED_MEDIA,
        projection=PrivacyProjectionConfig(structured_first=False),
    )
    layer_b = PrivacyConfig(processing_profile=ProcessingProfile.STRUCTURED_ONLY)
    merged_ab = merge_privacy_configs([layer_a, layer_b])
    assert merged_ab.projection.structured_first is True
    assert merged_ab.projection.allow_authorized_figure_crops is False
    round_tripped = PrivacyConfig.model_validate(merged_ab.model_dump(mode="json"))
    assert round_tripped.projection.structured_first is True

    # P1-4: ValidationEvidence.expires_at_utc requires timezone-aware ISO-8601 UTC timestamp
    with pytest.raises(ValidationError, match="expires_at_utc"):
        ValidationEvidence(
            request_sha256=_HEX64,
            validation_profile="strict/1",
            validator_versions=("privacy-validator/1",),
            decision=PrivacyDecision.ALLOW,
            coverage_status=EvidenceCoverageStatus.COMPLETE,
            expires_at_utc="not-a-timestamp",
        )

    # P1-5 & P2-1: IssuerMarkChangeAuthorization timestamps, opaque IDs, and issuer_signed proof
    with pytest.raises(ValidationError, match="expires_at_utc must be strictly after"):
        IssuerMarkChangeAuthorization(
            auth_id="auth_3",
            job_id="job1",
            issuer_id="acme",
            issuer_authority_ref="org_lock_01",
            mark_family_id="decor_v1",
            mark_purpose="decorative",
            approved_method="authorized_lab_attenuation",
            grantor_role="org_admin",
            issued_at_utc="2026-12-05T00:00:00Z",
            expires_at_utc="2026-12-04T00:00:00Z",
        )
    with pytest.raises(ValidationError, match="job_id"):
        IssuerMarkChangeAuthorization(
            auth_id="auth_4",
            job_id="  ",
            issuer_id="acme",
            issuer_authority_ref="org_lock_01",
            mark_family_id="decor_v1",
            mark_purpose="decorative",
            approved_method="authorized_lab_attenuation",
            grantor_role="org_admin",
            issued_at_utc="2026-12-04T00:00:00Z",
            expires_at_utc="2026-12-05T00:00:00Z",
        )
    with pytest.raises(ValidationError, match="authority_proof_ref"):
        IssuerMarkChangeAuthorization(
            auth_id="auth_5",
            job_id="job1",
            issuer_id="acme",
            issuer_authority_ref="org_lock_01",
            authority_source="issuer_signed",
            mark_family_id="decor_v1",
            mark_purpose="decorative",
            approved_method="authorized_lab_attenuation",
            grantor_role="org_admin",
            issued_at_utc="2026-12-04T00:00:00Z",
            expires_at_utc="2026-12-05T00:00:00Z",
        )

    # P2-4: PrivacyContext validates task_kind and detector_bundle_digest
    with pytest.raises(ValueError, match="task_kind"):
        PrivacyContext(
            enabled=True,
            mode=PrivacyMode.STRICT,
            policy_fingerprint=_HEX64,
            task_kind="invalid_task",
        )
    with pytest.raises(ValueError, match="detector_bundle_digest"):
        PrivacyContext(
            enabled=True,
            mode=PrivacyMode.STRICT,
            policy_fingerprint=_HEX64,
            detector_bundle_digest="short",
        )


def test_privacy_context_detector_bundle_digest_and_local_plan_invalidation() -> None:
    d1 = compute_detector_bundle_digest(
        [
            DetectorBundleEntry(
                detector_id="ocr.rapidocr",
                detector_version="1.4.4",
                model_digest=_HEX64,
            )
        ]
    )
    d2 = compute_detector_bundle_digest(
        [
            DetectorBundleEntry(
                detector_id="ocr.rapidocr",
                detector_version="1.4.4",
                model_digest=_HEX64_B,
            )
        ]
    )
    assert d1 != d2

    ctx1 = PrivacyContext(
        enabled=True,
        mode=PrivacyMode.STRICT,
        policy_fingerprint=_HEX64,
        processing_profile=ProcessingProfile.STRUCTURED_ONLY,
        detector_bundle_digest=d1,
    )
    ctx2 = PrivacyContext(
        enabled=True,
        mode=PrivacyMode.STRICT,
        policy_fingerprint=_HEX64,
        processing_profile=ProcessingProfile.STRUCTURED_ONLY,
        detector_bundle_digest=d2,
    )
    assert ctx1.payload_profile == PayloadProfile.STRUCTURED_ONLY
    assert ctx1.to_fingerprint_dict() != ctx2.to_fingerprint_dict()

    plan = LocalTaskProjectionPlan(
        plan_id="plan_001",
        job_id="job1",
        source_authorization_ref="auth_001",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        h6_decision_floor=PrivacyDecision.ALLOW,
        policy_fingerprint=_HEX64,
        processing_profile=ProcessingProfile.TASK_MINIMAL,
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        task_kind=TaskKind.OCR_REPAIR,
        destination_id="cloud_1",
        model_id="gpt-4o",
        permitted_field_refs=("blk_001:text",),
        baseline_block_digests={"blk_001": _HEX64},
        request_budget=TaskRequestBudget(),
        cumulative_disclosure_ref="disc_001",
        validator_profile="h7-strict/1",
        expiry_utc="2026-12-31T00:00:00Z",
    )
    assert plan.payload_profile == PayloadProfile.TASK_MINIMAL

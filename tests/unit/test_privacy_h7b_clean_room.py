"""H7-B clean-room B/C projection, wire allowlist, disclosure budget, and merge guards."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    LocalTaskProjectionPlan,
    PrivacyGatewayError,
    PrivacyPolicyError,
    TaskRequestBudget,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.projection import (
    build_h7_task_projection,
    compute_baseline_block_digest,
)
from video_scribe.privacy.task_merge import merge_structured_task_result
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.schemas.document_ir import BlockType, DocumentBlock
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    EvidenceCoverageStatus,
    MarkCategory,
    PayloadProfile,
    PrivacyDecision,
    ProcessingProfile,
    ProposedBlockChange,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    StructuredTaskResult,
    TaskKind,
    TaskUncertaintyItem,
    ValidationEvidence,
    ValidationResult,
)
from video_scribe.state.store import JobStore

NOW = datetime.now(UTC)
PUBLIC_IP = "93.184.216.34"
JOB_ID = "job1"


def _iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat(timespec="seconds")


def _destination() -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="cloud1",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host="api.example.com",
        path_prefix="/v1",
        allowed_models=("gpt-x",),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        require_tls=True,
    )


def _config(processing_profile: ProcessingProfile) -> PrivacyConfig:
    return PrivacyConfig.strict_default().model_copy(
        update={
            "approved_destinations": [_destination()],
            "processing_profile": processing_profile,
        }
    )


def _auth() -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id="auth1",
        job_id=JOB_ID,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=(MarkCategory.TEXT_ENTITY,),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=("cloud1",),
        issued_at_utc=_iso(timedelta(minutes=-1)),
        expires_at_utc=_iso(timedelta(hours=1)),
    )


def _resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _setup(tmp_path, processing_profile: ProcessingProfile = ProcessingProfile.STRUCTURED_ONLY):
    store = JobStore(tmp_path / "job")
    engine = PrivacyPolicyEngine(_config(processing_profile))
    validator = PrivacyValidator(engine)
    gateway = PrivacyGateway(store=store, policy_engine=engine, dns_resolver=_resolver)
    return store, engine, validator, gateway


def _bundle(
    engine: PrivacyPolicyEngine,
    blocks: list[DocumentBlock],
    task_kind: TaskKind,
    *,
    processing_profile: ProcessingProfile = ProcessingProfile.STRUCTURED_ONLY,
    target_block_ids: list[str] | None = None,
    context_neighbor_ids: list[str] | None = None,
    h6_floor: PrivacyDecision = PrivacyDecision.ALLOW,
    classification: SourceClassification = SourceClassification.INTERNAL_AUTHORIZED,
    budget: TaskRequestBudget | None = None,
):
    return build_h7_task_projection(
        blocks,
        processing_profile=processing_profile,
        task_kind=task_kind,
        job_id=JOB_ID,
        task_id="task-1",
        model_id="gpt-x",
        destination_id="cloud1",
        source_authorization_ref="auth1",
        source_classification=classification,
        h6_decision_floor=h6_floor,
        policy_fingerprint=engine.policy_fingerprint,
        validator_profile="privacy-validator/v1",
        expiry_utc=_iso(timedelta(hours=1)),
        budget=budget,
        target_block_ids=target_block_ids,
        context_neighbor_ids=context_neighbor_ids,
    )


def _wire_payload(engine: PrivacyPolicyEngine, bundle) -> ImmutableOutboundPayload:
    normalized, _ = engine.normalize_and_check_destination(
        "https://api.example.com/v1/chat",
        model_id="gpt-x",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="cloud1",
    )
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url=normalized,
        destination_id="cloud1",
        model_id="gpt-x",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        content_type="application/json",
        body_bytes=bundle.wire_body_bytes,
        job_id=JOB_ID,
    )


def _forged_payload(engine: PrivacyPolicyEngine, body: bytes) -> ImmutableOutboundPayload:
    baseline = _wire_payload(
        engine,
        _bundle(
            engine,
            [DocumentBlock(block_id="b1", block_type=BlockType.PARAGRAPH, text="hello")],
            TaskKind.LAYOUT_POLISH,
        ),
    )
    return replace(baseline, body_bytes=body)

def _mutate(body: bytes, mutator) -> bytes:
    document = json.loads(body.decode("utf-8"))
    mutator(document)
    return json.dumps(document).encode("utf-8")


def _fake_allow_validation(
    payload: ImmutableOutboundPayload, engine: PrivacyPolicyEngine
) -> ValidationResult:
    return ValidationResult(
        validation_id="forged-val",
        decision=PrivacyDecision.ALLOW,
        policy_fingerprint=engine.policy_fingerprint,
        request_sha256=payload.request_sha256,
        reason_codes=(),
        validator_version="forged",
        checked_at_utc=_iso(timedelta(seconds=-1)),
    )


def _profile_a_validation(
    payload: ImmutableOutboundPayload, engine: PrivacyPolicyEngine
) -> ValidationResult:
    return ValidationResult(
        validation_id="profile-a-val",
        decision=PrivacyDecision.ALLOW,
        policy_fingerprint=engine.policy_fingerprint,
        request_sha256=payload.request_sha256,
        reason_codes=(),
        validator_version="test",
        checked_at_utc=_iso(timedelta(seconds=-1)),
        evidence=ValidationEvidence(
            request_sha256=payload.request_sha256,
            validation_profile="privacy-validator/v1",
            validator_versions=("test",),
            decision=PrivacyDecision.ALLOW,
            coverage_status=EvidenceCoverageStatus.COMPLETE,
            expires_at_utc=_iso(timedelta(hours=1)),
            processing_profile=ProcessingProfile.SANITIZED_MEDIA,
            payload_profile=PayloadProfile.SANITIZED_MEDIA,
        ),
    )



def test_mode_b_layout_projection_strips_media_and_excludes_plan_from_wire(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    blocks = [
        DocumentBlock(block_id="h1", block_type=BlockType.HEADING, text="Title"),
        DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body"),
        DocumentBlock(
            block_id="f1",
            block_type=BlockType.FIGURE,
            figure_asset_path="C:/secret/figure.png",
            figure_frame_id="frame-7",
        ),
    ]
    bundle = _bundle(engine, blocks, TaskKind.LAYOUT_POLISH)
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.plan is not None
    assert bundle.wire_envelope is not None
    assert set(bundle.plan.baseline_block_digests) == {"h1", "p1"}
    excluded = {(ref.ref_id, ref.field_name) for ref in bundle.excluded_refs_and_reasons}
    assert ("f1", "block") in excluded
    assert ("f1", "figure_asset_path") in excluded
    body = bundle.wire_body_bytes
    assert b"data:image" not in body
    assert b"image_url" not in body.lower()
    assert b"baseline_block_digests" not in body
    assert b"permitted_field_refs" not in body
    assert b"figure.png" not in body
    assert b"frame-7" not in body


def test_mode_c_table_and_ocr_projection_zero_media(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    table = DocumentBlock(
        block_id="t1",
        block_type=BlockType.TABLE,
        table_headers=["Metric"],
        table_rows=[["-12.5%"]],
    )
    bundle = _bundle(
        engine,
        [table],
        TaskKind.TABLE_REBUILD,
        processing_profile=ProcessingProfile.TASK_MINIMAL,
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    assert bundle.content.blocks[0].block_type == BlockType.TABLE
    assert bundle.content.blocks[0].table_rows == (("-12.5%",),)
    assert b"image" not in bundle.wire_body_bytes.lower()

    paragraph = DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="OCR 42 ms")
    bundle = _bundle(
        engine,
        [paragraph],
        TaskKind.OCR_REPAIR,
        processing_profile=ProcessingProfile.TASK_MINIMAL,
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    assert bundle.content.blocks[0].text == "OCR 42 ms"


def test_h6_floor_and_restricted_source_fail_closed(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    blocks = [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")]
    review = _bundle(engine, blocks, TaskKind.LAYOUT_POLISH, h6_floor=PrivacyDecision.REVIEW)
    assert review.decision != PrivacyDecision.ALLOW
    assert review.wire_body_bytes == b""
    assert review.wire_envelope is None
    for classification in (
        SourceClassification.PROTECTED_THIRD_PARTY,
        SourceClassification.SECRET_BODY,
        SourceClassification.UNKNOWN,
    ):
        blocked = _bundle(
            engine,
            blocks,
            TaskKind.LAYOUT_POLISH,
            classification=classification,
        )
        assert blocked.decision != PrivacyDecision.ALLOW
        assert blocked.wire_body_bytes == b""

    sanitized = _bundle(
        engine,
        blocks,
        TaskKind.LAYOUT_POLISH,
        processing_profile=ProcessingProfile.SANITIZED_MEDIA,
    )
    assert sanitized.decision == PrivacyDecision.BLOCK
    assert ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE in sanitized.reason_codes


def test_projection_budget_blocks_oversized_request(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    blocks = [
        DocumentBlock(block_id=f"p{i}", block_type=BlockType.PARAGRAPH, text="x" * 20)
        for i in range(4)
    ]
    bundle = _bundle(
        engine,
        blocks,
        TaskKind.LAYOUT_POLISH,
        budget=TaskRequestBudget(max_blocks_per_request=2),
    )
    assert bundle.decision == PrivacyDecision.BLOCK
    assert ReasonCode.DISCLOSURE_BUDGET_EXCEEDED in bundle.reason_codes



def test_validator_accepts_clean_bc_envelope_and_emits_evidence(tmp_path):
    _store, engine, validator, _gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    result = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert result.decision == PrivacyDecision.ALLOW
    assert result.evidence is not None
    assert result.evidence.coverage_status == EvidenceCoverageStatus.COMPLETE
    assert result.evidence.payload_profile == PayloadProfile.STRUCTURED_ONLY
    assert result.evidence.request_sha256 == payload.request_sha256


@pytest.mark.parametrize(
    "mutator",
    [
        lambda doc: doc.update({"tools": []}),
        lambda doc: doc.update({"extra_key": 1}),
        lambda doc: doc["messages"].append(
            {"role": "user", "content": json.dumps({"image_url": "https://x/y.png"})}
        ),
        lambda doc: doc["messages"][0].update({"content": "data:image/png;base64,AAAA"}),
    ],
)
def test_validator_blocks_smuggled_bc_wire_fields(tmp_path, mutator):
    _store, engine, validator, _gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _forged_payload(engine, _mutate(bundle.wire_body_bytes, mutator))
    result = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert {
        ReasonCode.PAYLOAD_MISMATCH,
        ReasonCode.RESIDUAL_SENSITIVE_CONTENT,
        ReasonCode.UNSUPPORTED_FORMAT,
    } & set(result.reason_codes)


def test_validator_incomplete_coverage_cannot_allow(tmp_path):
    _store, engine, validator, _gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    result = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        coverage_status=EvidenceCoverageStatus.INCOMPLETE,
    )
    assert result.decision == PrivacyDecision.LOCAL_ONLY
    assert result.evidence is not None
    assert result.evidence.coverage_status == EvidenceCoverageStatus.INCOMPLETE



def _mock_gateway(gateway: PrivacyGateway) -> list[httpx.Request]:
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={"ok": True})
    )
    return calls


def test_gateway_dispatches_clean_bc_envelope_with_zero_media(tmp_path):
    store, engine, validator, gateway = _setup(tmp_path)
    calls = _mock_gateway(gateway)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    validation = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    approval = gateway.issue_approval(payload, validation, _auth())
    response = gateway.dispatch_sync(payload, approval)
    assert response.status_code == 200
    assert len(calls) == 1
    assert b"data:image" not in calls[0].content
    disclosure = store.load_privacy_disclosure_state(JOB_ID)
    assert disclosure["requests_sent"] == 1
    assert disclosure["reserved_requests"] == 0
    assert disclosure["disclosed_block_ids"] == ["p1"]


@pytest.mark.parametrize(
    "mutator",
    [
        lambda doc: doc.update({"tools": []}),
        lambda doc: doc.update({"extra_key": 1}),
        lambda doc: doc["messages"][0].update({"content": "data:image/png;base64,AAAA"}),
    ],
)
def test_gateway_blocks_smuggled_wire_even_with_forged_allow(tmp_path, mutator):
    store, engine, _validator, gateway = _setup(tmp_path)
    calls = _mock_gateway(gateway)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _forged_payload(engine, _mutate(bundle.wire_body_bytes, mutator))
    forged = _fake_allow_validation(payload, engine)
    with pytest.raises(PrivacyGatewayError):
        gateway.issue_approval(payload, forged, _auth())
    assert calls == []


def test_gateway_blocks_incomplete_or_mismatched_evidence(tmp_path):
    store, engine, validator, gateway = _setup(tmp_path)
    calls = _mock_gateway(gateway)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    validation = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    approval = gateway.issue_approval(payload, validation, _auth())

    incomplete = ValidationResult(
        validation_id=validation.validation_id,
        decision=PrivacyDecision.LOCAL_ONLY,
        policy_fingerprint=engine.policy_fingerprint,
        request_sha256=payload.request_sha256,
        reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
        validator_version="test",
        checked_at_utc=_iso(timedelta(seconds=-1)),
        evidence=ValidationEvidence(
            request_sha256=payload.request_sha256,
            validation_profile="privacy-validator/v1",
            validator_versions=("test",),
            decision=PrivacyDecision.LOCAL_ONLY,
            coverage_status=EvidenceCoverageStatus.INCOMPLETE,
            expires_at_utc=_iso(timedelta(hours=1)),
        ),
    )
    store.save_privacy_validation(incomplete, job_id=JOB_ID)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert calls == []

    mismatched_sha = "d" * 64
    mismatched = ValidationResult(
        validation_id=validation.validation_id,
        decision=PrivacyDecision.ALLOW,
        policy_fingerprint=engine.policy_fingerprint,
        request_sha256=mismatched_sha,
        reason_codes=(),
        validator_version="test",
        checked_at_utc=_iso(timedelta(seconds=-1)),
        evidence=ValidationEvidence(
            request_sha256=mismatched_sha,
            validation_profile="privacy-validator/v1",
            validator_versions=("test",),
            decision=PrivacyDecision.ALLOW,
            coverage_status=EvidenceCoverageStatus.COMPLETE,
            expires_at_utc=_iso(timedelta(hours=1)),
        ),
    )
    store.save_privacy_validation(mismatched, job_id=JOB_ID)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert calls == []



def _reserve(store: JobStore, task_id: str, block_ids: list[str], budget, chars=0):
    return store.reserve_privacy_disclosure_budget(
        job_id=JOB_ID,
        task_id=task_id,
        processing_profile="structured_only",
        payload_profile="structured_only",
        policy_fingerprint="a" * 64,
        block_ids=block_ids,
        chars_delta=chars,
        tokens_est_delta=0,
        budget=budget,
    )


def test_multi_task_split_cannot_bypass_job_level_disclosure_ceilings(tmp_path):
    store = JobStore(tmp_path / "job")
    budget = TaskRequestBudget(
        max_requests=2,
        max_blocks_per_request=1,
        max_total_blocks=2,
        max_total_chars=16,
        max_total_tokens_est=16,
    )
    ok, _, _ = _reserve(store, "t1", ["b1"], budget, chars=4)
    assert ok is True
    ok, _, _ = _reserve(store, "t2", ["b2"], budget, chars=4)
    assert ok is True
    ok, reason, totals = _reserve(store, "t3", ["b3"], budget, chars=4)
    assert ok is False and reason == "max_requests"
    assert totals["reserved_requests"] == 2
    state = store.load_privacy_disclosure_state(JOB_ID)
    assert state["total_blocks"] == 2
    assert state["reserved_blocks"] == 2
    assert state["reserved_block_ids"] == ["b1", "b2"]



def _table_plan(engine: PrivacyPolicyEngine, rows: list[list[str]]):
    table = DocumentBlock(
        block_id="t1",
        block_type=BlockType.TABLE,
        table_headers=["Metric"],
        table_rows=rows,
    )
    bundle = _bundle(engine, [table], TaskKind.TABLE_REBUILD)
    assert bundle.plan is not None
    return table, bundle.plan


def _table_result(plan: LocalTaskProjectionPlan, rows: list[list[str]]) -> StructuredTaskResult:
    return StructuredTaskResult(
        task_id=plan.plan_id,
        task_kind=plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="t1",
                expected_baseline_sha256=plan.baseline_block_digests["t1"],
                change_kind="table_structure_fix",
                proposed_table_headers=("Metric",),
                proposed_table_rows=tuple(tuple(row) for row in rows),
            ),
        ),
    )


def test_merge_applies_clean_table_fix(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    table, plan = _table_plan(engine, [["12.5%"]])
    report = merge_structured_task_result([table], plan, _table_result(plan, [["12.5%",]]))
    assert report.decision == PrivacyDecision.ALLOW
    assert len(report.accepted_changes) == 1
    assert report.merged_blocks[0].table_rows == [["12.5%"]]


@pytest.mark.parametrize("replacement", ["+12.5%", "13.5%", "12.5"])
def test_merge_rejects_numeric_sign_or_unit_alteration(tmp_path, replacement):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    table, plan = _table_plan(engine, [["-12.5%"]])
    report = merge_structured_task_result([table], plan, _table_result(plan, [[replacement]]))
    assert report.decision == PrivacyDecision.REVIEW
    assert len(report.review_required_changes) == 1
    assert report.merged_blocks[0].table_rows == [["-12.5%"]]


def test_merge_rejects_stale_digest_and_scope_mismatch(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    table, plan = _table_plan(engine, [["1"]])
    stale = StructuredTaskResult(
        task_id=plan.plan_id,
        task_kind=plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="t1",
                expected_baseline_sha256="e" * 64,
                change_kind="table_structure_fix",
                proposed_table_rows=(("1",),),
            ),
        ),
    )
    report = merge_structured_task_result([table], plan, stale)
    assert report.decision == PrivacyDecision.BLOCK
    assert report.all_rejected is True

    wrong_scope = StructuredTaskResult(
        task_id="other-task",
        task_kind=plan.task_kind,
        proposed_changes=(),
    )
    report = merge_structured_task_result([table], plan, wrong_scope)
    assert report.all_rejected is True
    assert ReasonCode.UNTRUSTED_RESPONSE_REJECTED in report.reason_codes


def test_merge_placeholder_integrity_and_model_derived_isolation(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    paragraph = DocumentBlock(
        block_id="p1",
        block_type=BlockType.PARAGRAPH,
        text="Contact [EMAIL_001] now",
    )
    bundle = _bundle(engine, [paragraph], TaskKind.LAYOUT_POLISH)
    assert bundle.plan is not None
    plan = bundle.plan
    dropped = StructuredTaskResult(
        task_id=plan.plan_id,
        task_kind=plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="p1",
                expected_baseline_sha256=compute_baseline_block_digest(paragraph),
                change_kind="layout_normalize",
                proposed_text="Contact alice@example.com now",
            ),
        ),
    )
    report = merge_structured_task_result(
        [paragraph],
        plan,
        dropped,
        expected_placeholders={"[EMAIL_001]": "alice@example.com"},
    )
    assert report.decision == PrivacyDecision.BLOCK
    assert report.rejected_changes[0].reason == "placeholder_integrity"

    equation = DocumentBlock(
        block_id="e1", block_type=BlockType.EQUATION, text="x = 1"
    )
    eq_bundle = _bundle(engine, [equation], TaskKind.EQUATION_EXPLAIN)
    assert eq_bundle.plan is not None
    explanation = StructuredTaskResult(
        task_id=eq_bundle.plan.plan_id,
        task_kind=eq_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="e1",
                expected_baseline_sha256=compute_baseline_block_digest(equation),
                change_kind="equation_explanation",
                proposed_text="This defines x as one.",
                is_model_derived=True,
            ),
        ),
    )
    report = merge_structured_task_result([equation], eq_bundle.plan, explanation)
    assert report.decision == PrivacyDecision.ALLOW
    assert len(report.model_derived_annotations) == 1
    assert report.model_derived_annotations[0].is_model_derived is True
    assert report.merged_blocks[0].text == "x = 1"


def test_gateway_rejects_expired_or_profile_mismatched_evidence(tmp_path):
    store, engine, validator, gateway = _setup(tmp_path)
    _mock_gateway(gateway)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    validation = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    approval = gateway.issue_approval(payload, validation, _auth())

    expired = ValidationResult(
        validation_id=validation.validation_id,
        decision=PrivacyDecision.ALLOW,
        policy_fingerprint=engine.policy_fingerprint,
        request_sha256=payload.request_sha256,
        reason_codes=(),
        validator_version="test",
        checked_at_utc=_iso(timedelta(hours=-2)),
        evidence=ValidationEvidence(
            request_sha256=payload.request_sha256,
            validation_profile="privacy-validator/v1",
            validator_versions=("test",),
            decision=PrivacyDecision.ALLOW,
            coverage_status=EvidenceCoverageStatus.COMPLETE,
            expires_at_utc=_iso(timedelta(hours=-1)),
            processing_profile=ProcessingProfile.STRUCTURED_ONLY,
            payload_profile=PayloadProfile.STRUCTURED_ONLY,
        ),
    )
    store.save_privacy_validation(expired, job_id=JOB_ID)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)

    store.save_privacy_validation(validation, job_id=JOB_ID)
    second_approval = gateway.issue_approval(payload, validation, _auth())
    mismatched = expired.model_copy(
        update={
            "evidence": expired.evidence.model_copy(
                update={
                    "expires_at_utc": _iso(timedelta(hours=1)),
                    "processing_profile": ProcessingProfile.TASK_MINIMAL,
                    "payload_profile": PayloadProfile.TASK_MINIMAL,
                }
            )
        }
    )
    store.save_privacy_validation(mismatched, job_id=JOB_ID)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, second_approval)


def test_gateway_unknown_outcome_consumes_budget_never_releases(tmp_path):
    store, engine, validator, gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    validation = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    approval = gateway.issue_approval(payload, validation, _auth())

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    gateway.inner_transport = httpx.MockTransport(fail)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    disclosure = store.load_privacy_disclosure_state(JOB_ID)
    assert disclosure["requests_sent"] == 1
    assert disclosure["reserved_requests"] == 0
    assert disclosure["disclosed_block_ids"] == ["p1"]


def test_local_only_profile_rejects_issue_approval(tmp_path):
    store, engine, validator, gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    validation = validator.validate_candidate_request(
        payload,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    local_engine = PrivacyPolicyEngine(_config(ProcessingProfile.LOCAL_ONLY))
    local_gateway = PrivacyGateway(
        store=store, policy_engine=local_engine, dns_resolver=_resolver
    )
    with pytest.raises(PrivacyPolicyError):
        local_gateway.issue_approval(payload, validation, _auth())


def test_validator_never_relaxes_profiles_and_enforces_permitted_fields(tmp_path):
    _store, engine, validator, _gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    payload = _wire_payload(engine, bundle)
    downgraded = validator.validate_candidate_request(
        payload,
        payload_profile=PayloadProfile.SANITIZED_MEDIA,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert downgraded.decision == PrivacyDecision.BLOCK
    assert ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN in downgraded.reason_codes

    unpermitted = validator.validate_candidate_request(
        payload,
        permitted_field_refs=("p1:table",),
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert unpermitted.decision == PrivacyDecision.BLOCK
    assert ReasonCode.PAYLOAD_MISMATCH in unpermitted.reason_codes


def test_projection_emits_minimal_permitted_fields_and_dedupes_neighbors(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    blocks = [
        DocumentBlock(block_id="h1", block_type=BlockType.HEADING, text="Title"),
        DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body"),
    ]
    bundle = _bundle(
        engine,
        blocks,
        TaskKind.LAYOUT_POLISH,
        target_block_ids=["p1"],
        context_neighbor_ids=["h1", "p1"],
    )
    assert bundle.plan is not None
    refs = set(bundle.plan.permitted_field_refs)
    assert "p1:text" in refs
    assert "p1:table" not in refs and "p1:heading" not in refs
    assert "h1:text" in refs
    assert "h1:heading" not in refs and "h1:code" not in refs
    assert [b.block_id for b in bundle.content.blocks].count("p1") == 1


def test_task_merge_closes_round_two_checks(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    paragraph = DocumentBlock(
        block_id="p1", block_type=BlockType.PARAGRAPH, text="Total 5"
    )
    bundle = _bundle(engine, [paragraph], TaskKind.OCR_REPAIR)
    assert bundle.plan is not None
    ocr = StructuredTaskResult(
        task_id=bundle.plan.plan_id,
        task_kind=bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="p1",
                expected_baseline_sha256=compute_baseline_block_digest(paragraph),
                change_kind="ocr_text_suggestion",
                proposed_text="Total 6",
            ),
        ),
    )
    report = merge_structured_task_result([paragraph], bundle.plan, ocr)
    assert report.decision == PrivacyDecision.REVIEW
    assert report.review_required_changes[0].reason == "unverified_numeric_change"

    layout_bundle = _bundle(engine, [paragraph], TaskKind.LAYOUT_POLISH)
    assert layout_bundle.plan is not None
    heading = StructuredTaskResult(
        task_id=layout_bundle.plan.plan_id,
        task_kind=layout_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="p1",
                expected_baseline_sha256=compute_baseline_block_digest(paragraph),
                change_kind="layout_normalize",
                proposed_heading_level=2,
            ),
        ),
    )
    report = merge_structured_task_result([paragraph], layout_bundle.plan, heading)
    assert report.rejected_changes[0].reason == "heading_level_not_applicable"

    table = DocumentBlock(
        block_id="t1",
        block_type=BlockType.TABLE,
        table_headers=["Metric"],
        table_rows=[["10"]],
    )
    table_bundle = _bundle(engine, [table], TaskKind.TABLE_REBUILD)
    assert table_bundle.plan is not None
    table_result = StructuredTaskResult(
        task_id=table_bundle.plan.plan_id,
        task_kind=table_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="t1",
                expected_baseline_sha256=compute_baseline_block_digest(table),
                change_kind="table_structure_fix",
                proposed_table_rows=(("11",),),
            ),
        ),
    )
    report = merge_structured_task_result([table], table_bundle.plan, table_result)
    assert report.decision == PrivacyDecision.REVIEW

    placeholder = DocumentBlock(
        block_id="p1", block_type=BlockType.PARAGRAPH, text="Contact [EMAIL_001]"
    )
    placeholder_bundle = _bundle(
        engine, [placeholder], TaskKind.SUMMARIZE_TRANSLATE
    )
    assert placeholder_bundle.plan is not None
    dropped = StructuredTaskResult(
        task_id=placeholder_bundle.plan.plan_id,
        task_kind=placeholder_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="p1",
                expected_baseline_sha256=compute_baseline_block_digest(placeholder),
                change_kind="summary_or_translation",
                proposed_text="Contact them",
                is_model_derived=True,
                rationale="local summary",
            ),
        ),
    )
    report = merge_structured_task_result([placeholder], placeholder_bundle.plan, dropped)
    assert report.rejected_changes[0].reason == "placeholder_integrity"

    injected = StructuredTaskResult(
        task_id=placeholder_bundle.plan.plan_id,
        task_kind=placeholder_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="p1",
                expected_baseline_sha256=compute_baseline_block_digest(placeholder),
                change_kind="summary_or_translation",
                proposed_text="Contact [EMAIL_001]",
                is_model_derived=True,
                rationale="see https://evil.example",
            ),
        ),
    )
    report = merge_structured_task_result([placeholder], placeholder_bundle.plan, injected)
    assert report.rejected_changes[0].reason == "injection_detected"

    abstained = StructuredTaskResult(
        task_id=placeholder_bundle.plan.plan_id,
        task_kind=placeholder_bundle.plan.task_kind,
        proposed_changes=(),
        uncertainties=(
            TaskUncertaintyItem(
                block_id="p1",
                reason="low contrast region, content unreadable",
                unreadable_or_ambiguous=True,
            ),
        ),
    )
    report = merge_structured_task_result([placeholder], placeholder_bundle.plan, abstained)
    assert report.decision == PrivacyDecision.REVIEW


def test_profile_a_requires_evidence_at_issue_approval(tmp_path):
    _store, engine, _validator, gateway = _setup(
        tmp_path, ProcessingProfile.SANITIZED_MEDIA
    )
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
        processing_profile=ProcessingProfile.SANITIZED_MEDIA,
    )
    payload = _wire_payload(engine, bundle)
    forged = _fake_allow_validation(payload, engine)
    with pytest.raises(PrivacyGatewayError):
        gateway.issue_approval(payload, forged, _auth())


def _delete_validation_row(store: JobStore, validation_id: str) -> None:
    connection = sqlite3.connect(store.state_db_path)
    try:
        connection.execute(
            "DELETE FROM privacy_validations WHERE validation_id = ?",
            (validation_id,),
        )
        connection.commit()
    finally:
        connection.close()


def test_profile_a_missing_validation_row_blocks_dispatch(tmp_path):
    store, engine, _validator, gateway = _setup(
        tmp_path, ProcessingProfile.SANITIZED_MEDIA
    )
    calls = _mock_gateway(gateway)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
        processing_profile=ProcessingProfile.SANITIZED_MEDIA,
    )
    payload = _wire_payload(engine, bundle)
    validation = _profile_a_validation(payload, engine)
    assert validation.decision == PrivacyDecision.ALLOW
    assert validation.evidence is not None
    approval = gateway.issue_approval(payload, validation, _auth())
    _delete_validation_row(store, approval.validation_id)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert calls == []


async def test_profile_a_missing_validation_row_blocks_async_dispatch(tmp_path):
    store, engine, _validator, gateway = _setup(
        tmp_path, ProcessingProfile.SANITIZED_MEDIA
    )
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    gateway.inner_async_transport = httpx.MockTransport(handler)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
        processing_profile=ProcessingProfile.SANITIZED_MEDIA,
    )
    payload = _wire_payload(engine, bundle)
    validation = _profile_a_validation(payload, engine)
    approval = gateway.issue_approval(payload, validation, _auth())
    _delete_validation_row(store, approval.validation_id)
    with pytest.raises(PrivacyGatewayError):
        await gateway.dispatch_async(payload, approval)
    assert calls == []


def test_validator_blocks_multiple_user_messages(tmp_path):
    _store, engine, validator, _gateway = _setup(tmp_path)
    bundle = _bundle(
        engine,
        [DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")],
        TaskKind.LAYOUT_POLISH,
    )
    document = json.loads(bundle.wire_body_bytes.decode("utf-8"))
    user_message = next(
        message for message in document["messages"] if message["role"] == "user"
    )
    document["messages"].append(
        {"role": "user", "content": user_message["content"]}
    )
    payload = _forged_payload(engine, json.dumps(document).encode("utf-8"))
    result = validator.validate_candidate_request(
        payload,
        permitted_field_refs=("p1:text",),
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.PAYLOAD_MISMATCH in result.reason_codes


def test_merge_table_fix_cannot_launder_numbers_via_proposed_text(tmp_path):
    _store, engine, _validator, _gateway = _setup(tmp_path)
    table, plan = _table_plan(engine, [["42"]])
    smuggled = StructuredTaskResult(
        task_id=plan.plan_id,
        task_kind=plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="t1",
                expected_baseline_sha256=plan.baseline_block_digests["t1"],
                change_kind="table_structure_fix",
                proposed_table_rows=(("",),),
                proposed_text="42",
            ),
        ),
    )
    report = merge_structured_task_result([table], plan, smuggled)
    assert report.decision == PrivacyDecision.BLOCK
    assert report.all_rejected is True
    assert report.rejected_changes[0].reason == "proposed_text_not_applicable"
    assert report.merged_blocks[0].table_rows == [["42"]]


def test_merge_rejects_explicit_empty_replacements_wiping_numbers_placeholders_or_symbols(
    tmp_path,
):
    _store, engine, _validator, _gateway = _setup(tmp_path)

    # 1. Explicit empty proposed_table_rows=() wiping table numbers must trigger REVIEW
    table, plan = _table_plan(engine, [["42"]])
    wipe_table = StructuredTaskResult(
        task_id=plan.plan_id,
        task_kind=plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="t1",
                expected_baseline_sha256=plan.baseline_block_digests["t1"],
                change_kind="table_structure_fix",
                proposed_table_headers=(),
                proposed_table_rows=(),
            ),
        ),
    )
    table_report = merge_structured_task_result([table], plan, wipe_table)
    assert table_report.decision == PrivacyDecision.REVIEW
    assert table_report.review_required_changes[0].reason == "unverified_numeric_change"
    assert table_report.merged_blocks[0].table_rows == [["42"]]

    # 2. Explicit empty proposed_text="" wiping a placeholder must be REJECTED
    ph_block = DocumentBlock(
        block_id="p1", block_type=BlockType.PARAGRAPH, text="Email [EMAIL_001]"
    )
    ph_bundle = _bundle(engine, [ph_block], TaskKind.LAYOUT_POLISH)
    assert ph_bundle.plan is not None
    wipe_ph = StructuredTaskResult(
        task_id=ph_bundle.plan.plan_id,
        task_kind=ph_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="p1",
                expected_baseline_sha256=compute_baseline_block_digest(ph_block),
                change_kind="layout_normalize",
                proposed_text="",
            ),
        ),
    )
    ph_report = merge_structured_task_result([ph_block], ph_bundle.plan, wipe_ph)
    assert ph_report.decision == PrivacyDecision.BLOCK
    assert ph_report.rejected_changes[0].reason == "placeholder_integrity"
    assert ph_report.merged_blocks[0].text == "Email [EMAIL_001]"

    # 3. Explicit empty proposed_text="" wiping CODE symbols must trigger REVIEW
    code_block = DocumentBlock(
        block_id="c1", block_type=BlockType.CODE, text="if a != b: return a + b"
    )
    code_bundle = _bundle(engine, [code_block], TaskKind.LAYOUT_POLISH)
    assert code_bundle.plan is not None
    wipe_code = StructuredTaskResult(
        task_id=code_bundle.plan.plan_id,
        task_kind=code_bundle.plan.task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id="c1",
                expected_baseline_sha256=compute_baseline_block_digest(code_block),
                change_kind="layout_normalize",
                proposed_text="",
            ),
        ),
    )
    code_report = merge_structured_task_result([code_block], code_bundle.plan, wipe_code)
    assert code_report.decision == PrivacyDecision.REVIEW
    assert code_report.review_required_changes[0].reason == "unverified_symbol_change"
    assert code_report.merged_blocks[0].text == "if a != b: return a + b"



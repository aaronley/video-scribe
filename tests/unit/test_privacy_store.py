"""Privacy Shield SQLite v3 migration, persistence, CAS, and ADR-06 guards."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from video_scribe.privacy.models import TaskRequestBudget, compute_outbound_request_sha256
from video_scribe.schemas.document_ir import MergedDocument, NormBBox, PrivacyViewMetadata
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedRequest,
    AuthorizationRecord,
    EvidenceCoverageStatus,
    MarkCategory,
    PayloadProfile,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
    ValidationEvidence,
    ValidationResult,
)
from video_scribe.state.store import _PRIVACY_INDEXES, JobStore, StateStoreError

NOW = datetime.now(UTC)
FINGERPRINT = "a" * 64
SHA = "b" * 64


def _store(tmp_path):
    return JobStore(tmp_path / "job")


def _job(store: JobStore, job_id: str = "job1") -> None:
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STRICT,
        state="CLASSIFIED",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=FINGERPRINT,
        policy_snapshot={"mode": "strict"},
    )


def _auth(job_id: str = "job1", **overrides):
    payload = {
        "authorization_id": "auth1",
        "job_id": job_id,
        "source_classification": SourceClassification.INTERNAL_AUTHORIZED,
        "grantor_role": "owner",
        "allowed_categories": (MarkCategory.TEXT_ENTITY,),
        "allowed_purposes": (RequestPurpose.RECOGNIZE_BATCH,),
        "allowed_destination_ids": ("cloud1",),
        "issued_at_utc": (NOW - timedelta(minutes=1)).isoformat(timespec="seconds"),
        "expires_at_utc": (NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
    }
    payload.update(overrides)
    return AuthorizationRecord(**payload)


def _validation(job_sha: str = SHA, **overrides):
    payload = {
        "validation_id": "val1",
        "decision": PrivacyDecision.ALLOW,
        "policy_fingerprint": FINGERPRINT,
        "request_sha256": job_sha,
        "reason_codes": (),
        "validator_version": "test",
        "checked_at_utc": NOW.isoformat(timespec="seconds"),
    }
    payload.update(overrides)
    return ValidationResult(**payload)


def _approval(**overrides):
    payload = {
        "approval_id": "app1",
        "job_id": "job1",
        "purpose": RequestPurpose.RECOGNIZE_BATCH,
        "destination_id": "cloud1",
        "model_id": "gpt-x",
        "request_sha256": SHA,
        "policy_fingerprint": FINGERPRINT,
        "authorization_id": "auth1",
        "validation_id": "val1",
        "issued_at_utc": NOW.isoformat(timespec="seconds"),
        "expires_at_utc": (NOW + timedelta(minutes=5)).isoformat(timespec="seconds"),
        "mac_hex": "c" * 64,
    }
    payload.update(overrides)
    return ApprovedRequest(**payload)


def test_schema_v3_creates_all_privacy_tables_and_indexes(tmp_path):
    store = _store(tmp_path)
    assert store.schema_version() == 7
    connection = sqlite3.connect(store.state_db_path)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        expected = {
            "privacy_jobs",
            "privacy_authorizations",
            "privacy_artifact_refs",
            "privacy_findings",
            "privacy_validations",
            "privacy_approvals",
            "privacy_audit_events",
            "privacy_disclosure_state",
        }
        assert expected <= tables
        indexes = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        for statement in _PRIVACY_INDEXES:
            name = statement.split("IF NOT EXISTS ", 1)[1].split(" ", 1)[0]
            assert name in indexes
        migrations = connection.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()
        migration_pairs = [(int(row[0]), str(row[1])) for row in migrations]
        assert (3, "privacy_shield_tables") in migration_pairs
        assert (4, "privacy_p2_regions_and_boxes") in migration_pairs
        assert (5, "privacy_p3_mapping_version") in migration_pairs
        assert (7, "privacy_h7_disclosure_state") in migration_pairs
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 0
    finally:
        connection.close()
    with store.session() as session:
        assert session.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_privacy_job_and_authorization_crud_and_revoke(tmp_path):
    store = _store(tmp_path)
    assert store.load_privacy_job("job1") is None
    _job(store)
    job = store.load_privacy_job("job1")
    assert job is not None
    assert job["privacy_mode"] == "strict"
    assert job["policy_snapshot"] == {"mode": "strict"}

    store.save_privacy_authorization(_auth())
    loaded = store.load_privacy_authorization("auth1")
    assert loaded is not None
    assert loaded.allowed_destination_ids == ("cloud1",)
    assert store.revoke_privacy_authorization("auth1") is True
    revoked = store.load_privacy_authorization("auth1")
    assert revoked is not None and revoked.revoked_at_utc is not None
    assert store.revoke_privacy_authorization("missing") is False


def test_authorization_requires_parent_job_foreign_key(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        store.save_privacy_authorization(_auth(job_id="ghost"))


def test_revoked_authorization_cannot_be_resurrected_by_upsert(tmp_path):
    store = _store(tmp_path)
    _job(store)
    store.save_privacy_authorization(_auth())
    assert store.revoke_privacy_authorization("auth1") is True

    # A later upsert that omits the revoked timestamp must not clear the
    # revocation or overwrite the stored payload with an unrevoked copy (P1-2).
    store.save_privacy_authorization(
        _auth(allowed_destination_ids=("tampered",), revoked_at_utc=None)
    )
    reloaded = store.load_privacy_authorization("auth1")
    assert reloaded is not None
    assert reloaded.revoked_at_utc is not None
    assert reloaded.allowed_destination_ids == ("cloud1",)


def test_artifact_refs_and_findings_roundtrip(tmp_path):
    store = _store(tmp_path)
    _job(store)
    artifact = SanitizedArtifactRef(
        artifact_id="art1",
        source_id="src1",
        frame_id="frame1",
        content_type="image/jpeg",
        sha256=SHA,
        size_bytes=10,
        policy_fingerprint=FINGERPRINT,
        unreadable_regions=(NormBBox(x1=0.1, y1=0.1, x2=0.4, y2=0.4),),
    )
    store.save_privacy_artifact_ref(artifact, job_id="job1", rel_path="privacy/art1.jpg")
    refs = store.list_privacy_artifact_refs("job1")
    assert len(refs) == 1
    assert refs[0]["artifact_id"] == "art1"
    assert refs[0]["zone"] == "Z1"

    finding = PrivacyFinding(
        finding_id="f1",
        source=SourceRef(job_id="job1", source_id="src1", frame_id="frame1"),
        category=MarkCategory.TEXT_ENTITY,
        confidence=0.9,
        detector_id="rules",
        detector_version="1",
        bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.4, y2=0.4),
        text_span=(1, 4),
        policy_reason=ReasonCode.LOW_CONFIDENCE,
    )
    store.save_privacy_findings("job1", [finding])
    loaded = store.list_privacy_findings("job1")
    assert len(loaded) == 1
    assert loaded[0].finding_id == "f1"
    assert loaded[0].bbox_norm == finding.bbox_norm
    assert loaded[0].text_span == (1, 4)
    assert store.list_privacy_findings("job1", frame_id="other") == []


def test_validation_and_approval_lifecycle_with_cas(tmp_path):
    store = _store(tmp_path)
    _job(store)
    store.save_privacy_authorization(_auth())
    store.save_privacy_validation(_validation(), job_id="job1")
    loaded_validation = store.load_privacy_validation("val1")
    assert loaded_validation is not None
    assert loaded_validation.decision == PrivacyDecision.ALLOW

    store.save_privacy_approval(_approval())
    loaded = store.load_privacy_approval("app1")
    assert loaded is not None
    assert loaded.dispatch_state == ApprovalDispatchState.ISSUED
    assert store.transition_approval_state("app1", "ISSUED", "DISPATCHING") is True
    assert store.transition_approval_state("app1", "ISSUED", "DISPATCHING") is False
    assert store.transition_approval_state("app1", "DISPATCHING", "COMMITTED") is True
    committed = store.load_privacy_approval("app1")
    assert committed is not None and committed.consumed_at_utc is not None
    assert store.revoke_job_approvals("job1") == 0


def test_approval_requires_existing_authorization_and_validation(tmp_path):
    store = _store(tmp_path)
    _job(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.save_privacy_approval(_approval())


def test_audit_event_roundtrip_and_summary(tmp_path):
    store = _store(tmp_path)
    _job(store)
    event_id = store.append_privacy_audit_event(
        job_id="job1",
        event_type="DENY",
        policy_fingerprint=FINGERPRINT,
        decision="BLOCK",
        purpose="recognize_batch",
        destination_id="cloud1",
        request_sha256=SHA,
        reason_codes=(ReasonCode.CREDENTIAL_DETECTED,),
    )
    assert event_id
    events = store.list_privacy_audit_events("job1")
    assert len(events) == 1
    assert events[0]["event_type"] == "DENY"
    assert events[0]["reason_codes"] == [ReasonCode.CREDENTIAL_DETECTED]
    with pytest.raises(sqlite3.IntegrityError):
        store.append_privacy_audit_event(
            job_id="ghost",
            event_type="DENY",
            policy_fingerprint=FINGERPRINT,
        )


def test_merged_document_rejects_local_full_and_restored_views(tmp_path):
    store = _store(tmp_path)
    local_full = MergedDocument(
        job_id="job1",
        source_video="video.mp4",
        privacy_view=PrivacyViewMetadata(view_kind="local_full", policy_fingerprint=FINGERPRINT),
    )
    with pytest.raises(ValueError, match="local_full"):
        store.save_merged_document(local_full)
    restored = MergedDocument(
        job_id="job1",
        source_video="video.mp4",
        privacy_view=PrivacyViewMetadata(
            view_kind="sanitized", restored=True, policy_fingerprint=FINGERPRINT
        ),
    )
    with pytest.raises(ValueError):
        store.save_merged_document(restored)
    sanitized = MergedDocument(
        job_id="job1",
        source_video="video.mp4",
        privacy_view=PrivacyViewMetadata(
            view_kind="sanitized", shareable_external=True, policy_fingerprint=FINGERPRINT
        ),
    )
    store.save_merged_document(sanitized)
    assert store.load_merged_document() is not None
    assert (
        compute_outbound_request_sha256(
            method="POST",
            normalized_url="https://api.example.com/v1/chat",
            destination_id="cloud1",
            model_id="gpt-x",
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            content_type="application/json",
            body_bytes=b"{}",
        )
        != SHA
    )


def test_schema_v4_manual_boxes_atomic_invalidation_and_unreadable_regions(tmp_path):
    from video_scribe.privacy.models import ManualRedactionBox, compute_manual_boxes_sha256
    from video_scribe.schemas.document_ir import NormBBox

    store = _store(tmp_path)
    box1 = ManualRedactionBox(
        bbox_norm=NormBBox(x1=0.1, y1=0.2, x2=0.4, y2=0.35),
        category=MarkCategory.VIS_TEXT,
        frame_id="frame_0001",
        label="header name",
    )
    # Upserts privacy_jobs if missing
    sha1, changed1 = store.save_privacy_manual_boxes("job1", [box1], validate_frame_ids=False)
    assert changed1 is True
    assert sha1 == compute_manual_boxes_sha256([box1])
    loaded_boxes, loaded_sha = store.load_privacy_manual_boxes("job1")
    assert len(loaded_boxes) == 1
    assert loaded_sha == sha1

    # Save Z1 artifact with unreadable_regions + authorization + approval
    store.upsert_privacy_job(
        "job1",
        privacy_mode=PrivacyMode.STRICT,
        state="APPROVED",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=FINGERPRINT,
        policy_snapshot={"mode": "strict"},
    )
    art = SanitizedArtifactRef(
        artifact_id="z1_art_1",
        source_id="src1",
        frame_id="frame_0001",
        content_type="image/png",
        sha256=SHA,
        size_bytes=128,
        policy_fingerprint=FINGERPRINT,
        unreadable_regions=(NormBBox(x1=0.1, y1=0.2, x2=0.4, y2=0.35),),
    )
    store.save_privacy_artifact_ref(
        art, job_id="job1", zone="Z1", rel_path="privacy/candidates/z1_art_1.png",
        manual_boxes_sha256=sha1,
    )
    refs = store.list_privacy_artifact_refs("job1")
    assert len(refs) == 1
    assert refs[0]["unreadable_regions"] == [[0.1, 0.2, 0.4, 0.35]]
    assert refs[0]["manual_boxes_sha256"] == sha1

    store.save_privacy_authorization(_auth())
    store.save_privacy_validation(_validation(), job_id="job1")
    store.save_privacy_approval(_approval())

    # Removing manual box must atomically purge Z1 refs, revoke authorizations & approvals,
    # and downgrade state to LOCAL_PREPARING (P0-1 TOCTOU guard)
    sha2, changed2 = store.save_privacy_manual_boxes("job1", [], validate_frame_ids=False)
    assert changed2 is True
    assert sha2 != sha1
    assert store.list_privacy_artifact_refs("job1") == []
    auth_after = store.load_privacy_authorization("auth1")
    assert auth_after is not None and auth_after.revoked_at_utc is not None
    app_after = store.load_privacy_approval("app1")
    assert app_after is not None and app_after.dispatch_state == ApprovalDispatchState.REVOKED
    job_after = store.load_privacy_job("job1")
    assert job_after is not None and job_after["state"] == "LOCAL_PREPARING"


def test_schema_v5_mapping_version_monotonic_anti_rollback(tmp_path):
    store = _store(tmp_path)
    assert store.get_privacy_mapping_version("missing_job") == 0
    with pytest.raises(ValueError, match="missing"):
        store.advance_privacy_mapping_version("missing_job", 1)

    _job(store, "job_v5")
    assert store.get_privacy_mapping_version("job_v5") == 0
    assert store.advance_privacy_mapping_version("job_v5", 1) == 1
    assert store.get_privacy_mapping_version("job_v5") == 1
    assert store.advance_privacy_mapping_version("job_v5", 3) == 3
    assert store.get_privacy_mapping_version("job_v5") == 3

    for bad in (0, 1, 2, 3):
        with pytest.raises(ValueError, match="rollback|>= 1"):
            store.advance_privacy_mapping_version("job_v5", bad)
    assert store.get_privacy_mapping_version("job_v5") == 3


def _reserve(
    store: JobStore,
    task_id: str,
    block_ids: list[str],
    *,
    chars_delta: int = 0,
    tokens_est_delta: int = 0,
    budget: TaskRequestBudget,
):
    return store.reserve_privacy_disclosure_budget(
        job_id="job1",
        task_id=task_id,
        processing_profile="structured_only",
        payload_profile="structured_only",
        policy_fingerprint=FINGERPRINT,
        block_ids=block_ids,
        chars_delta=chars_delta,
        tokens_est_delta=tokens_est_delta,
        budget=budget,
    )


def test_schema_v6_to_v7_migration_preserves_existing_rows(tmp_path):
    path = tmp_path / "job"
    store = JobStore(path)
    _job(store)
    store.close()
    connection = sqlite3.connect(path / "state.db")
    try:
        connection.execute("DROP TABLE privacy_disclosure_state")
        connection.execute("DELETE FROM schema_migrations WHERE version = 7")
        connection.execute("PRAGMA user_version = 6")
        connection.commit()
    finally:
        connection.close()

    upgraded = JobStore(path)
    assert upgraded.schema_version() == 7
    assert upgraded.load_privacy_job("job1") is not None
    assert upgraded.load_privacy_disclosure_state("job1")["requests_sent"] == 0
    connection = sqlite3.connect(path / "state.db")
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "privacy_disclosure_state" in tables
    finally:
        connection.close()


def test_reserve_disclosure_budget_aggregates_across_task_split(tmp_path):
    store = _store(tmp_path)
    budget = TaskRequestBudget(
        max_requests=2,
        max_blocks_per_request=2,
        max_total_blocks=4,
        max_total_chars=64,
        max_total_tokens_est=64,
    )
    ok, reason, totals = _reserve(store, "t1", ["b1"], budget=budget)
    assert ok is True and reason == "OK"
    assert totals["reserved_requests"] == 1
    ok, reason, totals = _reserve(store, "t2", ["b2"], budget=budget)
    assert ok is True and totals["reserved_requests"] == 2
    ok, reason, totals = _reserve(store, "t3", ["b3"], budget=budget)
    assert ok is False and reason == "max_requests"
    assert totals["reserved_requests"] == 2
    store.consume_privacy_disclosure_budget(
        "job1", "t1", block_ids=["b1"], chars_delta=0, tokens_est_delta=0
    )
    state = store.load_privacy_disclosure_state("job1")
    assert state["task_id"] is None
    assert state["requests_sent"] == 1
    assert state["reserved_requests"] == 1
    assert state["disclosed_block_ids"] == ["b1"]

    block_budget = TaskRequestBudget(
        max_requests=10,
        max_blocks_per_request=2,
        max_total_blocks=3,
        max_total_chars=64,
        max_total_tokens_est=64,
    )
    ok, _, _ = _reserve(store, "t4", ["b1", "b2"], budget=block_budget)
    assert ok is True
    ok, _, _ = _reserve(store, "t5", ["b2", "b3"], budget=block_budget)
    assert ok is True
    ok, reason, totals = _reserve(store, "t6", ["b4"], budget=block_budget)
    assert ok is False and reason == "max_total_blocks"
    assert totals["total_blocks"] == 3


def test_reserve_disclosure_budget_chars_tokens_and_per_request(tmp_path):
    store = _store(tmp_path)
    budget = TaskRequestBudget(
        max_requests=10,
        max_blocks_per_request=2,
        max_total_blocks=16,
        max_total_chars=10,
        max_total_tokens_est=4,
    )
    ok, _, _ = _reserve(store, "t1", ["b1"], chars_delta=6, tokens_est_delta=2, budget=budget)
    assert ok is True
    ok, reason, _ = _reserve(store, "t2", ["b2"], chars_delta=6, tokens_est_delta=0, budget=budget)
    assert ok is False and reason == "max_total_chars"
    ok, reason, _ = _reserve(store, "t3", ["b3"], chars_delta=0, tokens_est_delta=3, budget=budget)
    assert ok is False and reason == "max_total_tokens_est"
    ok, reason, _ = _reserve(store, "t4", ["b4", "b5", "b6"], budget=budget)
    assert ok is False and reason == "max_blocks_per_request"

    task_state = store.load_privacy_disclosure_state("job1", "t1")
    assert task_state["task_id"] == "t1"
    assert task_state["reserved_chars"] == 6
    assert task_state["reserved_block_ids"] == ["b1"]
    store.consume_privacy_disclosure_budget(
        "job1", "t1", block_ids=["b1"], chars_delta=6, tokens_est_delta=2
    )
    task_state = store.load_privacy_disclosure_state("job1", "t1")
    assert task_state["chars_sent"] == 6
    assert task_state["reserved_chars"] == 0
    assert task_state["disclosed_block_ids"] == ["b1"]


def test_corrupt_persisted_validation_evidence_fails_closed(tmp_path):
    store = _store(tmp_path)
    _job(store)
    evidence = ValidationEvidence(
        request_sha256=SHA,
        validation_profile="privacy-validator/v1",
        validator_versions=("test",),
        decision=PrivacyDecision.ALLOW,
        coverage_status=EvidenceCoverageStatus.COMPLETE,
        expires_at_utc=(NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
        processing_profile=ProcessingProfile.STRUCTURED_ONLY,
        payload_profile=PayloadProfile.STRUCTURED_ONLY,
    )
    store.save_privacy_validation(_validation(evidence=evidence), job_id="job1")
    connection = sqlite3.connect(store.state_db_path)
    try:
        connection.execute(
            "UPDATE privacy_validations SET evidence_json = ? WHERE validation_id = ?",
            ("{not-json", "val1"),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(StateStoreError):
        store.load_privacy_validation("val1")


def test_release_disclosure_budget_only_returns_reserved_capacity(tmp_path):
    store = _store(tmp_path)
    budget = TaskRequestBudget(max_requests=4, max_total_chars=64, max_total_tokens_est=64)
    ok, _, _ = _reserve(store, "t1", ["b1"], chars_delta=8, tokens_est_delta=2, budget=budget)
    assert ok is True
    released = store.release_privacy_disclosure_budget(
        "job1", "t1", block_ids=["b1"], chars_delta=8, tokens_est_delta=2
    )
    assert released["reserved_requests"] == 0
    assert released["reserved_chars"] == 0
    assert released["requests_sent"] == 0
    assert released["disclosed_block_ids"] == []


def test_release_preserves_concurrent_overlapping_reservation(tmp_path):
    store = _store(tmp_path)
    budget = TaskRequestBudget(
        max_requests=4,
        max_blocks_per_request=2,
        max_total_blocks=8,
        max_total_chars=64,
        max_total_tokens_est=64,
    )
    ok, _, _ = _reserve(store, "t1", ["b1", "b2"], chars_delta=4, budget=budget)
    assert ok is True
    store.save_privacy_dispatch_reservation(
        "app1",
        job_id="job1",
        task_id="t1",
        block_ids=["b1", "b2"],
        chars_delta=4,
        tokens_est_delta=0,
    )
    ok, _, _ = _reserve(store, "t1", ["b2", "b3"], chars_delta=4, budget=budget)
    assert ok is True
    store.save_privacy_dispatch_reservation(
        "app2",
        job_id="job1",
        task_id="t1",
        block_ids=["b2", "b3"],
        chars_delta=4,
        tokens_est_delta=0,
    )
    released = store.release_privacy_disclosure_budget(
        "job1",
        "t1",
        block_ids=["b1", "b2"],
        chars_delta=4,
        tokens_est_delta=0,
        approval_id="app1",
    )
    assert released["reserved_requests"] == 1
    assert released["reserved_blocks"] == 2
    assert released["reserved_block_ids"] == ["b2", "b3"]


def test_stale_dispatching_recovery_commits_reserved_budget(tmp_path):
    store = _store(tmp_path)
    _job(store)
    store.save_privacy_authorization(_auth())
    store.save_privacy_validation(_validation(), job_id="job1")
    store.save_privacy_approval(_approval())
    assert store.transition_approval_state("app1", "ISSUED", "DISPATCHING") is True
    budget = TaskRequestBudget(
        max_requests=4, max_total_chars=64, max_total_tokens_est=64
    )
    ok, _, _ = _reserve(store, "t1", ["b1"], chars_delta=5, budget=budget)
    assert ok is True
    store.save_privacy_dispatch_reservation(
        "app1",
        job_id="job1",
        task_id="t1",
        block_ids=["b1"],
        chars_delta=5,
        tokens_est_delta=0,
    )
    recovered = store.recover_stale_dispatching_privacy_approvals(
        job_id="job1", now_utc=NOW + timedelta(hours=1)
    )
    assert recovered == 1
    approval = store.load_privacy_approval("app1")
    assert approval is not None
    assert approval.dispatch_state == ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME
    state = store.load_privacy_disclosure_state("job1")
    assert state["requests_sent"] == 1
    assert state["disclosed_block_ids"] == ["b1"]
    assert state["reserved_requests"] == 0
    assert state["reserved_block_ids"] == []


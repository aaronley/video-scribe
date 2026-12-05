from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import video_scribe.config as config_module
import video_scribe.privacy.retention as retention_module
from video_scribe.config import PrivacyConfig, PrivacyRetentionConfig
from video_scribe.privacy.retention import (
    DELETION_LIMITATION_NOTE,
    JobRetentionCleanupReport,
    WorkRootCleanupReport,
    run_job_retention_cleanup,
    run_work_root_retention_cleanup,
    secure_delete_file,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyMode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
)
from video_scribe.state.store import JobStore

FINGERPRINT = "a" * 64
JOB_ID = "job_retention"


@pytest.fixture(autouse=True)
def _isolate_org_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config_module, "org_policy_readonly_path", lambda: tmp_path / "absent.yaml"
    )
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", raising=False)


def _write(path: Path, payload: bytes = b"secret-data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _job(
    tmp_path: Path,
    *,
    state: str = "CANDIDATE_READY",
) -> tuple[JobStore, Path]:
    job_dir = tmp_path / "job"
    store = JobStore(job_dir)
    store.upsert_privacy_job(
        JOB_ID,
        privacy_mode=PrivacyMode.STRICT,
        state=state,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=FINGERPRINT,
        policy_snapshot={"mode": "strict"},
    )
    return store, job_dir


def _authorization(*, revoked_at_utc: str | None = None) -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id="auth1",
        job_id=JOB_ID,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=(MarkCategory.TEXT_ENTITY,),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=("cloud1",),
        issued_at_utc=_now(),
        expires_at_utc=(datetime.now(UTC) + timedelta(days=1)).isoformat(
            timespec="seconds"
        ),
        revoked_at_utc=revoked_at_utc,
    )


def _artifact(rel_path: str, *, zone: str = "Z1", payload: bytes = b"png") -> SanitizedArtifactRef:
    return SanitizedArtifactRef(
        artifact_id="art1",
        source_id="src1",
        content_type="image/png",
        sha256="b" * 64,
        size_bytes=len(payload),
        policy_fingerprint=FINGERPRINT,
    )


# ---------------------------------------------------------------- secure delete


def test_secure_delete_file_zero_fills_and_unlinks(tmp_path: Path) -> None:
    root = tmp_path / "job"
    target = _write(root / "keyframes" / "frame.jpg", b"A" * 1000)
    freed = secure_delete_file(target, root=root)
    assert freed == 1000
    assert not target.exists()


def test_secure_delete_file_rejects_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "job"
    root.mkdir()
    outside = _write(tmp_path / "outside.txt")
    with pytest.raises(ValueError):
        secure_delete_file(outside, root=root)
    assert outside.exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unsupported")
def test_secure_delete_file_unlinks_symlink_only(tmp_path: Path) -> None:
    root = tmp_path / "job"
    root.mkdir()
    original = _write(tmp_path / "original.bin")
    link = root / "link.bin"
    try:
        os.symlink(original, link)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation not permitted")
    assert secure_delete_file(link, root=root) == 0
    assert not link.exists()
    assert original.exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unsupported")
def test_secure_delete_file_rejects_symlinked_parent(tmp_path: Path) -> None:
    root = tmp_path / "job"
    real = tmp_path / "real"
    root.mkdir()
    real.mkdir()
    target = _write(real / "payload.bin")
    link = root / "linked"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation not permitted")
    with pytest.raises(ValueError):
        secure_delete_file(link / "payload.bin", root=root)
    assert target.exists()


# ------------------------------------------------------------------- dry run


def test_dry_run_never_instantiates_job_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_dir = tmp_path / "job"
    _write(job_dir / "state.db", b"")
    _write(job_dir / "privacy" / "candidates" / "a.png")

    class _Boom:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("JobStore must not be created in dry-run")

    monkeypatch.setattr(retention_module, "JobStore", _Boom)
    report = run_job_retention_cleanup(job_dir, zone="all", dry_run=True, force=True)
    assert report.dry_run is True
    assert report.job_id == "job"
    assert report.z1.file_count == 1
    assert (job_dir / "privacy" / "candidates" / "a.png").exists()


def test_dry_run_tolerates_v1_v2_database_without_privacy_tables(tmp_path: Path) -> None:
    job_dir = tmp_path / "legacy"
    job_dir.mkdir()
    connection = sqlite3.connect(job_dir / "state.db")
    try:
        connection.execute("CREATE TABLE job_manifest (job_id TEXT PRIMARY KEY, payload TEXT)")
        connection.commit()
    finally:
        connection.close()
    _write(job_dir / "keyframes" / "old.jpg")
    report = run_job_retention_cleanup(job_dir, zone="all", dry_run=True, force=True)
    assert report.job_id == "legacy"
    assert report.z0.file_count == 1
    assert report.z0.eligible is True
    assert report.deletion_limitation_note.startswith("PR-020")


# ------------------------------------------------------------- zone selection


def test_z1_cleanup_only_removes_candidates(tmp_path: Path) -> None:
    store, job_dir = _job(tmp_path)
    candidate = _write(job_dir / "privacy" / "candidates" / "c.png")
    mapping = _write(job_dir / "privacy" / "mappings.enc")
    keyframe = _write(job_dir / "keyframes" / "k.jpg")

    report = run_job_retention_cleanup(job_dir, zone="z1", force=True)

    assert not candidate.exists()
    assert mapping.exists()
    assert keyframe.exists()
    assert report.z1.eligible is True
    assert report.z0.eligible is False
    assert report.state_rolled_back is True
    assert store.load_privacy_job(JOB_ID)["state"] == "LOCAL_PREPARING"


def test_z0_cleanup_keeps_assets_batches_and_outputs(tmp_path: Path) -> None:
    store, job_dir = _job(tmp_path)
    for name in ("keyframes", "selected_frames", "thumbs"):
        _write(job_dir / name / "frame.bin")
    for name in (
        "batches_plan.json",
        "image_sources.json",
        "asr_transcript.json",
        "revision_plan.json",
        "revision_cache.json",
    ):
        _write(job_dir / name, b"{}")
    _write(job_dir / "privacy" / "mappings.enc")
    _write(job_dir / "privacy" / "mappings.enc.tmp")
    keep = [
        _write(job_dir / "assets" / "keep.bin"),
        _write(job_dir / "batches" / "keep.json"),
        _write(job_dir / "output" / "final.md"),
        _write(job_dir / "output_local_full" / "final.md"),
        _write(job_dir / "manifest.json", b"{}"),
        _write(job_dir / "merged_document.json", b"{}"),
    ]
    state_db = job_dir / "state.db"

    report = run_job_retention_cleanup(job_dir, zone="z0", force=True)

    assert report.z0.eligible is True
    for name in ("keyframes", "selected_frames", "thumbs"):
        assert not any((job_dir / name).iterdir())
    assert not (job_dir / "batches_plan.json").exists()
    assert not (job_dir / "privacy" / "mappings.enc").exists()
    assert not (job_dir / "privacy" / "mappings.enc.tmp").exists()
    for path in keep:
        assert path.exists()
    assert state_db.exists()
    assert store.list_privacy_audit_events(JOB_ID)[-1]["event_type"] == "CLEANUP"


def test_zone_not_requested_is_untouched(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    candidate = _write(job_dir / "privacy" / "candidates" / "c.png")
    keyframe = _write(job_dir / "keyframes" / "k.jpg")
    report = run_job_retention_cleanup(job_dir, zone="z0", force=True)
    assert candidate.exists()
    assert not keyframe.exists()
    assert report.z1.eligible is False


# ------------------------------------------------------------- eligibility


def test_active_job_is_skipped(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    candidate = _write(job_dir / "privacy" / "candidates" / "c.png")
    report = run_job_retention_cleanup(job_dir, zone="z1", force=True, active=True)
    assert report.skipped_active is True
    assert report.z1.skipped_active is True
    assert report.z1.eligible is False
    assert candidate.exists()


def test_fresh_activity_is_not_eligible(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    candidate = _write(job_dir / "privacy" / "candidates" / "c.png")
    report = run_job_retention_cleanup(job_dir, zone="z1")
    assert report.z1.eligible is False
    assert candidate.exists()


def test_old_files_become_eligible(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    candidate = _write(job_dir / "privacy" / "candidates" / "c.png")
    future = datetime.now(UTC) + timedelta(days=400)
    report = run_job_retention_cleanup(job_dir, zone="z1", clock=lambda: future)
    assert report.z1.eligible is True
    assert not candidate.exists()


def test_zero_retention_days_forces_cleanup(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    candidate = _write(job_dir / "privacy" / "candidates" / "c.png")
    policy = PrivacyConfig(
        retention=PrivacyRetentionConfig(z0_retention_days=0, z1_retention_days=0)
    )
    report = run_job_retention_cleanup(
        job_dir, zone="z1", effective_privacy=policy
    )
    assert report.z1.eligible is True
    assert not candidate.exists()


# ------------------------------------------------------- store side effects


def test_cleanup_revokes_authorizations_and_appends_event(tmp_path: Path) -> None:
    store, job_dir = _job(tmp_path)
    store.save_privacy_authorization(_authorization())
    _write(job_dir / "keyframes" / "k.jpg")

    report = run_job_retention_cleanup(job_dir, zone="z0", force=True)

    assert report.authorizations_revoked == 1
    assert store.load_privacy_authorization("auth1").revoked_at_utc is not None
    events = store.list_privacy_audit_events(JOB_ID)
    cleanup_events = [event for event in events if event["event_type"] == "CLEANUP"]
    assert len(cleanup_events) == 1
    assert "RETENTION_Z0" in cleanup_events[0]["reason_codes"]


def test_keep_audit_events_false_clears_events(tmp_path: Path) -> None:
    store, job_dir = _job(tmp_path)
    store.append_privacy_audit_event(
        job_id=JOB_ID, event_type="INSPECT", policy_fingerprint=FINGERPRINT
    )
    _write(job_dir / "keyframes" / "k.jpg")
    policy = PrivacyConfig(
        retention=PrivacyRetentionConfig(keep_audit_events=False)
    )

    report = run_job_retention_cleanup(
        job_dir, zone="z0", force=True, effective_privacy=policy
    )

    assert report.audit_events_deleted == 1
    assert store.list_privacy_audit_events(JOB_ID) == []
    assert (job_dir / "state.db").exists()


def test_artifact_refs_are_deleted_for_zone(tmp_path: Path) -> None:
    store, job_dir = _job(tmp_path)
    _write(job_dir / "privacy" / "candidates" / "c.png")
    store.save_privacy_artifact_ref(
        _artifact("privacy/candidates/c.png"),
        job_id=JOB_ID,
        zone="Z1",
        rel_path="privacy/candidates/c.png",
    )
    run_job_retention_cleanup(job_dir, zone="z1", force=True)
    assert store.list_privacy_artifact_refs(JOB_ID) == []


def test_z0_does_not_delete_protected_state_or_assets(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    asset = _write(job_dir / "assets" / "keep.bin")
    state_db = job_dir / "state.db"
    run_job_retention_cleanup(job_dir, zone="z0", force=True)
    assert asset.exists()
    assert state_db.exists()


# ------------------------------------------------------------- work root


def test_work_root_skips_special_and_handles_collections(tmp_path: Path) -> None:
    root = tmp_path / "work"
    _write(root / "plain" / "state.db", b"")
    _write(root / "_uploads" / "tmp.bin")
    _write(root / ".cache" / "state.db")
    collection = root / "collection"
    _write(collection / "items" / "child" / "state.db", b"")
    _write(collection / "items" / "child" / "keyframes" / "k.jpg")

    report = run_work_root_retention_cleanup(root, dry_run=True, force=True)

    assert isinstance(report, WorkRootCleanupReport)
    labels = {job.job_label for job in report.jobs}
    assert "plain" in labels
    assert "collection/items/child" in labels
    assert "_uploads" in report.skipped
    assert ".cache" in report.skipped


def test_work_root_active_parent_protects_collection_items(tmp_path: Path) -> None:
    root = tmp_path / "work"
    _write(root / "collection" / "items" / "child" / "state.db", b"")
    report = run_work_root_retention_cleanup(
        root, zone="all", dry_run=True, force=True, active_job_ids={"collection"}
    )
    child = next(
        job for job in report.jobs if job.job_label == "collection/items/child"
    )
    assert child.skipped_active is True
    assert child.z0.eligible is False
    assert child.z1.eligible is False


def test_work_root_missing_directory_returns_empty(tmp_path: Path) -> None:
    report = run_work_root_retention_cleanup(tmp_path / "missing", dry_run=True)
    assert report.jobs == ()
    assert report.skipped == ()
    assert report.deletion_limitation_note == DELETION_LIMITATION_NOTE


def test_reports_are_frozen(tmp_path: Path) -> None:
    _, job_dir = _job(tmp_path)
    report = run_job_retention_cleanup(job_dir, zone="z1", dry_run=True, force=True)
    assert isinstance(report, JobRetentionCleanupReport)
    with pytest.raises(ValidationError):
        report.dry_run = False  # type: ignore[misc]

"""Track 4B end-to-end: org lock, watermark, authorization, retention, audit, probe."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from video_scribe.config import (
    AppConfig,
    PrivacyConfig,
    PrivacyRetentionConfig,
)
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.privacy.retention import DELETION_LIMITATION_NOTE
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyMode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.web.privacy_governance_views import (
    cleanup_job_privacy_payload,
    export_job_privacy_audit_payload,
)
from video_scribe.web.privacy_views import (
    get_job_privacy_payload,
    prepare_job_privacy,
    revoke_job_privacy,
)
from video_scribe.web.routes_config import check_vlm_payload

JOB_ID = "job_p4_e2e"
FRAME_IDS = ("kf_000001", "kf_000002")
CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_PATH = "C:/private/recordings/customer-roadmap.mp4"


def _write_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (72, 40), color=(190, 200, 210)).save(path)


def _seed(tmp_path: Path) -> tuple[Path, JobStore]:
    work_root = tmp_path / "work"
    job_dir = work_root / JOB_ID
    store = JobStore(job_dir)
    for index, frame_id in enumerate(FRAME_IDS):
        path = job_dir / "keyframes" / f"{frame_id}.png"
        _write_png(path)
        store.upsert_keyframe(
            KeyframeRecord(
                frame_id=frame_id,
                seq_index=index,
                timestamp_sec=float(index + 1),
                frame_index=(index + 1) * 30,
                image_path=str(path),
                width=72,
                height=40,
                sharpness=80.0,
                trigger_kind=FrameTriggerKind.INITIAL,
            )
        )
    return work_root, store


def _local_config() -> PrivacyConfig:
    return PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STRICT,
        watermark_attenuation="on",
        approved_destinations=[
            ApprovedDestination(
                destination_id="local-1",
                trust_class=DestinationTrustClass.LOCAL_TRUSTED_RUNTIME,
                scheme="http",
                host="127.0.0.1",
                path_prefix="/v1",
                allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
                require_tls=False,
            )
        ],
        retention=PrivacyRetentionConfig(
            z0_retention_days=0, z1_retention_days=0, keep_audit_events=True
        ),
    )


def test_privacy_p4_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_root, store = _seed(tmp_path)
    policy_path = tmp_path / "org.yaml"
    policy_path.write_text(
        "privacy:\n"
        "  enabled: true\n"
        "  mode: strict\n"
        "  watermark_attenuation: on\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(policy_path))

    locked, status = load_active_org_policy_with_status()
    assert status.locked is True and status.locked_failure is False
    assert locked is not None and locked.watermark_attenuation == "on"

    config = _local_config()
    prepared = prepare_job_privacy(
        work_root,
        JOB_ID,
        privacy_config=config,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert prepared["prepare"]["artifact_count"] >= 1
    snapshot = store.load_privacy_job(JOB_ID) or {}
    assert snapshot.get("policy_snapshot", {}).get("watermark_attenuation") in {
        "on",
        None,
    }

    now = datetime.now(UTC)
    authorization = AuthorizationRecord(
        authorization_id="auth_e2e",
        job_id=JOB_ID,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="user_confirmed",
        allowed_categories=(MarkCategory.VIS_TEXT,),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=("local-1",),
        issued_at_utc=(now - timedelta(minutes=5)).isoformat(),
        expires_at_utc=(now + timedelta(minutes=30)).isoformat(),
    )
    store.save_privacy_authorization(authorization)

    payload = get_job_privacy_payload(work_root, JOB_ID)
    row = next(
        item
        for item in payload["authorizations"]
        if item["authorization_id"] == "auth_e2e"
    )
    assert row["effective_status"] == "active"
    assert row["remaining_ttl_sec"] > 0

    with store.session() as connection:
        connection.execute(
            "UPDATE privacy_authorizations SET expires_at_utc = ? "
            "WHERE authorization_id = ?",
            ((now - timedelta(minutes=1)).isoformat(), "auth_e2e"),
        )
    expired = get_job_privacy_payload(work_root, JOB_ID)
    expired_row = next(
        item
        for item in expired["authorizations"]
        if item["authorization_id"] == "auth_e2e"
    )
    assert expired_row["effective_status"] == "expired"
    assert expired_row["remaining_ttl_sec"] == 0

    revoked = revoke_job_privacy(work_root, JOB_ID, authorization_id="auth_e2e")
    revoked_row = next(
        item
        for item in revoked["authorizations"]
        if item["authorization_id"] == "auth_e2e"
    )
    assert revoked_row["effective_status"] == "revoked"

    dry = cleanup_job_privacy_payload(
        work_root, JOB_ID, zone="all", dry_run=True, force=True, privacy_config=config
    )
    assert dry["dry_run"] is True
    assert dry["deletion_limitation_note"] == DELETION_LIMITATION_NOTE

    z1_cleanup = cleanup_job_privacy_payload(
        work_root, JOB_ID, zone="z1", dry_run=False, force=True, privacy_config=config
    )
    assert z1_cleanup["requested_zone"] == "z1"
    candidates = work_root / JOB_ID / "privacy" / "candidates"
    assert not any(candidates.glob("*.png"))

    z0_cleanup = cleanup_job_privacy_payload(
        work_root, JOB_ID, zone="all", dry_run=False, force=True, privacy_config=config
    )
    assert z0_cleanup["requested_zone"] == "all"
    assert not any((work_root / JOB_ID / "keyframes").glob("*.png"))

    exported = export_job_privacy_audit_payload(work_root, JOB_ID, fmt="json")
    assert exported["content_type"].startswith("application/json")
    assert exported["summary"]["job_id"] == JOB_ID
    encoded = str(exported["content"])
    assert CANARY_EMAIL not in encoded
    assert CANARY_PATH not in encoded
    assert "C:\\\\" not in encoded
    assert "sk-" not in encoded

    markdown = export_job_privacy_audit_payload(work_root, JOB_ID, fmt="md")
    assert markdown["content_type"] == "text/markdown; charset=utf-8"
    assert "# " in str(markdown["content"])

    captured: dict[str, Any] = {}

    @dataclass
    class ProbeResult:
        configured: bool
        reachable: bool
        model_found: bool | None
        error: str | None
        hint: str | None
        provider: str
        model: str
        latency_ms: float

    def fake_probe(
        effective: Any,
        *,
        timeout_sec: float,
        privacy_config: PrivacyConfig | None = None,
        privacy_gateway: Any = None,
    ) -> ProbeResult:
        captured["privacy_config"] = privacy_config
        captured["gateway"] = privacy_gateway
        return ProbeResult(
            configured=True,
            reachable=True,
            model_found=True,
            error=None,
            hint=None,
            provider=effective.provider,
            model=effective.model,
            latency_ms=1.0,
        )

    diagnostics = check_vlm_payload(
        {},
        current_config=AppConfig(),
        check_vlm_fn=fake_probe,
    )
    assert diagnostics["ok"] is True
    assert captured["privacy_config"] is not None
    assert captured["privacy_config"].enabled is True
    assert captured["gateway"] is not None

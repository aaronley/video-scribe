"""Track 4B adversarial: HTTP injection, late org lock, audit leaks, active jobs."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from video_scribe.config import AppConfig, PrivacyConfig
from video_scribe.schemas.privacy import (
    PrivacyJobState,
    PrivacyMode,
    SourceClassification,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.web.job_execution import build_job_config
from video_scribe.web.privacy_governance_views import (
    cleanup_job_privacy_payload,
    export_job_privacy_audit_payload,
    sanitize_http_privacy_overrides,
)
from video_scribe.web.routes_config import _active_privacy_config

JOB_ID = "job_p4_adv"
CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_PATH = "C:/private/recordings/customer-roadmap-session.mp4"


def _write_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (48, 30), color=(200, 210, 220)).save(path)


def _seed(tmp_path: Path) -> tuple[Path, JobStore]:
    work_root = tmp_path / "work"
    job_dir = work_root / JOB_ID
    store = JobStore(job_dir)
    frame_path = job_dir / "keyframes" / "kf_000001.png"
    _write_png(frame_path)
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_000001",
            seq_index=0,
            timestamp_sec=1.0,
            frame_index=30,
            image_path=CANARY_PATH,
            width=48,
            height=30,
            sharpness=70.0,
            trigger_kind=FrameTriggerKind.INITIAL,
        )
    )
    store.upsert_privacy_job(
        JOB_ID,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp-adv",
        policy_snapshot={"mode": "strict"},
    )
    return work_root, store


def test_sanitize_blocks_proxy_and_logo_injection() -> None:
    cleaned = sanitize_http_privacy_overrides(
        {
            "mode": "strict",
            "proxy": {
                "mode": "corporate_explicit",
                "proxy_url": "http://proxy.corp.invalid:8080",
                "ca_bundle_path": "C:/secret/ca.pem",
            },
            "ca_bundle_path": "C:/secret/ca.pem",
            "approved_destinations": [{"destination_id": "attacker"}],
            "org_policy_locked_failure": True,
            "allow_original_upload": True,
            "allow_raw_audio_upload": True,
            "allow_external_tools": True,
            "allow_unapproved_destinations": True,
        }
    )
    assert set(cleaned) == {"mode"}
    with pytest.raises(ValueError, match="logo_template_paths"):
        sanitize_http_privacy_overrides(
            {"semantic": {"logo_template_paths": ["C:/evil/logo.png"]}}
        )


def test_build_job_config_sanitizes_inline_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    config = build_job_config(
        AppConfig(),
        {
            "privacy_mode": "strict",
            "privacy_policy": {
                "enabled": True,
                "proxy": {
                    "mode": "corporate_explicit",
                    "proxy_url": "http://proxy.corp.invalid:8080",
                    "ca_bundle_path": "C:/secret/ca.pem",
                },
                "approved_destinations": [{"destination_id": "attacker"}],
                "allow_original_upload": True,
                "allow_unapproved_destinations": True,
            },
        },
    )
    assert config.privacy.proxy.ca_bundle_path is None
    assert config.privacy.proxy.mode == "direct_only"
    assert config.privacy.approved_destinations == []
    assert config.privacy.allow_original_upload is False
    assert config.privacy.allow_unapproved_destinations is False


def test_compose_default_off_does_not_activate_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    base = AppConfig(privacy=PrivacyConfig())
    for opts in ({}, {"watermark_attenuation": "off"}, {"watermark_attenuation": None}):
        config = build_job_config(base, opts)
        assert config.privacy.enabled is False
    strict = build_job_config(base, {"watermark_attenuation": "auto"})
    assert strict.privacy.enabled is True
    assert strict.privacy.watermark_attenuation == "auto"


def test_late_org_lock_intercepts_long_running_studio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    base = AppConfig()
    assert _active_privacy_config(base) is None

    policy = tmp_path / "late-org.yaml"
    policy.write_text(
        "privacy:\n  enabled: true\n  mode: strict\n  watermark_attenuation: auto\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(policy))
    active = _active_privacy_config(base)
    assert active is not None and active.enabled is True

    job_config = build_job_config(base, {})
    assert job_config.privacy.enabled is True
    assert job_config.privacy.mode.value == "strict"
    assert job_config.privacy.watermark_attenuation == "auto"


def test_corrupt_org_lock_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = tmp_path / "broken.yaml"
    policy.write_text("privacy: [not-a-mapping]\n", encoding="utf-8")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(policy))
    active = _active_privacy_config(AppConfig())
    assert active is not None
    assert active.mode.value == "offline"
    assert active.org_policy_locked_failure is True

    job_config = build_job_config(AppConfig(), {})
    assert job_config.privacy.enabled is True
    assert job_config.privacy.org_policy_locked_failure is True


def test_audit_export_never_leaks_paths_or_canaries(tmp_path: Path) -> None:
    work_root, _store = _seed(tmp_path)
    exported = export_job_privacy_audit_payload(work_root, JOB_ID, fmt="json")
    encoded = str(exported["content"])
    assert CANARY_PATH not in encoded
    assert CANARY_EMAIL not in encoded
    assert str(tmp_path).replace("\\", "/") not in encoded
    assert "C:\\\\" not in encoded
    assert "/home/" not in encoded
    assert "sk-" not in encoded


def test_active_job_is_never_deleted(tmp_path: Path) -> None:
    work_root, _store = _seed(tmp_path)
    frame = work_root / JOB_ID / "keyframes" / "kf_000001.png"
    assert frame.is_file()
    report = cleanup_job_privacy_payload(
        work_root,
        JOB_ID,
        zone="all",
        dry_run=False,
        force=True,
        active_job_ids={JOB_ID},
    )
    assert report["skipped_active"] is True
    assert report["z0"]["skipped_active"] is True
    assert frame.is_file()


def test_r1_p0_1_corrupt_org_lock_fails_closed_in_cli_and_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from video_scribe.cli_privacy import (
        load_org_locked_policy as cli_load_org_locked_policy,
    )
    from video_scribe.cli_privacy import resolve_cli_privacy_config
    from video_scribe.web.privacy_views import (
        load_org_locked_policy as web_load_org_locked_policy,
    )
    from video_scribe.web.privacy_views import (
        prepare_job_privacy,
        resolve_effective_privacy_config,
    )

    broken = tmp_path / "broken_org.yaml"
    broken.write_text("privacy: [corrupt]\n", encoding="utf-8")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(broken))

    cli_locked = cli_load_org_locked_policy()
    assert cli_locked is not None
    assert cli_locked.org_policy_locked_failure is True
    assert cli_locked.mode.value == "offline"

    web_locked = web_load_org_locked_policy()
    assert web_locked is not None
    assert web_locked.org_policy_locked_failure is True
    assert web_locked.mode.value == "offline"

    cli_effective = resolve_cli_privacy_config(AppConfig(), privacy_mode="standard")
    assert cli_effective.org_policy_locked_failure is True
    assert cli_effective.mode.value == "offline"

    web_effective = resolve_effective_privacy_config(None, require_enabled=True)
    assert web_effective.org_policy_locked_failure is True
    assert web_effective.mode.value == "offline"

    work_root, _store = _seed(tmp_path)
    prepared = prepare_job_privacy(
        work_root, JOB_ID, policy_overrides={"mode": "standard"}
    )
    assert prepared["privacy_mode"] == "offline"
    assert prepared["decision"] == "BLOCK"


def test_r1_p0_2_cli_check_vlm_honors_org_lock_without_cli_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from video_scribe.cli import app

    org = tmp_path / "org_offline.yaml"
    org.write_text("privacy:\n  enabled: true\n  mode: offline\n", encoding="utf-8")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(org))

    called_direct = False

    def _forbid_direct(*_args: object, **_kwargs: object) -> object:
        nonlocal called_direct
        called_direct = True
        raise AssertionError("check_vlm_endpoint must not run when org lock is active")

    monkeypatch.setattr("video_scribe.cli.check_vlm_endpoint", _forbid_direct)
    result = CliRunner().invoke(
        app,
        ["check-vlm", "--base-url", "https://api.example.invalid/v1", "--model", "m", "--json"],
    )
    assert not called_direct
    assert result.exit_code in {11, 12}
    assert "OFFLINE_MODE" in result.stdout


def test_r1_p1_1_corporate_proxy_skips_direct_cloud_dns_and_disables_trust_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from video_scribe.config import PrivacyConfig, PrivacyProxyTrustConfig
    from video_scribe.privacy.gateway import (
        PrivacyGateway,
        build_mock_json_response,
        create_mock_sync_transport,
    )
    from video_scribe.schemas.privacy import (
        ApprovedDestination,
        DestinationTrustClass,
        PrivacyMode,
        RequestPurpose,
    )
    from video_scribe.state.store import JobStore

    dns_calls: list[str] = []

    def _dns(host: str, _port: int) -> list[str]:
        dns_calls.append(host)
        if host == "proxy.corp.internal":
            return ["10.20.30.40"]
        raise OSError(f"air-gapped host cannot resolve external domain {host}")

    cfg = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STRICT,
        approved_destinations=[
            ApprovedDestination(
                destination_id="cloud-1",
                trust_class=DestinationTrustClass.APPROVED_CLOUD,
                scheme="https",
                host="api.cloud.example",
                path_prefix="/v1",
                allowed_models=("gpt-4o",),
                allowed_purposes=(RequestPurpose.ENDPOINT_PROBE,),
                require_tls=True,
            )
        ],
        proxy=PrivacyProxyTrustConfig(
            mode="corporate_explicit",
            proxy_url="https://proxy.corp.internal:8443",
            require_tls_proxy=True,
            allowed_proxy_hosts=["proxy.corp.internal"],
        ),
    )
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "gw"),
        config=cfg,
        dns_resolver=_dns,
        inner_transport=create_mock_sync_transport(
            lambda _req: build_mock_json_response(200, {"data": []})
        ),
    )
    resp = gateway.probe(
        "https://api.cloud.example/v1/models",
        model_id="gpt-4o",
        destination_id="cloud-1",
    )
    assert resp.status_code == 200
    assert dns_calls == ["proxy.corp.internal"]

    # Direct transport pools must always enforce trust_env=False
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    direct_gw = PrivacyGateway(store=JobStore(tmp_path / "direct"), config=PrivacyConfig())
    try:
        direct_sync = direct_gw._transport_for_spec(None)
        direct_probe = direct_gw._build_probe_transport(None)
        direct_async = direct_gw._async_transport_for_spec(None)
        assert getattr(direct_sync, "_pool", None) is not None
        assert "Proxy" not in type(getattr(direct_sync, "_pool", None)).__name__
        assert "Proxy" not in type(getattr(direct_probe, "_pool", None)).__name__
        assert "Proxy" not in type(getattr(direct_async, "_pool", None)).__name__
        direct_probe.close()
    finally:
        direct_gw.close()


def test_r1_p1_2_retention_corrupt_org_lock_keeps_audit_without_shrinking_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from video_scribe.config import PrivacyConfig, PrivacyRetentionConfig
    from video_scribe.privacy.retention import run_job_retention_cleanup

    work_root, store = _seed(tmp_path)
    job_dir = work_root / JOB_ID
    policy = PrivacyConfig(
        retention=PrivacyRetentionConfig(
            z0_retention_days=90,
            z1_retention_days=60,
            keep_audit_events=False,
        )
    )
    store.upsert_privacy_job(
        JOB_ID,
        privacy_mode="strict",
        state="CANDIDATE_READY",
        source_classification="internal_authorized",
        policy_fingerprint="f" * 64,
        policy_snapshot=policy.model_dump(mode="json"),
    )
    store.append_privacy_audit_event(
        job_id=JOB_ID, event_type="INSPECT", policy_fingerprint="f" * 64
    )
    broken = tmp_path / "broken_org.yaml"
    broken.write_text("privacy: [corrupt]\n", encoding="utf-8")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(broken))

    now = datetime.now(UTC) + timedelta(days=45)
    report = run_job_retention_cleanup(
        job_dir,
        zone="all",
        dry_run=False,
        force=False,
        clock=lambda: now,
        effective_privacy=policy,
    )
    # 45 days < 90/60 caller window -> must NOT be shrunk to 30/7 and purged
    assert report.z0.retention_days == 90
    assert report.z1.retention_days == 60
    assert report.z0.eligible is False
    assert report.z1.eligible is False
    # Audit events MUST be preserved on corrupt org lock
    assert report.audit_events_deleted == 0
    assert len(store.list_privacy_audit_events(JOB_ID)) >= 1


def test_r1_p1_3_studio_prepare_wires_watermark_attenuation_override() -> None:
    from video_scribe.web import STUDIO_TEMPLATE_PATH

    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    idx = html.index("async function preparePrivacy()")
    body = html[idx : idx + 800]
    assert "privacyWatermarkSelect" in body
    assert "watermark_attenuation" in body
    assert "policy_overrides" in body

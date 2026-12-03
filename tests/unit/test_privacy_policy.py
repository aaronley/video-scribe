"""Privacy policy engine, config merge, org lock, and destination normalization."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import video_scribe.config as config_module
from video_scribe.config import (
    PrivacyAuditConfig,
    PrivacyChecksConfig,
    PrivacyConfig,
    PrivacyPseudonymizationConfig,
    PrivacyRetentionConfig,
    load_config,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.privacy.models import PrivacyPolicyError
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)

NOW = datetime.now(UTC)


def _dest(**overrides) -> ApprovedDestination:
    payload = {
        "destination_id": "cloud1",
        "trust_class": DestinationTrustClass.APPROVED_CLOUD,
        "scheme": "https",
        "host": "api.example.com",
        "path_prefix": "/v1",
        "allowed_models": ("gpt-x",),
        "allowed_purposes": (
            RequestPurpose.RECOGNIZE_BATCH,
            RequestPurpose.BOUNDARY_ARBITER,
            RequestPurpose.ENDPOINT_PROBE,
        ),
        "require_tls": True,
    }
    payload.update(overrides)
    return ApprovedDestination(**payload)


def _local_dest(**overrides) -> ApprovedDestination:
    payload = {
        "destination_id": "sidecar1",
        "trust_class": DestinationTrustClass.LOCAL_TRUSTED_RUNTIME,
        "scheme": "http",
        "host": "127.0.0.1",
        "port": 8080,
        "path_prefix": "/",
        "require_tls": False,
    }
    payload.update(overrides)
    return ApprovedDestination(**payload)


def _config(**overrides) -> PrivacyConfig:
    values = {"approved_destinations": [_dest()], "mode": PrivacyMode.STRICT}
    values.update(overrides)
    return PrivacyConfig.strict_default().model_copy(update=values)


def _auth(**overrides) -> AuthorizationRecord:
    payload = {
        "authorization_id": "auth1",
        "job_id": "job1",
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


def _finding(category: MarkCategory, **overrides) -> PrivacyFinding:
    payload = {
        "finding_id": f"f-{category.value}",
        "source": SourceRef(job_id="job1", source_id="src1"),
        "category": category,
        "detector_id": "tests",
        "detector_version": "1",
        "bbox_norm": NormBBox(x1=0.1, y1=0.1, x2=0.3, y2=0.3),
    }
    payload.update(overrides)
    return PrivacyFinding(**payload)


# ---------------------------------------------------------------- config surface
def test_privacy_defaults_are_disabled_and_strict_default_is_fail_closed():
    default = PrivacyConfig()
    assert default.enabled is False
    assert default.mode == PrivacyMode.STANDARD
    assert load_config().privacy.enabled is False

    strict = PrivacyConfig.strict_default()
    assert strict.enabled is True
    assert strict.mode == PrivacyMode.STRICT
    assert strict.default_decision == PrivacyDecision.LOCAL_ONLY
    assert strict.fail_closed is True
    assert strict.require_authorization is True
    assert strict.require_independent_validation is True
    assert strict.allow_original_upload is False
    assert strict.allow_raw_audio_upload is False
    assert strict.allow_external_tools is False
    assert strict.allow_unapproved_destinations is False
    assert strict.approved_destinations == []


def test_repo_privacy_default_yaml_matches_strict_contract():
    path = Path(__file__).resolve().parents[2] / "config" / "privacy_default.yaml"
    config = load_config(privacy_policy_path=path).privacy
    assert config.enabled is True
    assert config.mode == PrivacyMode.STRICT
    assert config.default_decision == PrivacyDecision.LOCAL_ONLY
    assert config.fail_closed is True
    assert config.require_authorization is True
    assert config.require_independent_validation is True
    assert config.allow_original_upload is False
    assert config.allow_raw_audio_upload is False
    assert config.allow_external_tools is False
    assert config.allow_unapproved_destinations is False
    assert config.approved_destinations == []


def test_policy_fingerprint_is_deterministic_and_mode_sensitive():
    first = PrivacyPolicyEngine(_config())
    second = PrivacyPolicyEngine(_config())
    assert first.policy_fingerprint == second.policy_fingerprint
    assert len(first.policy_fingerprint) == 64
    assert first.policy_fingerprint == first.policy_fingerprint.lower()
    offline = PrivacyPolicyEngine(_config(mode=PrivacyMode.OFFLINE))
    assert offline.policy_fingerprint != first.policy_fingerprint


# ---------------------------------------------------------------- evaluate_findings
def test_offline_blocks_everything():
    engine = PrivacyPolicyEngine(_config(mode=PrivacyMode.OFFLINE))
    result = engine.evaluate_findings(
        (),
        source_classification=SourceClassification.PUBLIC,
        authorization=_auth(),
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="cloud1",
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.OFFLINE_MODE in result.reason_codes


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        (MarkCategory.PROTECTED, PrivacyDecision.BLOCK),
        (MarkCategory.SECRET_BODY, PrivacyDecision.BLOCK),
        (MarkCategory.UNKNOWN_MARK, PrivacyDecision.LOCAL_ONLY),
    ],
)
def test_restricted_mark_priority(category, expected):
    engine = PrivacyPolicyEngine(_config())
    result = engine.evaluate_findings(
        (_finding(category),),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(),
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="cloud1",
    )
    assert result.decision == expected


def test_credential_reason_blocks_and_unknown_source_is_local_only():
    engine = PrivacyPolicyEngine(_config())
    credential = _finding(
        MarkCategory.CODE_ID, policy_reason=ReasonCode.CREDENTIAL_DETECTED
    )
    result = engine.evaluate_findings(
        (credential,),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(allowed_categories=(MarkCategory.CODE_ID,)),
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="cloud1",
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in result.reason_codes

    unknown = engine.evaluate_findings(
        (),
        source_classification=SourceClassification.UNKNOWN,
        authorization=None,
    )
    assert unknown.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN in unknown.reason_codes
    assert ReasonCode.AUTHORIZATION_MISSING in unknown.reason_codes


def test_authorization_lifecycle_and_scope_checks():
    engine = PrivacyPolicyEngine(_config())
    assert (
        engine.evaluate_findings(
            (),
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            authorization=None,
        ).decision
        == PrivacyDecision.LOCAL_ONLY
    )
    revoked = engine.evaluate_findings(
        (),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(revoked_at_utc=NOW.isoformat(timespec="seconds")),
    )
    assert revoked.decision == PrivacyDecision.BLOCK
    assert ReasonCode.AUTHORIZATION_REVOKED in revoked.reason_codes

    expired = engine.evaluate_findings(
        (),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(
            issued_at_utc=(NOW - timedelta(days=2)).isoformat(timespec="seconds"),
            expires_at_utc=(NOW - timedelta(days=1)).isoformat(timespec="seconds"),
        ),
    )
    assert expired.decision == PrivacyDecision.REVIEW
    assert ReasonCode.APPROVAL_EXPIRED in expired.reason_codes

    wrong_destination = engine.evaluate_findings(
        (),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(),
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="other",
    )
    assert wrong_destination.decision == PrivacyDecision.REVIEW
    assert ReasonCode.UNAPPROVED_DESTINATION in wrong_destination.reason_codes

    valid = engine.evaluate_findings(
        (),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(),
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="cloud1",
    )
    assert valid.decision == PrivacyDecision.ALLOW
    assert valid.reason_codes == ()


def test_user_confirmed_cannot_authorize_restricted_sources_or_marks():
    with pytest.raises(ValueError, match="user_confirmed"):
        _auth(
            grantor_role="user_confirmed",
            source_classification=SourceClassification.UNKNOWN,
        )
    with pytest.raises(ValueError, match="user_confirmed"):
        _auth(
            grantor_role="user_confirmed",
            allowed_categories=(MarkCategory.PROTECTED,),
        )


# ---------------------------------------------------------------- destinations
def test_destination_normalization_and_whitelist():
    engine = PrivacyPolicyEngine(_config())
    url, dest = engine.normalize_and_check_destination(
        "https://API.example.com/v1/chat/completions",
        model_id="gpt-x",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="cloud1",
    )
    assert url == "https://api.example.com/v1/chat/completions"
    assert dest.destination_id == "cloud1"

    for bad in (
        "https://user:pass@api.example.com/v1/chat",
        "https://api.example.com/v1/chat?x=1",
        "https://api.example.com/v1/chat#frag",
        "https://api.example.com//v1/chat",
        "https://api.example.com/v1/../evil",
        "ftp://api.example.com/v1/chat",
    ):
        with pytest.raises(PrivacyPolicyError):
            engine.normalize_and_check_destination(
                bad,
                model_id="gpt-x",
                purpose=RequestPurpose.RECOGNIZE_BATCH,
                destination_id="cloud1",
            )

    with pytest.raises(PrivacyPolicyError):
        engine.normalize_and_check_destination(
            "https://api.example.com/v2/chat",
            model_id="gpt-x",
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            destination_id="cloud1",
        )
    with pytest.raises(PrivacyPolicyError):
        engine.normalize_and_check_destination(
            "https://api.example.com/v1/chat",
            model_id="not-approved",
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            destination_id="cloud1",
        )
    with pytest.raises(PrivacyPolicyError):
        engine.normalize_and_check_destination(
            "https://api.example.com/v1/chat",
            model_id="gpt-x",
            purpose=RequestPurpose.AUDIO_ASR,
            destination_id="cloud1",
        )


def test_offline_only_permits_local_trusted_runtime():
    engine = PrivacyPolicyEngine(
        _config(
            mode=PrivacyMode.OFFLINE,
            approved_destinations=[_local_dest(), _dest()],
        )
    )
    with pytest.raises(PrivacyPolicyError) as exc:
        engine.normalize_and_check_destination(
            "https://api.example.com/v1/chat",
            model_id="gpt-x",
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            destination_id="cloud1",
        )
    assert ReasonCode.OFFLINE_MODE in exc.value.reason_codes
    url, dest = engine.normalize_and_check_destination(
        "http://127.0.0.1:8080/v1/recognize",
        model_id="local",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id="sidecar1",
    )
    assert url == "http://127.0.0.1:8080/v1/recognize"
    assert dest.trust_class == DestinationTrustClass.LOCAL_TRUSTED_RUNTIME


def test_merge_tightens_modes_booleans_and_intersects_destinations():
    cloud = _dest()
    permissive = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        default_decision=PrivacyDecision.ALLOW,
        allow_original_upload=True,
        allow_unapproved_destinations=True,
        approved_destinations=[cloud],
    )
    locked = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.OFFLINE,
        default_decision=PrivacyDecision.BLOCK,
        allow_original_upload=False,
        allow_unapproved_destinations=False,
        approved_destinations=[
            cloud.model_copy(
                update={
                    "allowed_models": ("gpt-x", "other-model"),
                    "require_tls": True,
                }
            )
        ],
    )
    merged = merge_privacy_configs([permissive, locked])
    assert merged.enabled is True
    assert merged.mode == PrivacyMode.OFFLINE
    assert merged.default_decision == PrivacyDecision.BLOCK
    assert merged.allow_original_upload is False
    assert merged.allow_unapproved_destinations is False
    assert len(merged.approved_destinations) == 1
    assert merged.approved_destinations[0].allowed_models == ("gpt-x",)

    disjoint = locked.model_copy(
        update={
            "approved_destinations": [
                cloud.model_copy(update={"destination_id": "different"})
            ]
        }
    )
    assert merge_privacy_configs([permissive, disjoint]).approved_destinations == []


def test_merge_drops_destination_when_model_or_purpose_intersection_is_empty():
    base = PrivacyConfig(approved_destinations=[_dest()])
    other_model = PrivacyConfig(
        approved_destinations=[_dest(allowed_models=("a-model",))]
    )
    base_model = PrivacyConfig(
        approved_destinations=[_dest(allowed_models=("b-model",))]
    )
    assert merge_privacy_configs([base_model, other_model]).approved_destinations == []

    other_purpose = PrivacyConfig(
        approved_destinations=[_dest(allowed_purposes=(RequestPurpose.AUDIO_ASR,))]
    )
    base_purpose = PrivacyConfig(
        approved_destinations=[
            _dest(allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,))
        ]
    )
    assert (
        merge_privacy_configs([base_purpose, other_purpose]).approved_destinations == []
    )
    assert base.approved_destinations


def test_nested_privacy_configs_forbid_unknown_fields():
    classes = (
        PrivacyChecksConfig,
        PrivacyPseudonymizationConfig,
        PrivacyAuditConfig,
        PrivacyRetentionConfig,
        PrivacyConfig,
    )
    for model in classes:
        with pytest.raises(ValidationError):
            model.model_validate({"typoed_field": True})


def test_org_policy_omitted_fields_are_tightened_not_skipped():
    cloud = _dest()
    effective = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        default_decision=PrivacyDecision.ALLOW,
        fail_closed=False,
        require_authorization=False,
        require_independent_validation=False,
        allow_original_upload=True,
        allow_raw_audio_upload=True,
        allow_external_tools=True,
        allow_unapproved_destinations=True,
        approved_destinations=[cloud],
        checks=PrivacyChecksConfig(
            credentials=False,
            protected_marks=False,
            metadata=False,
            local_paths=False,
            canaries=False,
            embedded_images=False,
            raw_audio=False,
        ),
        pseudonymization=PrivacyPseudonymizationConfig(
            enabled=False,
            allow_persistent=True,
            mapping_local_only=False,
            encrypt_at_rest=False,
        ),
        audit=PrivacyAuditConfig(enabled=False, include_raw_content=True),
        retention=PrivacyRetentionConfig(
            z0_retention_days=10, z1_retention_days=3, keep_audit_events=False
        ),
    )
    locked = PrivacyConfig(
        mode=PrivacyMode.OFFLINE, default_decision=PrivacyDecision.BLOCK
    )
    tightened = tighten_with_org_policy(effective, locked)

    assert tightened.enabled is True
    assert tightened.mode == PrivacyMode.OFFLINE
    assert tightened.default_decision == PrivacyDecision.BLOCK
    assert tightened.fail_closed is True
    assert tightened.require_authorization is True
    assert tightened.require_independent_validation is True
    for allow_field in (
        "allow_original_upload",
        "allow_raw_audio_upload",
        "allow_external_tools",
        "allow_unapproved_destinations",
    ):
        assert getattr(tightened, allow_field) is False
    assert tightened.approved_destinations == []
    assert all(
        value
        for value in tightened.checks.model_dump().values()
    )
    assert tightened.pseudonymization.mapping_local_only is True
    assert tightened.pseudonymization.encrypt_at_rest is True
    assert tightened.pseudonymization.allow_persistent is False
    assert tightened.audit.include_raw_content is False
    assert tightened.retention.z0_retention_days == 10
    assert tightened.retention.z1_retention_days == 3
    assert tightened.retention.keep_audit_events is True


def test_org_policy_unknown_field_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    broken = _write_policy(
        tmp_path / "org-unknown.yaml",
        "enabled: true\nallow_original_upload: true\ntypoed_field: true\n",
    )
    cfg = load_config(org_policy_path=broken).privacy
    assert cfg.org_policy_locked_failure is True
    assert cfg.mode == PrivacyMode.OFFLINE
    assert cfg.default_decision == PrivacyDecision.BLOCK
    assert cfg.allow_original_upload is False


# ---------------------------------------------------------------- org lock
def _write_policy(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_org_policy_outranks_cli_and_cannot_be_loosened(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.setattr(
        config_module, "org_policy_readonly_path", lambda: tmp_path / "absent.yaml"
    )
    org = _write_policy(
        tmp_path / "org.yaml",
        "enabled: true\nmode: offline\ndefault_decision: BLOCK\nallow_original_upload: false\n",
    )
    cfg = load_config(
        privacy_overrides={"enabled": True, "mode": "standard", "allow_original_upload": True},
        org_policy_path=org,
    ).privacy
    assert cfg.enabled is True
    assert cfg.mode == PrivacyMode.OFFLINE
    assert cfg.default_decision == PrivacyDecision.BLOCK
    assert cfg.allow_original_upload is False


def test_corrupt_explicit_org_policy_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    broken = _write_policy(tmp_path / "broken.yaml", "approved_destinations: not-a-list\n")
    cfg = load_config(org_policy_path=broken).privacy
    assert cfg.enabled is True
    assert cfg.mode == PrivacyMode.OFFLINE
    assert cfg.default_decision == PrivacyDecision.BLOCK
    assert cfg.fail_closed is True
    assert cfg.approved_destinations == []
    assert cfg.org_policy_locked_failure is True

    missing = load_config(org_policy_path=tmp_path / "missing.yaml").privacy
    assert missing.org_policy_locked_failure is True
    assert missing.mode == PrivacyMode.OFFLINE


def test_org_policy_env_var_is_read_from_os_environ_only(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.setattr(
        config_module, "org_policy_readonly_path", lambda: tmp_path / "absent.yaml"
    )
    org = _write_policy(tmp_path / "env-org.yaml", "enabled: true\nmode: strict\n")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(org))
    assert load_config().privacy.mode == PrivacyMode.STRICT

    # A `.env` file must never inject the reserved org policy variable.
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH")
    monkeypatch.chdir(tmp_path)
    _write_policy(
        tmp_path / ".env",
        f"VIDEO_SCRIBE_ORG_POLICY_PATH={tmp_path / 'broken.yaml'}\n",
    )
    assert load_config().privacy.enabled is False
    assert load_config().privacy.org_policy_locked_failure is False


def test_recognition_cache_v1_unchanged_and_v2_binds_privacy(tmp_path):
    from video_scribe.config import RecognitionConfig
    from video_scribe.privacy.models import PrivacyContext, PrivacyPolicyError
    from video_scribe.recognition.batcher import (
        BatchRecognizer,
        compute_recognition_cache_fingerprint,
    )
    from video_scribe.state.store import JobStore

    config = RecognitionConfig()
    legacy = compute_recognition_cache_fingerprint(config)
    assert legacy.startswith("v1:")
    disabled = PrivacyContext(
        enabled=False, mode=PrivacyMode.STANDARD, policy_fingerprint=""
    )
    assert compute_recognition_cache_fingerprint(config, privacy_context=disabled) == legacy

    enabled = PrivacyContext(
        enabled=True, mode=PrivacyMode.STRICT, policy_fingerprint="a" * 64
    )
    privacy_v2 = compute_recognition_cache_fingerprint(config, privacy_context=enabled)
    assert privacy_v2.startswith("v2:")
    assert privacy_v2 != legacy
    other = PrivacyContext(
        enabled=True, mode=PrivacyMode.STRICT, policy_fingerprint="b" * 64
    )
    assert compute_recognition_cache_fingerprint(config, privacy_context=other) != privacy_v2

    with pytest.raises(PrivacyPolicyError):
        compute_recognition_cache_fingerprint(
            config,
            privacy_context=PrivacyContext(
                enabled=True, mode=PrivacyMode.STRICT, policy_fingerprint=""
            ),
        )
    with pytest.raises(PrivacyPolicyError):
        BatchRecognizer(
            backend=object(),
            store=JobStore(tmp_path / "job"),
            config=config,
            privacy_enabled=True,
        )
    with pytest.raises(PrivacyPolicyError):
        BatchRecognizer(
            backend=object(),
            store=JobStore(tmp_path / "job"),
            config=config,
            privacy_context=PrivacyContext(
                enabled=False, mode=PrivacyMode.STANDARD, policy_fingerprint=""
            ),
            privacy_enabled=True,
        )

    # A caller-supplied legacy or forged fingerprint must never bypass v2
    # cache isolation while privacy is enabled (P1-5).
    with pytest.raises(PrivacyPolicyError):
        BatchRecognizer(
            backend=object(),
            store=JobStore(tmp_path / "job"),
            config=config,
            privacy_context=enabled,
            cache_fingerprint=legacy,
        )
    with pytest.raises(PrivacyPolicyError):
        BatchRecognizer(
            backend=object(),
            store=JobStore(tmp_path / "job"),
            config=config,
            privacy_context=enabled,
            cache_fingerprint="v2:" + "f" * 32,
        )
    recognizer = BatchRecognizer(
        backend=object(),
        store=JobStore(tmp_path / "job"),
        config=config,
        privacy_context=enabled,
        cache_fingerprint=privacy_v2,
    )
    assert recognizer.cache_fingerprint == privacy_v2

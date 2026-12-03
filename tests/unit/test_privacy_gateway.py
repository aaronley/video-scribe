"""Unified Privacy Shield gateway: approvals, transports, DNS, retries, probes."""

from __future__ import annotations

import base64
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.gateway import (
    PrivacyGateway,
    PrivacyGuardedAsyncTransport,
    PrivacyGuardedTransport,
    create_passthrough_async_client,
    create_passthrough_sync_client,
)
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyGatewayError,
    PrivacyPolicyError,
    PrivacyValidationError,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    ValidationResult,
)
from video_scribe.state.store import JobStore

NOW = datetime.now(UTC)
PUBLIC_IP = "93.184.216.34"


def _cloud_dest() -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="cloud1",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host="api.example.com",
        path_prefix="/v1",
        allowed_models=("gpt-x",),
        allowed_purposes=(
            RequestPurpose.RECOGNIZE_BATCH,
            RequestPurpose.BOUNDARY_ARBITER,
            RequestPurpose.ENDPOINT_PROBE,
        ),
        require_tls=True,
    )


def _local_dest() -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="sidecar1",
        trust_class=DestinationTrustClass.LOCAL_TRUSTED_RUNTIME,
        scheme="http",
        host="127.0.0.1",
        port=8080,
        path_prefix="/",
        require_tls=False,
    )


def _config(
    *,
    destinations: tuple[ApprovedDestination, ...] | None = None,
    mode: PrivacyMode = PrivacyMode.STRICT,
) -> PrivacyConfig:
    return PrivacyConfig.strict_default().model_copy(
        update={
            "approved_destinations": list(destinations or (_cloud_dest(),)),
            "mode": mode,
        }
    )


def _auth(**overrides) -> AuthorizationRecord:
    payload = {
        "authorization_id": "auth1",
        "job_id": "job1",
        "source_classification": SourceClassification.INTERNAL_AUTHORIZED,
        "grantor_role": "owner",
        "allowed_categories": (MarkCategory.TEXT_ENTITY,),
        "allowed_purposes": (
            RequestPurpose.RECOGNIZE_BATCH,
            RequestPurpose.AUDIO_ASR,
        ),
        "allowed_destination_ids": ("cloud1", "sidecar1"),
        "issued_at_utc": (NOW - timedelta(minutes=1)).isoformat(timespec="seconds"),
        "expires_at_utc": (NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
    }
    payload.update(overrides)
    return AuthorizationRecord(**payload)


def _payload(
    engine: PrivacyPolicyEngine,
    *,
    body: bytes = b'{"prompt":"hello"}',
    destination_id: str = "cloud1",
    model_id: str = "gpt-x",
    purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
    url: str = "https://api.example.com/v1/chat",
) -> ImmutableOutboundPayload:
    normalized, _ = engine.normalize_and_check_destination(
        url, model_id=model_id, purpose=purpose, destination_id=destination_id
    )
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url=normalized,
        destination_id=destination_id,
        model_id=model_id,
        purpose=purpose,
        content_type="application/json",
        body_bytes=body,
        job_id="job1",
    )


def _resolver_public(host: str, port: int):
    return [PUBLIC_IP]


def _resolver_loopback(host: str, port: int):
    return ["127.0.0.1"]


def _setup(tmp_path, *, config: PrivacyConfig | None = None, resolver=_resolver_public):
    store = JobStore(tmp_path / "job")
    engine = PrivacyPolicyEngine(config or _config())
    validator = PrivacyValidator(engine)
    authorization = _auth()
    gateway = PrivacyGateway(
        store=store,
        policy_engine=engine,
        dns_resolver=resolver,
    )
    return store, engine, validator, authorization, gateway


def _approved(engine, validator, gateway, authorization):
    payload = _payload(engine)
    validation = validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert validation.decision.value == "ALLOW"
    approval = gateway.issue_approval(payload, validation, authorization)
    return payload, approval


def test_validation_and_approval_require_allow(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    payload = _payload(engine)
    blocked = validator.validate_candidate_request(
        ImmutableOutboundPayload(
            method=payload.method,
            normalized_url=payload.normalized_url,
            destination_id=payload.destination_id,
            model_id=payload.model_id,
            purpose=payload.purpose,
            content_type=payload.content_type,
            body_bytes=b'{"prompt":"sk-live-abcdefgh12345678"}',
            job_id="job1",
        ),
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert blocked.decision.value == "BLOCK"
    with pytest.raises(PrivacyValidationError):
        gateway.issue_approval(payload, blocked, authorization)


def test_successful_dispatch_commits_once_and_strips_extension(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    gateway.inner_transport = httpx.MockTransport(handler)
    gateway.bind_credential("cloud1", "Bearer token-123")
    payload, approval = _approved(engine, validator, gateway, authorization)

    response = gateway.dispatch_sync(payload, approval)
    assert response.status_code == 200
    assert len(seen) == 1
    assert "vs_privacy" not in seen[0].extensions
    assert seen[0].headers["authorization"] == "Bearer token-123"
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.COMMITTED
    events = {event["event_type"] for event in store.list_privacy_audit_events("job1")}
    assert {"APPROVE", "COMMITTED"} <= events


def test_replay_is_denied_before_second_wire_request(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    gateway.dispatch_sync(payload, approval)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.COMMITTED


def test_wire_payload_mismatch_blocks_and_preserves_issed_state(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    tampered = ImmutableOutboundPayload(
        method=payload.method,
        normalized_url=payload.normalized_url,
        destination_id=payload.destination_id,
        model_id=payload.model_id,
        purpose=payload.purpose,
        content_type=payload.content_type,
        body_bytes=b'{"prompt":"tampered"}',
        job_id=payload.job_id,
    )
    with pytest.raises(PrivacyGatewayError, match="digest"):
        gateway.dispatch_sync(tampered, approval)
    assert calls == []
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.ISSUED


def test_unknown_outcome_is_recorded_and_never_retried(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadError("network died after write")

    gateway.inner_transport = httpx.MockTransport(handler)
    payload, approval = _approved(engine, validator, gateway, authorization)
    with pytest.raises(PrivacyGatewayError, match="unknown"):
        gateway.dispatch_sync(payload, approval)
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME
    events = [event["event_type"] for event in store.list_privacy_audit_events("job1")]
    assert events.count("UNKNOWN_REQUEST_OUTCOME") == 1


def test_retryable_503_is_reissued_and_committed(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    gateway.max_retries = 1
    statuses = iter([503, 200])
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(next(statuses), json={})

    gateway.inner_transport = httpx.MockTransport(handler)
    payload, first = _approved(engine, validator, gateway, authorization)
    response = gateway.dispatch_sync(payload, first)
    assert response.status_code == 200
    assert len(calls) == 2
    stored_first = store.load_privacy_approval(first.approval_id)
    assert stored_first is not None
    assert stored_first.dispatch_state == ApprovalDispatchState.DENIED
    events = [event["event_type"] for event in store.list_privacy_audit_events("job1")]
    assert events.count("APPROVE") == 2
    assert events.count("DENY") == 1
    assert events.count("COMMITTED") == 1


def test_non_retryable_400_commits_without_reissue(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(400, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    response = gateway.dispatch_sync(payload, approval)
    assert response.status_code == 400
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.COMMITTED


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "::ffff:127.0.0.1", "169.254.1.2"])
def test_approved_cloud_rejects_private_mapped_and_link_local(tmp_path, address):
    store, engine, validator, authorization, gateway = _setup(
        tmp_path, resolver=lambda host, port: [address]
    )
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert calls == []
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.ISSUED


def test_local_runtime_rejects_non_loopback_resolution(tmp_path):
    store = JobStore(tmp_path / "job")
    engine = PrivacyPolicyEngine(_config(destinations=(_local_dest(),)))
    validator = PrivacyValidator(engine)
    gateway = PrivacyGateway(
        store=store,
        policy_engine=engine,
        dns_resolver=lambda host, port: ["10.1.2.3"],
    )
    authorization = _auth()
    payload = _payload(
        engine,
        destination_id="sidecar1",
        model_id="local",
        url="http://127.0.0.1:8080/v1/recognize",
    )
    validation = validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    approval = gateway.issue_approval(payload, validation, authorization)
    with pytest.raises(PrivacyGatewayError, match="non-loopback"):
        gateway.dispatch_sync(payload, approval)


def test_offline_probe_makes_zero_requests_and_dispatch_is_refused(tmp_path):
    store = JobStore(tmp_path / "job")
    engine = PrivacyPolicyEngine(
        _config(destinations=(_local_dest(),), mode=PrivacyMode.OFFLINE)
    )
    calls: list[httpx.Request] = []
    gateway = PrivacyGateway(
        store=store,
        policy_engine=engine,
        dns_resolver=_resolver_loopback,
        inner_transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200, json={})
        ),
    )
    with pytest.raises(PrivacyGatewayError) as exc:
        gateway.probe("http://127.0.0.1:8080/health", destination_id="sidecar1")
    assert exc.value.reason_codes and exc.value.reason_codes[0].value == "OFFLINE_MODE"
    assert calls == []


def test_credentials_are_only_attached_to_the_bound_endpoint(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    seen: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(200, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    response = gateway.dispatch_sync(
        payload, approval, headers={"Authorization": "Bearer caller-supplied"}
    )
    assert response.status_code == 200
    assert "authorization" not in seen[0].headers


def test_probe_uses_bound_credential_and_returns_response(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    seen: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(200, json={"data": []})
    )
    gateway.bind_credential("cloud1", "Bearer probe-token")
    response = gateway.probe(
        "https://api.example.com/v1/models",
        model_id="gpt-x",
        destination_id="cloud1",
    )
    assert response.status_code == 200
    assert seen[0].method == "GET"
    assert seen[0].headers["authorization"] == "Bearer probe-token"


def test_tampered_approval_mac_is_rejected(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    store.save_privacy_approval(approval.model_copy(update={"mac_hex": "0" * 64}))
    with pytest.raises(PrivacyGatewayError, match="MAC"):
        gateway.dispatch_sync(payload, approval)
    assert calls == []


def test_revoked_authorization_and_expired_approval_are_rejected(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={})
    )
    payload, approval = _approved(engine, validator, gateway, authorization)
    store.revoke_privacy_authorization(authorization.authorization_id)
    with pytest.raises(PrivacyGatewayError, match="revoked"):
        gateway.dispatch_sync(payload, approval)
    assert calls == []

    store, engine, validator, authorization, gateway = _setup(tmp_path / "expiry")
    clock_time = [NOW]
    engine_clock = PrivacyPolicyEngine(_config(), clock=lambda: clock_time[0])
    validator2 = PrivacyValidator(engine_clock)
    gateway2 = PrivacyGateway(
        store=store,
        policy_engine=engine_clock,
        dns_resolver=_resolver_public,
        clock=lambda: clock_time[0],
        inner_transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={})
        ),
    )
    payload2, approval2 = _approved(engine_clock, validator2, gateway2, authorization)
    clock_time[0] = NOW + timedelta(minutes=10)
    with pytest.raises(PrivacyGatewayError, match="expired"):
        gateway2.dispatch_sync(payload2, approval2)
    stored = store.load_privacy_approval(approval2.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.EXPIRED


async def test_async_dispatch_commits(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    gateway.inner_async_transport = httpx.MockTransport(handler)
    payload, approval = _approved(engine, validator, gateway, authorization)
    response = await gateway.dispatch_async(payload, approval)
    assert response.status_code == 200
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.COMMITTED


def test_passthrough_clients_hard_lock_network_flags():
    sync_client = create_passthrough_sync_client()
    async_client = create_passthrough_async_client()
    try:
        assert sync_client.follow_redirects is False
        assert async_client.follow_redirects is False
    finally:
        sync_client.close()
        import asyncio

        asyncio.run(async_client.aclose())


def test_guarded_client_rejects_request_without_approval(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    client = gateway.create_sync_client()
    try:
        request = client.build_request("POST", "https://api.example.com/v1/chat", content=b"{}")
        transport = PrivacyGuardedTransport(gateway)
        with pytest.raises(PrivacyGatewayError, match="vs_privacy"):
            transport.handle_request(request)
    finally:
        client.close()


def test_keystore_rejects_key_file_inside_work_dir(tmp_path):
    with pytest.raises(Exception, match="work directory"):
        LocalKeyProvider(
            key_file_path=tmp_path / "work" / "key.hex",
            work_dir=tmp_path / "work",
        )


def test_validation_result_is_bound_to_payload_and_policy(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    payload = _payload(engine)
    validation = validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert isinstance(validation, ValidationResult)
    assert validation.request_sha256 == payload.request_sha256
    assert validation.policy_fingerprint == engine.policy_fingerprint


def test_keystore_file_mac_roundtrip_and_persistence(tmp_path):
    fields = {
        "approval_id": "a1",
        "job_id": "job1",
        "purpose": "recognize_batch",
        "destination_id": "cloud1",
        "model_id": "gpt-x",
        "request_sha256": "1" * 64,
        "policy_fingerprint": "2" * 64,
        "authorization_id": "auth1",
        "validation_id": "val1",
        "issued_at_utc": "2026-01-01T00:00:00+00:00",
        "expires_at_utc": "2026-01-01T00:05:00+00:00",
    }
    key_path = tmp_path / "keys" / "approval-mac.hex"
    provider = LocalKeyProvider(
        key_file_path=key_path, work_dir=tmp_path / "job", prefer_keyring=False
    )
    assert provider.is_persistent is True
    mac = provider.compute_approval_mac(fields)
    assert provider.verify_approval_mac({**fields, "mac_hex": mac}) is True
    assert provider.verify_approval_mac({**fields, "mac_hex": "0" * 64}) is False
    reopened = LocalKeyProvider(key_file_path=key_path, prefer_keyring=False)
    assert reopened.compute_approval_mac(fields) == mac


def test_keystore_require_persistent_without_storage_fails_closed(tmp_path, monkeypatch):
    from video_scribe.privacy.keystore import KEY_FILE_ENV_VAR
    from video_scribe.privacy.models import PrivacyKeystoreError

    monkeypatch.delenv(KEY_FILE_ENV_VAR, raising=False)
    with pytest.raises(PrivacyKeystoreError):
        LocalKeyProvider(
            prefer_keyring=False,
            require_persistent=True,
            work_dir=tmp_path / "job",
        )


def test_keystore_rejects_key_file_next_to_state_db(tmp_path):
    from video_scribe.privacy.models import PrivacyKeystoreError

    with pytest.raises(PrivacyKeystoreError, match="state.db"):
        LocalKeyProvider(
            key_file_path=tmp_path / "job" / "approval-mac.hex",
            state_db_path=tmp_path / "job" / "state.db",
            prefer_keyring=False,
        )


# ---------------------------------------------------------------- red-team regressions
def _png_with_comment() -> str:
    metadata = PngInfo()
    metadata.add_text("Comment", "internal metadata")
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1), (255, 255, 255)).save(
        buffer, format="PNG", pnginfo=metadata
    )
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _clean_png() -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1), (255, 255, 255)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _validate_json(engine, validator, authorization, body: dict) -> ValidationResult:
    payload = _payload(engine, body=json.dumps(body).encode("utf-8"))
    return validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )


def test_unknown_content_type_blocks_and_scans_raw_body(tmp_path):
    _store, engine, validator, authorization, _gateway = _setup(tmp_path)
    payload = replace(
        _payload(engine),
        content_type="application/octet-stream",
        body_bytes=b"raw prefix sk-ABCDEFGHIJKLMNOP raw suffix",
    )
    result = validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.UNSUPPORTED_FORMAT in result.reason_codes
    assert ReasonCode.CREDENTIAL_DETECTED in result.reason_codes

    empty = validator.validate_candidate_request(
        replace(payload, body_bytes=b""),
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert empty.decision == PrivacyDecision.BLOCK
    assert ReasonCode.UNSUPPORTED_FORMAT in empty.reason_codes


def test_uppercase_data_image_and_bare_base64_images_are_rechecked(tmp_path):
    _store, engine, validator, authorization, _gateway = _setup(tmp_path)
    encoded = _png_with_comment()

    cases = (
        {"prompt": f"DATA:IMAGE/PNG;BASE64,{encoded}"},
        {"image_base64": encoded},
        {"frame_base64": encoded},
        {"frame": encoded},
    )
    for body in cases:
        result = _validate_json(engine, validator, authorization, body)
        assert result.decision == PrivacyDecision.BLOCK, body.keys()
        assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes

    clean_uri = f"data:image/png;base64,{_clean_png()}"
    clean = _validate_json(engine, validator, authorization, {"image_data": clean_uri})
    assert clean.decision == PrivacyDecision.ALLOW
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT not in clean.reason_codes


def test_unknown_source_never_allows_even_for_powerful_grantors(tmp_path):
    _store, engine, validator, _authorization, _gateway = _setup(tmp_path)
    payload = _payload(engine)
    for role in ("owner", "org_admin", "user_confirmed"):
        result = validator.validate_candidate_request(
            payload,
            authorization=_auth(grantor_role=role),
            source_classification=SourceClassification.UNKNOWN,
        )
        assert result.decision != PrivacyDecision.ALLOW
        assert ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN in result.reason_codes


def _multipart_body(
    *, filename: str | None = "audio.wav", prompt: str = "hello"
) -> bytes:
    boundary = "BOUNDARY42"
    file_part = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"'
    )
    if filename is not None:
        file_part += f'; filename = "{filename}"'
    file_part += "\r\nContent-Type: audio/wav\r\n\r\nRIFF...."
    return (
        file_part
        + f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"prompt\""
        + f"\r\n\r\n{prompt}\r\n--{boundary}--\r\n"
    ).encode("utf-8")


def _audio_payload(engine, body: bytes) -> ImmutableOutboundPayload:
    payload = _payload(
        engine,
        destination_id="sidecar1",
        model_id="local",
        purpose=RequestPurpose.AUDIO_ASR,
        url="http://127.0.0.1:8080/v1/transcribe",
    )
    return replace(
        payload,
        content_type="multipart/form-data; boundary=BOUNDARY42",
        body_bytes=body,
    )


def _audio_setup(tmp_path):
    config = _config(destinations=(_local_dest(),)).model_copy(
        update={"allow_raw_audio_upload": True}
    )
    return _setup(tmp_path, config=config)


def test_multipart_audio_parses_spaced_filename_and_scans_text_parts(tmp_path):
    _store, engine, validator, authorization, _gateway = _audio_setup(tmp_path)

    clean = validator.validate_candidate_request(
        _audio_payload(engine, _multipart_body()),
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert clean.decision == PrivacyDecision.ALLOW, clean.reason_codes

    secret_prompt = validator.validate_candidate_request(
        _audio_payload(
            engine,
            _multipart_body(prompt="sk-ABCDEFGHIJKLMNOP"),
        ),
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert secret_prompt.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in secret_prompt.reason_codes

    original_name = validator.validate_candidate_request(
        _audio_payload(engine, _multipart_body(filename="original-video.mp4")),
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert original_name.decision == PrivacyDecision.BLOCK


class _TamperedStream(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"prompt":"tampered"}'


class _TamperedAsyncStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'{"prompt":"tampered"}'


def _request_for(payload, approval) -> httpx.Request:
    request = httpx.Request(
        payload.method,
        payload.normalized_url,
        headers={"content-type": payload.content_type},
        content=payload.body_bytes,
    )
    request.extensions["vs_privacy"] = {
        "approval_id": approval.approval_id,
        "dispatch_nonce": "nonce1",
    }
    return request


def test_sync_transport_authorizes_the_consumed_stream_not_cached_content(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    payload, approval = _approved(engine, validator, gateway, authorization)
    calls: list[httpx.Request] = []
    transport = PrivacyGuardedTransport(
        gateway,
        inner_transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(200, json={})
        ),
    )
    request = _request_for(payload, approval)
    request.stream = _TamperedStream()
    request._content = payload.body_bytes  # cached value differs from stream

    with pytest.raises(PrivacyGatewayError, match="digest"):
        transport.handle_request(request)
    assert calls == []
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.ISSUED


async def test_async_transport_authorizes_the_consumed_stream_not_cached_content(
    tmp_path,
):
    store, engine, validator, authorization, gateway = _setup(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    calls: list[httpx.Request] = []
    payload, approval = _approved(engine, validator, gateway, authorization)
    transport = PrivacyGuardedAsyncTransport(
        gateway, inner_transport=httpx.MockTransport(handler)
    )
    request = _request_for(payload, approval)
    request.stream = _TamperedAsyncStream()
    request._content = payload.body_bytes

    with pytest.raises(PrivacyGatewayError, match="digest"):
        await transport.handle_async_request(request)
    assert calls == []
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.ISSUED


def test_issue_approval_rejects_authorization_revoked_in_sqlite(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    payload = _payload(engine)
    validation = validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    gateway.issue_approval(payload, validation, authorization)
    store.revoke_privacy_authorization("auth1")

    with pytest.raises(PrivacyPolicyError, match="revoked"):
        gateway.issue_approval(payload, validation, authorization)


def test_retry_rejects_authorization_revoked_during_the_first_attempt(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    gateway.max_retries = 1
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        store.revoke_privacy_authorization("auth1")
        return httpx.Response(503, json={})

    gateway.inner_transport = httpx.MockTransport(handler)
    payload, approval = _approved(engine, validator, gateway, authorization)
    with pytest.raises(PrivacyPolicyError, match="revoked"):
        gateway.dispatch_sync(payload, approval)
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.DENIED


def test_retry_cannot_extend_an_expired_original_approval(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    gateway.max_retries = 1
    calls: list[httpx.Request] = []
    clock = [NOW]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        clock[0] = NOW + timedelta(minutes=10)
        return httpx.Response(503, json={})

    gateway.inner_transport = httpx.MockTransport(handler)
    payload, approval = _approved(engine, validator, gateway, authorization)
    gateway._clock = lambda: clock[0]
    with pytest.raises(PrivacyGatewayError, match="expired"):
        gateway.dispatch_sync(payload, approval)
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.DENIED


def test_retry_rejects_a_revoked_approval_record(tmp_path):
    store, engine, validator, authorization, gateway = _setup(tmp_path)
    gateway.max_retries = 1
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        store.revoke_job_approvals("job1")
        return httpx.Response(503, json={})

    gateway.inner_transport = httpx.MockTransport(handler)
    payload, approval = _approved(engine, validator, gateway, authorization)
    with pytest.raises(PrivacyGatewayError, match="terminal"):
        gateway.dispatch_sync(payload, approval)
    assert len(calls) == 1
    stored = store.load_privacy_approval(approval.approval_id)
    assert stored is not None
    assert stored.dispatch_state == ApprovalDispatchState.REVOKED

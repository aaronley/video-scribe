"""Adversarial H0 remediation regressions: pinning, rebinding, metadata, reuse, HTTP."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from video_scribe.config import PrivacyConfig
from video_scribe.pipeline_scan_extract import _privacy_view_shareability
from video_scribe.privacy.figure_reuse import (
    build_local_clean_stitch_kwargs,
    resolve_verified_z1_frame_paths,
)
from video_scribe.privacy.gateway import (
    _ACTIVE_PINNED_ROUTE,
    PrivacyGateway,
    _install_pinned_backend,
    _PinnedAsyncNetworkBackend,
    _PinnedRoute,
    _PinnedSyncNetworkBackend,
    _ResolvedProxySpec,
)
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyGatewayError,
    PrivacyKeystoreError,
    compute_manual_boxes_sha256,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine, _canonical_url
from video_scribe.privacy.pseudonymizer import EncryptedMappingStore
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    PrivacyDecision,
    PrivacyJobState,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
)
from video_scribe.state.store import JobStore
from video_scribe.web import WebStudioServer
from video_scribe.web.privacy_views import resolve_privacy_preview_image

ROOT = Path(__file__).resolve().parents[2]


class _PinnedHandler(BaseHTTPRequestHandler):
    """Tiny loopback endpoint proving the dial landed on the pinned address."""

    def do_GET(self) -> None:  # noqa: N802 - http.server contract
        body = b"pinned-ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return None


@contextmanager
def _loopback_server() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PinnedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _DriftHandler(BaseHTTPRequestHandler):
    """HTTP/1.1 keep-alive endpoint that labels the IP it was reached on."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - http.server contract
        self.server.hits = int(getattr(self.server, "hits", 0)) + 1
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            self.rfile.read(length)
        body = bytes(getattr(self.server, "label", b"unset"))
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args: object) -> None:
        return None


@contextmanager
def _dual_loopback_servers() -> Iterator[tuple[int, ThreadingHTTPServer, ThreadingHTTPServer]]:
    first = ThreadingHTTPServer(("127.0.0.1", 0), _DriftHandler)
    first.label = b"server-one"  # type: ignore[attr-defined]
    port = int(first.server_address[1])
    second = ThreadingHTTPServer(("127.0.0.2", port), _DriftHandler)
    second.label = b"server-two"  # type: ignore[attr-defined]
    threads = [
        threading.Thread(target=server.serve_forever, daemon=True)
        for server in (first, second)
    ]
    for thread in threads:
        thread.start()
    try:
        yield port, first, second
    finally:
        for server in (first, second):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)


def _config(destinations: tuple[ApprovedDestination, ...]) -> PrivacyConfig:
    return PrivacyConfig.strict_default().model_copy(
        update={
            "approved_destinations": list(destinations),
            "mode": PrivacyMode.STRICT,
        }
    )


def _local_destination(port: int) -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="pin_local",
        trust_class=DestinationTrustClass.LOCAL_TRUSTED_RUNTIME,
        scheme="http",
        host="pin-h0-test.invalid",
        port=port,
        path_prefix="/",
        require_tls=False,
    )


def _drift_destination(port: int) -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="drift_local",
        trust_class=DestinationTrustClass.LOCAL_TRUSTED_RUNTIME,
        scheme="http",
        host="drift-h0-test.invalid",
        port=port,
        path_prefix="/",
        require_tls=False,
    )


def _cloud_destination() -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="cloud_h0",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host="cloud-h0-test.invalid",
        path_prefix="/",
    )


def _gateway(
    tmp_path: Path,
    destinations: tuple[ApprovedDestination, ...],
    resolver: object,
) -> PrivacyGateway:
    return PrivacyGateway(
        store=JobStore(tmp_path / "job"),
        policy_engine=PrivacyPolicyEngine(_config(destinations)),
        dns_resolver=resolver,  # type: ignore[arg-type]
    )


def _png_bytes(color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_pinned_route_dials_validated_ip_once_and_ignores_dns(tmp_path: Path) -> None:
    with _loopback_server() as port:
        calls: list[tuple[str, int]] = []

        def resolver(host: str, resolved_port: int) -> list[str]:
            calls.append((host, resolved_port))
            return ["127.0.0.1"]

        gateway = _gateway(tmp_path, (_local_destination(port),), resolver)
        try:
            response = gateway.probe(
                f"http://pin-h0-test.invalid:{port}/health",
                destination_id="pin_local",
            )
        finally:
            gateway.close()

    assert response.status_code == 200
    assert response.content == b"pinned-ok"
    assert calls == [("pin-h0-test.invalid", port)]


def test_pinned_backend_rejects_unexpected_connect_target() -> None:
    transport = httpx.HTTPTransport(trust_env=False)
    try:
        _install_pinned_backend(transport)
        route = _PinnedRoute(
            dest_host="expected.invalid",
            dest_port=8443,
            dest_ips=("127.0.0.1",),
            proxy_spec=None,
        )
        token = _ACTIVE_PINNED_ROUTE.set(route)
        try:
            with pytest.raises(PrivacyGatewayError, match="does not match"):
                transport.handle_request(httpx.Request("GET", "http://other.invalid:9/"))
        finally:
            _ACTIVE_PINNED_ROUTE.reset(token)
    finally:
        transport.close()


def test_pinned_backends_fail_closed_without_route_context() -> None:
    class _NeverDialInner:
        def connect_tcp(self, **kwargs: object) -> object:
            raise AssertionError("unpinned fallback dial must never happen")

    sync_backend = _PinnedSyncNetworkBackend(_NeverDialInner())
    async_backend = _PinnedAsyncNetworkBackend(_NeverDialInner())

    token = _ACTIVE_PINNED_ROUTE.set(None)
    try:
        with pytest.raises(PrivacyGatewayError, match="missing pinned route"):
            sync_backend.connect_tcp("unpinned.invalid", 443)
        with pytest.raises(PrivacyGatewayError, match="missing pinned route"):
            asyncio.run(async_backend.connect_tcp("unpinned.invalid", 443))
    finally:
        _ACTIVE_PINNED_ROUTE.reset(token)


def test_cloud_destination_rebinding_to_loopback_is_rejected(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path, (_cloud_destination(),), lambda host, port: ["127.0.0.1"]
    )
    try:
        with pytest.raises(PrivacyGatewayError, match="forbidden address"):
            gateway.probe("https://cloud-h0-test.invalid/v1/models")
    finally:
        gateway.close()


def test_proxy_transport_pool_keys_on_ca_and_pinned_ips(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path, (_cloud_destination(),), lambda host, port: [])
    base = {
        "proxy_url": "http://proxy.example:3128",
        "proxy_host": "proxy.example",
        "proxy_port": 3128,
    }
    spec_a = _ResolvedProxySpec(**base, resolved_ips=("1.1.1.1",))
    spec_b = _ResolvedProxySpec(**base, resolved_ips=("2.2.2.2",))
    spec_c = _ResolvedProxySpec(
        **base, ca_bundle_path="/tmp/h0-ca.pem", resolved_ips=("1.1.1.1",)
    )
    try:
        first = gateway._transport_for_spec(spec_a)
        assert gateway._transport_for_spec(spec_a) is first
        assert gateway._transport_for_spec(spec_b) is not first
        assert gateway._transport_for_spec(spec_c) is not first
        injected = httpx.MockTransport(lambda request: httpx.Response(200))
        gateway.inner_transport = injected
        assert gateway._transport_for_spec(spec_b) is injected
    finally:
        gateway.close()


def test_async_direct_ip_drift_evicts_the_async_keepalive_pool(
    tmp_path: Path,
) -> None:
    with _dual_loopback_servers() as (port, first_server, second_server):
        resolved = ["127.0.0.1"]

        def resolver(host: str, resolved_port: int) -> list[str]:
            return list(resolved)

        store = JobStore(tmp_path / "job")
        engine = PrivacyPolicyEngine(_config((_drift_destination(port),)))
        validator = PrivacyValidator(engine)
        gateway = PrivacyGateway(
            store=store,
            policy_engine=engine,
            dns_resolver=resolver,
        )
        authorization = AuthorizationRecord(
            authorization_id="auth_drift",
            job_id="job_drift",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            grantor_role="owner",
            allowed_destination_ids=("drift_local",),
            allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
            issued_at_utc=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            expires_at_utc=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        payload = ImmutableOutboundPayload(
            method="POST",
            normalized_url=f"http://drift-h0-test.invalid:{port}/ping",
            destination_id="drift_local",
            model_id="local",
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            content_type="application/json",
            body_bytes=b'{"prompt":"hello"}',
            job_id="job_drift",
        )
        validation = validator.validate_candidate_request(
            payload,
            authorization=authorization,
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        )
        assert validation.decision is PrivacyDecision.ALLOW

        async def _run() -> tuple[
            httpx.Response,
            httpx.Response,
            httpx.AsyncBaseTransport | None,
            httpx.AsyncBaseTransport | None,
            list[httpx.AsyncBaseTransport],
            list[httpx.AsyncBaseTransport],
        ]:
            first_approval = gateway.issue_approval(payload, validation, authorization)
            try:
                first_response = await gateway.dispatch_async(payload, first_approval)
                first_pool = gateway._direct_async_transport
                assert first_pool is not None
                resolved[0] = "127.0.0.2"
                second_approval = gateway.issue_approval(
                    payload, validation, authorization
                )
                second_response = await gateway.dispatch_async(payload, second_approval)
                second_pool = gateway._direct_async_transport
                retired = list(gateway._retired_async_transports)
            finally:
                await gateway.aclose()
            retired_after_close = list(gateway._retired_async_transports)
            return (
                first_response,
                second_response,
                first_pool,
                second_pool,
                retired,
                retired_after_close,
            )

        (
            first_response,
            second_response,
            first_pool,
            second_pool,
            retired,
            retired_after_close,
        ) = asyncio.run(_run())

    assert first_response.status_code == 200
    assert first_response.content == b"server-one"
    assert second_response.status_code == 200
    assert second_response.content == b"server-two"
    assert first_pool is not None and second_pool is not None
    assert second_pool is not first_pool
    assert first_pool in retired
    assert retired_after_close == []
    assert int(getattr(first_server, "hits", 0)) == 1
    assert int(getattr(second_server, "hits", 0)) == 1


def test_icc_only_image_is_blocked_as_residual_metadata() -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (240, 240, 240)).save(
        buffer, format="PNG", icc_profile=b"h0-prototype-profile" * 4
    )
    encoded = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    validator = PrivacyValidator(PrivacyPolicyEngine(PrivacyConfig.strict_default()))
    findings: list[tuple[PrivacyDecision, ReasonCode]] = []

    def require(decision: PrivacyDecision, reason: ReasonCode, *args: object) -> None:
        findings.append((decision, reason))

    assert validator._check_data_image(encoded, require) is True
    assert (PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT) in findings


def test_ipv6_authority_is_bracketed_in_canonical_url() -> None:
    assert _canonical_url("https", "2001:db8::1", 443, "/v1") == (
        "https://[2001:db8::1]/v1"
    )
    assert _canonical_url("http", "::1", 8080, "/") == "http://[::1]:8080/"


def _seed_z1_job(tmp_path: Path) -> tuple[JobStore, Path]:
    store = JobStore(tmp_path / "work" / "job_h0_z1")
    png = _png_bytes()
    path = store.work_dir / "privacy" / "candidates" / "f1_z1.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(png)
    store.upsert_privacy_job(
        "job_h0_z1",
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp_h0",
        policy_snapshot={"mode": "strict"},
    )
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_f1",
            source_id="src_f1",
            frame_id="f1",
            content_type="image/png",
            sha256=hashlib.sha256(png).hexdigest(),
            size_bytes=len(png),
            policy_fingerprint="fp_h0",
        ),
        job_id="job_h0_z1",
        zone="Z1",
        rel_path="privacy/candidates/f1_z1.png",
        manual_boxes_sha256=compute_manual_boxes_sha256(()),
    )
    return store, path


def test_tampered_z1_is_rejected_by_verified_loader(tmp_path: Path) -> None:
    store, path = _seed_z1_job(tmp_path)
    verified = resolve_verified_z1_frame_paths(store, "job_h0_z1")
    assert verified == {"f1": path.resolve()}
    path.write_bytes(path.read_bytes() + b"tamper")
    assert resolve_verified_z1_frame_paths(store, "job_h0_z1") == {}


def test_import_flow_withholds_tampered_z1_paths_behaviorally(tmp_path: Path) -> None:
    """F-04: the real import/export helper drops dirty Z1 frames end-to-end."""
    store, path = _seed_z1_job(tmp_path)
    stitch_fn = lambda **kwargs: None  # noqa: E731 - keyword probe stub

    clean = build_local_clean_stitch_kwargs(
        store,
        "job_h0_z1",
        PrivacyConfig.strict_default(),
        stitch_fn,
        prefer_clean_z1=True,
        accepts_keyword_fn=lambda fn, name: True,
    )
    assert clean["z1_frame_paths"] == {"f1": path.resolve()}

    path.write_bytes(path.read_bytes() + b"tamper")
    dirty = build_local_clean_stitch_kwargs(
        store,
        "job_h0_z1",
        PrivacyConfig.strict_default(),
        stitch_fn,
        prefer_clean_z1=True,
        accepts_keyword_fn=lambda fn, name: True,
    )
    assert "z1_frame_paths" not in dirty


def test_revision_and_import_use_the_verified_z1_loader() -> None:
    for relative in (
        "src/video_scribe/pipeline_revision.py",
        "src/video_scribe/pipeline_import_export.py",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "resolve_verified_z1_frame_paths" in source
        assert "z1_frame_paths_from_store" not in source


def _shareability_runtime(
    tmp_path: Path,
    *,
    mode: PrivacyMode = PrivacyMode.STRICT,
    classification: SourceClassification = SourceClassification.INTERNAL_AUTHORIZED,
    authorization: AuthorizationRecord | None,
    store_authorization: bool = True,
) -> SimpleNamespace:
    store = JobStore(tmp_path / "job")
    config = PrivacyConfig.strict_default().model_copy(
        update={"mode": mode, "approved_destinations": []}
    )
    gateway = PrivacyGateway(
        store=store, policy_engine=PrivacyPolicyEngine(config)
    )
    if authorization is not None and store_authorization:
        store.upsert_privacy_job(
            authorization.job_id,
            privacy_mode=mode,
            state=PrivacyJobState.CANDIDATE_READY.value,
            source_classification=classification,
            policy_fingerprint="fp_share",
            policy_snapshot={"mode": mode.value},
        )
        store.save_privacy_authorization(authorization)
    return SimpleNamespace(
        authorization=authorization,
        gateway=gateway,
        source_classification=classification,
    )


def _valid_authorization(
    *, classification: SourceClassification = SourceClassification.INTERNAL_AUTHORIZED
) -> AuthorizationRecord:
    now = datetime.now(UTC)
    return AuthorizationRecord(
        authorization_id="auth_share",
        job_id="job_share",
        source_classification=classification,
        grantor_role="owner",
        issued_at_utc=(now - timedelta(minutes=1)).isoformat(),
        expires_at_utc=(now + timedelta(hours=1)).isoformat(),
    )


def test_shareability_requires_live_authorization_and_policy_allow(
    tmp_path: Path,
) -> None:
    valid = _valid_authorization()

    offline = _shareability_runtime(
        tmp_path / "offline",
        mode=PrivacyMode.OFFLINE,
        authorization=valid,
    )
    assert _privacy_view_shareability(offline) == (False, "local_pipeline")  # type: ignore[arg-type]

    unauthorized = _shareability_runtime(
        tmp_path / "missing", authorization=None
    )
    assert _privacy_view_shareability(unauthorized) == (False, "local_pipeline")  # type: ignore[arg-type]

    now = datetime.now(UTC)
    expired = _valid_authorization().model_copy(
        update={
            "issued_at_utc": (now - timedelta(hours=2)).isoformat(),
            "expires_at_utc": (now - timedelta(hours=1)).isoformat(),
        }
    )
    expired_runtime = _shareability_runtime(tmp_path / "expired", authorization=expired)
    assert _privacy_view_shareability(expired_runtime) == (False, "local_pipeline")  # type: ignore[arg-type]

    revoked_runtime = _shareability_runtime(
        tmp_path / "revoked", authorization=valid
    )
    revoked_runtime.gateway.store.revoke_privacy_authorization(
        valid.authorization_id
    )
    assert _privacy_view_shareability(revoked_runtime) == (False, "local_pipeline")  # type: ignore[arg-type]

    for index, classification in enumerate(
        (
            SourceClassification.UNKNOWN,
            SourceClassification.PROTECTED_THIRD_PARTY,
            SourceClassification.SECRET_BODY,
        )
    ):
        restricted = _shareability_runtime(
            tmp_path / f"restricted_{index}",
            classification=classification,
            authorization=_valid_authorization(classification=classification),
        )
        assert _privacy_view_shareability(restricted) == (False, "local_pipeline")  # type: ignore[arg-type]

    allowed = _shareability_runtime(tmp_path / "allowed", authorization=valid)
    assert _privacy_view_shareability(allowed) == (True, "cloud_sanitized")  # type: ignore[arg-type]


def _http_get(url: str, token: str) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers={"X-VS-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            headers = {key.title(): value for key, value in response.headers.items()}
            return int(response.status), headers, response.read()
    except urllib.error.HTTPError as exc:
        headers = {key.title(): value for key, value in exc.headers.items()}
        return int(exc.code), headers, exc.read()


def test_private_job_frame_route_forbids_z0_with_no_store(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    (work_root / "job_h0_private" / "privacy").mkdir(parents=True)
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        status, headers, body = _http_get(
            f"{server.url}api/jobs/job_h0_private/frames/kf_00001/full",
            server.token,
        )
    assert status == 403
    assert headers.get("Cache-Control") == "no-store"
    assert b"privacy_z0_frame_forbidden" in body


def test_private_job_z1_frame_route_serves_no_store(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    job_id = "job_h0_private_z1"
    store = JobStore(work_root / job_id)
    png = _png_bytes((120, 130, 140))
    path = store.work_dir / "privacy" / "candidates" / "kf_00001_z1.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(png)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp_h0",
        policy_snapshot={"mode": "strict"},
    )
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_kf_00001",
            source_id="src_kf_00001",
            frame_id="kf_00001",
            content_type="image/png",
            sha256=hashlib.sha256(png).hexdigest(),
            size_bytes=len(png),
            policy_fingerprint="fp_h0",
        ),
        job_id=job_id,
        zone="Z1",
        rel_path="privacy/candidates/kf_00001_z1.png",
    )
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        status, headers, body = _http_get(
            f"{server.url}api/jobs/{job_id}/frames/kf_00001/full", server.token
        )
    assert status == 200
    assert headers.get("Cache-Control") == "no-store"
    assert body == png


def test_private_job_frame_route_rejects_crafted_ids_without_leaking_z0(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    job_id = "job_h0_crafted"
    job_dir = work_root / job_id
    (job_dir / "privacy").mkdir(parents=True)
    z0_bytes = b"Z0-SECRET-KEYFRAME-BYTES"
    keyframes = job_dir / "keyframes"
    keyframes.mkdir()
    (keyframes / "kf_00001.png").write_bytes(z0_bytes)

    crafted_frames = ["..", "..%2Fkf_00001", "%2F", "%5C", "%20", "%2E%2E"]
    crafted_jobs = ["..%2F..%2Fsecret", "%2E%2E%2F%2E%2E%2Fsecret", "%2Fetc"]
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        for frame_id in crafted_frames:
            status, headers, body = _http_get(
                f"{server.url}api/jobs/{job_id}/frames/{frame_id}/full",
                server.token,
            )
            assert status == 403, frame_id
            assert headers.get("Cache-Control") == "no-store"
            assert z0_bytes not in body
        for crafted_job in crafted_jobs:
            status, headers, body = _http_get(
                f"{server.url}api/jobs/{crafted_job}/frames/kf_00001/full",
                server.token,
            )
            assert status == 403, crafted_job
            assert headers.get("Cache-Control") == "no-store"
            assert z0_bytes not in body


def test_z1_ref_pointing_into_z0_directories_is_refused(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    job_id = "job_h0_tampered_z1"
    store = JobStore(work_root / job_id)
    png = _png_bytes((10, 20, 30))
    keyframes = store.work_dir / "keyframes"
    selected = store.work_dir / "selected_frames"
    keyframes.mkdir(parents=True, exist_ok=True)
    selected.mkdir(parents=True, exist_ok=True)
    (keyframes / "kf_00001.png").write_bytes(png)
    (selected / "kf_00002.png").write_bytes(png)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp_h0",
        policy_snapshot={"mode": "strict"},
    )
    for frame_id, rel_path in (
        ("kf_00001", "keyframes/kf_00001.png"),
        ("kf_00002", "selected_frames/kf_00002.png"),
    ):
        store.save_privacy_artifact_ref(
            SanitizedArtifactRef(
                artifact_id=f"art_{frame_id}",
                source_id=f"src_{frame_id}",
                frame_id=frame_id,
                content_type="image/png",
                sha256=hashlib.sha256(png).hexdigest(),
                size_bytes=len(png),
                policy_fingerprint="fp_h0",
            ),
            job_id=job_id,
            zone="Z1",
            rel_path=rel_path,
        )
        assert resolve_privacy_preview_image(
            work_root, job_id, frame_id, zone="z1"
        ) == ("not_found", None, None)

    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        for frame_id in ("kf_00001", "kf_00002"):
            status, headers, body = _http_get(
                f"{server.url}api/jobs/{job_id}/frames/{frame_id}/full",
                server.token,
            )
            assert status == 403
            assert headers.get("Cache-Control") == "no-store"
            assert png not in body


def _key(tmp_path: Path) -> LocalKeyProvider:
    return LocalKeyProvider(
        key_file_path=tmp_path / "keys" / "master.key",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )


def test_concurrent_mapping_saves_get_distinct_monotonic_versions(
    tmp_path: Path,
) -> None:
    store = EncryptedMappingStore(
        tmp_path / "store" / "deep" / "mappings.enc", job_id="job1", key_provider=_key(tmp_path)
    )
    versions: list[int] = []
    barrier = threading.Barrier(2)

    def worker(tag: str) -> None:
        barrier.wait()
        versions.append(store.save({f"[{tag}]": {"plaintext": tag, "tag": tag}}))

    threads = [threading.Thread(target=worker, args=(tag,)) for tag in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(versions) == [1, 2]
    envelope = json.loads(store.path.read_text(encoding="utf-8"))
    assert envelope["mapping_version"] == 2


def test_disk_version_floor_prevents_reuse_after_crash(tmp_path: Path) -> None:
    store = EncryptedMappingStore(
        tmp_path / "store" / "deep" / "mappings.enc", job_id="job1", key_provider=_key(tmp_path)
    )
    assert store.save({}) == 1

    class _StaleState:
        def get_privacy_mapping_version(self, job_id: str) -> int:
            return 0

        def advance_privacy_mapping_version(self, job_id: str, version: int) -> None:
            return None

    fresh = EncryptedMappingStore(
        tmp_path / "store" / "deep" / "mappings.enc",
        job_id="job1",
        key_provider=_key(tmp_path),
        state_store=_StaleState(),
    )
    assert fresh.save({}) == 2


def test_mapping_save_rejects_symlinked_lock_file(tmp_path: Path) -> None:
    store = EncryptedMappingStore(
        tmp_path / "store" / "deep" / "mappings.enc", job_id="job1", key_provider=_key(tmp_path)
    )
    store.path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = store.path.parent / f".{store.path.name}.lock"
    target = tmp_path / "attacker-lock-target"
    target.write_bytes(b"\0")
    try:
        lock_path.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation is unavailable in this environment")
    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        store.save({})


def test_mapping_save_rejects_symlinked_envelope_path(tmp_path: Path) -> None:
    store = EncryptedMappingStore(
        tmp_path / "store" / "deep" / "mappings.enc", job_id="job1", key_provider=_key(tmp_path)
    )
    store.path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "attacker-envelope-target"
    target.write_bytes(b"{}")
    try:
        store.path.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation is unavailable in this environment")
    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        store.save({})


def test_browser_renderers_disable_proxies() -> None:
    for relative in (
        "src/video_scribe/export/pdf.py",
        "src/video_scribe/export/mermaid_render.py",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert '"--no-proxy-server"' in source

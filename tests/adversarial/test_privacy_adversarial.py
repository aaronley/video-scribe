"""Adversarial privacy tests for Phase 15 P1 (Track 1A/1B/1C).

Every outbound call is intercepted with ``httpx.MockTransport``; no real key or
network access is used.  Canaries are fictional.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from video_scribe.batch_merge import _merge_privacy_views
from video_scribe.config import AppConfig, ExportOptions, PrivacyConfig, RecognitionConfig
from video_scribe.export import docx as docx_export
from video_scribe.export import mermaid_render
from video_scribe.export import pdf as pdf_export
from video_scribe.ingest import probe as probe_mod
from video_scribe.ingest import stream as stream_mod
from video_scribe.mcp.server import VideoScribeMCPServer
from video_scribe.pipeline_import_export import _apply_import_privacy
from video_scribe.pipeline_revision import _prepare_revision_privacy
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyError,
    PrivacyGatewayError,
    PrivacyPolicyError,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.openai_vlm import SyncOpenAIBoundaryArbiter
from video_scribe.revision import (
    BlockPatch,
    BlockPatchFields,
    OpenAIBlockReviser,
    RevisionCache,
    RevisionRequest,
    _revision_block_dto,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
)
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.state.store import JobStore
from video_scribe.web.privacy_views import resolve_privacy_preview_image
from video_scribe.web.routes_privacy import handle_privacy_get

NOW = datetime.now(UTC)
PUBLIC_IP = "93.184.216.34"
CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_EMP = "CANARY_EMP_88120"
CANARY_KEY = "sk-fake-canary-00000000000000000000"
LOCAL_PATH_MARK = "C:\\Users\\secret\\source.mp4"
ALL_CATEGORIES = tuple(
    c for c in MarkCategory if c not in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}
)
ALL_PURPOSES = (
    RequestPurpose.RECOGNIZE_BATCH,
    RequestPurpose.BOUNDARY_ARBITER,
    RequestPurpose.BLOCK_REVISION,
    RequestPurpose.AUDIO_ASR,
    RequestPurpose.ENDPOINT_PROBE,
)


# --------------------------------------------------------------------------- helpers
def _run(coro):
    return asyncio.run(coro)


def _cloud_dest() -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="cloud1",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host="api.example.com",
        path_prefix="/v1",
        allowed_models=("gpt-x", "whisper-1"),
        allowed_purposes=ALL_PURPOSES,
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
        allowed_models=(),
        allowed_purposes=ALL_PURPOSES,
        require_tls=False,
    )


def _config(*destinations: ApprovedDestination, **overrides) -> PrivacyConfig:
    destinations = destinations or (_cloud_dest(),)
    base = PrivacyConfig.strict_default().model_copy(
        update={"approved_destinations": list(destinations)}
    )
    return base.model_copy(update=overrides)


def _auth(
    *,
    job_id: str = "job1",
    authorization_id: str = "auth1",
    purposes: tuple[RequestPurpose, ...] = ALL_PURPOSES,
    destinations: tuple[str, ...] = ("cloud1", "sidecar1"),
    classification: SourceClassification = SourceClassification.INTERNAL_AUTHORIZED,
    **overrides,
) -> AuthorizationRecord:
    payload = {
        "authorization_id": authorization_id,
        "job_id": job_id,
        "source_classification": classification,
        "grantor_role": "owner",
        "allowed_categories": ALL_CATEGORIES,
        "allowed_purposes": purposes,
        "allowed_destination_ids": destinations,
        "issued_at_utc": (NOW - timedelta(minutes=1)).isoformat(),
        "expires_at_utc": (NOW + timedelta(hours=1)).isoformat(),
    }
    payload.update(overrides)
    return AuthorizationRecord(**payload)


def _setup(tmp_path: Path, config: PrivacyConfig | None = None, resolver=None):
    cfg = config or _config()
    store = JobStore(tmp_path / "job")
    policy = PrivacyPolicyEngine(cfg)
    validator = PrivacyValidator(policy, config=cfg)
    gateway = PrivacyGateway(
        store=store,
        policy_engine=policy,
        config=cfg,
        dns_resolver=resolver or (lambda host, port: [PUBLIC_IP]),
    )
    return store, policy, validator, gateway


def _payload(
    policy: PrivacyPolicyEngine,
    *,
    body: bytes = b'{"prompt":"hello"}',
    destination_id: str = "cloud1",
    model_id: str = "gpt-x",
    purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
    url: str = "https://api.example.com/v1/chat/completions",
    job_id: str = "job1",
) -> ImmutableOutboundPayload:
    canonical, _destination = policy.normalize_and_check_destination(
        url, model_id=model_id, purpose=purpose
    )
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url=canonical,
        destination_id=destination_id,
        model_id=model_id,
        purpose=purpose,
        content_type="application/json",
        body_bytes=body,
        job_id=job_id,
    )


def _approved(gateway, policy, validator, auth, *, payload=None):
    payload = payload or _payload(policy)
    validation = validator.validate_candidate_request(
        payload,
        authorization=auth,
        source_classification=auth.source_classification,
        known_canaries=(CANARY_EMAIL, CANARY_EMP, CANARY_KEY),
    )
    assert validation.decision is PrivacyDecision.ALLOW, validation.reason_codes
    return gateway.issue_approval(payload, validation, auth)


def _png_bytes(color=(255, 255, 255)) -> bytes:
    import io

    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _document(**overrides) -> MergedDocument:
    payload = {
        "job_id": "job1",
        "title": "Demo",
        "source_video": LOCAL_PATH_MARK,
        "blocks": [DocumentBlock(block_type=BlockType.PARAGRAPH, text="hello")],
    }
    payload.update(overrides)
    return MergedDocument(**payload)


class _FakeHandler:
    def __init__(self) -> None:
        self.status = None
        self.payload = None
        self.body = None
        self.content_type = None

    def send_json(self, status, payload, **_kwargs):
        self.status = status
        self.payload = payload

    def send_bytes(self, status, payload, content_type=None, **_kwargs):
        self.status = status
        self.body = payload
        self.content_type = content_type


# --------------------------------------------------------------------------- EG-14 / T19
def test_pandoc_remote_resource_injection_is_stripped(tmp_path):
    markdown = (
        "# Title\n\n"
        "![x](https://evil.invalid/exfil.png)\n"
        "![](http://169.254.169.254/latest)\n"
        "![](file:///etc/passwd)\n"
        '<img src="https://evil.invalid/p">\n'
        "![local](assets/fig_001.png)\n"
        "\n```\n![inside](https://evil.invalid/code.png)\n```\n"
    )
    cleaned, blocked = docx_export._strip_external_resources(markdown)
    assert blocked == 4
    assert cleaned.count("[blocked external resource]") == 4
    assert "169.254.169.254" not in cleaned
    assert not any(
        needle in cleaned.replace("![inside](https://evil.invalid/code.png)", "")
        for needle in ("evil.invalid", "169.254.169.254", "file://")
    )
    assert "assets/fig_001.png" in cleaned
    # Fenced code is documentation, not a live resource reference.
    assert "![inside](https://evil.invalid/code.png)" in cleaned


def test_pandoc_sandbox_is_enforced(tmp_path, monkeypatch):
    captured: list[list[str]] = []

    def fake_run(command, **kwargs):
        captured.append(list(command))
        target = Path(command[command.index("-o") + 1])
        target.write_bytes(b"docx")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(docx_export, "_pandoc_supports_sandbox", lambda _p: True)
    monkeypatch.setattr(docx_export.subprocess, "run", fake_run)
    markdown_path = tmp_path / "doc.md"
    markdown_path.write_text("# hi", encoding="utf-8")
    target = tmp_path / "doc.docx"
    warnings: list[str] = []
    ok = docx_export._run_pandoc(
        "pandoc",
        markdown_path,
        target,
        tmp_path,
        ExportOptions(),
        warnings,
        privacy_mode=True,
    )
    assert ok is True
    assert captured and "--sandbox" in captured[0]


def test_pandoc_without_sandbox_support_never_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(docx_export, "_pandoc_supports_sandbox", lambda _p: False)

    def explode(*_args, **_kwargs):
        raise AssertionError("pandoc must not run without --sandbox support")

    monkeypatch.setattr(docx_export.subprocess, "run", explode)
    markdown_path = tmp_path / "doc.md"
    markdown_path.write_text("# hi", encoding="utf-8")
    warnings: list[str] = []
    ok = docx_export._run_pandoc(
        "pandoc",
        markdown_path,
        tmp_path / "doc.docx",
        tmp_path,
        ExportOptions(),
        warnings,
        privacy_mode=True,
    )
    assert ok is False
    assert warnings


# --------------------------------------------------------------------------- EG-11
def test_print_html_has_strict_csp(tmp_path):
    html_text, _assets, _warnings = pdf_export._render_print_html_internal(
        _document(), tmp_path, ExportOptions()
    )
    assert '<meta http-equiv="Content-Security-Policy"' in html_text
    assert "default-src 'none'" in html_text
    assert "img-src 'self' data:" in html_text


def test_mermaid_harness_has_csp_and_connect_none():
    html_text = mermaid_render._build_harness_html(
        [
            mermaid_render.MermaidRenderItem(
                block_index=0, block_id="b1", code="graph TD; A-->B", filename_stem="m1"
            )
        ],
        scale=2.5,
        padding=16,
        max_dim=4096,
    )
    assert '<meta http-equiv="Content-Security-Policy"' in html_text
    assert "default-src 'none'" in html_text
    assert "connect-src 'none'" in html_text
    assert 'src="mermaid.min.js"' in html_text


def test_pdf_browser_blocks_dns_resolution(tmp_path, monkeypatch):
    browser = tmp_path / "chrome.exe"
    browser.write_bytes(b"fake")
    captured: list[list[str]] = []

    def fake_run(command, **kwargs):
        captured.append(list(command))
        for item in command:
            if str(item).startswith("--print-to-pdf="):
                Path(str(item).split("=", 1)[1]).write_bytes(b"%PDF-1.4")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(pdf_export.subprocess, "run", fake_run)
    pdf_export.export_pdf(
        _document(),
        tmp_path / "out",
        ExportOptions(),
        browser_executable=str(browser),
        timeout_sec=5,
    )
    assert captured
    assert (
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"
        in captured[0]
    )


def test_mermaid_browser_blocks_dns_resolution(tmp_path, monkeypatch):
    vendor = tmp_path / "mermaid.min.js"
    vendor.write_text("// vendored", encoding="utf-8")
    browser = tmp_path / "chrome.exe"
    browser.write_bytes(b"fake")
    captured: list[list[str]] = []

    def fake_run(command, **kwargs):
        captured.append(list(command))
        return SimpleNamespace(returncode=0, stdout="<html></html>", stderr="")

    monkeypatch.setattr(mermaid_render, "MERMAID_VENDOR_PATH", vendor)
    monkeypatch.setattr(mermaid_render.subprocess, "run", fake_run)
    mermaid_render.render_mermaid_batch(
        [
            mermaid_render.MermaidRenderItem(
                block_index=0, block_id="b1", code="graph TD; A-->B", filename_stem="m1"
            )
        ],
        browser_path=browser,
        timeout_sec=5,
    )
    assert captured
    assert "--dump-dom" in captured[0]
    assert (
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"
        in captured[0]
    )


# --------------------------------------------------------------------------- EG-18
INJECTION_URLS = [
    "http://evil.invalid/a.mp4",
    "https://evil.invalid/a.mp4",
    "rtsp://10.0.0.1/stream",
    "concat:a.mp4|b.mp4",
    "file:///tmp/a.mp4",
    "pipe:0",
]


@pytest.mark.parametrize("url", INJECTION_URLS)
def test_probe_rejects_url_protocol_before_subprocess(url, monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(probe_mod.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(probe_mod.subprocess, "Popen", lambda *a, **k: calls.append(a))
    with pytest.raises(ValueError):
        probe_mod.probe_video(url)
    assert calls == []


@pytest.mark.parametrize("url", INJECTION_URLS)
def test_stream_rejects_url_protocol_before_subprocess(url, monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(stream_mod.subprocess, "Popen", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(stream_mod.subprocess, "run", lambda *a, **k: calls.append(a))
    with pytest.raises(ValueError):
        list(stream_mod.stream_gray_frames(url))
    assert calls == []


# --------------------------------------------------------------------------- EG-15 / T19
def test_imported_batches_are_untrusted_and_egress_is_blocked(tmp_path):
    cfg = _config()
    host = SimpleNamespace(config=AppConfig(privacy=cfg))
    store = JobStore(tmp_path / "import_job")
    manifest = SimpleNamespace(job_id="import_job")
    block = DocumentBlock(
        block_id="blk_1",
        block_type=BlockType.PARAGRAPH,
        text="ordinary imported text",
    )
    batch = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        frame_ids=["frame_0001"],
        timestamp_start=0.0,
        timestamp_end=1.0,
        blocks=[block],
        model_name="external",
    )
    document = _document(job_id="import_job")
    result = _apply_import_privacy(host, store, manifest, [batch], document)
    assert result.privacy_view is not None
    assert result.privacy_view.view_kind == "sanitized"
    assert result.privacy_view.origin_kind == "untrusted_external_import"
    assert result.privacy_view.shareable_external is False
    assert store.load_privacy_job("import_job")["state"] == "imported"

    with pytest.raises(PrivacyPolicyError):
        _prepare_revision_privacy(
            host,
            store=store,
            manifest=manifest,
            document=result,
            keyframes=[],
            plan=None,
            reviser=None,
            privacy_config=cfg,
            privacy_gateway=None,
            privacy_authorization=None,
            cancel_token=None,
            allow_untrusted_external_revision=False,
        )


def test_import_credential_flagging_records_audit_event(tmp_path):
    cfg = _config()
    host = SimpleNamespace(config=AppConfig(privacy=cfg))
    store = JobStore(tmp_path / "import_job_cred")
    manifest = SimpleNamespace(job_id="import_job_cred")
    block = DocumentBlock(
        block_id="blk_1",
        block_type=BlockType.PARAGRAPH,
        text=f"api_key: {CANARY_KEY}",
    )
    batch = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        frame_ids=["frame_0001"],
        timestamp_start=0.0,
        timestamp_end=1.0,
        blocks=[block],
        model_name="external",
    )
    result = _apply_import_privacy(
        host, store, manifest, [batch], _document(job_id="import_job_cred")
    )
    assert "blk_1" in result.privacy_view.unverified_block_ids


# --------------------------------------------------------------------------- EG-02
def test_arbiter_privacy_errors_are_not_swallowed(tmp_path):
    store, policy, validator, gateway = _setup(tmp_path)
    auth = _auth(purposes=(RequestPurpose.BOUNDARY_ARBITER,))
    config = RecognitionConfig(
        base_url="https://api.example.com/v1",
        model="gpt-x",
        api_key=CANARY_KEY,
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        config,
        privacy_gateway=gateway,
        privacy_authorization=auth,
        privacy_validator=validator,
    )
    left = [DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"owner {CANARY_EMAIL}")]
    right = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="tail")]
    with pytest.raises(PrivacyError):
        arbiter(left, right)
    assert gateway.inner_transport is None
    assert all(
        event["event_type"] != "DISPATCH"
        for event in store.list_privacy_audit_events("job1")
    )


def test_arbiter_generic_errors_still_become_fallback_detail(tmp_path, monkeypatch):
    _store, _policy, _validator, gateway = _setup(tmp_path)
    config = RecognitionConfig(
        base_url="https://api.example.com/v1",
        model="gpt-x",
        api_key=CANARY_KEY,
    )
    arbiter = SyncOpenAIBoundaryArbiter(config, privacy_gateway=gateway)

    def _boom(_payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(arbiter, "_post", _boom)
    left = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="a")]
    right = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="b")]
    blocks, detail = arbiter(left, right)
    assert len(blocks) == 2
    assert "arbiter fallback" in detail


# --------------------------------------------------------------------------- EG-07
def test_revision_dto_omits_provenance_and_local_paths(tmp_path):
    block = DocumentBlock(
        block_id="b1",
        block_type=BlockType.FIGURE,
        figure_type="chart",
        figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.5, y2=0.5),
        figure_asset_path=LOCAL_PATH_MARK,
    )
    dto = _revision_block_dto(block)
    serialized = json.dumps(dto, ensure_ascii=False)
    assert "provenance" not in serialized
    assert "figure_asset_path" not in serialized
    assert "C:\\\\Users" not in serialized


def test_revision_outbound_payload_has_no_local_paths(tmp_path):
    store, policy, validator, gateway = _setup(tmp_path)
    auth = _auth(purposes=(RequestPurpose.BLOCK_REVISION,))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "block_id": "b1",
                                    "action": "update",
                                    "fields": {"text": "fixed"},
                                    "reason": "ok",
                                }
                            )
                        }
                    }
                ]
            },
        )

    gateway.inner_transport = httpx.MockTransport(handler)
    config = RecognitionConfig(
        base_url="https://api.example.com/v1",
        model="gpt-x",
        api_key=CANARY_KEY,
    )
    reviser = OpenAIBlockReviser(
        config,
        privacy_gateway=gateway,
        privacy_authorization=auth,
        privacy_config=policy.config if hasattr(policy, "config") else _config(),
        privacy_validator=validator,
        z1_frame_bytes_by_id={"frame_0001": _png_bytes()},
    )
    block = DocumentBlock(
        block_id="b1",
        block_type=BlockType.FIGURE,
        text="caption",
        figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.5, y2=0.5),
        figure_asset_path=LOCAL_PATH_MARK,
    )
    patch = reviser(
        RevisionRequest(
            job_id="job1",
            block_id="b1",
            status="flagged",
            review_note="tighten",
            block=block,
            keyframe_ids=["frame_0001"],
        )
    )
    assert isinstance(patch, BlockPatch)
    assert len(seen) == 1
    body = seen[0].content.decode("utf-8")
    assert "figure_asset_path" not in body
    assert "provenance" not in body
    assert "C:\\\\Users" not in body


def test_revision_cache_invalidates_on_policy_fingerprint(tmp_path):
    cache = RevisionCache(
        tmp_path, job_id="job1", policy_fingerprint="fp_one", privacy_mode=True
    )
    patch = BlockPatch(
        block_id="b1", action="update", fields=BlockPatchFields(text="fixed")
    )
    cache.put("key", patch)
    assert cache.get("key") is not None
    other = RevisionCache(
        tmp_path, job_id="job1", policy_fingerprint="fp_two", privacy_mode=True
    )
    assert other.get("key") is None


# --------------------------------------------------------------------------- T11/T12/T20/T24
def test_forged_approval_mac_is_rejected(tmp_path):
    store, policy, validator, gateway = _setup(tmp_path)
    auth = _auth()
    payload = _payload(policy)
    approval = _approved(gateway, policy, validator, auth, payload=payload)
    tampered = approval.model_copy(update={"mac_hex": "00" * 32})
    store.save_privacy_approval(tampered)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda r: (calls.append(r), httpx.Response(200, json={}))[1]
    )
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert calls == []
    assert store.load_privacy_approval(approval.approval_id).dispatch_state == "ISSUED"


def test_replayed_dispatch_nonce_allows_single_send(tmp_path):
    _store, policy, validator, gateway = _setup(tmp_path)
    auth = _auth()
    payload = _payload(policy)
    approval = _approved(gateway, policy, validator, auth, payload=payload)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda r: (calls.append(r), httpx.Response(200, json={"ok": True}))[1]
    )
    gateway.dispatch_sync(payload, approval)
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert len(calls) == 1


@pytest.mark.parametrize("address", ["::ffff:127.0.0.1", "10.0.0.1"])
def test_dns_rebinding_to_private_address_is_rejected(tmp_path, address):
    _store, policy, validator, gateway = _setup(
        tmp_path, resolver=lambda host, port: [address]
    )
    auth = _auth()
    payload = _payload(policy)
    approval = _approved(gateway, policy, validator, auth, payload=payload)
    calls: list[httpx.Request] = []
    gateway.inner_transport = httpx.MockTransport(
        lambda r: (calls.append(r), httpx.Response(200, json={}))[1]
    )
    with pytest.raises(PrivacyGatewayError):
        gateway.dispatch_sync(payload, approval)
    assert calls == []


def test_credential_is_not_leaked_to_another_endpoint(tmp_path):
    store, policy, validator, gateway = _setup(
        tmp_path,
        config=_config(_cloud_dest(), _local_dest()),
        resolver=lambda host, port: ["127.0.0.1"] if host == "127.0.0.1" else [PUBLIC_IP],
    )
    auth = _auth()
    payload = _payload(
        policy,
        destination_id="sidecar1",
        model_id="local-model",
        url="http://127.0.0.1:8080/v1/chat",
    )
    approval = _approved(gateway, policy, validator, auth, payload=payload)
    seen: list[httpx.Request] = []
    gateway.bind_credential("cloud1", "Bearer cloud-secret")
    gateway.inner_transport = httpx.MockTransport(
        lambda r: (seen.append(r), httpx.Response(200, json={"ok": True}))[1]
    )
    response = gateway.dispatch_sync(payload, approval)
    assert response.status_code == 200
    assert len(seen) == 1
    assert "authorization" not in {k.lower() for k in seen[0].headers}


def test_batch_merge_keeps_tightest_privacy_view():
    sanitized = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp1",
        shareable_external=True,
        origin_kind="cloud_sanitized",
    )
    local_full = PrivacyViewMetadata(
        view_kind="local_full",
        policy_fingerprint="fp2",
        shareable_external=False,
        origin_kind="local_pipeline",
    )
    merged = _merge_privacy_views(
        [
            SimpleNamespace(document=_document(privacy_view=sanitized)),
            SimpleNamespace(document=_document(privacy_view=local_full)),
        ]
    )
    assert merged is not None
    assert merged.view_kind == "local_full"
    assert merged.shareable_external is False

    untrusted = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp3",
        shareable_external=False,
        origin_kind="untrusted_external_import",
    )
    merged2 = _merge_privacy_views(
        [
            SimpleNamespace(document=_document(privacy_view=sanitized)),
            SimpleNamespace(document=_document(privacy_view=untrusted)),
        ]
    )
    assert merged2 is not None
    assert merged2.origin_kind == "untrusted_external_import"
    assert merged2.shareable_external is False


def test_preview_route_rejects_path_traversal(tmp_path):
    work_root = tmp_path / "work"
    (work_root / "job1" / "privacy").mkdir(parents=True)
    (work_root / "state.db").write_bytes(b"secret")
    owner = SimpleNamespace(work_root=work_root, output_root=tmp_path / "output")

    for frame_id in ("../state.db", "..\\secret", "sub/../../state.db"):
        with pytest.raises(ValueError):
            resolve_privacy_preview_image(work_root, "job1", frame_id)

    handler = _FakeHandler()
    raw = "/api/jobs/job1/privacy/preview/../state.db"
    handled = handle_privacy_get(
        handler, owner, raw, {}, head_only=False
    )
    assert handled is True
    assert handler.status in {400, 403}
    assert handler.status != 200


# --------------------------------------------------------------------------- EG-09 / EG-17
def _seed_private_job(
    tmp_path: Path,
    *,
    shareable: bool = True,
    cfg: PrivacyConfig | None = None,
    with_mcp_auth: bool = False,
):
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    job_id = "job_priv"
    work_dir = work_root / job_id
    out_dir = output_root / job_id
    (work_dir / "privacy").mkdir(parents=True)
    out_dir.mkdir(parents=True)
    (work_dir / "manifest.json").write_text(
        json.dumps({"job_id": job_id, "work_dir": LOCAL_PATH_MARK}),
        encoding="utf-8",
    )
    (out_dir / "document.md").write_text("# sanitized body\n", encoding="utf-8")
    (out_dir / "provenance.json").write_text(
        json.dumps({"frames": [], "path": LOCAL_PATH_MARK}), encoding="utf-8"
    )
    policy_fp = PrivacyPolicyEngine(cfg).policy_fingerprint if cfg is not None else "fp_privacy"
    view = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint=policy_fp,
        shareable_external=shareable,
        origin_kind="cloud_sanitized",
    )
    store = JobStore(work_dir)
    store.save_merged_document(_document(job_id=job_id, privacy_view=view))
    if with_mcp_auth:
        store.upsert_privacy_job(
            job_id,
            privacy_mode=(cfg.mode if cfg is not None else PrivacyMode.STRICT),
            state="COMPLETE",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            policy_fingerprint=policy_fp,
            policy_snapshot={},
        )
        store.save_privacy_authorization(
            _auth(
                job_id=job_id,
                purposes=(RequestPurpose.MCP_RESOURCE_READ,),
            )
        )
    return work_root, output_root, job_id


def _mcp_server(work_root: Path, output_root: Path, cfg: PrivacyConfig) -> VideoScribeMCPServer:
    app = AppConfig(privacy=cfg)
    app.recognition.api_key = CANARY_KEY
    return VideoScribeMCPServer(config=app, work_root=work_root, output_root=output_root)


def _read(server: VideoScribeMCPServer, uri: str) -> dict:
    return server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": uri}}
    )


def test_mcp_resources_guard_private_job(tmp_path):
    cfg = _config()
    # 1. Without privacy_jobs record / MCP_RESOURCE_READ authorization -> fail closed!
    work_unauth, out_unauth, job_unauth = _seed_private_job(
        tmp_path / "unauth", cfg=cfg, with_mcp_auth=False
    )
    server_unauth = _mcp_server(work_unauth, out_unauth, cfg)
    denied = _read(server_unauth, f"videoscribe://jobs/{job_unauth}/document")
    assert denied["error"]["code"] == -32602
    assert "AUTHORIZATION_MISSING" in denied["error"]["message"]

    # 2. With COMPLETE privacy_job + active MCP_RESOURCE_READ authorization + matching fp
    work_root, output_root, job_id = _seed_private_job(
        tmp_path / "auth", cfg=cfg, with_mcp_auth=True
    )
    server = _mcp_server(work_root, output_root, cfg)

    listing = server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list", "params": {}}
    )
    uris = {item["uri"] for item in listing["result"]["resources"]}
    assert "videoscribe://jobs" in uris
    assert f"videoscribe://jobs/{job_id}/document" in uris
    # P3 hardening: private jobs no longer advertise provenance in resources/list
    # (and direct reads continue to fail closed with PROTECTED_MARK below).
    assert f"videoscribe://jobs/{job_id}/provenance" not in uris
    assert f"videoscribe://jobs/{job_id}/manifest" in uris

    document = _read(server, f"videoscribe://jobs/{job_id}/document")
    assert "result" in document, document
    # P3 (P0-7): MCP renders sanitized MergedDocument from state.db rather than
    # trusting output_root/*.md on disk.
    doc_text = document["result"]["contents"][0]["text"]
    assert "privacy_view: sanitized" in doc_text
    assert "hello" in doc_text
    assert LOCAL_PATH_MARK not in json.dumps(document)

    manifest = _read(server, f"videoscribe://jobs/{job_id}/manifest")
    manifest_text = manifest["result"]["contents"][0]["text"]
    assert "manifest" not in manifest_text.lower() or "protected" in manifest_text
    assert LOCAL_PATH_MARK not in manifest_text

    provenance = _read(server, f"videoscribe://jobs/{job_id}/provenance")
    assert provenance["error"]["code"] == -32602
    assert "PROTECTED_MARK" in provenance["error"]["message"]

    jobs = _read(server, "videoscribe://jobs")
    jobs_text = jobs["result"]["contents"][0]["text"]
    assert str(work_root.resolve()) not in jobs_text
    assert LOCAL_PATH_MARK not in jobs_text
    assert CANARY_KEY not in jobs_text


def test_mcp_offline_blocks_private_resources(tmp_path):
    work_root, output_root, job_id = _seed_private_job(tmp_path)
    server = _mcp_server(work_root, output_root, _config(mode=PrivacyMode.OFFLINE))
    response = _read(server, f"videoscribe://jobs/{job_id}/document")
    assert response["error"]["code"] == -32602
    assert "OFFLINE_MODE" in response["error"]["message"]


def test_mcp_tool_results_and_progress_never_leak_paths(tmp_path, capsys):
    work_root, output_root, job_id = _seed_private_job(tmp_path)
    server = _mcp_server(work_root, output_root, _config())
    filtered = server._privacy_filter.filter_tool_result(
        "video_scribe_report",
        {
            "job_id": job_id,
            "work_dir": LOCAL_PATH_MARK,
            "output_dir": "C:\\Users\\secret\\output",
            "title": CANARY_EMAIL,
        },
    )
    assert "work_dir" not in filtered
    assert "output_dir" not in filtered
    assert filtered["title"] == "privacy-protected-source"

    server._progress_to_stderr(f"{LOCAL_PATH_MARK} {CANARY_EMAIL} {CANARY_KEY}")
    stderr = capsys.readouterr().err
    assert LOCAL_PATH_MARK not in stderr
    assert CANARY_EMAIL not in stderr
    assert CANARY_KEY not in stderr


def test_mcp_non_shareable_view_refuses_document(tmp_path):
    work_root, output_root, job_id = _seed_private_job(tmp_path, shareable=False)
    server = _mcp_server(work_root, output_root, _config())
    response = _read(server, f"videoscribe://jobs/{job_id}/document")
    assert response["error"]["code"] == -32602
    assert "AUTHORIZATION_MISSING" in response["error"]["message"]


# ------------------------------------------------------ Red-Team P0/P1 Regressions
def test_sidecar_local_trusted_runtime_cannot_bypass_privacy_gateway(tmp_path):
    from video_scribe.privacy.models import PreparedFrameArtifact
    from video_scribe.recognition.sidecar import SidecarRecognizer
    from video_scribe.schemas.privacy import SanitizedArtifactRef
    from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord

    local_dest = ApprovedDestination(
        destination_id="local_ocr",
        trust_class=DestinationTrustClass.LOCAL_TRUSTED_RUNTIME,
        scheme="http",
        host="127.0.0.1",
        port=8999,
        path_prefix="/v1",
        allowed_models=("rapidocr",),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        require_tls=False,
    )
    cfg = PrivacyConfig.strict_default().model_copy(
        update={"approved_destinations": [local_dest]}
    )
    store = JobStore(tmp_path / "sidecar_job")
    policy = PrivacyPolicyEngine(cfg)
    seen: list[httpx.Request] = []
    # DNS resolver returns non-loopback IP -> gateway MUST reject LOCAL_TRUSTED_RUNTIME!
    gateway = PrivacyGateway(
        store=store,
        policy_engine=policy,
        dns_resolver=lambda _host, _port: ["93.184.216.34"],
        inner_transport=httpx.MockTransport(lambda req: seen.append(req) or httpx.Response(200)),
    )
    z1_bytes = _png_bytes()
    z1_path = tmp_path / "z1.png"
    z1_path.write_bytes(z1_bytes)
    import hashlib

    ref = SanitizedArtifactRef(
        artifact_id="art_1",
        source_id="src_1",
        frame_id="f1",
        content_type="image/png",
        sha256=hashlib.sha256(z1_bytes).hexdigest(),
        size_bytes=len(z1_bytes),
        policy_fingerprint=policy.policy_fingerprint,
    )
    prepared = PreparedFrameArtifact(artifact_ref=ref, output_path=z1_path, frozen_bytes=z1_bytes)
    rec = RecognitionConfig(
        provider="sidecar",
        base_url="http://127.0.0.1:8999/v1",
        model="rapidocr",
        api_key="",
    )
    auth = _auth(
        job_id="job_sc",
        purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        destinations=("local_ocr",),
    )
    recognizer = SidecarRecognizer(
        rec,
        privacy_gateway=gateway,
        privacy_authorization=auth,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        sanitized_artifacts={"f1": prepared},
    )
    kf = KeyframeRecord(
        frame_id="f1",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(z1_path),
        width=16,
        height=16,
    )
    with pytest.raises(PrivacyError):
        asyncio.run(recognizer.recognize_batch("b0", 0, (kf,)))
    assert seen == []


def test_mcp_check_vlm_offline_blocks_probe_zero_calls(tmp_path):
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    work_root.mkdir()
    output_root.mkdir()
    calls: list[object] = []
    app = AppConfig(privacy=_config(mode=PrivacyMode.OFFLINE))
    server = VideoScribeMCPServer(
        config=app,
        work_root=work_root,
        output_root=output_root,
        vlm_checker=lambda *a, **kw: calls.append((a, kw)),
    )
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_check_vlm",
                "arguments": {"base_url": "https://api.example.com/v1", "model": "gpt-x"},
            },
        }
    )
    assert calls == []
    assert "OFFLINE_MODE" in json.dumps(resp)


def test_org_lock_cannot_be_downgraded_by_cli_or_web_and_web_rejects_policy_path(
    tmp_path, monkeypatch
):
    from video_scribe.cli_privacy import resolve_cli_privacy_config
    from video_scribe.web.job_execution import build_job_config

    org_file = tmp_path / "org_policy.yaml"
    org_file.write_text(
        "privacy:\n  enabled: true\n  mode: offline\n  default_decision: BLOCK\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(org_file))

    resolved = resolve_cli_privacy_config(
        AppConfig(), privacy_mode="standard", privacy_policy=None, privacy_auth=None
    )
    assert resolved.enabled is True
    assert resolved.mode == PrivacyMode.OFFLINE

    web_cfg = build_job_config(AppConfig(), {"privacy_mode": "standard"})
    assert web_cfg.privacy.enabled is True
    assert web_cfg.privacy.mode == PrivacyMode.OFFLINE

    with pytest.raises(ValueError, match="filesystem|path|forbidden"):
        build_job_config(AppConfig(), {"privacy_policy": str(org_file)})


def test_apply_patch_sanitized_refuses_z0_raw_frame_crop(tmp_path):
    from video_scribe.revision import RevisionError, RevisionPatch, apply_patch_to_document

    kf_dir = tmp_path / "keyframes"
    kf_dir.mkdir()
    raw_kf = kf_dir / "f1.png"
    raw_kf.write_bytes(_png_bytes())
    view = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp_1234",
        shareable_external=False,
    )
    doc = _document(job_id="job_patch", privacy_view=view)
    doc.blocks[0].block_id = "blk_fig"
    doc.blocks[0].block_type = BlockType.FIGURE
    doc.blocks[0].figure_frame_id = "f1"
    patch = RevisionPatch.model_validate(
        {
            "schema": "video-scribe-revision-patch/1.0",
            "job_id": "job_patch",
            "edits": [
                {
                    "block_id": "blk_fig",
                    "action": "update",
                    "fields": {
                        "figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.8, "y2": 0.8},
                    },
                }
            ],
        }
    )
    from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord

    kf_rec = KeyframeRecord(
        frame_id="f1",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(raw_kf),
        width=16,
        height=16,
    )
    with pytest.raises(RevisionError):
        apply_patch_to_document(
            doc,
            patch,
            keyframes=[kf_rec],
            work_dir=tmp_path,
            z1_frame_paths={},
        )


def test_docx_strip_external_resources_covers_reference_angle_unc_and_multiline_html():
    from video_scribe.export.docx import _strip_external_resources

    md = (
        "![ok](assets/fig_001.png)\n"
        "![ang](<https://evil.invalid/a.png>)\n"
        "![pad]( https://evil.invalid/b.png )\n"
        "![proto](//evil.invalid/c.png)\n"
        "![unc](\\\\evil-host\\share\\d.png)\n"
        "[ref]: https://evil.invalid/ref.png\n"
        "<img\n src=https://evil.invalid/html.png alt=x>\n"
    )
    cleaned, blocked_count = _strip_external_resources(md)
    assert blocked_count == 6
    assert "assets/fig_001.png" in cleaned
    assert "evil.invalid" not in cleaned
    assert "evil-host" not in cleaned
    assert "[blocked external resource]" in cleaned


def test_cli_revise_forwards_privacy_authorization_file(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from video_scribe import cli

    review_path = tmp_path / "review.json"
    review_path.write_text('{"reviews": []}', encoding="utf-8")
    auth = _auth(job_id="job_rev", purposes=(RequestPurpose.BLOCK_REVISION,))
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(auth.model_dump_json(), encoding="utf-8")

    captured: dict[str, object] = {}

    class _DummyPipeline:
        def __init__(self, cfg, **kwargs):
            captured["privacy_authorization"] = kwargs.get("privacy_authorization")
            captured["privacy_enabled"] = cfg.privacy.enabled

        def plan_revision(self, *_a, **_kw):
            return SimpleNamespace(
                job_id="job_rev",
                requests=[],
                model_dump=lambda **_kw: {"job_id": "job_rev", "requests": []},
            )

    monkeypatch.setattr(cli, "VideoScribePipeline", _DummyPipeline)
    result = CliRunner().invoke(
        cli.app,
        [
            "revise",
            "job_rev",
            "--review",
            str(review_path),
            "--plan-only",
            "--privacy-auth",
            str(auth_file),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["privacy_enabled"] is True
    assert captured["privacy_authorization"] == auth


def test_batch_extract_fresh_video_asr_does_not_hit_unbound_store(tmp_path, monkeypatch):
    from video_scribe.batch import run_batch_collection
    from video_scribe.pipeline import VideoScribePipeline
    from video_scribe.schemas.export import ExportResult

    src_dir = tmp_path / "course"
    src_dir.mkdir()
    video = src_dir / "01_intro.mp4"
    video.write_bytes(b"fake-mp4")

    app_cfg = AppConfig(privacy=_config())
    auth = _auth(job_id="job_batch", purposes=(RequestPurpose.AUDIO_ASR,))
    parent = VideoScribePipeline(
        app_cfg,
        work_root=tmp_path / "work",
        privacy_authorization=auth,
    )

    def _fake_extract(self, _path, *, job_id: str, work_dir: Path | None = None, **_kwargs):
        wdir = Path(work_dir) if work_dir is not None else self.work_root / job_id
        out = tmp_path / "out" / job_id
        out.mkdir(parents=True, exist_ok=True)
        doc = _document(
            job_id=job_id,
            privacy_view=PrivacyViewMetadata(
                view_kind="sanitized",
                policy_fingerprint="fp_batch",
                shareable_external=False,
            ),
        )
        store = JobStore(wdir)
        store.save_merged_document(doc)
        return SimpleNamespace(
            job_id=job_id,
            work_dir=wdir,
            document=doc,
            manifest=SimpleNamespace(
                video_meta=SimpleNamespace(duration_sec=10.0),
                keyframe_count=1,
            ),
            export_result=ExportResult(output_dir=str(out)),
            keyframes=[],
            warnings=[],
        )

    monkeypatch.setattr(VideoScribePipeline, "extract", _fake_extract)
    # Newly extracted non-resumed video with cloud ASR (no local transcriber_fn):
    # must NOT raise UnboundLocalError on `store`, and must enforce privacy_gateway
    # (allow_raw_audio_upload=False raises PrivacyPolicyError instead of UnboundLocalError!).
    with pytest.raises(PrivacyError):
        run_batch_collection(
            parent,
            src_dir,
            output_dir=tmp_path / "out",
            subtitles="auto",
            asr_model="whisper-1",
            continue_on_error=False,
        )


def test_condition6_persisted_privacy_job_cannot_silently_downgrade(tmp_path):
    """Condition 6: A job persisted with privacy_jobs MUST NOT silently downgrade to
    privacy.enabled=False when resume/confirm-extract/revise/Web/MCP omits --privacy-mode.
    """
    from video_scribe.pipeline import VideoScribePipeline
    from video_scribe.pipeline_common import _prepare_privacy_stage
    from video_scribe.pipeline_revision import _prepare_revision_privacy
    from video_scribe.privacy.policy import (
        PrivacyPolicyEngine,
        resolve_effective_job_privacy_config,
    )
    from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
    from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, VideoMeta
    from video_scribe.web.privacy_views import hydrate_job_config_privacy

    work_root = tmp_path / "work"
    job_id = "job_no_downgrade"
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    z0_path = store.keyframes_dir / "kf_0001.png"
    z0_path.write_bytes(_png_bytes())
    kf = KeyframeRecord(
        frame_id="kf_0001",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(z0_path),
        width=16,
        height=16,
    )
    store.upsert_keyframe(kf)
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    manifest = JobManifest(
        job_id=job_id,
        video_meta=VideoMeta(
            path=LOCAL_PATH_MARK,
            duration_sec=2.0,
            width=16,
            height=16,
            fps=30.0,
            avg_fps=30.0,
            codec="h264",
            file_size_bytes=128,
            sha256_head="deadbeef1234",
        ),
        created_at=now_iso,
        updated_at=now_iso,
        current_stage=StageName.EXTRACT_FRAMES,
        status=JobStatus.PAUSED,
        total_keyframes=1,
    )
    store.save_manifest(manifest)

    offline_cfg = _config(mode=PrivacyMode.OFFLINE)
    offline_fp = PrivacyPolicyEngine(offline_cfg).policy_fingerprint
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=PrivacyMode.OFFLINE,
        state="NEW",
        source_classification=SourceClassification.UNKNOWN,
        policy_fingerprint=offline_fp,
        policy_snapshot=offline_cfg.model_dump(mode="json"),
    )

    # 1. Policy helper refuses downgrade from persisted offline job to enabled=False.
    default_disabled = AppConfig().privacy
    assert default_disabled.enabled is False
    hydrated = resolve_effective_job_privacy_config(store, job_id, default_disabled)
    assert hydrated.enabled is True
    assert hydrated.mode == PrivacyMode.OFFLINE

    # 2. _prepare_privacy_stage (used by extract_from_scan / continue_job / resume) blocks
    #    with PrivacyPolicyError instead of returning None!
    host = VideoScribePipeline(AppConfig(), work_root=work_root)
    with pytest.raises(PrivacyError):
        _prepare_privacy_stage(host, store, manifest, [kf])

    # 3. _prepare_revision_privacy enforces persisted offline privacy even when caller passes
    #    default disabled config!
    doc = _document(
        job_id=job_id,
        privacy_view=PrivacyViewMetadata(
            view_kind="sanitized",
            policy_fingerprint=offline_fp,
            shareable_external=False,
        ),
    )
    rev_cfg, rev_gw, _auth, rev_fp, _frozen, _cls = _prepare_revision_privacy(
        host,
        store=store,
        manifest=manifest,
        document=doc,
        keyframes=[kf],
        plan=SimpleNamespace(targets=[]),
        reviser=None,
        privacy_config=None,
        privacy_gateway=None,
        privacy_authorization=None,
        cancel_token=None,
        allow_untrusted_external_revision=False,
    )
    assert rev_cfg.enabled is True
    assert rev_cfg.mode == PrivacyMode.OFFLINE
    assert rev_gw is not None
    assert rev_fp == offline_fp

    # 4. Web Studio hydrate_job_config_privacy upgrades disabled AppConfig to offline.
    web_cfg = hydrate_job_config_privacy(work_root, job_id, AppConfig())
    assert web_cfg.privacy.enabled is True
    assert web_cfg.privacy.mode == PrivacyMode.OFFLINE

    # 5. MCP plan_only revision on a persisted privacy job with default-disabled server config
    #    still treats the job as private and returns an opaque plan!
    store.update_manifest(current_stage=StageName.DONE, status=JobStatus.COMPLETED)
    store.save_merged_document(doc)
    review_path = work_dir / "review.json"
    review_path.write_text(
        json.dumps(
            {
                "schema": "video-scribe-review/1.1",
                "job_id": job_id,
                "reviews": [
                    {
                        "block_id": doc.blocks[0].block_id or "blk_1",
                        "status": "flagged",
                        "note": f"contains {CANARY_EMAIL}",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out_root = tmp_path / "output"
    out_root.mkdir()
    mcp_server = VideoScribeMCPServer(
        config=AppConfig(),  # server default privacy.enabled=False!
        work_root=work_root,
        output_root=out_root,
    )
    resp = mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_revise",
                "arguments": {
                    "mode": "plan_only",
                    "job_id": job_id,
                    "review_path": str(review_path),
                },
            },
        }
    )
    serialized = json.dumps(resp)
    assert "privacy-protected-revision-plan" in serialized
    assert CANARY_EMAIL not in serialized


def test_apply_import_privacy_hydrates_persisted_job_and_persists_snapshot(tmp_path):
    store = JobStore(tmp_path / "imp_job")
    offline_cfg = _config(mode=PrivacyMode.OFFLINE)
    offline_fp = PrivacyPolicyEngine(offline_cfg).policy_fingerprint
    store.upsert_privacy_job(
        job_id="imp_job",
        privacy_mode=PrivacyMode.OFFLINE,
        state="NEW",
        source_classification=SourceClassification.UNKNOWN,
        policy_fingerprint=offline_fp,
        policy_snapshot=offline_cfg.model_dump(mode="json"),
    )
    # Caller host has default privacy.enabled=False -> MUST hydrate persisted offline job!
    host = SimpleNamespace(config=AppConfig())
    manifest = SimpleNamespace(job_id="imp_job")
    batch = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        frame_ids=["frame_0001"],
        timestamp_start=0.0,
        timestamp_end=1.0,
        blocks=[DocumentBlock(block_id="blk_1", block_type=BlockType.PARAGRAPH, text="safe")],
        model_name="external",
    )
    updated = _apply_import_privacy(host, store, manifest, [batch], _document(job_id="imp_job"))
    assert updated.privacy_view is not None
    assert updated.privacy_view.origin_kind == "untrusted_external_import"
    assert updated.privacy_view.policy_fingerprint == offline_fp
    persisted = store.load_privacy_job("imp_job")
    assert persisted is not None
    assert persisted["policy_snapshot"].get("mode") == "offline"
    assert persisted["policy_snapshot"].get("enabled") is True

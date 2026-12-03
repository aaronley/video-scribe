"""Phase 15 Privacy Shield end-to-end integration tests (T09/T15/T18/T21/T25/T26/T27).

All network traffic is intercepted with ``httpx.MockTransport`` spies; no real API
keys are used and no packet ever leaves the machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from video_scribe.cancellation import CancelToken, JobCancelledError
from video_scribe.config import PrivacyConfig, RecognitionConfig
from video_scribe.ingest.subtitles import transcribe_video_audio
from video_scribe.privacy.engine import FramePrepareInput, PrivacyEngine
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import (
    ManualRedactionBox,
    PrivacyContext,
    PrivacyGatewayError,
    PrivacyPolicyError,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.batcher import (
    BatchRecognizer,
    cache_fingerprint_matches,
    compute_recognition_cache_fingerprint,
)
from video_scribe.recognition.openai_vlm import OpenAIVLMRecognizer
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
)
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, VideoMeta
from video_scribe.state.store import JobStore
from video_scribe.stitching.pipeline import DocumentStitcher

NOW = datetime.now(UTC)
PUBLIC_IP = "93.184.216.34"
CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_EMP = "CANARY_EMP_88120"
CANARY_KEY = "sk-fake-canary-00000000000000000000"
LOCAL_PATH_MARK = "C:\\Users\\secret\\source.mp4"

_ALL_CATEGORIES = tuple(
    category
    for category in MarkCategory
    if category not in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}
)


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
        allowed_purposes=(
            RequestPurpose.RECOGNIZE_BATCH,
            RequestPurpose.BOUNDARY_ARBITER,
            RequestPurpose.ENDPOINT_PROBE,
            RequestPurpose.AUDIO_ASR,
        ),
        require_tls=True,
    )


def _config(**overrides) -> PrivacyConfig:
    data = {
        "approved_destinations": [_cloud_dest()],
        "mode": PrivacyMode.STRICT,
    }
    data.update(overrides)
    return PrivacyConfig.strict_default().model_copy(update=data)


def _auth(job_id: str = "job1", **overrides) -> AuthorizationRecord:
    payload = {
        "authorization_id": "auth1",
        "job_id": job_id,
        "source_classification": SourceClassification.INTERNAL_AUTHORIZED,
        "grantor_role": "owner",
        "allowed_categories": _ALL_CATEGORIES,
        "allowed_purposes": (
            RequestPurpose.RECOGNIZE_BATCH,
            RequestPurpose.AUDIO_ASR,
            RequestPurpose.BOUNDARY_ARBITER,
        ),
        "allowed_destination_ids": ("cloud1",),
        "issued_at_utc": (NOW - timedelta(minutes=1)).isoformat(timespec="seconds"),
        "expires_at_utc": (NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
    }
    payload.update(overrides)
    return AuthorizationRecord(**payload)


def _setup(tmp_path: Path):
    store = JobStore(tmp_path / "job")
    policy = PrivacyPolicyEngine(_config())
    validator = PrivacyValidator(policy)
    gateway = PrivacyGateway(
        store=store,
        policy_engine=policy,
        dns_resolver=lambda host, port: [PUBLIC_IP],
    )
    return store, policy, validator, gateway


def _write_z0(path: Path) -> str:
    """Synthetic Z0 keyframe: PII text, a colored sensitive bar, EXIF + PNG text."""
    arr = np.full((300, 400, 3), 250, dtype=np.uint8)
    arr[150:220, 40:380] = (20, 120, 220)  # sensitive colored bar
    arr[40:80, 40:380] = (40, 40, 40)  # header block
    image = Image.fromarray(arr)
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"
    exif[0x010E] = CANARY_EMAIL
    info = PngInfo()
    info.add_text("Comment", f"{CANARY_EMAIL} {LOCAL_PATH_MARK}")
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG", exif=exif.tobytes(), pnginfo=info)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ocr_provider(_image: Image.Image):
    return [
        OcrTextBox(
            text=f"Owner {CANARY_EMAIL} id {CANARY_EMP}",
            bbox_norm=NormBBox(x1=0.10, y1=0.15, x2=0.90, y2=0.25),
            confidence=0.98,
        )
    ]


def _frames(z0: Path, job_id: str = "job1") -> list[FramePrepareInput]:
    return [
        FramePrepareInput(
            image_path=z0,
            source=SourceRef(job_id=job_id, source_id="src_0001", frame_id="frame_0001"),
            text_context=f"employee {CANARY_EMP} email {CANARY_EMAIL}",
            original_filename="screen-recording.mp4",
            manual_boxes=(
                ManualRedactionBox(
                    bbox_norm=NormBBox(x1=0.55, y1=0.52, x2=0.95, y2=0.72),
                    category=MarkCategory.VIS_TEXT,
                    frame_id="frame_0001",
                    label="sensitive bar",
                ),
            ),
        )
    ]


def _keyframe(z0: Path) -> KeyframeRecord:
    return KeyframeRecord(
        frame_id="frame_0001",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(z0),
        width=400,
        height=300,
    )


def _prepared(tmp_path: Path):
    z0 = tmp_path / "keyframes" / "frame_0001.png"
    z0_sha = _write_z0(z0)
    store, policy, validator, gateway = _setup(tmp_path)
    engine = PrivacyEngine(
        policy_engine=policy,
        validator=validator,
        ocr_provider=_ocr_provider,
        require_visual_ocr=True,
    )
    outcome = engine.prepare_job(
        job_id="job1",
        frames=_frames(z0),
        z1_dir=tmp_path / "job" / "privacy" / "z1",
        texts={"anchor": f"contact {CANARY_EMAIL}"},
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth("job1"),
        destination_id="cloud1",
        model_id="gpt-x",
        normalized_url="https://api.example.com/v1/chat/completions",
        known_canaries=(CANARY_EMAIL, CANARY_EMP, CANARY_KEY),
    )
    return SimpleNamespace(
        z0=z0,
        z0_sha=z0_sha,
        store=store,
        policy=policy,
        validator=validator,
        gateway=gateway,
        engine=engine,
        outcome=outcome,
        auth=_auth("job1"),
    )


def _chat_response(text: str = "clean paragraph") -> httpx.Response:
    content = json.dumps({"blocks": [{"type": "paragraph", "text": text}]})
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
    )


def test_e2e_sanitized_frame_closed_loop_and_figure_crop(tmp_path: Path) -> None:
    ctx = _prepared(tmp_path)
    # Masking visual regions is conservative by design: independent validation
    # flags CONTENT_LOSS and requires human review before any automatic egress.
    assert ctx.outcome.decision == PrivacyDecision.REVIEW
    assert ctx.outcome.state.value == "REVIEW_REQUIRED"
    assert "CONTENT_LOSS" in {reason.value for reason in ctx.outcome.reason_codes}
    assert ctx.outcome.validation is not None
    assert len(ctx.outcome.artifacts) == 1
    artifact = ctx.outcome.artifacts[0]

    # (a) Z0 is immutable.
    assert hashlib.sha256(ctx.z0.read_bytes()).hexdigest() == ctx.z0_sha

    # (b) Drive the real recognizer through the gateway + Mock Transport spy.
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _chat_response()

    transport = httpx.MockTransport(handler)
    ctx.gateway.inner_async_transport = transport  # type: ignore[assignment]
    recognizer = OpenAIVLMRecognizer(
        RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x", api_key=""),
        privacy_gateway=ctx.gateway,
        privacy_authorization=ctx.auth,
        privacy_validator=ctx.validator,
        privacy_context=PrivacyContext(
            enabled=True,
            mode=PrivacyMode.STRICT,
            policy_fingerprint=ctx.policy.policy_fingerprint,
            destination_id="cloud1",
            authorization_id=ctx.auth.authorization_id,
        ),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        sanitized_artifacts={"frame_0001": artifact},
    )
    result = _run(
        recognizer.recognize_batch(
            "batch_0000", 0, [_keyframe(ctx.z0)], anchor=None
        )
    )
    _run(recognizer.aclose())

    assert len(seen) == 1
    body = seen[0].content.decode("utf-8", errors="ignore")
    assert result.blocks
    for canary in (CANARY_EMAIL, CANARY_EMP, CANARY_KEY, "canary"):
        assert canary not in body
    assert "secret" not in body.lower()
    assert "users" not in body.lower()
    assert "exif" not in body.lower()
    assert "phonecamera" not in body.lower() and "secretcamera" not in body.lower()
    assert artifact.output_path.exists()

    # (c) Stitch with the Z1 frames and verify the sanitized view.
    view = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint=ctx.policy.policy_fingerprint,
        shareable_external=True,
        origin_kind="cloud_sanitized",
    )
    figure = DocumentBlock(
        block_id="b1",
        block_type=BlockType.FIGURE,
        figure_bbox=NormBBox(x1=0.60, y1=0.58, x2=0.90, y2=0.70),
        figure_frame_id="frame_0001",
    )
    batch = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        frame_ids=["frame_0001"],
        blocks=[figure],
        timestamp_start=0.0,
        timestamp_end=1.0,
    )
    assets = tmp_path / "assets"
    doc, _decisions = DocumentStitcher().stitch(
        [batch],
        job_id="job1",
        source_video=str(ctx.z0),
        keyframes_by_id={"frame_0001": _keyframe(ctx.z0)},
        assets_dir=assets,
        z1_frame_paths={"frame_0001": artifact.output_path},
        privacy_view=view,
        opaque_source_id="opaque_source_123",
    )
    assert doc.privacy_view is not None
    assert doc.privacy_view.view_kind == "sanitized"
    assert doc.privacy_view.shareable_external is True
    assert doc.source_video == "opaque_source_123"
    assert str(ctx.z0) not in doc.model_dump_json()
    assert CANARY_EMAIL not in doc.model_dump_json()

    # (d) Figure crop is rendered from Z1 (masked black bar), never Z0 pixels.
    crop_files = sorted(assets.glob("fig_*.png"))
    assert crop_files, "expected a cropped figure asset"
    crop = np.asarray(Image.open(crop_files[0]).convert("RGB"))
    assert crop.size > 0
    assert float(crop.mean()) < 40.0  # Z1 bar is solid black
    z0_crop = np.asarray(Image.open(ctx.z0).convert("RGB"))[174:210, 240:360]
    assert float(z0_crop.mean()) > 100.0  # Z0 still has the blue sensitive pixels


def test_subtitle_privacy_gate_default_blocks_with_zero_requests(tmp_path: Path) -> None:
    video = tmp_path / "recording.mp4"
    video.write_bytes(b"\x00" * 1024)
    calls: list[httpx.Request] = []

    with pytest.raises(PrivacyPolicyError):
        transcribe_video_audio(
            video,
            cache_dir=tmp_path / "cache",
            base_url="https://api.example.com/v1",
            api_key=CANARY_KEY,
            privacy_config=PrivacyConfig.strict_default(),
            transport=httpx.MockTransport(lambda request: calls.append(request)),
        )
    assert calls == []


def test_subtitle_privacy_multipart_opaque_and_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import video_scribe.ingest.subtitles as subtitles

    video = tmp_path / "very-secret-recording.mp4"
    video.write_bytes(b"\x00" * 1024)

    def _fake_extract(_video: Path, target: Path) -> bool:
        target.write_bytes(b"ID3fake-audio-bytes")
        return True

    monkeypatch.setattr(subtitles, "_video_has_audio_stream", lambda _p: True)
    monkeypatch.setattr(subtitles, "_extract_mono_audio", _fake_extract)

    config = _config(allow_raw_audio_upload=True)
    store = JobStore(tmp_path / "job")
    policy = PrivacyPolicyEngine(config)
    validator = PrivacyValidator(policy, config=config)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"segments": [{"start": 0.0, "end": 1.0, "text": "hello"}]},
        )

    gateway = PrivacyGateway(
        store=store,
        policy_engine=policy,
        dns_resolver=lambda host, port: [PUBLIC_IP],
        inner_transport=httpx.MockTransport(handler),
    )
    auth = _auth(
        "job_audio",
        allowed_purposes=(RequestPurpose.AUDIO_ASR,),
    )
    cues, cached = transcribe_video_audio(
        video,
        cache_dir=tmp_path / "cache",
        base_url="https://api.example.com/v1",
        api_key=CANARY_KEY,
        model="whisper-1",
        privacy_config=config,
        privacy_gateway=gateway,
        privacy_authorization=auth,
        privacy_validator=validator,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert cached is False and len(cues) == 1
    assert len(seen) == 1
    body = seen[0].content
    assert b'filename="audio.mp3"' in body
    assert b"----VideoScribePrivacyBoundary7MA4YWxkTrZu0gW" in body
    assert b"very-secret-recording" not in body
    assert CANARY_KEY.encode() not in body

    # Cache is bound to the policy fingerprint: tampering invalidates it and the
    # deterministic transcriber path re-runs without any network call.
    cache_file = tmp_path / "cache" / "asr_transcript.json"
    raw = json.loads(cache_file.read_text(encoding="utf-8"))
    assert raw["privacy_mode"] is True
    assert raw["policy_fingerprint"] == policy.policy_fingerprint

    raw["policy_fingerprint"] = "fp_stale_policy"
    cache_file.write_text(json.dumps(raw), encoding="utf-8")
    cues2, cached2 = transcribe_video_audio(
        video,
        cache_dir=tmp_path / "cache",
        base_url="https://api.example.com/v1",
        api_key=CANARY_KEY,
        model="whisper-1",
        transcriber_fn=lambda _v, _m: [],
        privacy_config=config,
        privacy_gateway=gateway,
        privacy_authorization=auth,
        privacy_validator=validator,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert cached2 is False and cues2 == []
    refreshed = json.loads(cache_file.read_text(encoding="utf-8"))
    assert refreshed["policy_fingerprint"] == policy.policy_fingerprint

    refreshed["privacy_mode"] = False
    cache_file.write_text(json.dumps(refreshed), encoding="utf-8")
    _cues3, cached3 = transcribe_video_audio(
        video,
        cache_dir=tmp_path / "cache",
        base_url="https://api.example.com/v1",
        api_key=CANARY_KEY,
        model="whisper-1",
        transcriber_fn=lambda _v, _m: [],
        privacy_config=config,
        privacy_gateway=gateway,
        privacy_authorization=auth,
        privacy_validator=validator,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert cached3 is False
    assert len(seen) == 1


def test_unknown_request_outcome_is_not_retried(tmp_path: Path) -> None:
    ctx = _prepared(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.TimeoutException("blackholed")

    ctx.gateway.inner_async_transport = httpx.MockTransport(handler)  # type: ignore[assignment]
    recognizer = OpenAIVLMRecognizer(
        RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x", api_key=""),
        privacy_gateway=ctx.gateway,
        privacy_authorization=ctx.auth,
        privacy_validator=ctx.validator,
        privacy_context=PrivacyContext(
            enabled=True,
            mode=PrivacyMode.STRICT,
            policy_fingerprint=ctx.policy.policy_fingerprint,
            destination_id="cloud1",
        ),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        sanitized_artifacts={"frame_0001": ctx.outcome.artifacts[0]},
    )
    with pytest.raises(PrivacyGatewayError):
        _run(recognizer.recognize_batch("batch_0000", 0, [_keyframe(ctx.z0)]))
    _run(recognizer.aclose())

    assert len(calls) == 1
    events = ctx.store.list_privacy_audit_events("job1")
    unknown = [e for e in events if e["event_type"] == "UNKNOWN_REQUEST_OUTCOME"]
    assert len(unknown) == 1
    approval = ctx.store.load_privacy_approval(unknown[0]["approval_id"])
    assert approval is not None
    assert approval.dispatch_state == ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME


def test_cancel_token_stops_later_dispatch(tmp_path: Path) -> None:
    ctx = _prepared(tmp_path)
    calls: list[httpx.Request] = []
    ctx.gateway.inner_async_transport = httpx.MockTransport(  # type: ignore[assignment]
        lambda request: calls.append(request) or _chat_response()
    )
    token = CancelToken()
    token.cancel("cancelled", "user aborted")
    recognizer = OpenAIVLMRecognizer(
        RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x", api_key=""),
        privacy_gateway=ctx.gateway,
        privacy_authorization=ctx.auth,
        privacy_validator=ctx.validator,
        privacy_context=PrivacyContext(
            enabled=True,
            mode=PrivacyMode.STRICT,
            policy_fingerprint=ctx.policy.policy_fingerprint,
            destination_id="cloud1",
        ),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        sanitized_artifacts={"frame_0001": ctx.outcome.artifacts[0]},
        cancel_token=token,
    )
    with pytest.raises(JobCancelledError):
        _run(recognizer.recognize_batch("batch_0000", 0, [_keyframe(ctx.z0)]))
    _run(recognizer.aclose())
    assert calls == []


def test_batch_cache_privacy_namespace_and_policy_change(tmp_path: Path) -> None:
    strict = _config()
    ctx = PrivacyContext(
        enabled=True,
        mode=PrivacyMode.STRICT,
        policy_fingerprint=PrivacyPolicyEngine(strict).policy_fingerprint,
    )
    fp1 = compute_recognition_cache_fingerprint(
        RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x"),
        privacy_context=ctx,
    )
    assert fp1.startswith("v2:")

    relaxed = _config(mode=PrivacyMode.STANDARD)
    ctx2 = PrivacyContext(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        policy_fingerprint=PrivacyPolicyEngine(relaxed).policy_fingerprint,
    )
    fp2 = compute_recognition_cache_fingerprint(
        RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x"),
        privacy_context=ctx2,
    )
    assert fp1 != fp2
    assert cache_fingerprint_matches(fp1, fp2, allow_legacy_unfingerprinted=False) is False
    assert cache_fingerprint_matches(None, fp1, allow_legacy_unfingerprinted=False) is False

    with pytest.raises(PrivacyPolicyError):
        BatchRecognizer(
            backend=SimpleNamespace(model_name="m"),
            store=JobStore(tmp_path / "job"),
            config=RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x"),
            privacy_context=PrivacyContext(
                enabled=True, mode=PrivacyMode.STRICT, policy_fingerprint=""
            ),
            privacy_enabled=True,
        )


def test_batch_recognizer_refuses_legacy_unfingerprinted_cache(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    ctx = PrivacyContext(
        enabled=True,
        mode=PrivacyMode.STRICT,
        policy_fingerprint=PrivacyPolicyEngine(_config()).policy_fingerprint,
    )
    recognizer = BatchRecognizer(
        backend=SimpleNamespace(model_name="m"),
        store=store,
        config=RecognitionConfig(base_url="https://api.example.com/v1", model="gpt-x"),
        privacy_context=ctx,
        privacy_enabled=True,
    )
    assert recognizer.privacy_enabled is True
    assert cache_fingerprint_matches(None, ctx.policy_fingerprint) is True
    assert (
        cache_fingerprint_matches(
            None, ctx.policy_fingerprint, allow_legacy_unfingerprinted=False
        )
        is False
    )


def _write_job(tmp_path: Path, *, source_name: str = "screen-recording.mp4") -> Path:
    work = tmp_path / "work" / "job_web"
    store = JobStore(work)
    now = NOW.isoformat(timespec="seconds")
    from video_scribe.schemas.pipeline import JobManifest

    manifest_obj = JobManifest(
        job_id="job_web",
        video_meta=VideoMeta(
            path=str(tmp_path / source_name),
            duration_sec=1.0,
            width=400,
            height=300,
            fps=30.0,
            avg_fps=30.0,
        ),
        created_at=now,
        updated_at=now,
    )
    store.save_manifest(manifest_obj)
    z0 = work / "keyframes" / "frame_0001.png"
    _write_z0(z0)
    store.upsert_keyframes([_keyframe(z0)])
    return work


class _FakeHandler:
    def __init__(self) -> None:
        self.status: int | None = None
        self.payload = None
        self.body = b""
        self.content_type = ""
        self._incoming: dict = {}

    def send_json(self, status, payload, **_kwargs) -> None:
        self.status = int(status)
        self.payload = payload

    def send_bytes(self, status, payload: bytes, *, content_type="", **_kwargs) -> None:
        self.status = int(status)
        self.body = payload
        self.content_type = content_type

    def read_json_body(self, **_kwargs):
        return self._incoming

    def set_body(self, payload) -> None:
        self._incoming = payload


def _owner(work_root: Path, *, privacy: PrivacyConfig | None = None):
    return SimpleNamespace(
        work_root=work_root,
        output_root=work_root.parent / "output",
        _config=SimpleNamespace(privacy=privacy or _config()),
        _settings_store=None,
    )


def test_web_privacy_center_full_loop_and_escalation_rejected(tmp_path: Path) -> None:
    from video_scribe.web import routes_privacy

    _write_job(tmp_path)
    owner = _owner(tmp_path / "work", privacy=_config())
    handler = _FakeHandler()

    assert routes_privacy.handle_privacy_get(
        handler, owner, "/api/privacy/policy", {}, head_only=False
    )
    assert handler.status == 200
    assert handler.payload["limitation_statement"]
    assert "absolute anonymization" in handler.payload["limitation_statement"]

    assert routes_privacy.handle_privacy_post(
        handler, owner, "/api/jobs/job_web/privacy/prepare"
    )
    assert handler.status == 200
    assert handler.payload["prepare"]["artifact_count"] >= 1

    assert routes_privacy.handle_privacy_get(
        handler, owner, "/api/jobs/job_web/privacy", {}, head_only=False
    )
    assert handler.status == 200
    assert handler.payload["job_id"] == "job_web"
    assert handler.payload["artifacts"]

    # Frontend-forged user_confirmed privilege escalation is rejected.
    handler.set_body(
        {
            "grantor_role": "user_confirmed",
            "source_classification": "unknown",
            "allowed_categories": ["TEXT_ENTITY"],
            "allowed_purposes": ["recognize_batch"],
            "allowed_destination_ids": ["cloud1"],
        }
    )
    assert routes_privacy.handle_privacy_post(
        handler, owner, "/api/jobs/job_web/privacy/approve"
    )
    assert handler.status == 400
    assert handler.payload["ok"] is False

    handler.set_body(
        {
            "grantor_role": "owner",
            "source_classification": "internal_authorized",
            "allowed_categories": ["TEXT_ENTITY"],
            "allowed_purposes": ["recognize_batch"],
            "allowed_destination_ids": ["cloud1"],
        }
    )
    assert routes_privacy.handle_privacy_post(
        handler, owner, "/api/jobs/job_web/privacy/approve"
    )
    assert handler.status == 200, handler.payload
    auth_id = handler.payload["authorization_id"]
    assert auth_id

    assert routes_privacy.handle_privacy_get(
        handler, owner, "/api/jobs/job_web/privacy/preview/frame_0001", {}, head_only=False
    )
    assert handler.status == 200
    assert handler.body[:4] == b"\x89PNG"

    assert routes_privacy.handle_privacy_get(
        handler, owner, "/api/jobs/job_web/privacy/report", {}, head_only=False
    )
    assert handler.status == 200
    assert handler.payload["limitation_statement"]

    handler.set_body({"authorization_id": auth_id})
    assert routes_privacy.handle_privacy_post(
        handler, owner, "/api/jobs/job_web/privacy/revoke"
    )
    assert handler.status == 200
    assert handler.payload["revoked_count"] >= 1


def test_cli_privacy_exit_codes_and_limitation(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from video_scribe.cli_privacy import (
        EXIT_BLOCKED,
        EXIT_LOCAL_ONLY,
        EXIT_OK,
        EXIT_REVIEW_REQUIRED,
        privacy_app,
    )

    runner = CliRunner()
    benign = tmp_path / "benign-recording.mp4"
    benign.write_bytes(b"0")
    secret = tmp_path / "secret-recording.mp4"
    secret.write_bytes(b"0")

    result = runner.invoke(privacy_app, ["scan", str(benign), "--json"])
    assert result.exit_code == EXIT_OK
    assert json.loads(result.stdout)["network_requests"] == 0

    result = runner.invoke(privacy_app, ["scan", str(secret), "--json"])
    assert result.exit_code == EXIT_REVIEW_REQUIRED

    result = runner.invoke(privacy_app, ["scan", str(benign), "--mode", "offline", "--json"])
    assert result.exit_code == EXIT_LOCAL_ONLY

    result = runner.invoke(privacy_app, ["scan", str(secret), "--mode", "blocked", "--json"])
    assert result.exit_code != EXIT_OK

    result = runner.invoke(privacy_app, ["policy", "--json"])
    assert result.exit_code == EXIT_OK
    payload = json.loads(result.stdout)
    assert "cannot guarantee absolute anonymization" in payload["limitation_statement"]
    assert not payload.get("claims_total_anonymization", False)

    # Non-privacy failure maps to the blocked class, never a green exit.
    assert EXIT_BLOCKED == 12


def test_cli_offline_extract_and_check_vlm_make_zero_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from video_scribe import cli

    video = tmp_path / "demo.mp4"
    video.write_bytes(b"0")
    seen: list[str] = []

    class _Pipeline:
        def extract(self, _video, **kwargs):
            seen.append("extract")
            return SimpleNamespace(job_id="job_cli", output_dir=str(tmp_path))

    def _fake_pipeline(_config, **kwargs):
        assert kwargs["privacy_mode"] == "offline"
        return _Pipeline()

    monkeypatch.setattr(cli, "_pipeline", _fake_pipeline)
    monkeypatch.setattr(cli, "_print_result", lambda _result: None)
    result = CliRunner().invoke(
        cli.app,
        ["extract", str(video), "--privacy-mode", "offline"],
    )
    assert result.exit_code == 0
    assert seen == ["extract"]

    # Offline mode must short-circuit before any network use. A configured (fake)
    # key is supplied so the offline branch is reached instead of the earlier
    # auth-presence gate.
    monkeypatch.setenv("VIDEO_SCRIBE_VLM_API_KEY", CANARY_KEY)
    result = CliRunner().invoke(
        cli.app,
        [
            "check-vlm",
            "--privacy-mode",
            "offline",
            "--base-url",
            "https://api.example.com/v1",
            "--model",
            "gpt-x",
            "--json",
        ],
    )
    assert result.exit_code == 11
    assert '"OFFLINE_MODE"' in result.output


def test_cli_check_vlm_offline_without_key_reports_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from video_scribe import cli

    monkeypatch.delenv("VIDEO_SCRIBE_VLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    result = CliRunner().invoke(
        cli.app,
        [
            "check-vlm",
            "--privacy-mode",
            "offline",
            "--base-url",
            "https://api.example.com/v1",
            "--model",
            "gpt-x",
            "--json",
        ],
    )
    assert result.exit_code == 11
    assert '"OFFLINE_MODE"' in result.output


def _model_document(*, view: PrivacyViewMetadata) -> MergedDocument:
    return MergedDocument(
        job_id="job1",
        title="Demo",
        source_video=LOCAL_PATH_MARK,
        blocks=[DocumentBlock(block_id="b1", block_type=BlockType.PARAGRAPH, text="hello")],
        privacy_view=view,
    )


def test_export_view_separation_and_store_rejects_local_full(tmp_path: Path) -> None:
    from video_scribe.export.markdown import export_markdown, write_provenance
    from video_scribe.schemas.export import ExportOptions

    sanitized = _model_document(
        view=PrivacyViewMetadata(
            view_kind="sanitized",
            policy_fingerprint="fp1",
            shareable_external=True,
            origin_kind="cloud_sanitized",
        )
    )
    artifact = export_markdown(sanitized, tmp_path / "out", ExportOptions())
    text = Path(artifact.path).read_text(encoding="utf-8")
    assert "privacy_view: sanitized" in text
    assert "shareable_external: true" in text
    assert "source_id: opaque_" in text
    assert LOCAL_PATH_MARK not in text

    local_full = _model_document(
        view=PrivacyViewMetadata(
            view_kind="local_full",
            policy_fingerprint="fp1",
            shareable_external=False,
        )
    )
    artifact_local = export_markdown(local_full, tmp_path / "out_local", ExportOptions())
    local_text = Path(artifact_local.path).read_text(encoding="utf-8")
    assert "shareable_external: false" in local_text
    assert LOCAL_PATH_MARK in local_text

    write_provenance(sanitized, tmp_path / "prov")
    prov_text = (tmp_path / "prov" / "provenance.json").read_text(encoding="utf-8")
    assert LOCAL_PATH_MARK not in prov_text

    store = JobStore(tmp_path / "job")
    with pytest.raises(ValueError):
        store.save_merged_document(local_full)


def test_review_server_exposes_and_validates_privacy_view(tmp_path: Path) -> None:
    from video_scribe.export.review_server import ReviewSyncServer

    work = tmp_path / "job"
    store = JobStore(work)
    doc = _model_document(
        view=PrivacyViewMetadata(
            view_kind="sanitized",
            policy_fingerprint="fp1",
            shareable_external=False,
        )
    )
    store.save_merged_document(doc)
    server = ReviewSyncServer(
        job_id="job1",
        work_dir=work,
        report_path=tmp_path / "report.html",
    )
    try:
        state = server._read_status_payload()
        assert state["privacy_view"]["view_kind"] == "sanitized"
        assert state["shareable_external"] is False
        assert state["external_writeback_allowed"] is False
    finally:
        server.stop()


def test_condition8_manual_box_prepare_approve_recognize_stitch_closed_loop(
    tmp_path: Path,
) -> None:
    """Full Condition 8 closed loop: manual box -> prepare -> preview -> approve ->
    pipeline Z1 reuse (no overwrite!) -> validator -> mock cloud VLM -> Z1 figure crop.
    """
    import base64
    import io

    from video_scribe.config import AppConfig
    from video_scribe.pipeline import VideoScribePipeline
    from video_scribe.pipeline_common import _prepare_privacy_stage
    from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
    from video_scribe.web.privacy_views import (
        approve_job_privacy,
        prepare_job_privacy,
        resolve_privacy_preview_image,
    )

    work_root = tmp_path / "work"
    job_id = "job_closed_loop"
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    z0_path = store.keyframes_dir / "kf_0001.png"

    # Build a synthetic Z0 frame with a bright red sensitive box in [0.1..0.4, 0.1..0.4].
    img = Image.new("RGB", (200, 200), color=(255, 255, 255))
    arr = np.array(img)
    arr[20:80, 20:80] = (255, 0, 0)
    Image.fromarray(arr).save(z0_path, format="PNG")
    z0_sha_before = hashlib.sha256(z0_path.read_bytes()).hexdigest()

    kf = KeyframeRecord(
        frame_id="kf_0001",
        seq_index=0,
        timestamp_sec=1.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(z0_path),
        width=200,
        height=200,
    )
    store.upsert_keyframe(kf)
    now_iso = NOW.isoformat(timespec="seconds")
    manifest = JobManifest(
        job_id=job_id,
        video_meta=VideoMeta(
            path=LOCAL_PATH_MARK,
            duration_sec=5.0,
            width=200,
            height=200,
            fps=30.0,
            avg_fps=30.0,
            codec="h264",
            file_size_bytes=1024,
            sha256_head="abcdef123456",
        ),
        created_at=now_iso,
        updated_at=now_iso,
        current_stage=StageName.EXTRACT_FRAMES,
        status=JobStatus.PAUSED,
        total_keyframes=1,
    )
    store.save_manifest(manifest)

    cfg = _config()
    # 1. Prepare with ManualRedactionBox covering the red sensitive region.
    prep = prepare_job_privacy(
        work_root,
        job_id,
        privacy_config=cfg,
        source_classification="internal_authorized",
        manual_boxes=[
            {"x1": 0.1, "y1": 0.1, "x2": 0.4, "y2": 0.4, "category": "VIS_TEXT"},
        ],
    )
    assert prep["prepare"]["artifact_count"] == 1

    # 2. Preview Z1 candidate and verify red sensitive pixels are completely masked.
    preview_status, preview_path, _mime = resolve_privacy_preview_image(
        work_root, job_id, "kf_0001", zone="z1"
    )
    assert preview_status == "ok" and preview_path is not None
    prepared_z1_bytes = preview_path.read_bytes()
    prepared_z1_sha = hashlib.sha256(prepared_z1_bytes).hexdigest()
    with Image.open(io.BytesIO(prepared_z1_bytes)) as z1_img:
        patch = np.array(z1_img.convert("RGB"))[25:75, 25:75]
        assert int(np.max(patch[:, :, 0])) < 100, "ManualRedactionBox must mask red region"

    # 3. Server-side approval.
    approve_job_privacy(
        work_root,
        job_id,
        grantor_role="owner",
        source_classification="internal_authorized",
        allowed_categories=["VIS_TEXT", "IMG_METADATA", "TEXT_ENTITY"],
        allowed_purposes=["recognize_batch"],
        allowed_destination_ids=["cloud1"],
    )

    # 4. Run pipeline privacy stage WITHOUT passing privacy.enabled=True on AppConfig:
    #    - Must hydrate persisted privacy job config (Condition 6: no silent downgrade!)
    #    - Must pick up persisted approval
    #    - Must reuse the EXACT prepared ManualRedactionBox Z1 artifact (Condition 8: no overwrite!)
    rec_cfg = RecognitionConfig(
        provider="openai_compatible",
        base_url="https://api.example.com/v1",
        model="gpt-x",
        api_key=CANARY_KEY,
    )
    host = VideoScribePipeline(
        AppConfig(recognition=rec_cfg),  # privacy.enabled=False on caller config!
        work_root=work_root,
    )
    runtime = _prepare_privacy_stage(host, store, manifest, [kf])
    assert runtime is not None
    assert runtime.artifacts["kf_0001"].artifact_ref.sha256 == prepared_z1_sha
    assert runtime.artifacts["kf_0001"].frozen_bytes == prepared_z1_bytes

    # 5. Dispatch through OpenAIVLMRecognizer + PrivacyGateway Mock Transport Spy.
    captured: list[bytes] = []

    def _mock_vlm(request: httpx.Request) -> httpx.Response:
        captured.append(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "blocks": [
                                        {
                                            "block_type": "figure",
                                            "text": "Sanitized Figure",
                                            "figure_type": "diagram",
                                            "figure_bbox": {
                                                "x1": 0.05,
                                                "y1": 0.05,
                                                "x2": 0.45,
                                                "y2": 0.45,
                                            },
                                            "figure_frame_id": "kf_0001",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    runtime.gateway.dns_resolver = lambda _h, _p: [PUBLIC_IP]
    runtime.gateway.inner_async_transport = httpx.MockTransport(_mock_vlm)
    recognizer = OpenAIVLMRecognizer(
        rec_cfg,
        privacy_gateway=runtime.gateway,
        privacy_authorization=runtime.authorization,
        privacy_validator=runtime.validator,
        source_classification=runtime.source_classification,
        sanitized_artifacts=runtime.artifacts,
    )
    batch = _run(recognizer.recognize_batch("batch_0000", 0, (kf,)))
    assert len(captured) == 1
    body_json = json.loads(captured[0].decode("utf-8"))
    data_uri = next(
        part["image_url"]["url"]
        for part in body_json["messages"][1]["content"]
        if isinstance(part, dict) and part.get("type") == "image_url"
    )
    wire_img_bytes = base64.b64decode(data_uri.split(",", 1)[1])
    with Image.open(io.BytesIO(wire_img_bytes)) as wire_img:
        assert not wire_img.getexif()
        wire_patch = np.array(wire_img.convert("RGB"))[25:75, 25:75]
        assert int(np.max(wire_patch[:, :, 0])) < 100

    # 6. Local reconstruction/stitching crops strictly from Z1 masked frame; Z0 untouched.
    stitcher = DocumentStitcher()
    doc, _decisions = stitcher.stitch(
        [batch],
        job_id=job_id,
        source_video=LOCAL_PATH_MARK,
        keyframes_by_id={"kf_0001": kf},
        assets_dir=store.assets_dir,
        z1_frame_paths=runtime.z1_frame_paths,
        privacy_view=PrivacyViewMetadata(
            view_kind="sanitized",
            policy_fingerprint=runtime.policy_fingerprint,
            shareable_external=False,
            origin_kind="cloud_sanitized",
        ),
        opaque_source_id="src_closed_loop",
    )
    assert doc.privacy_view is not None and doc.privacy_view.view_kind == "sanitized"
    assert doc.source_video == "src_closed_loop"
    fig_block = next(b for b in doc.blocks if b.block_type == BlockType.FIGURE)
    assert fig_block.figure_asset_path
    crop_file = store.assets_dir / Path(fig_block.figure_asset_path).name
    with Image.open(crop_file) as crop_img:
        crop_arr = np.array(crop_img.convert("RGB"))
        # Zero bright-red Z0 pixels leaked into the Z1 figure crop!
        red_mask = (crop_arr[:, :, 0] > 200) & (crop_arr[:, :, 1] < 50) & (crop_arr[:, :, 2] < 50)
        assert not np.any(red_mask)
    assert hashlib.sha256(z0_path.read_bytes()).hexdigest() == z0_sha_before


def test_reprepare_replaces_stale_z1_and_supports_frame_scoped_manual_boxes(
    tmp_path: Path,
) -> None:
    """Re-preparing replaces older unmasked Z1 refs and scopes ManualRedactionBox per frame."""
    import io

    from video_scribe.privacy.engine import load_verified_z1_artifacts
    from video_scribe.web.privacy_views import (
        prepare_job_privacy,
        resolve_privacy_preview_image,
    )

    work_root = tmp_path / "work"
    job_id = "job_multiframe_reprepare"
    store = JobStore(work_root / job_id)
    for idx, fid in enumerate(("kf_0001", "kf_0002")):
        p = store.keyframes_dir / f"{fid}.png"
        arr = np.full((100, 100, 3), 255, dtype=np.uint8)
        arr[10:40, 10:40] = (255, 0, 0)
        Image.fromarray(arr).save(p, format="PNG")
        store.upsert_keyframe(
            KeyframeRecord(
                frame_id=fid,
                seq_index=idx,
                timestamp_sec=float(idx),
                trigger_kind=FrameTriggerKind.INITIAL,
                image_path=str(p),
                width=100,
                height=100,
            )
        )

    cfg = _config()
    fp = PrivacyPolicyEngine(cfg).policy_fingerprint
    # 1. First prepare WITHOUT manual boxes (leaves red box unmasked).
    prepare_job_privacy(
        work_root, job_id, privacy_config=cfg, source_classification="internal_authorized"
    )
    # 2. Re-prepare WITH a frame-scoped ManualRedactionBox targeting ONLY kf_0001.
    prepare_job_privacy(
        work_root,
        job_id,
        privacy_config=cfg,
        source_classification="internal_authorized",
        manual_boxes=[
            {
                "x1": 0.1,
                "y1": 0.1,
                "x2": 0.4,
                "y2": 0.4,
                "category": "VIS_TEXT",
                "frame_id": "kf_0001",
            }
        ],
    )
    # Only the latest 2 Z1 refs remain (no stale unmasked duplicate for kf_0001).
    z1_rows = [r for r in store.list_privacy_artifact_refs(job_id) if r["zone"] == "Z1"]
    assert len(z1_rows) == 2

    reused = load_verified_z1_artifacts(store, job_id, policy_fingerprint=fp)
    assert set(reused) == {"kf_0001", "kf_0002"}
    with Image.open(io.BytesIO(reused["kf_0001"].frozen_bytes)) as img1:
        assert int(np.max(np.array(img1.convert("RGB"))[15:35, 15:35, 0])) < 100
    with Image.open(io.BytesIO(reused["kf_0002"].frozen_bytes)) as img2:
        assert int(np.max(np.array(img2.convert("RGB"))[15:35, 15:35, 0])) > 200

    status, preview_path, _mime = resolve_privacy_preview_image(
        work_root, job_id, "kf_0001", zone="z1"
    )
    assert status == "ok" and preview_path is not None
    with Image.open(preview_path) as prev_img:
        assert int(np.max(np.array(prev_img.convert("RGB"))[15:35, 15:35, 0])) < 100

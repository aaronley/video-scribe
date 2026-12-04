"""Track 3A: structured minimal projection, authorized Z1 crops, and outbound payload."""

from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from video_scribe.config import PrivacyConfig, PrivacyProjectionConfig
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PreparedFrameArtifact,
    PrivacyPolicyError,
    StructuredProjectionResult,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.projection import (
    FigureCropCandidate,
    build_structured_outbound_payload,
    build_structured_projection,
)
from video_scribe.privacy.pseudonymizer import Pseudonymizer
from video_scribe.privacy.validator import _PATH_PATTERNS, PrivacyValidator
from video_scribe.recognition.prompts import build_structured_projection_prompt
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
)

JOB_ID = "job-1"
SOURCE_ID = "src-1"
EMAIL = "alice@example.com"


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


def _config(
    *,
    allow_crops: bool = True,
    max_crops: int = 6,
    min_retention: float = 0.80,
) -> PrivacyConfig:
    return PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        require_authorization=True,
        allow_unapproved_destinations=True,
        projection=PrivacyProjectionConfig(
            allow_authorized_figure_crops=allow_crops,
            max_figure_crops_per_batch=max_crops,
            min_body_retention_ratio=min_retention,
        ),
    )


def _auth() -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id="auth-1",
        job_id=JOB_ID,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        issued_at_utc=_iso(timedelta(minutes=-1)),
        expires_at_utc=_iso(timedelta(hours=1)),
    )


def _bbox(x1: float, y1: float, x2: float, y2: float) -> NormBBox:
    return NormBBox(x1=x1, y1=y1, x2=x2, y2=y2)


def _png(width: int = 200, height: int = 100) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _artifact(
    engine: PrivacyPolicyEngine,
    *,
    frame_id: str = "f1",
    png: bytes | None = None,
    sha256: str | None = None,
    policy_fingerprint: str | None = None,
    tmp_path: Path | None = None,
) -> PreparedFrameArtifact:
    payload = png or _png()
    reference = SanitizedArtifactRef(
        artifact_id=f"art-{frame_id}",
        source_id=SOURCE_ID,
        frame_id=frame_id,
        content_type="image/png",
        sha256=sha256 or hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
        policy_fingerprint=policy_fingerprint or engine.policy_fingerprint,
    )
    return PreparedFrameArtifact(
        artifact_ref=reference,
        output_path=(tmp_path or Path(".")) / "z1" / f"{frame_id}.png",
        frozen_bytes=payload,
    )


def _block(text: str = "Body text", *, block_id: str = "b1") -> DocumentBlock:
    return DocumentBlock(block_id=block_id, block_type=BlockType.PARAGRAPH, text=text)


def _projection(
    blocks: list[DocumentBlock],
    *,
    engine: PrivacyPolicyEngine | None = None,
    pseudonymizer: Pseudonymizer | None = None,
    crops: list[FigureCropCandidate] | None = None,
    artifacts: dict[str, PreparedFrameArtifact] | None = None,
    config: PrivacyConfig | None = None,
) -> StructuredProjectionResult:
    active_engine = engine or PrivacyPolicyEngine(_config())
    return build_structured_projection(
        blocks,
        job_id=JOB_ID,
        source_id=SOURCE_ID,
        policy_engine=active_engine,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        pseudonymizer=pseudonymizer,
        candidate_figure_crops=crops or (),
        z1_artifacts_by_frame=artifacts,
        config=config or active_engine.config,
    )


def _payload(
    body: dict[str, object],
    *,
    destination_id: str = "cloud-1",
    job_id: str = JOB_ID,
) -> ImmutableOutboundPayload:
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url="https://api.example.com/v1/chat",
        destination_id=destination_id,
        model_id="model-x",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        content_type="application/json; charset=utf-8",
        body_bytes=json.dumps(body).encode("utf-8"),
        job_id=job_id,
    )


# --------------------------------------------------------------------- text
def test_projection_pseudonymizes_all_text_fields_and_reuses_placeholders() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    block = DocumentBlock(
        block_id="b1",
        block_type=BlockType.TABLE,
        text=f"Contact {EMAIL} today",
        table_headers=[f"Owner {EMAIL}"],
        table_rows=[["Call 13800138000 now"]],
        mermaid_code="flowchart TD",
        heading_numbering="1.1",
    )
    result = _projection([block], pseudonymizer=pseudo)
    projected = result.projected_blocks[0]
    assert "[EMAIL_001]" in projected.text
    assert EMAIL not in projected.text
    assert projected.table_headers == ["Owner [EMAIL_001]"]
    assert projected.table_rows == [["Call [PHONE_001] now"]]
    assert projected.mermaid_code == "flowchart TD"
    assert projected.heading_numbering == "1.1"
    assert result.decision == PrivacyDecision.ALLOW
    assert result.reason_codes == ()
    assert result.body_retention_ratio == 1.0
    assert result.mapping_epoch == pseudo.mapping_epoch()


def test_projection_default_non_reversible_redacts_and_escalates() -> None:
    result = _projection([_block(EMAIL)])
    assert result.projected_blocks[0].text == "[REDACTED_EMAIL]"
    assert result.body_retention_ratio == 0.0
    assert ReasonCode.CONTENT_LOSS in result.reason_codes
    assert result.decision == PrivacyDecision.REVIEW
    assert result.mapping_epoch == ""


def test_projection_empty_blocks_retains_full_body() -> None:
    result = _projection([])
    assert result.body_retention_ratio == 1.0
    assert result.decision == PrivacyDecision.ALLOW
    assert result.projected_blocks == ()


def test_projection_preserves_code_markdown_structure() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    block = DocumentBlock(
        block_id="b1",
        block_type=BlockType.CODE,
        text=f"curl `{EMAIL}` now",
        code_language="bash",
    )
    result = _projection([block], pseudonymizer=pseudo)
    projected = result.projected_blocks[0]
    assert projected.text == "curl `[EMAIL_001]` now"
    assert projected.code_language == "bash"


# -------------------------------------------------------------------- crops
def test_authorized_crop_roundtrip_and_outbound_payload(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, tmp_path=tmp_path)
    bbox = _bbox(0.0, 0.0, 0.4, 0.4)
    result = _projection(
        [_block()],
        engine=engine,
        crops=[FigureCropCandidate(frame_id="f1", bbox_norm=bbox)],
        artifacts={"f1": artifact},
    )
    assert result.decision == PrivacyDecision.ALLOW
    assert len(result.authorized_crops) == 1
    crop = result.authorized_crops[0]
    assert crop.frame_id == "f1"
    assert crop.bbox_norm == bbox
    assert crop.content_type == "image/png"
    assert crop.crop_sha256 == hashlib.sha256(crop.crop_bytes).hexdigest()

    payload = build_structured_outbound_payload(
        result,
        destination_id="cloud-1",
        model_id="model-x",
        normalized_url="https://api.example.com/v1/chat",
        job_id=JOB_ID,
    )
    body = json.loads(payload.body_bytes.decode("utf-8"))
    assert body["structured_projection"] is True
    assert body["blocks"][0]["block_id"] == "b1"
    assert body["figures"][0]["frame_id"] == "f1"
    assert body["figures"][0]["bbox_norm"] == [0.0, 0.0, 0.4, 0.4]
    assert body["figures"][0]["data_uri"].startswith("data:image/png;base64,")
    assert len(payload.artifact_refs) == 1
    assert payload.artifact_refs[0].artifact_id == "art-f1"
    assert EMAIL.encode() not in payload.body_bytes


def test_outbound_payload_fails_closed_when_decision_is_not_allow() -> None:
    result = _projection([_block(EMAIL)])
    assert result.decision != PrivacyDecision.ALLOW
    with pytest.raises(PrivacyPolicyError):
        build_structured_outbound_payload(
            result,
            destination_id="cloud-1",
            model_id="model-x",
            normalized_url="https://api.example.com/v1/chat",
            job_id=JOB_ID,
        )


def test_missing_z1_artifact_reports_content_loss() -> None:
    result = _projection(
        [_block()],
        crops=[FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.4, 0.4))],
    )
    assert result.authorized_crops == ()
    assert ReasonCode.CONTENT_LOSS in result.reason_codes
    assert result.decision == PrivacyDecision.REVIEW


def test_split_crop_union_bypass_is_rejected(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, tmp_path=tmp_path)
    crops = [
        FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.5, 1.0)),
        FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.5, 0.0, 1.0, 1.0)),
    ]
    result = _projection(
        [_block()], engine=engine, crops=crops, artifacts={"f1": artifact}
    )
    assert len(result.authorized_crops) == 1
    assert ReasonCode.CONTENT_LOSS in result.reason_codes
    assert result.decision == PrivacyDecision.REVIEW


def test_single_oversized_crop_is_rejected(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, tmp_path=tmp_path)
    result = _projection(
        [_block()],
        engine=engine,
        crops=[FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.95, 0.95))],
        artifacts={"f1": artifact},
    )
    assert result.authorized_crops == ()
    assert ReasonCode.CONTENT_LOSS in result.reason_codes


def test_max_crops_per_batch_is_enforced(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config(max_crops=1))
    artifacts = {
        "f1": _artifact(engine, frame_id="f1", tmp_path=tmp_path),
        "f2": _artifact(engine, frame_id="f2", tmp_path=tmp_path),
    }
    crops = [
        FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.4, 0.4)),
        FigureCropCandidate(frame_id="f2", bbox_norm=_bbox(0.0, 0.0, 0.4, 0.4)),
    ]
    result = _projection(
        [_block()], engine=engine, crops=crops, artifacts=artifacts
    )
    assert len(result.authorized_crops) == 1
    assert ReasonCode.CONTENT_LOSS in result.reason_codes


def test_crops_disabled_reports_content_loss(tmp_path: Path) -> None:
    config = _config(allow_crops=False)
    engine = PrivacyPolicyEngine(config)
    artifact = _artifact(engine, tmp_path=tmp_path)
    result = _projection(
        [_block()],
        engine=engine,
        config=config,
        crops=[FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.4, 0.4))],
        artifacts={"f1": artifact},
    )
    assert result.authorized_crops == ()
    assert ReasonCode.CONTENT_LOSS in result.reason_codes
    assert result.decision == PrivacyDecision.REVIEW


def test_tampered_crop_sha_is_rejected(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, sha256="0" * 64, tmp_path=tmp_path)
    result = _projection(
        [_block()],
        engine=engine,
        crops=[FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.4, 0.4))],
        artifacts={"f1": artifact},
    )
    assert result.authorized_crops == ()
    assert ReasonCode.CONTENT_LOSS in result.reason_codes


def test_crop_policy_fingerprint_mismatch_is_rejected(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, policy_fingerprint="stale-fingerprint", tmp_path=tmp_path)
    result = _projection(
        [_block()],
        engine=engine,
        crops=[FigureCropCandidate(frame_id="f1", bbox_norm=_bbox(0.0, 0.0, 0.4, 0.4))],
        artifacts={"f1": artifact},
    )
    assert result.authorized_crops == ()
    assert ReasonCode.CONTENT_LOSS in result.reason_codes


# -------------------------------------------------------------------- prompt
def test_structured_projection_prompt_is_neutral_and_preserves_tokens() -> None:
    prompt = build_structured_projection_prompt(block_count=3, figure_count=2)
    lowered = prompt.lower()
    for banned in ("secret", "protected", "confidential", "受保护", "机密", "绝密"):
        assert banned not in lowered
    assert "[TAG_NNN]" in prompt
    assert "[[VS_ESC:" in prompt
    assert "3" in prompt
    assert "2" in prompt


# ----------------------------------------------------------------- validator
def _validate(body: dict[str, object], config: PrivacyConfig | None = None) -> object:
    cfg = config or _config()
    engine = PrivacyPolicyEngine(cfg)
    result = PrivacyValidator(engine).validate_candidate_request(
        _payload(body),
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    return result


def test_validator_allows_structured_projection_within_crop_limit() -> None:
    result = _validate(
        {"structured_projection": True, "blocks": [], "figures": [{}, {}]}
    )
    assert result.decision == PrivacyDecision.ALLOW


def test_validator_blocks_crops_when_disallowed() -> None:
    result = _validate(
        {"structured_projection": True, "blocks": [], "figures": [{}]},
        _config(allow_crops=False),
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes


def test_validator_blocks_too_many_crops() -> None:
    result = _validate(
        {"structured_projection": True, "blocks": [], "figures": [{}, {}]},
        _config(max_crops=1),
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes


def test_validator_does_not_treat_plain_json_as_projection() -> None:
    result = _validate({"messages": [{"content": "hello"}]})
    assert result.decision == PrivacyDecision.ALLOW


def test_path_patterns_catch_local_paths_without_url_false_positives() -> None:
    blocked = [
        "C:\\tmp\\x",
        "C:/tmp/x",
        "\\\\host\\share\\x",
        "//host/share/x",
        "/tmp/x",
        "/var/log/x",
        "/etc/passwd",
        "/opt/x",
        "/private/x",
        "/mnt/x",
        "file:///tmp/x",
    ]
    for text in blocked:
        assert any(pattern.search(text) for pattern in _PATH_PATTERNS), text
    assert not any(
        pattern.search("https://api.example.com/v1/var/foo") for pattern in _PATH_PATTERNS
    )


def test_validator_blocks_local_path_in_json_body() -> None:
    result = _validate({"messages": [{"content": "C:\\tmp\\x"}]})
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes

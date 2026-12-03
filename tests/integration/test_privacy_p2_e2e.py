"""P2 privacy-shield end-to-end integration tests.

Covers EXIF-upright visual detection, multi-engine semantic detection, PR-009
propagation (prompt -> parse -> stitch -> Markdown/Report), unsafe figure-crop
quarantine, P0-1 manual-box binding/reuse, persisted-finding policy gates, and
the two frozen synthetic privacy benchmarks.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from video_scribe.benchmark import run_synthetic_benchmarks
from video_scribe.config import PrivacyConfig
from video_scribe.export.markdown import render_markdown
from video_scribe.export.report import build_report_payload
from video_scribe.pipeline_common import _prepare_privacy_stage
from video_scribe.privacy.engine import PrivacyEngine, load_verified_z1_artifacts
from video_scribe.privacy.models import (
    ManualRedactionBox,
    SanitizedArtifactRef,
    compute_manual_boxes_sha256,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.openai_vlm import parse_blocks_payload
from video_scribe.recognition.prompts import build_user_prompt
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    NormBBox,
    PrivacyViewMetadata,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportOptions
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyFinding,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.stitching.pipeline import DocumentStitcher

NOW = datetime.now(UTC)
CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_EMP = "CANARY_EMP_88120"


def _policy_config() -> PrivacyConfig:
    return PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        require_authorization=False,
        approved_destinations=[
            ApprovedDestination(
                destination_id="cloud1",
                trust_class=DestinationTrustClass.APPROVED_CLOUD,
                scheme="https",
                host="api.example.com",
                path_prefix="/v1",
            )
        ],
    )


def _engine(ocr) -> PrivacyEngine:
    config = _policy_config()
    policy = PrivacyPolicyEngine(config)
    return PrivacyEngine(
        policy_engine=policy,
        validator=PrivacyValidator(policy, config=config),
        ocr_provider=ocr,
    )


def _write_exif_rotated(path: Path) -> None:
    image = Image.new("RGB", (320, 480), "white")
    draw = ImageDraw.Draw(image)
    draw.text((20, 20), "Protected body", fill="black")
    for row in range(8):
        draw.text((20, 80 + row * 30), f"row {row} of sensitive content", fill="black")
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 CW on display
    exif[0x010F] = "CanaryCam"
    image.save(path, format="JPEG", exif=exif.tobytes(), quality=92)


def test_engine_runs_upright_visual_and_multilingual_semantic_detection(tmp_path: Path):
    image_path = tmp_path / "rotated.jpg"
    _write_exif_rotated(image_path)
    seen_sizes: list[tuple[int, int]] = []

    def ocr(image: Image.Image):
        seen_sizes.append(image.size)
        return [
            OcrTextBox(
                text=f"内部机密 {CANARY_EMAIL} {CANARY_EMP}",
                bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.5, y2=0.2),
                confidence=0.97,
            )
        ]

    source = SourceRef(job_id="job", source_id="src", frame_id="f1")
    findings = _engine(ocr).inspect_frame(image_path, source=source)

    assert seen_sizes == [(480, 320)]  # EXIF orientation 6 swaps width/height
    categories = {finding.category for finding in findings}
    assert MarkCategory.PROTECTED in categories
    assert MarkCategory.TEXT_ENTITY in categories
    email_findings = [
        finding
        for finding in findings
        if finding.category == MarkCategory.TEXT_ENTITY and finding.bbox_norm is not None
    ]
    assert email_findings
    mapped = email_findings[0].bbox_norm
    assert mapped is not None
    # Orientation 6 maps the upright box back into the original landscape frame.
    assert mapped == NormBBox(x1=0.1, y1=0.5, x2=0.2, y2=0.9)
    assert not any(
        finding.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE for finding in findings
    )


def _batch(blocks: list[DocumentBlock]) -> BatchRecognitionResult:
    return BatchRecognitionResult(
        batch_id="b1",
        batch_index=0,
        frame_ids=["f1"],
        timestamp_start=0.0,
        timestamp_end=1.0,
        blocks=blocks,
        model_name="mock-vlm",
    )


def _privacy_view() -> PrivacyViewMetadata:
    return PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp-privacy",
        shareable_external=True,
        origin_kind="cloud_sanitized",
    )


def test_pr009_flows_from_prompt_through_stitch_to_markdown_and_report():
    prompt = build_user_prompt(0, [], redacted_frame_regions={0: 2})
    assert "REDACTION NOTICE" in prompt
    assert "[REDACTED]" in prompt
    assert "redaction_uncertain" in prompt

    parsed = parse_blocks_payload(
        {
            "blocks": [
                {
                    "type": "paragraph",
                    "text": "Visible [REDACTED] text",
                    "redaction_uncertain": True,
                },
                {"type": "table", "headers": ["A [REDACTED]"], "rows": [["1"]]},
            ]
        }
    )
    assert parsed[0].redaction_uncertain is True

    stitcher = DocumentStitcher()
    merged, _decisions = stitcher.stitch(
        [_batch(parsed)],
        job_id="job",
        source_video=str(Path("input.mp4")),
        privacy_view=_privacy_view(),
        content_loss_frame_ids={"f1"},
        frame_unreadable_regions={"f1": (NormBBox(x1=0.1, y1=0.1, x2=0.4, y2=0.4),)},
    )
    assert merged.blocks
    assert all(block.redaction_uncertain for block in merged.blocks)
    assert merged.privacy_view is not None
    assert set(merged.privacy_view.unverified_block_ids) >= {
        block.block_id for block in merged.blocks
    }

    markdown, _warnings = render_markdown(merged, ExportOptions())
    assert "[redaction_uncertain]" in markdown
    payload = build_report_payload(merged)
    assert payload["stats"]["uncertain_block_count"] >= 1


def test_unsafe_figure_crop_is_unlinked_and_cleared(tmp_path: Path):
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    crop_path = assets_dir / "fig_001.jpg"
    crop = Image.new("RGB", (160, 120), "white")
    exif = Image.Exif()
    exif[0x010F] = "CanaryCam"
    crop.save(crop_path, format="JPEG", exif=exif.tobytes())

    blocks = [
        DocumentBlock(
            block_id="fig-block",
            block_type=BlockType.FIGURE,
            figure_bbox=NormBBox(x1=0.1, y1=0.2, x2=0.6, y2=0.7),
            figure_frame_id="f1",
            figure_asset_path="assets/fig_001.jpg",
            provenance=ProvenanceRef(
                frame_ids=["f1"], timestamp_start=0.0, timestamp_end=1.0, batch_id="b1"
            ),
        ),
    ]
    merged, decisions = DocumentStitcher().stitch(
        [_batch(blocks)],
        job_id="job",
        source_video=str(tmp_path / "input.mp4"),
        assets_dir=assets_dir,
        privacy_view=_privacy_view(),
    )
    figure = next(block for block in merged.blocks if block.block_type == BlockType.FIGURE)
    assert figure.figure_asset_path is None
    assert figure.redaction_uncertain is True
    assert not crop_path.exists()
    assert any("quarantin" in warning.lower() for warning in merged.warnings + decisions)


def _seed_z1(
    store: JobStore, *, job_id: str, fingerprint: str, manual_sha: str
) -> SanitizedArtifactRef:
    z1_dir = store.work_dir / "privacy" / "candidates"
    z1_dir.mkdir(parents=True, exist_ok=True)
    z1_path = z1_dir / "z1_f1.png"
    Image.new("RGB", (120, 80), "white").save(z1_path, format="PNG")
    payload = z1_path.read_bytes()
    ref = SanitizedArtifactRef(
        artifact_id="art-f1",
        source_id="src",
        frame_id="f1",
        content_type="image/png",
        sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
        policy_fingerprint=fingerprint,
        transform_id="t1",
        unreadable_regions=(NormBBox(x1=0.2, y1=0.2, x2=0.4, y2=0.4),),
    )
    store.save_privacy_artifact_ref(
        ref,
        job_id=job_id,
        zone="Z1",
        rel_path=z1_path.relative_to(store.work_dir).as_posix(),
        manual_boxes_sha256=manual_sha,
    )
    return ref


def test_p0_1_manual_boxes_bind_z1_and_restore_unreadable_regions(tmp_path: Path):
    store = JobStore(tmp_path / "job")
    job_id = "p0-1"
    fingerprint = "fp-1"
    sha_a = compute_manual_boxes_sha256(())
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=PrivacyMode.STRICT,
        state="CANDIDATE_READY",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    _seed_z1(store, job_id=job_id, fingerprint=fingerprint, manual_sha=sha_a)

    assert load_verified_z1_artifacts(
        store, job_id, policy_fingerprint=fingerprint, expected_manual_boxes_sha256="sha-b"
    ) == {}
    restored = load_verified_z1_artifacts(
        store, job_id, policy_fingerprint=fingerprint, expected_manual_boxes_sha256=sha_a
    )
    assert set(restored) == {"f1"}
    assert restored["f1"].artifact_ref.unreadable_regions == (
        NormBBox(x1=0.2, y1=0.2, x2=0.4, y2=0.4),
    )

    # Saving new manual boxes atomically invalidates Z1 and revokes authorizations.
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=PrivacyMode.STRICT,
        state="CANDIDATE_READY",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    store.save_privacy_authorization(
        AuthorizationRecord(
            authorization_id="auth1",
            job_id=job_id,
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            grantor_role="owner",
            allowed_categories=tuple(MarkCategory),
            allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
            allowed_destination_ids=("cloud1",),
            issued_at_utc=(NOW - timedelta(minutes=1)).isoformat(),
            expires_at_utc=(NOW + timedelta(hours=1)).isoformat(),
        )
    )
    new_sha, changed = store.save_privacy_manual_boxes(
        job_id,
        [ManualRedactionBox(bbox_norm=NormBBox(x1=0.3, y1=0.3, x2=0.5, y2=0.5), frame_id="f1")],
        validate_frame_ids=False,
    )
    assert changed is True
    assert new_sha != sha_a
    assert store.list_privacy_artifact_refs(job_id) == []
    assert store.load_privacy_authorization(job_id) is None
    assert (store.load_privacy_job(job_id) or {}).get("state") == "LOCAL_PREPARING"


@pytest.mark.parametrize(
    "category,reason",
    [
        (MarkCategory.UNKNOWN_MARK, None),
        (MarkCategory.VIS_REPEAT, "CONTENT_LOSS"),
        (MarkCategory.VIS_LOGO, "DETECTOR_UNAVAILABLE"),
    ],
)
def test_persisted_findings_cannot_be_bypassed_by_empty_evaluation(
    tmp_path: Path, category: MarkCategory, reason: str | None
):
    from video_scribe.schemas.privacy import PrivacyFinding, ReasonCode

    store = JobStore(tmp_path / "job")
    job_id = "persisted-gate"
    config = _policy_config()
    policy = PrivacyPolicyEngine(config)
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=config.mode,
        state="REVIEW_REQUIRED",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=policy.policy_fingerprint,
        policy_snapshot=config.model_dump(mode="json"),
    )
    finding = PrivacyFinding(
        finding_id="finding-1",
        source=SourceRef(job_id=job_id, source_id="src", frame_id="f1"),
        category=category,
        confidence=0.9,
        detector_id="privacy.test",
        detector_version="1.0.0",
        policy_reason=ReasonCode(reason) if reason else None,
    )
    store.save_privacy_findings(job_id, [finding])

    host = SimpleNamespace(
        config=SimpleNamespace(privacy=config),
        privacy_authorization=None,
    )
    manifest = SimpleNamespace(job_id=job_id)
    with pytest.raises(Exception) as excinfo:
        _prepare_privacy_stage(host, store, manifest, [SimpleNamespace(frame_id="f1")])
    message = str(excinfo.value).lower()
    assert "privacy" in type(excinfo.value).__name__.lower() or "policy" in message
    assert (store.load_privacy_job(job_id) or {}).get("state") != "CANDIDATE_READY"


def test_p1_3_z1_reuse_blocks_even_when_persisted_state_is_candidate_ready(tmp_path: Path):
    store = JobStore(tmp_path / "job_cr")
    job_id = "reuse-cr"
    config = PrivacyConfig.strict_default()
    fingerprint = PrivacyPolicyEngine(config).policy_fingerprint
    manual_sha = compute_manual_boxes_sha256(())
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=PrivacyMode.STRICT,
        state="CANDIDATE_READY",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
        policy_snapshot=config.model_dump(mode="json"),
    )
    _seed_z1(store, job_id=job_id, fingerprint=fingerprint, manual_sha=manual_sha)
    store.save_privacy_findings(
        job_id,
        [
            PrivacyFinding(
                finding_id="f-loss",
                source=SourceRef(job_id=job_id, source_id="src", frame_id="f1"),
                category=MarkCategory.VIS_LOGO,
                confidence=0.9,
                detector_id="privacy.visual.logo_template",
                detector_version="1.0.0",
                policy_reason=ReasonCode.DETECTOR_UNAVAILABLE,
            )
        ],
    )
    auth = AuthorizationRecord(
        authorization_id="auth-cr",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=tuple(MarkCategory),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=("cloud1",),
        issued_at_utc=(NOW - timedelta(minutes=1)).isoformat(),
        expires_at_utc=(NOW + timedelta(hours=1)).isoformat(),
    )
    host = SimpleNamespace(
        config=SimpleNamespace(privacy=config),
        privacy_authorization=auth,
    )
    manifest = SimpleNamespace(job_id=job_id)
    with pytest.raises(Exception) as excinfo:
        _prepare_privacy_stage(host, store, manifest, [SimpleNamespace(frame_id="f1")])
    assert "privacy" in type(excinfo.value).__name__.lower() or "policy" in str(
        excinfo.value
    ).lower()
    assert (store.load_privacy_job(job_id) or {}).get("state") != "CANDIDATE_READY"


def test_p0_1_real_normalizer_assets_prefix_figure_crop_quarantined_and_unreadable(
    tmp_path: Path,
):
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    z1_path = tmp_path / "z1_f1.png"
    Image.new("RGB", (200, 200), "white").save(z1_path, format="PNG")
    kf = KeyframeRecord(
        frame_id="f1",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.PAGE_FLIP,
        image_path=str(z1_path),
        width=200,
        height=200,
    )
    fig_block = DocumentBlock(
        block_id="fig-real",
        block_type=BlockType.FIGURE,
        figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.6, y2=0.6),
        figure_frame_id="f1",
        provenance=ProvenanceRef(
            frame_ids=["f1"], timestamp_start=0.0, timestamp_end=1.0, batch_id="b1"
        ),
    )
    merged, _ = DocumentStitcher().stitch(
        [_batch([fig_block])],
        job_id="job-real",
        source_video=str(tmp_path / "in.mp4"),
        keyframes_by_id={"f1": kf},
        z1_frame_paths={"f1": z1_path},
        assets_dir=assets_dir,
        privacy_view=_privacy_view(),
        frame_unreadable_regions={"f1": (NormBBox(x1=0.2, y1=0.2, x2=0.4, y2=0.4),)},
    )
    fig = next(b for b in merged.blocks if b.block_type == BlockType.FIGURE)
    assert fig.figure_asset_path is not None and fig.figure_asset_path.startswith("assets/")
    assert fig.redaction_uncertain is True
    assert merged.privacy_view is not None
    assert fig.block_id in merged.privacy_view.unverified_block_ids


def test_synthetic_privacy_benchmarks_pass(tmp_path: Path):
    results = run_synthetic_benchmarks(
        tmp_path,
        scenarios=["privacy_pii_video", "privacy_protected_photo"],
    )
    assert len(results) == 2
    assert all(metric.passed is True for metric in results)
    by_name = {metric.scenario_name: metric for metric in results}
    assert by_name["privacy_pii_video"].table_fidelity >= 0.95
    assert by_name["privacy_pii_video"].code_fidelity >= 0.95
    assert by_name["privacy_protected_photo"].keyframe_count == 6

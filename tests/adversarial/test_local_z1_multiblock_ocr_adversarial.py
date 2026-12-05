"""Adversarial coverage for reusable local Z1, boundary stitching, and local OCR wiring."""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app as cli_app
from video_scribe.cli_privacy import EXIT_BLOCKED, privacy_app
from video_scribe.config import PrivacyConfig
from video_scribe.ingest.enhance import EnhanceMode
from video_scribe.pipeline_common import resolve_verified_z1_frame_paths
from video_scribe.pipeline_import_export import recrop_figures_for_export
from video_scribe.privacy.engine import PrivacyEngine
from video_scribe.privacy.metadata import verify_image_metadata_clean
from video_scribe.privacy.models import PrivacyValidationError
from video_scribe.privacy.ocr_adapter import resolve_local_ocr_provider
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName, StitchDecisionKind
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyJobState,
    PrivacyMode,
    ReasonCode,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso
from video_scribe.stitching.healer import heal_implicit_paragraph_overlap
from video_scribe.stitching.pipeline import DocumentStitcher
from video_scribe.web.privacy_views import prepare_job_privacy

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


def _write_image(path: Path, color: tuple[int, int, int], *, gps_exif: bool = False) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (120, 90), color)
    if gps_exif:
        exif = Image.Exif()
        exif[0x010F] = "CameraVendor"
        exif[0x8825] = {1: "N", 2: (37.0, 46.0, 0.0)}
        image.save(path, format="JPEG", exif=exif.tobytes())
    else:
        image.save(path, format="PNG")
    return path.read_bytes()


def _prov(frame_id: str = "kf_0") -> ProvenanceRef:
    return ProvenanceRef(frame_ids=[frame_id], timestamp_start=0.0, timestamp_end=1.0)


def _seed_z1_job(
    tmp_path: Path,
    *,
    job_id: str,
    z0_color: tuple[int, int, int] = (220, 20, 20),
    z1_color: tuple[int, int, int] = (245, 245, 245),
    privacy_view: PrivacyViewMetadata | None = None,
    z0_has_gps: bool = False,
) -> tuple[JobStore, KeyframeRecord, Path]:
    work_dir = tmp_path / "work" / job_id
    store = JobStore(work_dir)
    z0_ext = "jpg" if z0_has_gps else "png"
    z0_path = work_dir / "keyframes" / f"kf_00001.{z0_ext}"
    _write_image(z0_path, z0_color, gps_exif=z0_has_gps)

    z1_path = work_dir / "privacy" / "candidates" / "z1_kf_00001.png"
    z1_bytes = _write_image(z1_path, z1_color)
    z1_sha = hashlib.sha256(z1_bytes).hexdigest()

    keyframe = KeyframeRecord(
        frame_id="kf_00001",
        seq_index=0,
        timestamp_sec=0.0,
        frame_index=0,
        image_path=str(z0_path),
        width=120,
        height=90,
        sharpness=100.0,
        trigger_kind=FrameTriggerKind.INITIAL,
    )
    store.upsert_keyframe(keyframe)

    now = utc_now_iso()
    store.save_manifest(
        JobManifest(
            job_id=job_id,
            video_meta=VideoMeta(
                path=str(tmp_path / "source.mp4"),
                duration_sec=5.0,
                fps=1.0,
                avg_fps=1.0,
                width=120,
                height=90,
                codec="h264",
                sha256_head="abcdef0123456789",
            ),
            requested_mode=MotionMode.PAGE_FLIP,
            detected_mode=MotionMode.PAGE_FLIP,
            current_stage=StageName.DONE,
            status=JobStatus.COMPLETED,
            total_keyframes=1,
            total_batches=1,
            completed_batches=1,
            created_at=now,
            updated_at=now,
        )
    )

    fingerprint = "fp_local_z1_adversarial"
    _, boxes_sha = store.load_privacy_manual_boxes(job_id)
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
        policy_snapshot={"enabled": True, "mode": "strict"},
    )
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_kf_00001",
            source_id="src_00001",
            frame_id="kf_00001",
            content_type="image/png",
            sha256=z1_sha,
            size_bytes=len(z1_bytes),
            policy_fingerprint=fingerprint,
        ),
        job_id=job_id,
        zone="Z1",
        rel_path="privacy/candidates/z1_kf_00001.png",
        manual_boxes_sha256=boxes_sha,
    )

    store.save_merged_document(
        MergedDocument(
            job_id=job_id,
            title="Local Z1 Adversarial",
            source_video=str(tmp_path / "source.mp4"),
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.FIGURE,
                    text="Architecture",
                    figure_frame_id="kf_00001",
                    figure_bbox=NormBBox(x1=0.0, y1=0.0, x2=1.0, y2=1.0),
                    figure_asset_path="assets/fig_001.png",
                    provenance=_prov("kf_00001"),
                )
            ],
            total_keyframes=1,
            total_batches=1,
            privacy_view=privacy_view,
        )
    )
    return store, keyframe, z1_path


def _mean_rgb(path: Path) -> tuple[float, float, float]:
    with Image.open(path) as image:
        array = np.asarray(image.convert("RGB"), dtype=np.float32)
    return (
        float(array[:, :, 0].mean()),
        float(array[:, :, 1].mean()),
        float(array[:, :, 2].mean()),
    )


# ---------------------------------------------------------------------------
# Task 1: reusable local Z1
# ---------------------------------------------------------------------------


def test_sanitized_view_uses_clean_z1_even_when_prefer_clean_figures_is_false(
    tmp_path: Path,
) -> None:
    sanitized = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp_local_z1_adversarial",
        restored=False,
        shareable_external=True,
        origin_kind="cloud_sanitized",
    )
    store, keyframe, z1_path = _seed_z1_job(
        tmp_path,
        job_id="job_sanitized_dual",
        privacy_view=sanitized,
        z0_has_gps=True,
    )
    document = store.load_merged_document()
    assert document is not None

    staging = tmp_path / "staging"
    count = recrop_figures_for_export(
        document,
        [keyframe],
        store.work_dir,
        staging,
        mode=EnhanceMode.OFF,
        z1_frame_paths={"kf_00001": z1_path},
        prefer_clean_z1=False,
    )

    assert count == 1
    exported = staging / "fig_001.png"
    assert exported.is_file()
    assert _mean_rgb(exported) == pytest.approx((245.0, 245.0, 245.0), abs=1.0)
    assert verify_image_metadata_clean(exported.read_bytes()) == []


def test_forged_z1_hash_and_path_escape_are_rejected(tmp_path: Path) -> None:
    store, _keyframe, z1_path = _seed_z1_job(tmp_path, job_id="job_forged_z1")
    assert "kf_00001" in resolve_verified_z1_frame_paths(store, "job_forged_z1")

    # Byte-level tamper invalidates the recorded SHA-256.
    z1_path.write_bytes(z1_path.read_bytes() + b"\x00")
    assert resolve_verified_z1_frame_paths(store, "job_forged_z1") == {}

    # Restore a valid hash but point the artifact into the Z0 keyframe zone.
    z1_bytes = _write_image(z1_path, (245, 245, 245))
    z0_path = store.work_dir / "keyframes" / "kf_00001.png"
    z0_bytes = z0_path.read_bytes()
    _, boxes_sha = store.load_privacy_manual_boxes("job_forged_z1")
    store.delete_privacy_artifact_refs("job_forged_z1", zone="Z1")
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_evil",
            source_id="src_evil",
            frame_id="kf_00001",
            content_type="image/png",
            sha256=hashlib.sha256(z0_bytes).hexdigest(),
            size_bytes=len(z0_bytes),
            policy_fingerprint="fp_local_z1_adversarial",
        ),
        job_id="job_forged_z1",
        zone="Z1",
        rel_path="keyframes/kf_00001.png",
        manual_boxes_sha256=boxes_sha,
    )
    assert resolve_verified_z1_frame_paths(store, "job_forged_z1") == {}

    # Absolute path that escapes the job work directory with a valid hash is refused.
    outside = tmp_path / "outside.png"
    outside.write_bytes(z1_bytes)
    store.delete_privacy_artifact_refs("job_forged_z1", zone="Z1")
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_escape",
            source_id="src_escape",
            frame_id="kf_00001",
            content_type="image/png",
            sha256=hashlib.sha256(z1_bytes).hexdigest(),
            size_bytes=len(z1_bytes),
            policy_fingerprint="fp_local_z1_adversarial",
        ),
        job_id="job_forged_z1",
        zone="Z1",
        rel_path=str(outside.resolve()),
        manual_boxes_sha256=boxes_sha,
    )
    assert resolve_verified_z1_frame_paths(store, "job_forged_z1") == {}


def test_exif_and_gps_are_zeroed_in_local_z1_export(tmp_path: Path) -> None:
    store, keyframe, z1_path = _seed_z1_job(
        tmp_path,
        job_id="job_exif_export",
        z0_has_gps=True,
    )
    document = store.load_merged_document()
    assert document is not None

    staging = tmp_path / "exif_staging"
    count = recrop_figures_for_export(
        document,
        [keyframe],
        store.work_dir,
        staging,
        mode=EnhanceMode.OFF,
        z1_frame_paths={"kf_00001": z1_path},
        prefer_clean_z1=True,
    )
    assert count == 1
    assert verify_image_metadata_clean((staging / "fig_001.png").read_bytes()) == []


def test_local_full_view_cannot_be_shared_or_exported_externally(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        PrivacyViewMetadata(
            view_kind="local_full",
            policy_fingerprint="fp_local_z1_adversarial",
            shareable_external=True,
        )

    local_full = PrivacyViewMetadata(
        view_kind="local_full",
        policy_fingerprint="fp_local_z1_adversarial",
        shareable_external=False,
    )
    document = MergedDocument(
        job_id="job_local_full",
        title="Local Full Adversarial",
        source_video="source.mp4",
        blocks=[],
        privacy_view=local_full,
    )

    from video_scribe.export.privacy_export import (
        LOCAL_FULL_BANNER,
        privacy_view_banner_text,
        validate_export_audience,
    )
    from video_scribe.privacy.models import PrivacyPolicyError

    assert privacy_view_banner_text(document) == LOCAL_FULL_BANNER
    with pytest.raises(PrivacyPolicyError):
        validate_export_audience(document, audience="external_sanitized")


# ---------------------------------------------------------------------------
# Task 2: multi-block vs single-block stitching edges
# ---------------------------------------------------------------------------


def _batch(index: int, blocks: list[DocumentBlock]) -> BatchRecognitionResult:
    return BatchRecognitionResult(
        batch_id=f"b{index}",
        batch_index=index,
        frame_ids=[f"kf_{index}"],
        blocks=blocks,
    )


def test_numeric_guard_blocks_step_and_experiment_number_merges() -> None:
    left = _batch(
        0,
        [
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Step 1: 初始化连接池，lr=0.001，验证迁移脚本。",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Step 2: 启动批处理 worker，batch_size=32，检查断点。",
            ),
        ],
    )
    right = _batch(
        1,
        [
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "Step 3: 初始化连接池，lr=0.002，验证迁移脚本。\n"
                    "Step 4: 启动批处理 worker，batch_size=64，检查断点。"
                ),
            )
        ],
    )
    document, decisions = DocumentStitcher().stitch(
        [left, right], job_id="j_step", source_video="v.mp4"
    )
    assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(document.blocks) == 3

    exp_left = _batch(
        0,
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="实验 1-2：原生工具调用测试",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="本实验评估模型在多轮任务中自动规划工具调用并汇总结果的能力。",
            ),
        ],
    )
    exp_right = _batch(
        1,
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="实验 1-3：原生工具调用测试",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="本实验评估模型在多轮任务中自动规划工具调用并汇总结果的能力。",
            ),
        ],
    )
    exp_document, exp_decisions = DocumentStitcher().stitch(
        [exp_left, exp_right], job_id="j_exp", source_video="v.mp4"
    )
    assert exp_decisions[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(exp_document.blocks) == 4


def test_interior_repeat_and_reversed_paragraphs_are_not_deleted() -> None:
    p1 = "第一段说明恒定内存流式扫描如何逐帧测量位移并保留安全重叠带。"
    p2 = "第二段说明批次结果通过 SQLite 原子落盘，重启后不会重复调用 VLM。"
    p3 = "第三段讨论完全不同的导出排版与图表降级策略。"

    interior_left = _batch(
        0,
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p3),
        ],
    )
    interior_right = _batch(
        1, [DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{p1}\n{p2}")]
    )
    interior_doc, interior_decisions = DocumentStitcher().stitch(
        [interior_left, interior_right], job_id="j_interior", source_video="v.mp4"
    )
    assert interior_decisions[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(interior_doc.blocks) == 4

    reversed_left = _batch(
        0,
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p3),
        ],
    )
    reversed_right = _batch(
        1,
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
        ],
    )
    reversed_doc, reversed_decisions = DocumentStitcher().stitch(
        [reversed_left, reversed_right], job_id="j_reversed", source_video="v.mp4"
    )
    assert reversed_decisions[0].kind in {
        StitchDecisionKind.NO_OVERLAP,
        StitchDecisionKind.EXACT_DEDUP,
    }
    reversed_text = "\n".join(block.text for block in reversed_doc.blocks)
    # Safety invariant: out-of-order overlap must never silently delete content.
    assert reversed_text.count(p1) >= 1
    assert reversed_text.count(p2) >= 1
    assert reversed_text.count(p3) == 1


def test_unicode_casefold_offsets_are_safe_at_seams() -> None:
    u1 = "Große Maßnahmen für ﬁnale Prüfungen bleiben stabil."
    u2 = "Die Ofﬂine-Auswertung überprüft İstanbul-Ergebnisse mit höchster Präzisionß"
    tail = " und erstellt einen Abschlussbericht."

    left = _batch(
        0,
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=u1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=u2),
        ],
    )
    right = _batch(
        1,
        [DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{u1}\n{u2}{tail}")],
    )
    document, decisions = DocumentStitcher().stitch(
        [left, right], job_id="j_unicode", source_video="v.mp4"
    )
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert len(document.blocks) == 2
    full_text = "\n".join(block.text for block in document.blocks)
    assert full_text.count("Maßnahmen") == 1
    assert "Abschlussbericht." in full_text
    assert "İstanbul" in full_text


def test_non_prose_table_code_figure_barriers_prevent_false_merge() -> None:
    p1 = "表格之前的说明段落，描述实验环境与数据采集流程。"
    p2 = "表格之后的说明段落，描述指标定义与统计口径。"
    for barrier in (
        DocumentBlock(block_type=BlockType.TABLE, text="| a | b |\n| 1 | 2 |"),
        DocumentBlock(block_type=BlockType.CODE, code_language="python", text="print('x')"),
        DocumentBlock(
            block_type=BlockType.FIGURE,
            text="图 1 架构",
            figure_frame_id="kf_0",
        ),
    ):
        left = _batch(
            0,
            [
                DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
                barrier,
                DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
            ],
        )
        right = _batch(1, [DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{p1}\n{p2}")])
        document, decisions = DocumentStitcher().stitch(
            [left, right],
            job_id=f"j_barrier_{barrier.block_type.value}",
            source_video="v.mp4",
        )
        assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP
        assert len(document.blocks) == 4


def test_level_one_two_three_stats_contract() -> None:
    p1 = "第一段描述跨屏断裂的段落如何通过 Level 1 截断修复无缝合并。"
    p2 = "第二段描述 Level 2 确定性后缀前缀去重如何避免重复输出。"
    left = _batch(
        0,
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
        ],
    )
    right = _batch(
        1,
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
        ],
    )
    document, decisions = DocumentStitcher().stitch(
        [left, right], job_id="j_stats", source_video="v.mp4"
    )
    assert decisions[0].kind == StitchDecisionKind.EXACT_DEDUP
    assert document.healed_boundaries == 0
    assert document.deduplicated_blocks >= 1
    assert document.llm_arbitrated_boundaries == 0
    full_text = "\n".join(block.text for block in document.blocks)
    assert full_text.count("Level 2") == 1

    # Level 1 truncation healing increments healed_boundaries once.
    seam_left = _batch(
        0,
        [
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="This paragraph breaks mid",
                truncated_bottom=True,
            )
        ],
    )
    seam_right = _batch(
        1,
        [
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="breaks mid sentence and continues with the complete tail.",
                truncated_top=True,
            )
        ],
    )
    healed_doc, healed_decisions = DocumentStitcher().stitch(
        [seam_left, seam_right], job_id="j_heal", source_video="v.mp4"
    )
    assert healed_decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert healed_doc.healed_boundaries == 1
    assert healed_doc.blocks[0].text.endswith("complete tail.")


# ---------------------------------------------------------------------------
# Task 3: local OCR wiring
# ---------------------------------------------------------------------------


def _seed_ocr_job(tmp_path: Path, job_id: str = "job_local_ocr") -> JobStore:
    work_dir = tmp_path / "work" / job_id
    store = JobStore(work_dir)
    image_path = work_dir / "keyframes" / "kf_00001.png"
    _write_image(image_path, (255, 255, 255))
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_00001",
            seq_index=0,
            timestamp_sec=0.0,
            frame_index=0,
            image_path=str(image_path),
            width=120,
            height=90,
            sharpness=100.0,
            trigger_kind=FrameTriggerKind.INITIAL,
        )
    )
    now = utc_now_iso()
    store.save_manifest(
        JobManifest(
            job_id=job_id,
            video_meta=VideoMeta(
                path=str(tmp_path / "source.mp4"),
                duration_sec=5.0,
                fps=1.0,
                avg_fps=1.0,
                width=120,
                height=90,
                codec="h264",
                sha256_head="abcdef0123456789",
            ),
            requested_mode=MotionMode.AUTO,
            detected_mode=MotionMode.AUTO,
            current_stage=StageName.SCAN,
            status=JobStatus.COMPLETED,
            total_keyframes=1,
            total_batches=0,
            completed_batches=0,
            created_at=now,
            updated_at=now,
        )
    )
    return store


def _fake_provider(*texts: str):
    def provider(_image: Image.Image) -> tuple[OcrTextBox, ...]:
        return tuple(
            OcrTextBox(
                text=text,
                bbox_norm=NormBBox(x1=0.05, y1=0.05, x2=0.95, y2=0.20),
                confidence=0.99,
            )
            for text in texts
        )

    return provider


def test_resolve_on_mode_fails_closed_without_rapidocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: False
    )
    with pytest.raises(PrivacyValidationError) as excinfo:
        resolve_local_ocr_provider("on")
    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes
    assert resolve_local_ocr_provider("auto") is None
    assert resolve_local_ocr_provider("off") is None


def test_cli_rejects_invalid_local_ocr_value(tmp_path: Path) -> None:
    store = _seed_ocr_job(tmp_path, job_id="job_cli_bad_ocr")
    runner = CliRunner()
    result = runner.invoke(
        privacy_app,
        ["prepare", str(store.work_dir), "--local-ocr", "bogus"],
    )
    assert result.exit_code == 2, result.output


def test_prepare_job_privacy_on_mode_without_dependency_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _seed_ocr_job(tmp_path, job_id="job_prepare_missing")
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: False
    )
    with pytest.raises(PrivacyValidationError) as excinfo:
        prepare_job_privacy(
            store.work_dir.parent,
            "job_prepare_missing",
            privacy_config=PrivacyConfig.strict_default(),
            local_ocr="on",
        )
    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes


def test_prepare_job_privacy_reports_local_ocr_off_and_active(tmp_path: Path) -> None:
    store = _seed_ocr_job(tmp_path, job_id="job_prepare_off")
    payload_off = prepare_job_privacy(
        store.work_dir.parent,
        "job_prepare_off",
        privacy_config=PrivacyConfig.strict_default(),
        local_ocr="off",
    )
    assert payload_off["prepare"]["local_ocr_active"] is False

    store_on = _seed_ocr_job(tmp_path, job_id="job_prepare_on")
    payload_on = prepare_job_privacy(
        store_on.work_dir.parent,
        "job_prepare_on",
        privacy_config=PrivacyConfig.strict_default(),
        local_ocr="on",
        ocr_provider=_fake_provider("第三章 系统架构"),
    )
    assert payload_on["prepare"]["local_ocr_active"] is True


def test_high_contrast_secrets_trigger_ocr_findings_but_normal_text_does_not(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "page.png"
    Image.new("RGB", (400, 200), (255, 255, 255)).save(image_path)

    secret_provider = _fake_provider(
        "alice.chen@corp.internal",
        "sk-live-secret1234567890abcdef",
        "CONFIDENTIAL 内部机密",
    )
    secret_engine = PrivacyEngine(
        policy_engine=PrivacyPolicyEngine(PrivacyConfig.strict_default()),
        ocr_provider=secret_provider,
        require_visual_ocr=True,
    )
    source = SourceRef(job_id="job_secret", source_id="src_secret", frame_id="f_0001")
    secret_findings = secret_engine.inspect_frame(image_path, source=source)
    sensitive = [
        finding
        for finding in secret_findings
        if finding.category
        in {
            MarkCategory.PROTECTED,
            MarkCategory.SECRET_BODY,
            MarkCategory.TEXT_ENTITY,
            MarkCategory.CODE_ID,
        }
    ]
    assert sensitive, [finding.category for finding in secret_findings]

    benign_provider = _fake_provider(
        "第三章 系统架构",
        "本文介绍离线文档提取流水线的整体设计。",
        "表 3-1 模块职责",
    )
    benign_engine = PrivacyEngine(
        policy_engine=PrivacyPolicyEngine(PrivacyConfig.strict_default()),
        ocr_provider=benign_provider,
        require_visual_ocr=True,
    )
    benign_findings = benign_engine.inspect_frame(image_path, source=source)
    assert not [
        finding
        for finding in benign_findings
        if finding.category
        in {
            MarkCategory.PROTECTED,
            MarkCategory.SECRET_BODY,
            MarkCategory.TEXT_ENTITY,
            MarkCategory.CODE_ID,
        }
    ]
    plan = benign_engine.plan_frame_sanitization(
        source=source,
        findings=benign_findings,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert plan.image_redaction_boxes == ()
    assert not plan.text_redactions


# ---------------------------------------------------------------------------
# P1-1 / P1-2 numeric, negation, and Roman numeral safety regressions
# ---------------------------------------------------------------------------


def _assert_unflagged_prefix_pairs_never_heal(
    cases: list[tuple[str, str, tuple[str, ...]]],
    *,
    job_prefix: str,
) -> None:
    for index, (left_text, right_text, markers) in enumerate(cases):
        left_block = DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text=left_text,
            truncated_bottom=False,
        )
        right_block = DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text=right_text,
            truncated_top=False,
        )
        document, decisions = DocumentStitcher().stitch(
            [_batch(0, [left_block]), _batch(1, [right_block])],
            job_id=f"{job_prefix}_{index}",
            source_video="v.mp4",
        )
        merged = "\n".join(block.text for block in document.blocks)
        assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP
        assert len(document.blocks) == 2
        assert left_text in merged
        assert right_text in merged
        for marker in markers:
            assert marker in merged

        implicit = heal_implicit_paragraph_overlap([left_block], [right_block])
        assert implicit.healed is False
        assert implicit.healed_block is None
        assert [block.text for block in implicit.remaining_right_blocks] == [right_text]


def test_p1_1_decimal_prefix_numbers_never_merge_or_lose_digits() -> None:
    _assert_unflagged_prefix_pairs_never_heal(
        [
            (
                "The acceptance threshold for this experiment is equal to 1",
                "The acceptance threshold for this experiment is equal to 1.23"
                " in the revised protocol.",
                ("equal to 1", "equal to 1.23"),
            ),
            (
                "Please read Section 1.2 carefully before running the migration script.",
                "Please read Section 1.2.3 carefully before running the migration script"
                " and record the result.",
                ("Section 1.2", "Section 1.2.3"),
            ),
        ],
        job_prefix="j_decimal",
    )


def test_p1_2_negation_and_roman_numerals_never_merge_or_drop() -> None:
    _assert_unflagged_prefix_pairs_never_heal(
        [
            (
                "In strict mode the gateway can forward raw frames to the remote endpoint.",
                "not forward raw frames to the remote endpoint under any circumstances.",
                (
                    "can forward raw frames to the remote endpoint.",
                    "not forward raw frames to the remote endpoint under any circumstances.",
                ),
            ),
            (
                "First we verify Part I: initialize the offline extraction pipeline.",
                "II: initialize the offline extraction pipeline under deterministic recovery.",
                (
                    "Part I: initialize",
                    "II: initialize the offline extraction pipeline under deterministic recovery.",
                ),
            ),
        ],
        job_prefix="j_negation",
    )


# ---------------------------------------------------------------------------
# P2-3: explicit --local-ocr on must fail closed on every CLI entry point
# ---------------------------------------------------------------------------


def test_cli_local_ocr_on_fails_closed_on_all_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: False
    )
    store = _seed_ocr_job(tmp_path, job_id="job_cli_gate")
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"not-a-real-video")
    image = tmp_path / "page.png"
    Image.new("RGB", (20, 20), (255, 255, 255)).save(image)
    review = tmp_path / "review.json"
    review.write_text("{}", encoding="utf-8")

    runner = CliRunner()
    invocations = [
        (privacy_app, ["prepare", str(store.work_dir), "--local-ocr", "on"]),
        (cli_app, ["extract", str(video), "--local-ocr", "on"]),
        (cli_app, ["extract-images", str(image), "--local-ocr", "on"]),
        (cli_app, ["resume", "job_cli_gate", "--local-ocr", "on"]),
        (
            cli_app,
            ["revise", "--review", str(review), "--vlm", "--local-ocr", "on"],
        ),
    ]
    for app_under_test, args in invocations:
        result = runner.invoke(app_under_test, args)
        assert result.exit_code == EXIT_BLOCKED, (
            args,
            result.output,
            repr(result.exception),
        )

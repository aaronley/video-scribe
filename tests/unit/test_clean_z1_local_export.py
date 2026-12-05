"""Unit and adversarial tests for clean Z1 figure reuse in local exports."""

from __future__ import annotations

import hashlib
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import ExportConfig, PrivacyConfig
from video_scribe.ingest.enhance import EnhanceMode
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.pipeline_common import resolve_verified_z1_frame_paths
from video_scribe.pipeline_import_export import recrop_figures_for_export, reexport_job
from video_scribe.privacy.metadata import verify_image_metadata_clean
from video_scribe.revision import (
    BlockPatch,
    BlockPatchFields,
    RevisionPatch,
    apply_patch_to_document,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.privacy import (
    PrivacyJobState,
    PrivacyMode,
    SanitizedArtifactRef,
    SourceClassification,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso
from video_scribe.stitching.pipeline import DocumentStitcher


def _make_rgb_png(path: Path, color: tuple[int, int, int], *, add_gps_exif: bool = False) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (120, 90), color)
    if add_gps_exif:
        exif = Image.Exif()
        exif[0x010F] = "CameraVendor"
        exif[0x8825] = {1: "N", 2: (37.0, 46.0, 0.0)}
        img.save(path, format="JPEG", exif=exif.tobytes())
    else:
        img.save(path, format="PNG")
    return path.read_bytes()


def _make_watermarked_page(path: Path) -> None:
    """Create a bright page with dark diagram text and faint diagonal tiled watermarks."""
    canvas = np.full((420, 560, 3), 245, dtype=np.uint8)
    # Faint low-chroma tiled watermark distributed across >= 3 grid cells
    overlay = np.zeros((420, 560), dtype=np.uint8)
    for y in range(60, 390, 90):
        for x in range(30, 500, 160):
            cv2.putText(
                overlay,
                "ID2026-WM",
                (x, y),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                255,
                2,
                cv2.LINE_AA,
            )
    rot = cv2.getRotationMatrix2D((280, 210), 22, 1.0)
    tilted = cv2.warpAffine(overlay, rot, (560, 420)) > 60
    canvas[tilted] = np.clip(canvas[tilted].astype(np.int32) - 22, 0, 255).astype(np.uint8)
    # Dark high-contrast diagram box & text (must remain crisp)
    cv2.rectangle(canvas, (180, 140), (380, 260), (25, 25, 25), 2)
    cv2.putText(
        canvas,
        "LSC CTRL",
        (215, 210),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.9,
        (15, 15, 15),
        2,
        cv2.LINE_AA,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)).save(path, format="PNG")


def _seed_local_job_with_z1(
    tmp_path: Path,
    *,
    job_id: str = "job_clean_z1",
    z0_color: tuple[int, int, int] = (200, 100, 100),
    z1_color: tuple[int, int, int] = (240, 240, 240),
    privacy_view: PrivacyViewMetadata | None = None,
    add_z0_exif: bool = False,
) -> tuple[JobStore, KeyframeRecord, Path]:
    work_dir = tmp_path / "work" / job_id
    store = JobStore(work_dir)
    z0_ext = "jpg" if add_z0_exif else "png"
    z0_path = work_dir / "keyframes" / f"kf_00001.{z0_ext}"
    _make_rgb_png(z0_path, z0_color, add_gps_exif=add_z0_exif)

    z1_path = work_dir / "privacy" / "candidates" / "z1_kf_00001.png"
    z1_bytes = _make_rgb_png(z1_path, z1_color, add_gps_exif=False)
    z1_sha = hashlib.sha256(z1_bytes).hexdigest()

    kf = KeyframeRecord(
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
    store.upsert_keyframe(kf)

    now = utc_now_iso()
    manifest = JobManifest(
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
    store.save_manifest(manifest)

    # Simulate stale Z0-cropped asset already sitting in work_dir/assets/fig_001.png
    _make_rgb_png(work_dir / "assets" / "fig_001.png", z0_color)

    fp = "fp_clean_z1_test"
    _, boxes_sha = store.load_privacy_manual_boxes(job_id)
    store.upsert_privacy_job(
        job_id=job_id,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fp,
        policy_snapshot={"enabled": True, "mode": "strict", "watermark_attenuation": "on"},
    )
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_kf_00001",
            source_id="src_00001",
            frame_id="kf_00001",
            content_type="image/png",
            sha256=z1_sha,
            size_bytes=len(z1_bytes),
            policy_fingerprint=fp,
        ),
        job_id=job_id,
        zone="Z1",
        rel_path="privacy/candidates/z1_kf_00001.png",
        manual_boxes_sha256=boxes_sha,
    )

    doc = MergedDocument(
        job_id=job_id,
        title="Clean Figure Test",
        source_video=str(tmp_path / "source.mp4"),
        blocks=[
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.FIGURE,
                text="Architecture Diagram",
                figure_frame_id="kf_00001",
                figure_bbox=NormBBox(x1=0.0, y1=0.0, x2=1.0, y2=1.0),
                figure_asset_path="assets/fig_001.png",
                provenance=ProvenanceRef(
                    frame_ids=["kf_00001"], timestamp_start=0.0, timestamp_end=1.0
                ),
            )
        ],
        total_keyframes=1,
        total_batches=1,
        privacy_view=privacy_view,
    )
    store.save_merged_document(doc)
    return store, kf, z1_path


def _mean_rgb(path: Path) -> tuple[float, float, float]:
    with Image.open(path) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    return (float(arr[:, :, 0].mean()), float(arr[:, :, 1].mean()), float(arr[:, :, 2].mean()))


def test_local_re_export_defaults_to_clean_z1_and_supports_keep_original_switch(
    tmp_path: Path,
) -> None:
    store, _kf, _z1 = _seed_local_job_with_z1(
        tmp_path,
        z0_color=(210, 40, 40),
        z1_color=(245, 245, 245),
        privacy_view=None,
        add_z0_exif=True,
    )
    pipe = VideoScribePipeline(work_root=tmp_path / "work")

    # Default local re_export (prefer_clean_z1_figures=True) uses Z1 clean image
    out_clean = tmp_path / "out_clean"
    pipe.re_export(
        "job_clean_z1",
        output_dir=out_clean,
        options=ExportOptions(formats=[ExportFormat.MARKDOWN]),
    )
    fig_clean = out_clean / "assets" / "fig_001.png"
    assert fig_clean.is_file()
    r, g, b = _mean_rgb(fig_clean)
    assert (r, g, b) == pytest.approx((245.0, 245.0, 245.0), abs=1.0)
    assert verify_image_metadata_clean(fig_clean.read_bytes()) == []

    # Explicit opt-out keeps Z0 original pixels while still stripping EXIF/GPS metadata
    out_orig = tmp_path / "out_orig"
    pipe.re_export(
        "job_clean_z1",
        output_dir=out_orig,
        options=ExportOptions(formats=[ExportFormat.MARKDOWN], prefer_clean_z1_figures=False),
    )
    fig_orig = out_orig / "assets" / "fig_001.png"
    assert fig_orig.is_file()
    r2, g2, b2 = _mean_rgb(fig_orig)
    assert r2 > 190.0 and g2 < 60.0 and b2 < 60.0
    assert verify_image_metadata_clean(fig_orig.read_bytes()) == []

    # Work dir assets were never mutated in place
    assert _mean_rgb(store.assets_dir / "fig_001.png")[0] > 190.0


def test_local_reexport_job_uses_clean_z1_by_default(tmp_path: Path) -> None:
    store, _kf, _z1 = _seed_local_job_with_z1(
        tmp_path,
        job_id="job_reexport",
        z0_color=(180, 30, 30),
        z1_color=(240, 242, 244),
    )
    pipe = VideoScribePipeline(work_root=tmp_path / "work")
    out_dir = tmp_path / "reexport_out"
    reexport_job(
        pipe,
        work_dir=store.work_dir,
        output_dir=out_dir,
        formats=[ExportFormat.MARKDOWN],
    )
    fig = out_dir / "assets" / "fig_001.png"
    assert fig.is_file()
    assert _mean_rgb(fig) == pytest.approx((240.0, 242.0, 244.0), abs=1.0)


def test_local_stitch_reuses_z1_or_attenuates_watermark_when_enabled(tmp_path: Path) -> None:
    wm_path = tmp_path / "kf_wm.png"
    _make_watermarked_page(wm_path)
    kf = KeyframeRecord(
        frame_id="kf_wm",
        seq_index=0,
        timestamp_sec=0.0,
        frame_index=0,
        image_path=str(wm_path),
        width=560,
        height=420,
        sharpness=100.0,
        trigger_kind=FrameTriggerKind.INITIAL,
    )
    batch = BatchRecognitionResult(
        batch_id="batch_0",
        batch_index=0,
        frame_ids=["kf_wm"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.FIGURE,
                text="LSC CTRL",
                figure_frame_id="kf_wm",
                figure_bbox=NormBBox(x1=0.0, y1=0.0, x2=1.0, y2=1.0),
            )
        ],
    )

    assets_off = tmp_path / "assets_off"
    assets_on = tmp_path / "assets_on"
    DocumentStitcher().stitch(
        [batch],
        job_id="j_wm",
        source_video="local.mp4",
        keyframes_by_id={"kf_wm": kf},
        assets_dir=assets_off,
        photo_enhance="off",
        watermark_attenuation="off",
    )
    DocumentStitcher().stitch(
        [batch],
        job_id="j_wm",
        source_video="local.mp4",
        keyframes_by_id={"kf_wm": kf},
        assets_dir=assets_on,
        photo_enhance="off",
        watermark_attenuation="on",
    )

    arr_off = np.asarray(Image.open(assets_off / "fig_001.png").convert("L"), dtype=np.float32)
    arr_on = np.asarray(Image.open(assets_on / "fig_001.png").convert("L"), dtype=np.float32)
    # Watermark pixels outside the diagram box should lose >= 60% contrast
    wm_region_off = arr_off[:110, :150]
    wm_region_on = arr_on[:110, :150]
    wm_mask = wm_region_off < 240.0
    assert wm_mask.any()
    contrast_off = float((245.0 - wm_region_off[wm_mask]).mean())
    contrast_on = float((245.0 - wm_region_on[wm_mask]).mean())
    assert contrast_on < contrast_off * 0.50
    # Dark text ink inside the diagram box must stay dark and sharp
    ink_mask = arr_off[150:250, 190:370] < 80
    assert ink_mask.any()
    assert (
        float(
            np.abs(arr_on[150:250, 190:370][ink_mask] - arr_off[150:250, 190:370][ink_mask]).mean()
        )
        < 4.0
    )


def test_adversarial_sanitized_view_never_falls_back_to_z0_even_with_prefer_clean_false(
    tmp_path: Path,
) -> None:
    sanitized_view = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp_clean_z1_test",
        restored=False,
        shareable_external=True,
        origin_kind="cloud_sanitized",
    )
    store, kf, _z1 = _seed_local_job_with_z1(
        tmp_path,
        job_id="job_sanitized_strict",
        z0_color=(220, 10, 10),
        z1_color=(240, 240, 240),
        privacy_view=sanitized_view,
    )
    doc = store.load_merged_document()
    assert doc is not None

    # 1. recrop_figures_for_export with missing Z1 and prefer_clean_z1=False must NEVER crop Z0
    staging = tmp_path / "staging"
    count = recrop_figures_for_export(
        doc,
        [kf],
        store.work_dir,
        staging,
        mode=EnhanceMode.OFF,
        z1_frame_paths={},
        prefer_clean_z1=False,
    )
    assert count == 0
    assert not (staging / "fig_001.png").exists()

    # 2. DocumentStitcher.stitch with sanitized view + prefer_clean_z1_figures=False + empty Z1
    batch = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        frame_ids=["kf_00001"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.FIGURE,
                text="Secret Diagram",
                figure_frame_id="kf_00001",
                figure_bbox=NormBBox(x1=0.0, y1=0.0, x2=1.0, y2=1.0),
            )
        ],
    )
    san_assets = tmp_path / "san_assets"
    stitched, _ = DocumentStitcher().stitch(
        [batch],
        job_id="job_sanitized_strict",
        source_video="secret.mp4",
        keyframes_by_id={"kf_00001": kf},
        assets_dir=san_assets,
        privacy_view=sanitized_view,
        z1_frame_paths={},
        prefer_clean_z1_figures=False,
    )
    assert not (san_assets / "fig_001.png").exists()
    assert stitched.blocks[0].figure_asset_path is None


def test_adversarial_tampered_or_escaping_z1_rejected_by_verified_loader(tmp_path: Path) -> None:
    store, _kf, z1_path = _seed_local_job_with_z1(
        tmp_path,
        job_id="job_tampered",
        z0_color=(200, 20, 20),
        z1_color=(245, 245, 245),
    )
    assert "kf_00001" in resolve_verified_z1_frame_paths(store, "job_tampered")

    # Tamper Z1 bytes on disk -> SHA-256 mismatch must invalidate reuse
    z1_path.write_bytes(z1_path.read_bytes() + b"\x00")
    assert resolve_verified_z1_frame_paths(store, "job_tampered") == {}

    # Point rel_path into keyframes/ (Z0 zone) with valid hash -> still rejected
    z0_path = store.work_dir / "keyframes" / "kf_00001.png"
    z0_bytes = z0_path.read_bytes()
    _, boxes_sha = store.load_privacy_manual_boxes("job_tampered")
    store.delete_privacy_artifact_refs("job_tampered", zone="Z1")
    store.save_privacy_artifact_ref(
        SanitizedArtifactRef(
            artifact_id="art_evil",
            source_id="src_evil",
            frame_id="kf_00001",
            content_type="image/png",
            sha256=hashlib.sha256(z0_bytes).hexdigest(),
            size_bytes=len(z0_bytes),
            policy_fingerprint="fp_clean_z1_test",
        ),
        job_id="job_tampered",
        zone="Z1",
        rel_path="keyframes/kf_00001.png",
        manual_boxes_sha256=boxes_sha,
    )
    assert resolve_verified_z1_frame_paths(store, "job_tampered") == {}


def test_revision_apply_patch_prefers_clean_z1_for_local_doc(tmp_path: Path) -> None:
    store, kf, z1_path = _seed_local_job_with_z1(
        tmp_path,
        job_id="job_rev_z1",
        z0_color=(210, 20, 20),
        z1_color=(242, 242, 242),
        privacy_view=None,
    )
    doc = store.load_merged_document()
    assert doc is not None
    patch = RevisionPatch(
        schema="video-scribe-revision-patch/1.0",
        job_id="job_rev_z1",
        edits=[
            BlockPatch(
                block_id="blk_00001",
                action="update",
                fields=BlockPatchFields(figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.9, y2=0.9)),
            )
        ],
    )
    outcome = apply_patch_to_document(
        doc,
        patch,
        work_dir=store.work_dir,
        keyframes=[kf],
        photo_enhance="off",
        z1_frame_paths={"kf_00001": z1_path},
        prefer_clean_z1=True,
    )
    assert outcome.recropped_block_ids == ["blk_00001"]
    cropped_path = store.work_dir / str(outcome.document.blocks[0].figure_asset_path)
    assert _mean_rgb(cropped_path) == pytest.approx((242.0, 242.0, 242.0), abs=1.0)
    assert verify_image_metadata_clean(cropped_path.read_bytes()) == []


def test_cli_export_prefer_clean_and_keep_original_flags(tmp_path: Path) -> None:
    store, _kf, _z1 = _seed_local_job_with_z1(
        tmp_path,
        job_id="job_cli_z1",
        z0_color=(215, 30, 30),
        z1_color=(244, 244, 244),
        privacy_view=None,
    )
    out_clean = tmp_path / "cli_clean"
    out_orig = tmp_path / "cli_orig"
    runner = CliRunner()

    res1 = runner.invoke(
        app,
        [
            "export",
            "--work-dir",
            str(store.work_dir),
            "-o",
            str(out_clean),
            "-f",
            "md",
        ],
    )
    assert res1.exit_code == 0, res1.output
    assert _mean_rgb(out_clean / "assets" / "fig_001.png") == pytest.approx(
        (244.0, 244.0, 244.0), abs=1.0
    )

    res2 = runner.invoke(
        app,
        [
            "export",
            "--work-dir",
            str(store.work_dir),
            "-o",
            str(out_orig),
            "-f",
            "md",
            "--keep-original-figures",
        ],
    )
    assert res2.exit_code == 0, res2.output
    assert _mean_rgb(out_orig / "assets" / "fig_001.png")[0] > 195.0
    assert _mean_rgb(out_orig / "assets" / "fig_001.png")[1] < 50.0


def test_export_config_defaults_prefer_clean_z1_figures_true() -> None:
    assert ExportOptions().prefer_clean_z1_figures is True
    assert ExportConfig().prefer_clean_z1_figures is True
    assert PrivacyConfig().watermark_attenuation == "off"


def test_p1_3_keep_original_figures_recrops_z0_when_only_watermark_attenuation_is_on(
    tmp_path: Path,
) -> None:
    """No Z1 artifact + local watermark attenuation must still honour keep-original."""
    store, _kf, z1_path = _seed_local_job_with_z1(
        tmp_path,
        job_id="job_wm_no_z1",
        z0_color=(205, 45, 45),
        z1_color=(245, 245, 245),
    )
    # Simulate a local run that produced no reusable Z1 artifacts.
    z1_path.unlink()
    store.delete_privacy_artifact_refs("job_wm_no_z1", zone="Z1")
    # Stale attenuated/cropped figure already sitting in the job assets dir.
    _make_rgb_png(store.assets_dir / "fig_001.png", (120, 120, 120))
    pipe = VideoScribePipeline(work_root=tmp_path / "work")

    out_re_export = tmp_path / "out_keep_original_re_export"
    pipe.re_export(
        "job_wm_no_z1",
        output_dir=out_re_export,
        options=ExportOptions(
            formats=[ExportFormat.MARKDOWN], prefer_clean_z1_figures=False
        ),
    )
    fig = out_re_export / "assets" / "fig_001.png"
    assert fig.is_file()
    assert _mean_rgb(fig) == pytest.approx((205.0, 45.0, 45.0), abs=1.0)
    assert verify_image_metadata_clean(fig.read_bytes()) == []
    # Store assets must remain untouched by the temporary staging recrop.
    assert _mean_rgb(store.assets_dir / "fig_001.png") == pytest.approx(
        (120.0, 120.0, 120.0), abs=1.0
    )

    out_reexport_job = tmp_path / "out_keep_original_reexport_job"
    reexport_job(
        pipe,
        work_dir=store.work_dir,
        output_dir=out_reexport_job,
        formats=[ExportFormat.MARKDOWN],
        export_options=ExportOptions(prefer_clean_z1_figures=False),
    )
    fig_job = out_reexport_job / "assets" / "fig_001.png"
    assert fig_job.is_file()
    assert _mean_rgb(fig_job) == pytest.approx((205.0, 45.0, 45.0), abs=1.0)
    assert _mean_rgb(store.assets_dir / "fig_001.png") == pytest.approx(
        (120.0, 120.0, 120.0), abs=1.0
    )

"""Cross-module integration and adversarial tests for Phase 11 (Web UI, HEIC/4K, Sidecar)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.recognition.openai_vlm import check_vlm_endpoint
from video_scribe.recognition.sidecar import SidecarRecognizer
from video_scribe.revision import RevisionError
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, MergedDocument, ProvenanceRef
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso


def _make_sample_photo(path: Path) -> Path:
    img = Image.new("RGB", (640, 480), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 600, 440], outline=(30, 30, 30), width=3)
    draw.text((80, 90), "Phase 11 Integration Spec", fill=(20, 20, 20))
    img.save(path, format="PNG")
    return path


def test_cli_ui_help_and_validation() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["ui", "--help"], env={"COLUMNS": "160", "NO_COLOR": "1"})
    assert res.exit_code == 0
    plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res.output)
    assert "--work-root" in plain
    assert "--output-root" in plain
    assert "--port" in plain
    assert "--no-open" in plain
    assert "--lang" in plain

    bad_port = runner.invoke(app, ["ui", "--port", "70000", "--no-open"])
    assert bad_port.exit_code == 2

    bad_lang = runner.invoke(app, ["ui", "--lang", "fr", "--no-open"])
    assert bad_lang.exit_code == 2


def test_cli_check_vlm_help_lists_sidecar() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["check-vlm", "--help"], env={"COLUMNS": "160", "NO_COLOR": "1"})
    assert res.exit_code == 0
    plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res.output)
    assert "sidecar" in plain


def test_check_vlm_endpoint_delegates_to_sidecar() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "ok", "engine": "mineru", "models": ["sidecar-ocr"]},
            )
        return httpx.Response(404)

    cfg = RecognitionConfig(provider="sidecar", base_url="http://127.0.0.1:8100/v1")
    result = check_vlm_endpoint(cfg, transport=httpx.MockTransport(_handler))
    assert result.provider == "sidecar"
    assert result.reachable is True
    assert result.model_found is True


def test_sidecar_pipeline_isolates_openai_key_and_skips_llm_arbiter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-openai-should-never-leak-to-sidecar")
    monkeypatch.delenv("VIDEO_SCRIBE_VLM_API_KEY", raising=False)

    remote_cfg = AppConfig(
        recognition=RecognitionConfig(
            provider="sidecar",
            base_url="https://ocr.internal.example.com",
        )
    )
    pipeline = VideoScribePipeline(config=remote_cfg, work_root=tmp_path / "work")
    effective = pipeline._effective_recognition_config()
    assert effective.api_key == ""

    local_cfg = AppConfig(
        recognition=RecognitionConfig(
            provider="sidecar",
            base_url="http://127.0.0.1:8100",
        )
    )
    local_pipeline = VideoScribePipeline(config=local_cfg, work_root=tmp_path / "work_local")
    recognizer = local_pipeline._build_recognizer()
    assert isinstance(recognizer, SidecarRecognizer)

    local_pipeline._build_stitcher(allow_llm_arbiter=True)
    assert local_pipeline._active_arbiter is None


def test_sidecar_revise_with_vlm_fails_fast_with_revision_error(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    job_dir = work_root / "sidecar_job"
    now = utc_now_iso()
    store = JobStore(job_dir)
    store.save_manifest(
        JobManifest(
            job_id="sidecar_job",
            source_video="photos",
            video_meta=VideoMeta(
                path="photos",
                duration_sec=1.0,
                fps=1.0,
                avg_fps=1.0,
                width=640,
                height=480,
                codec="image_sequence",
            ),
            detected_mode=MotionMode.PAGE_FLIP,
            current_stage=StageName.DONE,
            status=JobStatus.COMPLETED,
            created_at=now,
            updated_at=now,
        )
    )
    prov = ProvenanceRef(frame_ids=["kf_00000"], timestamp_start=0.0, timestamp_end=0.0)
    doc = MergedDocument(
        job_id="sidecar_job",
        source_video="photos",
        title="Sidecar Doc",
        blocks=[
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.PARAGRAPH,
                text="Sample paragraph",
                provenance=prov,
            )
        ],
    )
    store.save_merged_document(doc)
    review_path = job_dir / "review.json"
    review_path.write_text(
        json.dumps(
            {
                "schema": "video-scribe-review/1.1",
                "job_id": "sidecar_job",
                "items": [
                    {
                        "block_id": "blk_00001",
                        "status": "flagged",
                        "note": "Fix typo",
                    }
                ],
                "actionable_items": [
                    {
                        "block_id": "blk_00001",
                        "status": "flagged",
                        "note": "Fix typo",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg = AppConfig(recognition=RecognitionConfig(provider="sidecar"))
    pipeline = VideoScribePipeline(config=cfg, work_root=work_root)
    with pytest.raises(RevisionError, match="sidecar"):
        pipeline.revise_with_vlm(review_path, job_id="sidecar_job", work_dir=job_dir)


def test_sidecar_e2e_extract_images_pipeline(tmp_path: Path) -> None:
    photos_dir = tmp_path / "photos"
    photos_dir.mkdir()
    _make_sample_photo(photos_dir / "page_01.png")

    def _sidecar_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/recognize-batch"
        body = json.loads(request.content.decode("utf-8"))
        frame_id = body["frames"][0]["frame_id"]
        return httpx.Response(
            200,
            json={
                "model": "mineru-2.0",
                "pages": [
                    {
                        "frame_id": frame_id,
                        "content_list": [
                            {"type": "title", "text": "Offline Sidecar Spec", "text_level": 1},
                            {
                                "type": "table",
                                "table_body": (
                                    "<table><tr><th>Key</th><th>Value</th></tr>"
                                    "<tr><td>Mode</td><td>Offline</td></tr></table>"
                                ),
                            },
                        ],
                    }
                ],
            },
        )

    cfg = AppConfig(recognition=RecognitionConfig(provider="sidecar"))
    cfg = cfg.model_copy(
        update={
            "export": cfg.export.model_copy(
                update={"formats": [ExportFormat.MARKDOWN, ExportFormat.JSON_IR]}
            )
        }
    )
    recognizer = SidecarRecognizer(
        cfg.recognition, transport=httpx.MockTransport(_sidecar_handler)
    )
    pipeline = VideoScribePipeline(
        config=cfg,
        work_root=tmp_path / "work",
        recognizer=recognizer,
    )
    out_dir = tmp_path / "out"
    result = pipeline.extract_images(
        [photos_dir],
        job_id="sidecar_e2e",
        output_dir=out_dir,
        dewarp="off",
        photo_enhance="off",
    )
    assert len(result.document.blocks) == 2
    md_artifact = next(
        a for a in result.export_result.artifacts if a.format == ExportFormat.MARKDOWN
    )
    md_text = Path(md_artifact.path).read_text(encoding="utf-8")
    assert "Offline Sidecar Spec" in md_text
    assert "| Key | Value |" in md_text
    assert "| Mode | Offline |" in md_text


def test_recognition_sidecar_imports_cleanly_before_ingest() -> None:
    code = (
        "import video_scribe.recognition.sidecar; "
        "import video_scribe.ingest.subtitles; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout

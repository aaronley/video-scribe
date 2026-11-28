"""Unit tests for Phase 8.2 live review sync server & zero-export revision loop."""

from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path

import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import AppConfig
from video_scribe.export import ReviewSyncServer
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.revision import (
    DEFAULT_REVIEW_FILENAME,
    BlockPatch,
    BlockPatchFields,
    default_review_path,
    load_review_document,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore

_LIVE_CONFIG_RE = re.compile(
    r'<script id="vs-live-config" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def _seed_job(
    work_root: Path,
    job_id: str = "live_job",
    *,
    with_manifest: bool = True,
) -> tuple[Path, Path]:
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    frame_path = work_dir / "keyframes" / "kf_000001.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 180), color=(240, 240, 240)).save(frame_path)

    if with_manifest:
        manifest = JobManifest(
            job_id=job_id,
            status=JobStatus.COMPLETED,
            current_stage=StageName.DONE,
            requested_mode=MotionMode.PAGE_FLIP,
            detected_mode=MotionMode.PAGE_FLIP,
            video_meta=VideoMeta(
                path=str(work_dir / "source.mp4"),
                width=320,
                height=180,
                fps=30.0,
                avg_fps=30.0,
                duration_sec=10.0,
                frame_count=300,
                codec="h264",
            ),
            total_keyframes=1,
            total_batches=1,
            completed_batches=1,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        store.save_manifest(manifest)

    kf = KeyframeRecord(
        frame_id="kf_000001",
        seq_index=0,
        timestamp_sec=1.0,
        frame_index=30,
        image_path=str(frame_path),
        width=320,
        height=180,
        sharpness=120.0,
        trigger_kind="initial",
    )
    store.upsert_keyframe(kf)

    doc = MergedDocument(
        job_id=job_id,
        title="Live Sync Test Doc",
        source_video=str(work_dir / "source.mp4"),
        detected_mode=MotionMode.PAGE_FLIP,
        blocks=[
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.HEADING,
                heading_level=1,
                text="Overview",
                order_index=0,
                provenance=ProvenanceRef(
                    frame_ids=["kf_000001"],
                    timestamp_start=1.0,
                    timestamp_end=1.0,
                    batch_id="batch_0000",
                ),
            ),
            DocumentBlock(
                block_id="blk_00002",
                block_type=BlockType.PARAGRAPH,
                text="Initial paragraph content.",
                order_index=1,
                provenance=ProvenanceRef(
                    frame_ids=["kf_000001"],
                    timestamp_start=1.0,
                    timestamp_end=1.0,
                    batch_id="batch_0000",
                ),
            ),
        ],
    )
    store.save_merged_document(doc)
    return work_dir, frame_path


def _sample_review_payload(job_id: str = "live_job", *, empty: bool = False) -> dict:
    if empty:
        return {
            "schema": "video-scribe-review/1.1",
            "job_id": job_id,
            "summary": {
                "total_blocks": 2,
                "verified": 0,
                "flagged": 0,
                "unreviewed": 2,
                "noted": 0,
            },
            "flagged_block_ids": [],
            "actionable_items": [],
            "items": [],
        }
    return {
        "schema": "video-scribe-review/1.1",
        "job_id": job_id,
        "summary": {"total_blocks": 2, "verified": 1, "flagged": 1, "unreviewed": 0, "noted": 1},
        "flagged_block_ids": ["blk_00002"],
        "actionable_items": [
            {
                "block_id": "blk_00002",
                "status": "flagged",
                "note": "Fix typo in paragraph",
                "frame_ids": ["kf_000001"],
            }
        ],
        "items": [
            {"block_id": "blk_00001", "status": "verified", "note": ""},
            {"block_id": "blk_00002", "status": "flagged", "note": "Fix typo in paragraph"},
        ],
    }


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return resp.status, dict(resp.headers.items()), resp.read()


def test_default_review_path_helper(tmp_path: Path) -> None:
    assert DEFAULT_REVIEW_FILENAME == "review.json"
    assert default_review_path(tmp_path) == tmp_path / "review.json"


def test_server_binds_loopback_and_injects_config_in_memory_only(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("live_job")
    disk_before = artifact.path.read_text(encoding="utf-8")

    with ReviewSyncServer(
        job_id="live_job",
        work_dir=work_dir,
        report_path=artifact.path,
    ) as server:
        assert server.url.startswith("http://127.0.0.1:")
        assert server.port > 0

        for path in ("/", "/inspection_report.html"):
            status, headers, body = _http_request(server.url.rstrip("/") + path)
            assert status == 200
            assert headers.get("Cache-Control") == "no-store"
            assert "Access-Control-Allow-Origin" not in headers
            html = body.decode("utf-8")
            match = _LIVE_CONFIG_RE.search(html)
            assert match is not None
            cfg = json.loads(match.group(1))
            assert cfg["token"] == server.token
            assert cfg["job_id"] == "live_job"
            assert isinstance(cfg["report_mtime_ns"], int)

        # HEAD returns headers + exact Content-Length with empty body
        head_status, head_headers, head_body = _http_request(server.url, method="HEAD")
        assert head_status == 200
        assert head_body == b""
        assert int(head_headers["Content-Length"]) == len(body)

    # On-disk HTML must remain 100% untouched and token-free
    disk_after = artifact.path.read_text(encoding="utf-8")
    assert disk_after == disk_before
    assert server.token not in disk_after
    assert '<script id="vs-live-config"' not in disk_after


def test_api_review_roundtrip_and_empty_reset(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("live_job")

    with ReviewSyncServer(
        job_id="live_job",
        work_dir=work_dir,
        report_path=artifact.path,
    ) as server:
        headers = {"X-VS-Token": server.token}
        status, _, body = _http_request(f"{server.url}api/review", headers=headers)
        assert status == 200
        assert json.loads(body) == {"exists": False, "review": None, "mtime_ns": None}

        payload = _sample_review_payload("live_job")
        raw = json.dumps(payload).encode("utf-8")
        status, _, body = _http_request(
            f"{server.url}api/review",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=raw,
        )
        assert status == 200
        post_resp = json.loads(body)
        assert post_resp["ok"] is True
        assert server.review_path.is_file()
        loaded = load_review_document(server.review_path)
        assert loaded.job_id == "live_job"
        assert [item.block_id for item in loaded.actionable_items] == ["blk_00002"]

        status, _, body = _http_request(f"{server.url}api/review", headers=headers)
        assert status == 200
        get_resp = json.loads(body)
        assert get_resp["exists"] is True
        assert get_resp["review"]["job_id"] == "live_job"
        assert isinstance(get_resp["mtime_ns"], int)

        # Empty reset payload is also valid and persists cleanly
        reset_raw = json.dumps(_sample_review_payload("live_job", empty=True)).encode("utf-8")
        status, _, body = _http_request(
            f"{server.url}api/review",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=reset_raw,
        )
        assert status == 200
        assert load_review_document(server.review_path).items == []


def test_api_status_updates_after_revision_cascade(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("live_job")

    with ReviewSyncServer(
        job_id="live_job",
        work_dir=work_dir,
        report_path=artifact.path,
    ) as server:
        headers = {"X-VS-Token": server.token}
        _, _, body1 = _http_request(f"{server.url}api/status", headers=headers)
        before = json.loads(body1)
        assert before["revision_count"] == 0
        assert before["latest_revision_id"] is None
        assert before["review_exists"] is False

        # Ensure mtime advances measurably across filesystem resolution
        time.sleep(0.02)
        patch = {
            "schema": "video-scribe-revision-patch/1.0",
            "job_id": "live_job",
            "edits": [
                {
                    "block_id": "blk_00002",
                    "action": "update",
                    "fields": {"text": "Updated paragraph content."},
                    "reason": "Fix typo",
                }
            ],
        }
        pipeline.apply_revision_patch(patch, "live_job", run_export=False, generate_report=True)

        _, _, body2 = _http_request(f"{server.url}api/status", headers=headers)
        after = json.loads(body2)
        assert after["revision_count"] == 1
        assert after["latest_revision_id"] == "rev_0001"
        assert after["report_mtime_ns"] != before["report_mtime_ns"]

        # Reloading GET / serves the rebuilt report content
        _, _, html_bytes = _http_request(server.url)
        assert "Updated paragraph content." in html_bytes.decode("utf-8")


def test_revise_auto_discovers_default_review_json(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)

    # Without review.json, plan_revision / revise_with_vlm raise PipelineError
    with pytest.raises(PipelineError, match="No review file found"):
        pipeline.plan_revision(None, "live_job")

    review_file = default_review_path(work_dir)
    review_file.write_text(
        json.dumps(_sample_review_payload("live_job"), ensure_ascii=False),
        encoding="utf-8",
    )

    plan = pipeline.plan_revision(None, "live_job")
    assert plan.job_id == "live_job"
    assert plan.summary.total_actionable == 1
    assert plan.targets[0].block_id == "blk_00002"

    # revise_with_vlm also auto-discovers review.json
    def fake_reviser(req):
        return BlockPatch(
            block_id=req.block_id,
            action="update",
            fields=BlockPatchFields(text="VLM fixed paragraph."),
            reason="Applied auto-discovered review",
        )

    result = pipeline.revise_with_vlm(
        None,
        "live_job",
        reviser=fake_reviser,
        run_export=False,
        generate_report=False,
    )
    assert result.revision_id == "rev_0001"
    assert result.applied_block_ids == ["blk_00002"]

    # CLI revise --plan-only with --work-dir and NO --review works
    runner = CliRunner()
    cli_res = runner.invoke(
        app,
        ["revise", "--work-dir", str(work_dir), "--plan-only", "--json"],
    )
    assert cli_res.exit_code == 0, cli_res.output
    parsed = json.loads(cli_res.stdout)
    assert parsed["job_id"] == "live_job"
    assert parsed["summary"]["total_actionable"] == 1


def test_resolve_report_serve_target_without_manifest(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path, job_id="no_manifest_job", with_manifest=False)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    resolved_dir, served_job_id = pipeline.resolve_report_serve_target(
        "no_manifest_job"
    )
    assert resolved_dir == work_dir.resolve()
    assert served_job_id == "no_manifest_job"


def test_server_stop_never_deadlocks_without_start(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("live_job")

    server = ReviewSyncServer(
        job_id="live_job",
        work_dir=work_dir,
        report_path=artifact.path,
    )
    assert server.port > 0
    # Calling stop() before start() and twice must return immediately without hanging
    t0 = time.monotonic()
    server.stop()
    server.stop()
    assert time.monotonic() - t0 < 2.0


def test_cli_report_serve_lifecycle_and_no_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir, _ = _seed_job(tmp_path)
    opened_urls: list[str] = []

    monkeypatch.setattr(
        "video_scribe.cli.webbrowser.open",
        lambda url: opened_urls.append(url) or True,
    )
    monkeypatch.setattr(
        ReviewSyncServer,
        "serve_forever",
        lambda self: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    runner = CliRunner()
    res_no_open = runner.invoke(
        app,
        ["report", "--work-dir", str(work_dir), "--serve", "--no-open"],
    )
    assert res_no_open.exit_code == 0, res_no_open.output
    assert opened_urls == []
    assert "http://127.0.0.1:" in res_no_open.output

    res_open = runner.invoke(
        app,
        ["report", "--work-dir", str(work_dir), "--serve"],
    )
    assert res_open.exit_code == 0, res_open.output
    assert len(opened_urls) == 1
    assert opened_urls[0].startswith("http://127.0.0.1:")


def test_api_shutdown_stops_serve_forever_cleanly(tmp_path: Path) -> None:
    import threading

    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("live_job")

    server = ReviewSyncServer(
        job_id="live_job",
        work_dir=work_dir,
        report_path=artifact.path,
    )
    exited = threading.Event()

    def _run_foreground() -> None:
        try:
            server.serve_forever()
        finally:
            exited.set()

    worker = threading.Thread(target=_run_foreground, daemon=True)
    worker.start()
    time.sleep(0.05)

    try:
        status, _, body = _http_request(
            f"{server.url}api/shutdown",
            method="POST",
            headers={"X-VS-Token": server.token},
            body=b"",
        )
        assert status == 200
        assert json.loads(body) == {"ok": True, "stopping": True}
        assert exited.wait(timeout=3.0)
        assert server.stopped_by_client is True
    finally:
        server.stop()
        worker.join(timeout=2.0)


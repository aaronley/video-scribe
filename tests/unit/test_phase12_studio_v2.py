"""Unit, adversarial, and headless DOM tests for Phase 12.3 (Web Studio v2)."""

from __future__ import annotations

import html as html_mod
import http.client
import json
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from video_scribe.config import AppConfig
from video_scribe.export.mermaid_render import find_headless_browser
from video_scribe.export.review_server import MAX_REVIEW_BYTES
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.revision import default_review_path, load_review_document
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore
from video_scribe.web import STUDIO_TEMPLATE_PATH, WebStudioServer

_LIVE_CONFIG_RE = re.compile(
    r'<script id="vs-live-config" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _seed_revisable_job(
    work_root: Path,
    job_id: str = "rev_job",
    *,
    output_dir: Path | None = None,
    block_text: str = "Original body text.",
) -> tuple[Path, Path]:
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    frame_path = work_dir / "keyframes" / "kf_000001.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 180), color=(225, 230, 235)).save(frame_path)

    store.save_manifest(
        JobManifest(
            job_id=job_id,
            status=JobStatus.COMPLETED,
            current_stage=StageName.DONE,
            requested_mode=MotionMode.PAGE_FLIP,
            detected_mode=MotionMode.PAGE_FLIP,
            video_meta=VideoMeta(
                path=str(work_dir / "lecture.mp4"),
                width=320,
                height=180,
                fps=30.0,
                avg_fps=30.0,
                duration_sec=5.0,
                frame_count=150,
                codec="h264",
            ),
            total_keyframes=1,
            total_batches=1,
            completed_batches=1,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:05Z",
        )
    )
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_000001",
            seq_index=0,
            timestamp_sec=1.0,
            frame_index=30,
            image_path=str(frame_path),
            width=320,
            height=180,
            sharpness=100.0,
            trigger_kind="initial",
        )
    )
    store.save_merged_document(
        MergedDocument(
            job_id=job_id,
            title="Revisable Doc",
            source_video=str(work_dir / "lecture.mp4"),
            detected_mode=MotionMode.PAGE_FLIP,
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.PARAGRAPH,
                    text=block_text,
                    order_index=0,
                    provenance=ProvenanceRef(
                        frame_ids=["kf_000001"],
                        timestamp_start=1.0,
                        timestamp_end=1.0,
                        batch_id="batch_0000",
                    ),
                )
            ],
        )
    )
    target_out = output_dir if output_dir is not None else work_dir / "output"
    pipeline = VideoScribePipeline(AppConfig(), work_root=work_root)
    artifact = pipeline.generate_report(job_id, work_dir=work_dir, output_dir=target_out)
    (target_out / "revisable-doc.md").write_text(f"{block_text}\n", encoding="utf-8")
    return work_dir, artifact.path


def _valid_review(job_id: str, note: str = "Fix typo") -> dict[str, Any]:
    return {
        "schema": "video-scribe-review/1.1",
        "job_id": job_id,
        "summary": {
            "total_blocks": 1,
            "verified": 0,
            "flagged": 1,
            "unreviewed": 0,
            "noted": 1,
        },
        "flagged_block_ids": ["blk_00001"],
        "actionable_items": [
            {"block_id": "blk_00001", "status": "flagged", "note": note}
        ],
        "items": [{"block_id": "blk_00001", "status": "flagged", "note": note}],
    }


def test_studio_template_v2_security_invariants() -> None:
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "eval(" not in html
    assert "http://" not in html and "https://" not in html
    assert 'id="tabBatch"' in html
    assert 'id="panelBatch"' in html
    assert 'id="reviewRevisionCard"' in html
    assert 'id="planRevisionBtn"' in html
    assert 'id="applyPatchBtn"' in html
    assert 'id="vlmReviseBtn"' in html


def test_host_binding_and_allowed_hosts_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "VIDEO_SCRIBE_UI_ALLOWED_HOSTS", "studio.internal, proxy.local:9000"
    )
    with WebStudioServer(
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
        host="0.0.0.0",
        extra_allowed_hosts=["docker.host"],
    ) as server:
        assert server.url == f"http://127.0.0.1:{server.port}/"

        for allowed_host in (
            f"127.0.0.1:{server.port}",
            f"localhost:{server.port}",
            f"[::1]:{server.port}",
            "docker.host",
            f"docker.host:{server.port}",
            "studio.internal",
            f"studio.internal:{server.port}",
            "proxy.local:9000",
        ):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
            conn.request(
                "GET",
                "/api/config",
                headers={"Host": allowed_host, "X-VS-Token": server.token},
            )
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 200, f"Expected 200 for {allowed_host}, got {resp.status}"

        for rejected_host in (
            "evil.example.com",
            f"evil.example.com:{server.port}",
            "proxy.local",
            f"proxy.local:{server.port}",
        ):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
            conn.request(
                "GET",
                "/api/config",
                headers={"Host": rejected_host, "X-VS-Token": server.token},
            )
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 403, f"Expected 403 for {rejected_host}, got {resp.status}"


def test_batch_collection_submit_discovery_download_and_revise_rejected(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    input_dir = tmp_path / "course_root"
    input_dir.mkdir(parents=True, exist_ok=True)
    (input_dir / "01_intro.mp4").write_bytes(b"fake-video")

    # Seed a historical batch collection without state.db to confirm read-only scan
    hist_dir = work_root / "hist_batch_1"
    hist_dir.mkdir(parents=True, exist_ok=True)
    (hist_dir / "batch_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "video-scribe-collection-manifest/1.0",
                "collection_id": "hist_batch_1",
                "title": "Historical Course",
                "root_dir": str(input_dir),
                "status": "completed",
                "updated_at": "2026-02-01T00:00:00Z",
                "items": [{"item_id": "item_01", "status": "done"}],
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeBatchPipeline:
        def __init__(self, config: AppConfig, *, work_root: Path, progress):  # noqa: ANN001
            self.config = config
            self.work_root = work_root
            self.progress = progress

        def batch_extract(
            self,
            src_dir: Path,
            *,
            collection_id: str,
            work_dir: Path,
            output_dir: Path,
            sort_mode: str,
            recursive: bool,
            title: str | None,
            subtitles: str,
            asr_model: str | None,
            include_toc: bool,
            generate_report: bool,
            report_locale: str,
            continue_on_error: bool,
            **extra: Any,
        ) -> None:
            calls.append(
                (
                    "batch_extract",
                    {
                        "src_dir": src_dir,
                        "collection_id": collection_id,
                        "work_dir": work_dir,
                        "output_dir": output_dir,
                        "sort_mode": sort_mode,
                        "recursive": recursive,
                        "title": title,
                        "subtitles": subtitles,
                        "asr_model": asr_model,
                        "include_toc": include_toc,
                        "generate_report": generate_report,
                        "report_locale": report_locale,
                        "continue_on_error": continue_on_error,
                    },
                )
            )
            work_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "batch_manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "video-scribe-collection-manifest/1.0",
                        "collection_id": collection_id,
                        "title": title or "Batch",
                        "root_dir": str(src_dir),
                        "status": "completed",
                        "updated_at": "2026-02-02T00:00:00Z",
                        "items": [],
                    }
                ),
                encoding="utf-8",
            )
            (output_dir / "collection.md").write_text(
                "# Unified Batch\n\nContent.\n", encoding="utf-8"
            )
            (output_dir / "collection_provenance.json").write_text(
                '{"schema_version":"video-scribe-collection-provenance/1.0"}',
                encoding="utf-8",
            )
            (output_dir / "inspection_report.html").write_text(
                "<!doctype html><html><body>Batch Report</body></html>",
                encoding="utf-8",
            )

        def generate_report(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("generate_report", {"args": args, "kwargs": kwargs}))
            raise AssertionError("generate_report must NOT be called for batch_collection")

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        pipeline_factory=FakeBatchPipeline,
    ) as server:
        headers = {"X-VS-Token": server.token}

        # Historical batch_manifest.json is discovered read-only
        s_jobs, _, b_jobs = _http_request(f"{server.url}api/jobs", headers=headers)
        assert s_jobs == 200
        jobs_by_id = {j["job_id"]: j for j in json.loads(b_jobs)["jobs"]}
        assert "hist_batch_1" in jobs_by_id
        assert jobs_by_id["hist_batch_1"]["source_kind"] == "batch_collection"
        assert jobs_by_id["hist_batch_1"]["is_batch_collection"] is True
        assert not (hist_dir / "state.db").exists()

        # Submit batch_collection job
        s_sub, _, b_sub = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(
                {
                    "job_id": "batch_job_1",
                    "source_kind": "batch_collection",
                    "source_path": str(input_dir),
                    "recursive": True,
                    "sort": "natural",
                    "title": "My Course",
                    "subtitles": "auto",
                    "asr_model": "whisper-1",
                    "include_toc": False,
                    "continue_on_error": True,
                    "lang": "en",
                }
            ).encode("utf-8"),
        )
        assert s_sub == 202, b_sub

        detail: dict[str, Any] = {}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            s_det, _, b_det = _http_request(
                f"{server.url}api/jobs/batch_job_1", headers=headers
            )
            assert s_det == 200
            detail = json.loads(b_det)
            if detail["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)

        assert detail["status"] == "completed"
        assert detail["is_batch_collection"] is True
        assert any(a["name"] == "collection_provenance.json" for a in detail["artifacts"])
        assert [c[0] for c in calls] == ["batch_extract"]
        batch_args = calls[0][1]
        assert batch_args["sort_mode"] == "natural"
        assert batch_args["recursive"] is True
        assert batch_args["title"] == "My Course"
        assert batch_args["subtitles"] == "auto"
        assert batch_args["asr_model"] == "whisper-1"
        assert batch_args["include_toc"] is False
        assert batch_args["continue_on_error"] is True
        assert batch_args["report_locale"] == "en"

        # Download collection_provenance.json succeeds
        s_prov, _, b_prov = _http_request(
            f"{server.url}api/jobs/batch_job_1/artifacts/collection_provenance.json",
            headers=headers,
        )
        assert s_prov == 200
        assert b"video-scribe-collection-provenance/1.0" in b_prov

        # Revise on batch_collection -> 400 batch_collection_revision_unsupported
        s_rev, _, b_rev = _http_request(
            f"{server.url}api/jobs/batch_job_1/revise",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps({"mode": "plan_only"}).encode("utf-8"),
        )
        assert s_rev == 400
        assert json.loads(b_rev)["error"] == "batch_collection_revision_unsupported"


def test_live_report_injection_and_review_sync_endpoints(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    work_dir, report_path = _seed_revisable_job(
        work_root, job_id="sync_job", output_dir=output_root / "sync_job"
    )
    disk_before = report_path.read_text(encoding="utf-8")
    assert '<script id="vs-live-config"' not in disk_before

    with WebStudioServer(work_root=work_root, output_root=output_root) as server:
        headers = {"X-VS-Token": server.token}

        # 1. GET & HEAD /reports/<id>/inspection_report.html inject config in memory only
        s_rep, h_rep, b_rep = _http_request(
            f"{server.url}reports/sync_job/inspection_report.html"
        )
        assert s_rep == 200
        html_rep = b_rep.decode("utf-8")
        match = _LIVE_CONFIG_RE.search(html_rep)
        assert match is not None
        live_cfg = json.loads(match.group(1))
        assert live_cfg["job_id"] == "sync_job"
        assert live_cfg["token"] == server.token
        assert live_cfg["poll_ms"] == 2500
        assert live_cfg["review_url"] == "/api/jobs/sync_job/review"
        assert live_cfg["status_url"] == "/api/jobs/sync_job/report-status"
        assert live_cfg["shutdown_url"] == ""
        assert report_path.read_text(encoding="utf-8") == disk_before

        s_head, h_head, b_head = _http_request(
            f"{server.url}reports/sync_job/inspection_report.html", method="HEAD"
        )
        assert s_head == 200
        assert b_head == b""
        assert int(h_head["Content-Length"]) == len(b_rep)

        # 2. GET review before any write
        s_get0, _, b_get0 = _http_request(
            f"{server.url}api/jobs/sync_job/review", headers=headers
        )
        assert s_get0 == 200
        assert json.loads(b_get0)["exists"] is False

        # 3. Missing/wrong token & ?token= rejected
        s_noauth, _, _ = _http_request(f"{server.url}api/jobs/sync_job/review")
        assert s_noauth == 403
        s_qauth, _, _ = _http_request(
            f"{server.url}api/jobs/sync_job/review?token={urllib.parse.quote(server.token)}"
        )
        assert s_qauth == 403

        # 4. Oversized > 16 MiB rejected with 413
        with socket.create_connection(("127.0.0.1", server.port), timeout=5.0) as sock:
            raw_req = (
                f"POST /api/jobs/sync_job/review HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"X-VS-Token: {server.token}\r\n"
                f"Content-Length: {MAX_REVIEW_BYTES + 1}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw_req)
            resp_head = sock.recv(4096).decode("ascii", errors="replace")
            assert "413" in resp_head.splitlines()[0]

        # 5. Prototype pollution keys and job_id mismatch rejected (400)
        for bad_payload in (
            {**_valid_review("sync_job"), "__proto__": {"polluted": True}},
            {
                **_valid_review("sync_job"),
                "items": [{"block_id": "constructor", "status": "flagged", "note": "x"}],
            },
            _valid_review("other_job"),
        ):
            s_bad, _, _ = _http_request(
                f"{server.url}api/jobs/sync_job/review",
                method="POST",
                headers={**headers, "Content-Type": "application/json"},
                body=json.dumps(bad_payload).encode("utf-8"),
            )
            assert s_bad == 400

        # 6. POST saves atomically and PUT updates atomically
        s_post, _, b_post = _http_request(
            f"{server.url}api/jobs/sync_job/review",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(_valid_review("sync_job", "Post note")).encode("utf-8"),
        )
        assert s_post == 200
        assert json.loads(b_post)["ok"] is True
        assert load_review_document(default_review_path(work_dir)).items[0].note == "Post note"

        s_put, _, b_put = _http_request(
            f"{server.url}api/jobs/sync_job/review",
            method="PUT",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(_valid_review("sync_job", "Put note")).encode("utf-8"),
        )
        assert s_put == 200
        assert json.loads(b_put)["ok"] is True
        assert load_review_document(default_review_path(work_dir)).items[0].note == "Put note"
        assert not [p for p in work_dir.iterdir() if p.name.endswith(".tmp")]

        # 7. GET review & report-status & job detail review_summary
        s_get1, _, b_get1 = _http_request(
            f"{server.url}api/jobs/sync_job/review", headers=headers
        )
        assert s_get1 == 200
        g1 = json.loads(b_get1)
        assert g1["exists"] is True
        assert g1["review"]["items"][0]["note"] == "Put note"

        s_st, _, b_st = _http_request(
            f"{server.url}api/jobs/sync_job/report-status", headers=headers
        )
        assert s_st == 200
        st = json.loads(b_st)
        assert st["job_id"] == "sync_job"
        assert isinstance(st["report_mtime_ns"], int)
        assert isinstance(st["review_mtime_ns"], int)
        assert st["review_exists"] is True
        assert st["latest_revision_id"] is None

        s_det, _, b_det = _http_request(f"{server.url}api/jobs/sync_job", headers=headers)
        assert s_det == 200
        det = json.loads(b_det)
        assert det["review_summary"] == {
            "exists": True,
            "actionable_count": 1,
            "flagged_count": 1,
            "noted_count": 1,
        }


def test_revision_loop_plan_patch_vlm_repeatable_and_conflict(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    legacy_out = work_root / "cli_rev_job" / "output"
    work_dir, _report_path = _seed_revisable_job(
        work_root, job_id="cli_rev_job", output_dir=legacy_out
    )
    default_review_path(work_dir).write_text(
        json.dumps(_valid_review("cli_rev_job", "Rewrite cleanly")),
        encoding="utf-8",
    )

    gate = threading.Event()
    vlm_calls: list[dict[str, Any]] = []

    class RevisionFakePipeline(VideoScribePipeline):
        def revise_with_vlm(  # type: ignore[override]
            self,
            review_path=None,
            job_id=None,
            *,
            work_dir=None,
            output_dir=None,
            **kwargs: Any,
        ):
            vlm_calls.append({"job_id": job_id, "output_dir": output_dir})
            gate.wait(timeout=5.0)
            patch = {
                "schema": "video-scribe-revision-patch/1.0",
                "job_id": job_id,
                "edits": [
                    {
                        "block_id": "blk_00001",
                        "action": "update",
                        "fields": {"text": "VLM updated text."},
                        "reason": "vlm_fix",
                    }
                ],
            }
            return self.apply_revision_patch(
                patch,
                job_id=job_id,
                work_dir=work_dir,
                output_dir=output_dir,
                review_path=default_review_path(work_dir),
                run_export=True,
                generate_report=True,
                report_locale=kwargs.get("report_locale", "zh"),
            )

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        pipeline_factory=RevisionFakePipeline,
    ) as server:
        headers = {"X-VS-Token": server.token}

        # 1. Missing job -> 404
        s_404, _, _ = _http_request(
            f"{server.url}api/jobs/nonexistent_job/revise",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps({"mode": "plan_only"}).encode("utf-8"),
        )
        assert s_404 == 404

        # 2. plan_only synchronous
        s_plan, _, b_plan = _http_request(
            f"{server.url}api/jobs/cli_rev_job/revise",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps({"mode": "plan_only"}).encode("utf-8"),
        )
        assert s_plan == 200
        plan_resp = json.loads(b_plan)
        assert plan_resp["mode"] == "plan_only"
        assert plan_resp["targets_count"] == 1
        assert plan_resp["plan"]["targets"][0]["block_id"] == "blk_00001"

        # 3. apply_patch updates legacy_out in-place & cleans up .studio_patch_*.json
        patch_payload = {
            "schema": "video-scribe-revision-patch/1.0",
            "job_id": "cli_rev_job",
            "edits": [
                {
                    "block_id": "blk_00001",
                    "action": "update",
                    "fields": {"text": "Patched paragraph text."},
                    "reason": "manual_patch",
                }
            ],
        }
        s_patch, _, b_patch = _http_request(
            f"{server.url}api/jobs/cli_rev_job/revise",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(
                {"mode": "apply_patch", "patch": patch_payload, "formats": ["md"]}
            ).encode("utf-8"),
        )
        assert s_patch == 202

        deadline = time.monotonic() + 8.0
        detail: dict[str, Any] = {}
        while time.monotonic() < deadline:
            _, _, b_det = _http_request(
                f"{server.url}api/jobs/cli_rev_job", headers=headers
            )
            detail = json.loads(b_det)
            if detail["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)

        assert detail["status"] == "completed"
        assert "Patched paragraph text." in detail["markdown_preview"]
        assert not [
            p for p in work_dir.iterdir() if p.name.startswith(".studio_patch_")
        ]

        # 4. Repeatable revision on the SAME completed job via VLM + 409 Conflict while running
        s_vlm, _, _ = _http_request(
            f"{server.url}api/jobs/cli_rev_job/revise",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps({"mode": "vlm", "formats": ["md"]}).encode("utf-8"),
        )
        assert s_vlm == 202

        # Concurrent revise while running/queued -> 409 Conflict
        s_409, _, b_409 = _http_request(
            f"{server.url}api/jobs/cli_rev_job/revise",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps({"mode": "plan_only"}).encode("utf-8"),
        )
        assert s_409 == 409
        assert json.loads(b_409)["error"] == "job_busy"

        gate.set()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            _, _, b_det = _http_request(
                f"{server.url}api/jobs/cli_rev_job", headers=headers
            )
            detail = json.loads(b_det)
            if detail["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)

        assert detail["status"] == "completed"
        assert "VLM updated text." in detail["markdown_preview"]
        assert len(vlm_calls) == 1
        assert vlm_calls[0]["output_dir"] == legacy_out

        # report-status reflects latest_revision_id
        s_st, _, b_st = _http_request(
            f"{server.url}api/jobs/cli_rev_job/report-status", headers=headers
        )
        assert s_st == 200
        assert json.loads(b_st)["revision_count"] == 2


def test_headless_browser_studio_v2_and_live_report_sync(tmp_path: Path) -> None:
    browser, diagnostic = find_headless_browser()
    if browser is None:
        pytest.skip(f"Headless Edge/Chrome unavailable: {diagnostic}")

    work_root = tmp_path / "work"
    output_root = tmp_path / "output"

    # Seed XSS historical batch collection + revisable report job
    xss_batch = work_root / "xss_batch"
    xss_batch.mkdir(parents=True, exist_ok=True)
    (xss_batch / "batch_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "video-scribe-collection-manifest/1.0",
                "collection_id": "xss_batch",
                "title": '<img src=x onerror="window.__xss=1">',
                "root_dir": str(tmp_path),
                "status": "completed",
                "updated_at": "2026-02-01T00:00:00Z",
                "items": [],
            }
        ),
        encoding="utf-8",
    )

    job_work, report_path = _seed_revisable_job(
        work_root, job_id="dom_report_job", output_dir=output_root / "dom_report_job"
    )
    studio_profile = tmp_path / "studio_profile"
    studio_profile.mkdir(parents=True, exist_ok=True)
    report_profile = tmp_path / "report_profile"
    report_profile.mkdir(parents=True, exist_ok=True)

    with WebStudioServer(work_root=work_root, output_root=output_root, lang="zh") as server:
        # (a) Studio v2 DOM boot, v2 elements present, zero JS errors, XSS escaped
        studio_res = subprocess.run(
            [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={studio_profile}",
                "--virtual-time-budget=3500",
                "--dump-dom",
                server.url,
            ],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=45.0,
            check=False,
        )
        assert studio_res.returncode == 0, studio_res.stderr
        studio_dom = studio_res.stdout
        assert 'data-booted="true"' in studio_dom
        assert 'data-js-errors="0"' in studio_dom
        assert 'id="tabBatch"' in studio_dom
        assert 'id="panelBatch"' in studio_dom
        assert 'id="reviewRevisionCard"' in studio_dom
        assert 'id="planRevisionBtn"' in studio_dom
        assert 'id="vlmReviseBtn"' in studio_dom
        assert "xss_batch" in studio_dom
        assert "<img src=x" not in studio_dom
        assert "&lt;img src=x" in studio_dom

        # (b) Injected report hides #stopServeBtn and syncs note to /api/jobs/<id>/review
        harness_js = r"""
window.addEventListener("DOMContentLoaded", () => {
  const results = [];
  const check = (name, ok, detail = "") => results.push({ name, ok: !!ok, detail: String(detail) });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  (async () => {
    await sleep(400);
    const pill = document.querySelector("#syncPill");
    const stopBtn = document.querySelector("#stopServeBtn");
    const blk = document.querySelector("#b-blk_00001");
    check("pill-visible", !!pill && pill.hidden === false);
    check("stop-btn-hidden", !!stopBtn && stopBtn.hidden === true);

    blk.querySelector(".rv-f").click();
    const ta = blk.querySelector(".note-ta");
    ta.value = "Studio v2 browser note";
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    ta.dispatchEvent(new Event("blur", { bubbles: true }));
    await sleep(700);
    check("pill-synced", pill.classList.contains("is-synced"));

    const out = document.createElement("pre");
    out.id = "vs-studio-report-results";
    out.textContent = JSON.stringify(results);
    document.body.appendChild(out);
  })();
});
"""
        raw_html = report_path.read_text(encoding="utf-8")
        report_path.write_text(
            raw_html.replace("</body>", f"<script>{harness_js}</script></body>", 1),
            encoding="utf-8",
        )

        report_res = subprocess.run(
            [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={report_profile}",
                "--virtual-time-budget=6000",
                "--dump-dom",
                f"{server.url}reports/dom_report_job/inspection_report.html",
            ],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60.0,
            check=False,
        )
        assert report_res.returncode == 0, report_res.stderr
        match = re.search(
            r'<pre id="vs-studio-report-results">(.*?)</pre>',
            report_res.stdout,
            re.DOTALL,
        )
        assert match is not None, report_res.stdout[-2000:]
        results = json.loads(html_mod.unescape(match.group(1)))
        failures = [entry for entry in results if not entry["ok"]]
        assert not failures, failures

        saved_review = load_review_document(default_review_path(job_work))
        assert saved_review.job_id == "dom_report_job"
        assert saved_review.items[0].note == "Studio v2 browser note"

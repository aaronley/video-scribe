"""Unit and integration tests for Phase 11.1 (Zero-CLI Lightweight Web Studio)."""

from __future__ import annotations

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

import pytest
from PIL import Image

from video_scribe.config import PROVIDER_NAMES, AppConfig
from video_scribe.export.mermaid_render import find_headless_browser
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore
from video_scribe.web import (
    STUDIO_TEMPLATE_PATH,
    StudioJobManager,
    StudioJobRecord,
    WebStudioServer,
)

_STUDIO_CONFIG_RE = re.compile(
    r'<script id="vs-studio-config" type="application/json">(.*?)</script>',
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


def _seed_cli_job(
    work_root: Path,
    job_id: str = "cli_hist_job",
    *,
    output_dir: Path | None = None,
) -> Path:
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    frame_path = work_dir / "keyframes" / "kf_000001.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 180), color=(230, 235, 240)).save(frame_path)

    manifest = JobManifest(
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
    store.save_manifest(manifest)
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
    doc = MergedDocument(
        job_id=job_id,
        title="Historical CLI Doc",
        source_video=str(work_dir / "lecture.mp4"),
        detected_mode=MotionMode.PAGE_FLIP,
        blocks=[
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.HEADING,
                heading_level=1,
                text="Historical Heading",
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
    store.save_merged_document(doc)

    target_out = output_dir if output_dir is not None else work_dir / "output"
    target_out.mkdir(parents=True, exist_ok=True)
    (target_out / "historical-cli-doc.md").write_text(
        "# Historical Heading\n\nBody text.\n",
        encoding="utf-8",
    )
    (target_out / "inspection_report.html").write_text(
        "<!doctype html><html><body>report</body></html>",
        encoding="utf-8",
    )
    thumbs = target_out / "report_thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 36), color=(200, 200, 200)).save(thumbs / "kf_000001.jpg")
    return work_dir


def test_exports_and_template_exist() -> None:
    assert STUDIO_TEMPLATE_PATH.is_file()
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "eval(" not in html
    assert "http://" not in html and "https://" not in html
    assert StudioJobManager is not None
    assert StudioJobRecord is not None


def test_security_host_token_query_param_and_no_cors(tmp_path: Path) -> None:
    with WebStudioServer(
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
    ) as server:
        assert server.url.startswith("http://127.0.0.1:")
        assert server.port > 0
        assert len(server.token) >= 32

        # GET / injects config and emits no CORS header
        status, headers, body = _http_request(server.url)
        assert status == 200
        assert headers.get("Cache-Control") == "no-store"
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert "Access-Control-Allow-Origin" not in headers
        html = body.decode("utf-8")
        match = _STUDIO_CONFIG_RE.search(html)
        assert match is not None
        cfg = json.loads(match.group(1))
        assert cfg["token"] == server.token

        # HEAD / returns Content-Length with empty body
        head_status, head_headers, head_body = _http_request(server.url, method="HEAD")
        assert head_status == 200
        assert head_body == b""
        assert int(head_headers["Content-Length"]) == len(body)

        # Valid alternate Host headers: localhost:<port> and [::1]:<port>
        for valid_host in (f"localhost:{server.port}", f"[::1]:{server.port}"):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
            conn.request(
                "GET",
                "/api/config",
                headers={"Host": valid_host, "X-VS-Token": server.token},
            )
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 200

        # DNS-rebinding Host rejections
        for bad_host in (
            "evil.example.com",
            f"evil.example.com:{server.port}",
            "127.0.0.1:1",
            "127.0.0.1",
            "localhost",
        ):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
            conn.request("GET", "/", headers={"Host": bad_host})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 403

        # Missing or wrong X-VS-Token rejected
        s_missing, _, _ = _http_request(f"{server.url}api/config")
        assert s_missing == 403
        s_wrong, _, _ = _http_request(
            f"{server.url}api/config", headers={"X-VS-Token": "wrong-token"}
        )
        assert s_wrong == 403

        # ?token= query parameter MUST be explicitly rejected when header is absent
        s_query, _, _ = _http_request(
            f"{server.url}api/config?token={urllib.parse.quote(server.token)}"
        )
        assert s_query == 403

        # Valid X-VS-Token returns redacted config with sidecar provider
        s_ok, h_ok, b_ok = _http_request(
            f"{server.url}api/config", headers={"X-VS-Token": server.token}
        )
        assert s_ok == 200
        assert "Access-Control-Allow-Origin" not in h_ok
        cfg_resp = json.loads(b_ok)
        provider_names = [p["name"] for p in cfg_resp["providers"]]
        for name in PROVIDER_NAMES:
            assert name in provider_names
        assert "sidecar" in provider_names
        assert "api_key" not in cfg_resp["defaults"]


def test_secret_redaction_in_config_and_check_vlm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-super-secret-phase11-key"
    cfg = AppConfig()
    cfg = cfg.model_copy(
        update={
            "recognition": cfg.recognition.model_copy(
                update={"api_key": secret, "base_url": "https://api.example.invalid/v1"}
            )
        }
    )

    from video_scribe.recognition.openai_vlm import VLMHealthCheck

    def fake_check(rec_cfg, *, timeout_sec=10.0, transport=None):  # noqa: ANN001
        return VLMHealthCheck(
            provider=rec_cfg.provider,
            base_url=rec_cfg.base_url,
            model=rec_cfg.model,
            is_local=False,
            configured=True,
            reachable=False,
            model_found=None,
            available_models=[],
            latency_ms=12.3,
            error=f"Auth failed with Bearer {rec_cfg.api_key}",
            hint=f"Key {secret} rejected",
        )

    monkeypatch.setattr("video_scribe.web.server.check_vlm_endpoint", fake_check)

    with WebStudioServer(
        config=cfg,
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
    ) as server:
        headers = {"X-VS-Token": server.token}
        _, _, cfg_body = _http_request(f"{server.url}api/config", headers=headers)
        assert secret not in cfg_body.decode("utf-8")
        assert json.loads(cfg_body)["defaults"]["has_api_key"] is True

        status, _, check_body = _http_request(
            f"{server.url}api/check-vlm",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps({"api_key": secret}).encode("utf-8"),
        )
        assert status == 200
        text = check_body.decode("utf-8")
        assert secret not in text
        parsed = json.loads(text)
        assert "[REDACTED]" in parsed["error"]
        assert "[REDACTED]" in parsed["hint"]


def test_streaming_upload_cjk_disambiguation_and_validation(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "output") as server:
        headers = {"X-VS-Token": server.token}

        # 1. CJK filename percent-encoded + duplicate filename disambiguation
        cjk_name = "会议录屏_第1页.png"
        encoded_cjk = urllib.parse.quote(cjk_name, safe="")
        payload_1 = b"\x89PNG\r\n\x1a\nfirst-image"
        payload_2 = b"\x89PNG\r\n\x1a\nsecond-image"

        s1, _, b1 = _http_request(
            f"{server.url}api/uploads",
            method="POST",
            headers={
                **headers,
                "X-VS-Upload-Id": "batch_cjk_1",
                "X-VS-Filename": encoded_cjk,
            },
            body=payload_1,
        )
        assert s1 == 200
        r1 = json.loads(b1)
        assert r1["upload_id"] == "batch_cjk_1"
        assert r1["filename"] == cjk_name
        assert r1["size_bytes"] == len(payload_1)
        assert r1["kind"] == "image"

        s2, _, b2 = _http_request(
            f"{server.url}api/uploads",
            method="POST",
            headers={
                **headers,
                "X-VS-Upload-Id": "batch_cjk_1",
                "X-VS-Filename": encoded_cjk,
            },
            body=payload_2,
        )
        assert s2 == 200
        r2 = json.loads(b2)
        assert r2["filename"] == "会议录屏_第1页_2.png"
        assert (work_root / "_uploads" / "batch_cjk_1" / cjk_name).read_bytes() == payload_1
        assert (
            work_root / "_uploads" / "batch_cjk_1" / "会议录屏_第1页_2.png"
        ).read_bytes() == payload_2

        # 2. Windows reserved device name sanitized cleanly
        s_con, _, b_con = _http_request(
            f"{server.url}api/uploads",
            method="POST",
            headers={
                **headers,
                "X-VS-Upload-Id": "batch_reserved",
                "X-VS-Filename": "CON.mp4",
            },
            body=b"fake-mp4-bytes",
        )
        assert s_con == 200
        r_con = json.loads(b_con)
        assert r_con["filename"] == "CON_file.mp4"
        assert r_con["kind"] == "video"

        # 3. Disallowed extension (.exe) -> 400
        s_exe, _, _ = _http_request(
            f"{server.url}api/uploads",
            method="POST",
            headers={
                **headers,
                "X-VS-Upload-Id": "batch_bad",
                "X-VS-Filename": "malware.exe",
            },
            body=b"MZ",
        )
        assert s_exe == 400

        # 4. Unsafe X-VS-Upload-Id -> 400
        s_uid, _, _ = _http_request(
            f"{server.url}api/uploads",
            method="POST",
            headers={
                **headers,
                "X-VS-Upload-Id": "../escape",
                "X-VS-Filename": "ok.png",
            },
            body=b"123",
        )
        assert s_uid == 400

        # 5. Transfer-Encoding rejected (400/501) and oversized Content-Length -> 413
        with socket.create_connection(("127.0.0.1", server.port), timeout=5.0) as sock:
            raw_req = (
                f"POST /api/uploads HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"X-VS-Token: {server.token}\r\n"
                f"X-VS-Filename: chunked.mp4\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Connection: close\r\n\r\n0\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw_req)
            resp_head = sock.recv(4096).decode("ascii", errors="replace")
            assert "400" in resp_head.splitlines()[0] or "501" in resp_head.splitlines()[0]

        with socket.create_connection(("127.0.0.1", server.port), timeout=5.0) as sock:
            too_big = 2 * 1024**3 + 1
            raw_req = (
                f"POST /api/uploads HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"X-VS-Token: {server.token}\r\n"
                f"X-VS-Filename: huge.mp4\r\n"
                f"Content-Length: {too_big}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw_req)
            resp_head = sock.recv(4096).decode("ascii", errors="replace")
            assert "413" in resp_head.splitlines()[0]

        # 6. Truncated upload cleans up .part file
        with socket.create_connection(("127.0.0.1", server.port), timeout=5.0) as sock:
            raw_req = (
                f"POST /api/uploads HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.port}\r\n"
                f"X-VS-Token: {server.token}\r\n"
                f"X-VS-Upload-Id: trunc_id\r\n"
                f"X-VS-Filename: partial.mp4\r\n"
                f"Content-Length: 4096\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii") + b"only-a-few-bytes"
            sock.sendall(raw_req)
            sock.shutdown(socket.SHUT_WR)
            resp_head = sock.recv(4096).decode("ascii", errors="replace")
            assert "400" in resp_head.splitlines()[0]

        trunc_dir = work_root / "_uploads" / "trunc_id"
        if trunc_dir.exists():
            assert list(trunc_dir.iterdir()) == []


def test_output_root_equals_work_root_isolation(tmp_path: Path) -> None:
    shared_root = tmp_path / "shared"
    job_dir = _seed_cli_job(shared_root, job_id="iso_job", output_dir=shared_root / "iso_job")
    # Also create sensitive JSON files that must NEVER leak
    (job_dir / "review.json").write_text("{}", encoding="utf-8")
    (job_dir / "stitch_decisions.json").write_text("[]", encoding="utf-8")

    with WebStudioServer(work_root=shared_root, output_root=shared_root) as server:
        headers = {"X-VS-Token": server.token}

        # /reports/<job_id>/* must block state.db, manifest.json, review.json, traversal
        for forbidden in (
            "state.db",
            "manifest.json",
            "review.json",
            "merged_document.json",
            "stitch_decisions.json",
            "../iso_job/state.db",
            "report_thumbs/../../iso_job/state.db",
        ):
            s_rep, _, _ = _http_request(f"{server.url}reports/iso_job/{forbidden}")
            assert s_rep in (403, 404), f"Expected 403/404 for {forbidden}, got {s_rep}"

        # Valid report + thumbs succeed
        s_html, _, b_html = _http_request(f"{server.url}reports/iso_job/inspection_report.html")
        assert s_html == 200
        assert b"report" in b_html

        s_thumb, _, _ = _http_request(f"{server.url}reports/iso_job/report_thumbs/kf_000001.jpg")
        assert s_thumb == 200

        # /api/jobs/<job_id>/artifacts/<name> blocks work state files & traversal
        for forbidden_art in (
            "state.db",
            "manifest.json",
            "review.json",
            "merged_document.json",
            "stitch_decisions.json",
            "..%2Fstate.db",
        ):
            s_art, _, _ = _http_request(
                f"{server.url}api/jobs/iso_job/artifacts/{forbidden_art}",
                headers=headers,
            )
            assert s_art in (403, 404), f"Expected 403/404 for {forbidden_art}, got {s_art}"

        # ?token= query param rejected on artifact download too
        s_qart, _, _ = _http_request(
            f"{server.url}api/jobs/iso_job/artifacts/historical-cli-doc.md?token={urllib.parse.quote(server.token)}"
        )
        assert s_qart == 403

        # Valid artifact succeeds with header auth
        s_md, _, b_md = _http_request(
            f"{server.url}api/jobs/iso_job/artifacts/historical-cli-doc.md",
            headers=headers,
        )
        assert s_md == 200
        assert b"# Historical Heading" in b_md


def test_readonly_historical_scan_skips_uploads_without_creating_state_db(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    _seed_cli_job(work_root, job_id="legacy_job")

    # Create _uploads and a hidden dir and a bare dir with only manifest.json (no state.db!)
    uploads = work_root / "_uploads" / "up_123"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "manifest.json").write_text('{"job_id":"_uploads"}', encoding="utf-8")

    hidden = work_root / ".hidden_dir"
    hidden.mkdir(parents=True, exist_ok=True)
    (hidden / "manifest.json").write_text('{"job_id":".hidden_dir"}', encoding="utf-8")

    readonly_only = work_root / "manifest_only_job"
    readonly_only.mkdir(parents=True, exist_ok=True)
    (readonly_only / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "manifest_only_job",
                "status": "completed",
                "current_stage": "done",
                "video_meta": {"path": "demo.mp4", "codec": "h264"},
                "created_at": "2026-01-02T00:00:00Z",
                "updated_at": "2026-01-02T00:01:00Z",
            }
        ),
        encoding="utf-8",
    )

    with WebStudioServer(work_root=work_root, output_root=output_root) as server:
        headers = {"X-VS-Token": server.token}
        s_jobs, _, b_jobs = _http_request(f"{server.url}api/jobs", headers=headers)
        assert s_jobs == 200
        jobs = json.loads(b_jobs)["jobs"]
        ids = [j["job_id"] for j in jobs]
        assert "legacy_job" in ids
        assert "manifest_only_job" in ids
        assert "_uploads" not in ids
        assert ".hidden_dir" not in ids
        # Confirm JobStore was never instantiated on manifest_only_job
        assert not (readonly_only / "state.db").exists()
        assert not (readonly_only / "keyframes").exists()

        # Legacy CLI job falls back to <work_root>/<job_id>/output
        s_detail, _, b_detail = _http_request(
            f"{server.url}api/jobs/legacy_job", headers=headers
        )
        assert s_detail == 200
        detail = json.loads(b_detail)
        assert detail["report_url"] == "/reports/legacy_job/inspection_report.html"
        assert "# Historical Heading" in detail["markdown_preview"]
        assert any(a["name"] == "historical-cli-doc.md" for a in detail["artifacts"])


def test_end_to_end_job_execution_and_shutdown_drain(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    gate = threading.Event()
    calls: list[tuple[str, str]] = []

    class FakePipeline:
        def __init__(self, config: AppConfig, *, work_root: Path, progress):  # noqa: ANN001
            self.config = config
            self.work_root = work_root
            self.progress = progress

        def extract(
            self,
            video_path: Path,
            *,
            job_id: str,
            mode,  # noqa: ANN001
            work_dir: Path,
            output_dir: Path,
            **kw,  # noqa: ANN003
        ) -> None:
            calls.append(("extract", job_id))
            self.progress("Stage 1-2: scanning video")
            self.progress("Stage 3: recognizing batches")
            if job_id == "slow_job":
                gate.wait(timeout=5.0)
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "result.md").write_text(
                "# Studio Output\n\nExtracted!\n", encoding="utf-8"
            )
            (output_dir / "result.docx").write_bytes(b"PK\x03\x04fake-docx")
            self.progress("Done: 2 blocks")

        def extract_images(
            self,
            inputs,  # noqa: ANN001
            *,
            job_id: str,
            mode,  # noqa: ANN001
            work_dir: Path,
            output_dir: Path,
            **kw,  # noqa: ANN003
        ) -> None:
            calls.append(("extract_images", job_id))
            self.progress("Stage 1-2: ingesting images")
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "photos.md").write_text(
                "# Photo Doc\n\nPage 1.\n", encoding="utf-8"
            )

        def generate_report(
            self,
            job_id: str,
            *,
            work_dir: Path,
            output_dir: Path,
            locale: str = "zh",
        ) -> None:
            calls.append(("report", job_id))
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "inspection_report.html").write_text(
                f"<html><body>Report {job_id} ({locale})</body></html>",
                encoding="utf-8",
            )

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        pipeline_factory=FakePipeline,
    ) as server:
        headers = {"X-VS-Token": server.token}

        # Upload two ordered photos and run extract_images job
        for idx in (1, 2):
            s_up, _, _ = _http_request(
                f"{server.url}api/uploads",
                method="POST",
                headers={
                    **headers,
                    "X-VS-Upload-Id": "photo_up",
                    "X-VS-Filename": f"page_{idx}.png",
                },
                body=b"\x89PNG\r\n\x1a\nimg",
            )
            assert s_up == 200

        s_submit, _, b_submit = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(
                {
                    "job_id": "photo_job_1",
                    "upload_id": "photo_up",
                    "mode": "page",
                    "formats": ["md", "docx"],
                    "generate_report": True,
                    "lang": "en",
                    "dedup_burst": True,
                    "dewarp": "on",
                }
            ).encode("utf-8"),
        )
        assert s_submit == 202

        detail = {}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            s_det, _, b_det = _http_request(
                f"{server.url}api/jobs/photo_job_1", headers=headers
            )
            assert s_det == 200
            detail = json.loads(b_det)
            if detail["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)

        assert detail["status"] == "completed"
        assert detail["stage"] == "done"
        assert detail["report_url"] == "/reports/photo_job_1/inspection_report.html"
        assert "# Photo Doc" in detail["markdown_preview"]
        assert any(a["name"] == "photos.md" for a in detail["artifacts"])
        assert ("extract_images", "photo_job_1") in calls
        assert ("report", "photo_job_1") in calls

        # Verify report route works
        s_rep, _, b_rep = _http_request(f"{server.url}reports/photo_job_1/inspection_report.html")
        assert s_rep == 200
        assert b"Report photo_job_1 (en)" in b_rep

        # Now submit a slow video job + a queued second job, then trigger /api/shutdown
        local_vid = tmp_path / "demo.mp4"
        local_vid.write_bytes(b"fake-video")
        s_slow, _, _ = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(
                {"job_id": "slow_job", "source_path": str(local_vid), "mode": "auto"}
            ).encode("utf-8"),
        )
        assert s_slow == 202

        # Wait briefly until slow_job is running
        for _ in range(40):
            _, _, b_s = _http_request(f"{server.url}api/jobs/slow_job", headers=headers)
            if json.loads(b_s)["status"] == "running":
                break
            time.sleep(0.02)

        s_queued, _, _ = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers={**headers, "Content-Type": "application/json"},
            body=json.dumps(
                {"job_id": "queued_job", "source_path": str(local_vid), "mode": "auto"}
            ).encode("utf-8"),
        )
        assert s_queued == 202

        # Trigger shutdown: must cancel queued_job and reject subsequent POST /api/jobs with 503
        s_shut, _, b_shut = _http_request(
            f"{server.url}api/shutdown",
            method="POST",
            headers=headers,
            body=b"",
        )
        assert s_shut == 200
        assert json.loads(b_shut) == {"ok": True, "stopping": True}
        assert server.stopped_by_client is True
        assert server.job_manager.get_job_detail("queued_job")["status"] == "cancelled"

        # Immediately test POST /api/jobs -> 503 (or connection closed after server stops)
        try:
            s_after, _, _ = _http_request(
                f"{server.url}api/jobs",
                method="POST",
                headers={**headers, "Content-Type": "application/json"},
                body=json.dumps({"source_path": str(local_vid)}).encode("utf-8"),
            )
            assert s_after == 503
        except urllib.error.URLError:
            pass
        finally:
            gate.set()


def test_headless_browser_studio_dom_and_xss_safety(tmp_path: Path) -> None:
    browser, diagnostic = find_headless_browser()
    if browser is None:
        pytest.skip(f"Headless Edge/Chrome unavailable: {diagnostic}")

    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    xss_dir = work_root / "xss_check_job"
    xss_dir.mkdir(parents=True, exist_ok=True)
    # Put an XSS payload inside video_meta.path (displayed in Recent Jobs!)
    (xss_dir / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "xss_check_job",
                "status": "completed",
                "current_stage": "done",
                "video_meta": {
                    "path": 'C:/tmp/<img src=x onerror="window.__xss=1">.mp4',
                    "codec": "h264",
                },
                "created_at": "2026-01-03T00:00:00Z",
                "updated_at": "2026-01-03T00:00:01Z",
            }
        ),
        encoding="utf-8",
    )

    profile_dir = tmp_path / "edge_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        lang="zh",
    ) as server:
        completed = subprocess.run(
            [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile_dir}",
                "--virtual-time-budget=3500",
                "--dump-dom",
                server.url,
            ],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        dom = completed.stdout
        assert 'data-booted="true"' in dom
        assert 'data-js-errors="0"' in dom
        assert '<option value="sidecar">sidecar</option>' in dom
        assert "xss_check_job" in dom
        # XSS payload must be escaped in DOM text, never rendered as an active <img> element
        assert "<img src=x" not in dom
        assert "&lt;img src=x" in dom

"""Adversarial security, framing, Windows path, and concurrency tests for Phase 8.2."""

from __future__ import annotations

import concurrent.futures
import html as html_mod
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import AppConfig
from video_scribe.export import ReviewSyncServer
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


def _seed_job(work_root: Path, job_id: str = "adv_live") -> tuple[Path, Path]:
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    frame_path = work_dir / "keyframes" / "kf_000001.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 180), color=(220, 220, 220)).save(frame_path)

    store.save_manifest(
        JobManifest(
            job_id=job_id,
            status=JobStatus.COMPLETED,
            current_stage=StageName.DONE,
            requested_mode=MotionMode.PAGE_FLIP,
            detected_mode=MotionMode.PAGE_FLIP,
            video_meta=VideoMeta(
                path=str(work_dir / "src.mp4"),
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
            updated_at="2026-01-01T00:00:00Z",
        )
    )
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_000001",
            seq_index=0,
            timestamp_sec=0.5,
            frame_index=15,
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
            title="Adversarial Live Sync",
            source_video=str(work_dir / "src.mp4"),
            detected_mode=MotionMode.PAGE_FLIP,
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.PARAGRAPH,
                    text="Body text.",
                    order_index=0,
                    provenance=ProvenanceRef(
                        frame_ids=["kf_000001"],
                        timestamp_start=0.5,
                        timestamp_end=0.5,
                        batch_id="batch_0000",
                    ),
                )
            ],
        )
    )
    return work_dir, frame_path


def _raw_http(port: int, raw_request: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send a raw HTTP/1.1 request over loopback TCP to test hostile framing/headers."""
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(raw_request)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


def _valid_review(job_id: str, note: str = "note") -> dict:
    return {
        "schema": "video-scribe-review/1.1",
        "job_id": job_id,
        "summary": {"total_blocks": 1, "verified": 0, "flagged": 1, "unreviewed": 0, "noted": 1},
        "flagged_block_ids": ["blk_00001"],
        "actionable_items": [{"block_id": "blk_00001", "status": "flagged", "note": note}],
        "items": [{"block_id": "blk_00001", "status": "flagged", "note": note}],
    }


def test_dns_rebinding_host_header_rejected_everywhere(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("adv_live")

    with ReviewSyncServer(
        job_id="adv_live", work_dir=work_dir, report_path=artifact.path
    ) as server:
        bad_requests = [
            f"GET / HTTP/1.1\r\nHost: evil.com:{server.port}\r\nConnection: close\r\n\r\n",
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.port + 1}\r\nConnection: close\r\n\r\n",
            "GET / HTTP/1.1\r\nConnection: close\r\n\r\n",
            (
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
                f"Host: evil.com:{server.port}\r\nConnection: close\r\n\r\n"
            ),
            (
                f"GET /api/status HTTP/1.1\r\nHost: attacker.local:{server.port}\r\n"
                f"X-VS-Token: {server.token}\r\nConnection: close\r\n\r\n"
            ),
        ]
        for req in bad_requests:
            status, _, body = _raw_http(server.port, req.encode("ascii"))
            assert status == 403, (req, status, body)
            assert json.loads(body)["error"] == "invalid_host"

        # Legitimate localhost Host is allowed
        ok_req = (
            f"GET /api/status HTTP/1.1\r\nHost: localhost:{server.port}\r\n"
            f"X-VS-Token: {server.token}\r\nConnection: close\r\n\r\n"
        )
        status, headers, _ = _raw_http(server.port, ok_req.encode("ascii"))
        assert status == 200
        assert "access-control-allow-origin" not in headers


def test_api_auth_and_framing_dos_matrix(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("adv_live")

    with ReviewSyncServer(
        job_id="adv_live", work_dir=work_dir, report_path=artifact.path
    ) as server:
        host = f"127.0.0.1:{server.port}"
        tok = server.token

        # Missing, wrong, and non-ASCII token -> 403 (never 500 TypeError)
        for req in (
            (
                f"GET /api/review HTTP/1.1\r\nHost: {host}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii"),
            (
                f"GET /api/status HTTP/1.1\r\nHost: {host}\r\n"
                "X-VS-Token: wrong\r\nConnection: close\r\n\r\n"
            ).encode("ascii"),
            (
                f"GET /api/status HTTP/1.1\r\nHost: {host}\r\n"
                "X-VS-Token: \xe9\xe8\r\nConnection: close\r\n\r\n"
            ).encode("iso-8859-1"),
            (
                f"POST /api/review HTTP/1.1\r\nHost: {host}\r\n"
                "Content-Length: 2\r\nConnection: close\r\n\r\n{}"
            ).encode("ascii"),
        ):
            status, _, _ = _raw_http(server.port, req)
            assert status == 403

        # Transfer-Encoding rejected (400)
        te_req = (
            f"POST /api/review HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
            f"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n"
        )
        assert _raw_http(server.port, te_req.encode("ascii"))[0] == 400

        # Missing Content-Length -> 411
        no_cl = (
            f"POST /api/review HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
            f"Connection: close\r\n\r\n"
        )
        assert _raw_http(server.port, no_cl.encode("ascii"))[0] == 411

        # Negative, signed, non-digit, duplicate Content-Length -> 400
        for cl_block in (
            "Content-Length: -1\r\n",
            "Content-Length: +5\r\n",
            "Content-Length: abc\r\n",
            "Content-Length: 2\r\nContent-Length: 2\r\n",
        ):
            req = (
                f"POST /api/review HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
                f"{cl_block}Connection: close\r\n\r\n{{}}"
            )
            assert _raw_http(server.port, req.encode("ascii"))[0] == 400

        # > 16 MiB Content-Length -> 413 immediately without reading body
        oversized = (
            f"POST /api/review HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
            f"Content-Length: {16 * 1024 * 1024 + 1}\r\nConnection: close\r\n\r\n"
        )
        assert _raw_http(server.port, oversized.encode("ascii"))[0] == 413

        # Truncated body -> 400
        truncated = (
            f"POST /api/review HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
            f"Content-Length: 50\r\nConnection: close\r\n\r\n{{}}"
        )
        assert _raw_http(server.port, truncated.encode("ascii"))[0] == 400

        # Bad UTF-8, invalid JSON, bad schema, mismatched job_id -> 400
        bad_bodies = [
            b"\xff\xfe",
            b"{not-json",
            b"[]",
            json.dumps({"schema": "bad/1.0", "job_id": "adv_live"}).encode("utf-8"),
            json.dumps(_valid_review("other_job")).encode("utf-8"),
        ]
        for body in bad_bodies:
            req = (
                f"POST /api/review HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii") + body
            assert _raw_http(server.port, req)[0] == 400

        # Unsupported methods -> 405
        for method, path in (
            ("PUT", "/api/review"),
            ("DELETE", "/"),
            ("POST", "/api/status"),
            ("GET", "/api/shutdown"),
        ):
            req = (
                f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
                f"Connection: close\r\n\r\n"
            )
            assert _raw_http(server.port, req.encode("ascii"))[0] == 405

        # POST /api/shutdown without token -> 403; with bad Host -> 403; with TE -> 400
        no_tok_shutdown = (
            f"POST /api/shutdown HTTP/1.1\r\nHost: {host}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        assert _raw_http(server.port, no_tok_shutdown)[0] == 403
        assert (
            _raw_http(
                server.port,
                (
                    f"POST /api/shutdown HTTP/1.1\r\nHost: evil.com:{server.port}\r\n"
                    f"X-VS-Token: {tok}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                ).encode("ascii"),
            )[0]
            == 403
        )
        assert (
            _raw_http(
                server.port,
                (
                    f"POST /api/shutdown HTTP/1.1\r\nHost: {host}\r\nX-VS-Token: {tok}\r\n"
                    "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n"
                ).encode("ascii"),
            )[0]
            == 400
        )


def test_windows_static_path_containment_and_encoded_filenames(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    # Intentionally set output_dir == work_dir to test state.db / review.json isolation!
    artifact = pipeline.generate_report("adv_live", output_dir=work_dir)
    default_review_path(work_dir).write_text(
        json.dumps(_valid_review("adv_live")), encoding="utf-8"
    )

    thumbs_dir = work_dir / "report_thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    # Filenames with literal '#' and '?' as produced by report.py on hostile frame_ids
    (thumbs_dir / "kf#000.jpg").write_bytes(b"HASH_IMG")
    # Windows does not allow literal '?' in filenames; test '#' universally and '?' on POSIX
    if os.name != "nt":
        (thumbs_dir / "kf?000.jpg").write_bytes(b"QMARK_IMG")

    with ReviewSyncServer(
        job_id="adv_live", work_dir=work_dir, report_path=artifact.path
    ) as server:
        host = f"127.0.0.1:{server.port}"

        # Encoded '#' + trailing query string succeeds
        encoded_req = (
            f"GET /report_thumbs/kf%23000.jpg?v=123 HTTP/1.1\r\n"
            f"Host: {host}\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        status, headers, body = _raw_http(server.port, encoded_req)
        assert status == 200
        assert body == b"HASH_IMG"
        assert headers.get("content-type") == "image/jpeg"

        # Non-allowlisted files inside work_dir (--output == work_dir) MUST NOT leak (404)
        for blocked in ("/state.db", "/review.json", "/merged_document.json", "/report_thumbs"):
            status, _, _ = _raw_http(
                server.port,
                f"GET {blocked} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode(
                    "ascii"
                ),
            )
            assert status == 404, (blocked, status)

        # Traversal, backslash/UNC, drive letters, NUL bytes -> 403
        for hostile in (
            "/../state.db",
            "/report_thumbs/../../state.db",
            "/report_thumbs/%2e%2e/state.db",
            "/report_thumbs/..%5cstate.db",
            "/%5c%5cattacker%5cshare%5cx",
            "/C:/Windows/win.ini",
            "/report_thumbs/a%00.jpg",
        ):
            status, _, _ = _raw_http(
                server.port,
                f"GET {hostile} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode(
                    "ascii"
                ),
            )
            assert status == 403, (hostile, status)


def test_corrupted_review_json_handled_gracefully(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("adv_live")
    review_path = default_review_path(work_dir)

    with ReviewSyncServer(
        job_id="adv_live", work_dir=work_dir, report_path=artifact.path
    ) as server:
        for bad_content in (
            "{corrupt json",
            json.dumps(_valid_review("wrong_job_id")),
            json.dumps({"schema": "bad/9.9", "job_id": "adv_live"}),
        ):
            review_path.write_text(bad_content, encoding="utf-8")
            req = urllib.request.Request(
                f"{server.url}api/review",
                headers={"X-VS-Token": server.token},
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                assert resp.status == 200
                data = json.loads(resp.read())
                assert data["exists"] is False
                assert data["review"] is None
                assert data.get("error")


def test_concurrent_post_review_atomic_no_tmp_leftover(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("adv_live")

    with ReviewSyncServer(
        job_id="adv_live", work_dir=work_dir, report_path=artifact.path
    ) as server:

        def post_one(idx: int) -> int:
            body = json.dumps(_valid_review("adv_live", note=f"rev-{idx}")).encode("utf-8")
            req = urllib.request.Request(
                f"{server.url}api/review",
                data=body,
                headers={
                    "X-VS-Token": server.token,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(post_one, range(16)))
        assert all(code == 200 for code in statuses)

    loaded = load_review_document(default_review_path(work_dir))
    assert loaded.job_id == "adv_live"
    assert loaded.items[0].note.startswith("rev-")
    assert not list(work_dir.glob(".review.*.tmp"))


def test_cli_flag_conflicts_and_traversal_blocked(tmp_path: Path) -> None:
    runner = CliRunner()
    for args in (
        ["report", "adv_live", "--serve", "--json"],
        ["report", "adv_live", "--port", "8765"],
        ["report", "adv_live", "--no-open"],
        ["report", "adv_live", "--serve", "--port", "-1"],
        ["report", "adv_live", "--serve", "--port", "70000"],
        ["revise", "--plan-only"],
        ["revise", "--vlm"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 2, (args, res.exit_code, res.output)

    # Traversal job_id with --serve is rejected before generate_report runs
    res_trav = runner.invoke(app, ["report", "../escape", "--serve", "--no-open"])
    assert res_trav.exit_code == 1


def test_offline_html_invariants_and_layout_placement(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("adv_live")
    html = artifact.path.read_text(encoding="utf-8")

    # Frozen security invariants
    assert "eval" not in html.lower()
    assert "innerHTML" not in html
    assert '<script id="vs-live-config"' not in html

    # #updateBanner must be inside .doc-inner (never a 4th child of <body> CSS grid)
    doc_inner_pos = html.index('<div class="doc-inner">')
    banner_pos = html.index('id="updateBanner"')
    doc_head_pos = html.index('<div class="doc-head">')
    assert doc_inner_pos < banner_pos < doc_head_pos
    assert (
        "#syncPill[hidden], #stopServeBtn[hidden], #updateBanner[hidden] { display: none; }"
        in html
    )


_HEADLESS_BROWSERS = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path("/usr/bin/chromium"),
    Path("/usr/bin/chromium-browser"),
    Path("/usr/bin/google-chrome"),
)


def _headless_browser() -> Path | None:
    for candidate in _HEADLESS_BROWSERS:
        if candidate.is_file():
            return candidate
    return None


@pytest.mark.skipif(_headless_browser() is None, reason="no headless Chromium/Edge available")
def test_browser_live_sync_hydration_autosave_and_update_banner(tmp_path: Path) -> None:
    work_dir, _ = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path)
    artifact = pipeline.generate_report("adv_live")

    # Pre-seed review.json on disk to verify boot hydration
    review_path = default_review_path(work_dir)
    review_path.write_text(
        json.dumps(
            {
                "schema": "video-scribe-review/1.1",
                "job_id": "adv_live",
                "summary": {
                    "total_blocks": 1,
                    "verified": 1,
                    "flagged": 0,
                    "unreviewed": 0,
                    "noted": 0,
                },
                "flagged_block_ids": [],
                "actionable_items": [],
                "items": [{"block_id": "blk_00001", "status": "verified", "note": ""}],
            }
        ),
        encoding="utf-8",
    )

    # Create a test-only copy of the report with an async DOM verification harness
    harness_js = r"""
window.addEventListener("DOMContentLoaded", () => {
  const results = [];
  const check = (name, ok, detail = "") => results.push({ name, ok: !!ok, detail: String(detail) });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  (async () => {
    await sleep(350);
    const pill = document.querySelector("#syncPill");
    const blk = document.querySelector("#b-blk_00001");
    check("pill-visible", !!pill && pill.hidden === false);
    check("hydrated-verified", !!blk && blk.classList.contains("is-verified"));

    // Flag block + type note -> triggers debounced live POST /api/review
    blk.querySelector(".rv-f").click();
    const ta = blk.querySelector(".note-ta");
    ta.value = "Live browser sync note";
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    ta.dispatchEvent(new Event("blur", { bubbles: true }));
    await sleep(600);
    check("pill-synced-after-edit", pill.classList.contains("is-synced"));

    // Wait for background report mtime touch -> /api/status poll shows #updateBanner
    let bannerShown = false;
    for (let i = 0; i < 20; i++) {
      if (document.querySelector("#updateBanner").hidden === false) {
        bannerShown = true;
        break;
      }
      await sleep(200);
    }
    check("update-banner-visible", bannerShown);

    const out = document.createElement("pre");
    out.id = "vs-results";
    out.textContent = JSON.stringify(results);
    document.body.appendChild(out);
  })();
});
"""
    harness_report = artifact.path.with_name("live_harness.html")
    raw_html = artifact.path.read_text(encoding="utf-8")
    harness_report.write_text(
        raw_html.replace("</body>", f"<script>{harness_js}</script></body>", 1),
        encoding="utf-8",
    )

    browser = _headless_browser()
    assert browser is not None
    with ReviewSyncServer(
        job_id="adv_live",
        work_dir=work_dir,
        report_path=harness_report,
        poll_ms=500,
    ) as server:
        # Synchronously bump harness_report mtime inside the POST /api/review handler
        # before returning HTTP 200 so Chromium --virtual-time-budget fast-forward
        # cannot outrun a wall-clock polling thread on Windows CI.
        original_save = server._save_review_payload
        touched = False

        def _save_and_touch(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal touched
            result = original_save(payload)
            if not touched and any(
                isinstance(item, dict) and item.get("note") == "Live browser sync note"
                for item in payload.get("items", [])
            ):
                touched = True
                st = harness_report.stat()
                os.utime(
                    harness_report,
                    ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000),
                )
            return result

        server._save_review_payload = _save_and_touch  # type: ignore[method-assign]

        completed = subprocess.run(
            [
                str(browser),
                "--headless",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-extensions",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1440,900",
                f"--user-data-dir={tmp_path / 'live_profile'}",
                "--virtual-time-budget=18000",
                "--dump-dom",
                server.url,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

    match = re.search(r'<pre id="vs-results">(.*?)</pre>', completed.stdout, re.DOTALL)
    assert match is not None, completed.stdout[-2000:]
    results = json.loads(html_mod.unescape(match.group(1)))
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures

    # Verify disk review.json received the real browser edit
    loaded = load_review_document(review_path)
    assert [item.block_id for item in loaded.actionable_items] == ["blk_00001"]
    assert loaded.items[0].note == "Live browser sync note"


def test_browser_toc_navigation_and_toggle(tmp_path: Path) -> None:
    browser = _headless_browser()
    if browser is None:
        pytest.skip("no headless Chromium/Edge available")
    work_dir = tmp_path / "toc_job"
    store = JobStore(work_dir)
    frame_path = work_dir / "keyframes" / "kf_000001.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 180), color=(220, 220, 220)).save(frame_path)
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_000001",
            seq_index=0,
            timestamp_sec=0.5,
            frame_index=15,
            image_path=str(frame_path),
            width=320,
            height=180,
            sharpness=100.0,
            trigger_kind="initial",
        )
    )
    store.save_merged_document(
        MergedDocument(
            job_id="toc_job",
            title="TOC Test",
            source_video=str(work_dir / "src.mp4"),
            detected_mode=MotionMode.PAGE_FLIP,
            blocks=[
                DocumentBlock(
                    block_id="h1",
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text="Chapter 1",
                    order_index=0,
                    provenance=ProvenanceRef(
                        frame_ids=["kf_000001"],
                        timestamp_start=0.5,
                        timestamp_end=0.5,
                        batch_id="batch_0000",
                    ),
                ),
                DocumentBlock(
                    block_id="p1",
                    block_type=BlockType.PARAGRAPH,
                    text="Intro text.",
                    order_index=1,
                    provenance=ProvenanceRef(
                        frame_ids=["kf_000001"],
                        timestamp_start=0.5,
                        timestamp_end=0.5,
                        batch_id="batch_0000",
                    ),
                ),
                DocumentBlock(
                    block_id="h2",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    text="Section 1.1",
                    order_index=2,
                    provenance=ProvenanceRef(
                        frame_ids=["kf_000001"],
                        timestamp_start=0.5,
                        timestamp_end=0.5,
                        batch_id="batch_0000",
                    ),
                ),
            ],
        )
    )
    artifact = VideoScribePipeline(AppConfig(), work_root=tmp_path).generate_report(
        "toc_job"
    )
    harness_js = r"""
(() => {
  const results = [];
  const check = (name, ok) => results.push({ name, ok: !!ok });
  const rail = document.querySelector("#tocRail");
  const toggle = document.querySelector("#tocToggle");
  const items = document.querySelectorAll("#tocList [data-toc-id]");
  check("toc-open-on-desktop", !!rail && rail.hidden === false);
  check("toc-toggle-visible", !!toggle && toggle.hidden === false);
  check("toc-item-count", items.length === 2);
  const h2Btn = document.querySelector('#tocList [data-toc-id="h2"]');
  h2Btn.click();
  check("toc-jump-activates-h2", document.querySelector("#b-h2").classList.contains("is-active"));
  check("toc-active-highlights-h2", h2Btn.classList.contains("is-active"));
  toggle.click();
  check("toc-toggle-hides", rail.hidden === true);
  toggle.click();
  check("toc-toggle-reopens", rail.hidden === false);
  const out = document.createElement("pre");
  out.id = "vs-results";
  out.textContent = JSON.stringify(results);
  document.body.appendChild(out);
})();
"""
    harness = artifact.path.with_name("toc_harness.html")
    raw_html = artifact.path.read_text(encoding="utf-8")
    harness.write_text(
        raw_html.replace("</body>", f"<script>{harness_js}</script></body>", 1),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            str(browser),
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1440,900",
            f"--user-data-dir={tmp_path / 'toc_profile'}",
            "--virtual-time-budget=3000",
            "--dump-dom",
            harness.resolve().as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    match = re.search(r'<pre id="vs-results">(.*?)</pre>', completed.stdout, re.DOTALL)
    assert match is not None, completed.stdout[-2000:]
    results = json.loads(html_mod.unescape(match.group(1)))
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures



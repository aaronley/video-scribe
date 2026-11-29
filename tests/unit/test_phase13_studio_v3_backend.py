"""Comprehensive unit and integration tests for Phase 13 Track 3 (Studio v3 Backend)."""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from video_scribe.config import AppConfig
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
    NormBBox,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
    VideoMeta,
)
from video_scribe.state.store import JobStore
from video_scribe.web.server import WebStudioServer
from video_scribe.web.settings_store import (
    clean_reclaimable_cache,
    diagnose_vlm_connection,
    inspect_reclaimable_cache,
    list_storage_drives,
    mask_key_hint,
    open_storage_target,
    vlm_fingerprint,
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


def _seed_scanned_job(
    work_root: Path,
    job_id: str = "scan_job_1",
    *,
    frame_count: int = 3,
    size: tuple[int, int] = (800, 600),
    status: JobStatus = JobStatus.AWAITING_PICK,
) -> tuple[Path, list[KeyframeRecord]]:
    work_dir = work_root / job_id
    store = JobStore(work_dir)
    keyframes: list[KeyframeRecord] = []
    for idx in range(frame_count):
        fid = f"kf_{idx + 1:06d}"
        img_path = work_dir / "keyframes" / f"{fid}.png"
        img_path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", size, color=(240, 240, 240))
        # Paint a distinct red rectangle inside [0.25, 0.25, 0.75, 0.75] of the full frame
        for x in range(int(size[0] * 0.25), int(size[0] * 0.75)):
            for y in range(int(size[1] * 0.25), int(size[1] * 0.75)):
                img.putpixel((x, y), (200, 30, 30))
        img.save(img_path)
        kf = KeyframeRecord(
            frame_id=fid,
            seq_index=idx,
            timestamp_sec=float(idx * 10 + 5),
            trigger_kind=FrameTriggerKind.INITIAL if idx == 0 else FrameTriggerKind.PAGE_FLIP,
            image_path=str(img_path),
            width=size[0],
            height=size[1],
            sharpness=120.0 if idx != 1 else 20.0,  # frame 1 intentionally blurry
            overlap_ratio_est=0.0,
        )
        keyframes.append(kf)

    store.save_manifest(
        JobManifest(
            job_id=job_id,
            status=status,
            current_stage=StageName.EXTRACT_FRAMES,
            requested_mode=MotionMode.PAGE_FLIP,
            detected_mode=MotionMode.PAGE_FLIP,
            roi=ROIBox(
                x=0,
                y=0,
                width=size[0],
                height=size[1],
                sticky_top_px=36,
                sticky_bottom_px=36,
            ),
            video_meta=VideoMeta(
                path=str(work_dir / "lesson.mp4"),
                width=size[0],
                height=size[1],
                fps=30.0,
                avg_fps=30.0,
                duration_sec=35.0,
                codec="h264",
            ),
            total_keyframes=len(keyframes),
            total_batches=1,
            completed_batches=0,
            created_at="2026-11-29T00:00:00Z",
            updated_at="2026-11-29T00:00:10Z",
        )
    )
    store.upsert_keyframes(keyframes)
    return work_dir, keyframes


def test_config_key_hygiene_masking_and_persistence(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"

    assert mask_key_hint("") is None
    assert mask_key_hint("short123") == "saved"
    assert mask_key_hint("sk-1234567890abcd") == "sk-****abcd"
    fp_a = vlm_fingerprint(
        "cloud", "openai", "https://api.openai.com/v1", "gpt-4o-mini", True, 1
    )
    fp_b = vlm_fingerprint(
        "cloud", "openai", "https://api.openai.com/v1", "gpt-4o-mini", True, 2
    )
    assert fp_a != fp_b

    secret1 = "sk-super-secret-token-9876"
    secret2 = "sk-rotated-secret-token-4321"

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        config_dir=config_dir,
    ) as server:
        headers = {"X-VS-Token": server.token, "Content-Type": "application/json"}

        # Initial GET /api/config includes both v2 & v3 keys
        s0, _, b0 = _http_request(
            f"{server.url}api/config", headers={"X-VS-Token": server.token}
        )
        assert s0 == 200
        c0 = json.loads(b0)
        for v2_key in (
            "version",
            "lang",
            "work_root",
            "output_root",
            "defaults",
            "providers",
            "limits",
            "recent_jobs",
        ):
            assert v2_key in c0
        for v3_key in ("vlm", "presets", "storage", "capabilities", "batch_size"):
            assert v3_key in c0
        assert c0["vlm"]["has_key"] is False
        assert c0["vlm"]["key_hint"] is None
        assert c0["vlm"]["configured"] is False

        # Save VLM with raw API key
        s1, _, b1 = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {
                    "vlm": {
                        "group": "cloud",
                        "preset": "deepseek",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                        "api_key": secret1,
                    }
                }
            ).encode("utf-8"),
        )
        assert s1 == 200
        assert secret1 not in b1.decode("utf-8")
        r1 = json.loads(b1)
        assert r1["ok"] is True
        assert r1["vlm"]["has_key"] is True
        assert r1["vlm"]["key_hint"] == "sk-****9876"
        assert r1["vlm"]["configured"] is True
        fp1 = r1["vlm"]["fingerprint"]

        # Raw secret NEVER in studio_settings.json; only in studio.env
        settings_text = (config_dir / "studio_settings.json").read_text(encoding="utf-8")
        assert secret1 not in settings_text
        assert "api_key" not in settings_text
        env_text = (config_dir / "studio.env").read_text(encoding="utf-8")
        assert secret1 in env_text

        # Empty api_key keeps stored key & preserves fingerprint
        s2, _, b2 = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {
                    "vlm": {
                        "group": "cloud",
                        "preset": "deepseek",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                        "api_key": "",
                    }
                }
            ).encode("utf-8"),
        )
        assert s2 == 200
        assert json.loads(b2)["vlm"]["fingerprint"] == fp1
        assert json.loads(b2)["vlm"]["key_hint"] == "sk-****9876"

        # Rotating key updates key_hint and fingerprint
        s3, _, b3 = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {
                    "vlm": {
                        "group": "cloud",
                        "preset": "deepseek",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                        "api_key": secret2,
                    }
                }
            ).encode("utf-8"),
        )
        assert s3 == 200
        assert secret2 not in b3.decode("utf-8")
        r3 = json.loads(b3)
        assert r3["vlm"]["key_hint"] == "sk-****4321"
        assert r3["vlm"]["fingerprint"] != fp1

        # Validation errors
        s_bad_url, _, b_bad_url = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {"vlm": {"preset": "custom", "base_url": "ftp://evil", "model": "x"}}
            ).encode("utf-8"),
        )
        assert s_bad_url == 400
        assert json.loads(b_bad_url)["code"] == "bad_url"

        # clear_key=True removes key
        s_clr, _, b_clr = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {
                    "vlm": {
                        "preset": "deepseek",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                        "clear_key": True,
                    }
                }
            ).encode("utf-8"),
        )
        assert s_clr == 200
        r_clr = json.loads(b_clr)
        assert r_clr["vlm"]["has_key"] is False
        assert r_clr["vlm"]["key_hint"] is None
        assert secret2 not in (config_dir / "studio.env").read_text(encoding="utf-8")


def test_diagnose_vlm_connection_and_redirects_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed_follow_redirects: list[bool] = []
    secret = "sk-diag-secret-value-12345"
    real_httpx_client = httpx.Client

    def _make_client_spy(handler):
        class SpyClient(real_httpx_client):
            def __init__(self, *args, **kwargs):
                observed_follow_redirects.append(bool(kwargs.get("follow_redirects", True)))
                kwargs["transport"] = httpx.MockTransport(handler)
                super().__init__(*args, **kwargs)

        return SpyClient

    # 1. OK + 32x32 PNG vision probe verified + follow_redirects=False verified
    seen_vision_payload: dict[str, Any] = {}

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})
        if request.url.path.endswith("/chat/completions"):
            seen_vision_payload.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "Client", _make_client_spy(ok_handler))
    res_ok = diagnose_vlm_connection(
        group="cloud",
        preset="openai",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        api_key=secret,
        probe="vision",
        fingerprint="fp1234567890",
    )
    assert observed_follow_redirects and all(f is False for f in observed_follow_redirects)
    assert res_ok["ok"] is True
    assert res_ok["code"] == "ok"
    assert res_ok["message_key"] == "diag.ok"
    assert res_ok["supports_vision"] is True
    assert seen_vision_payload["max_tokens"] == 1
    assert "data:image/png;base64," in json.dumps(seen_vision_payload)

    # 2. Auth invalid + secret redaction
    def auth_err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"Invalid Bearer {secret}"}})

    monkeypatch.setattr(httpx, "Client", _make_client_spy(auth_err_handler))
    res_auth = diagnose_vlm_connection(
        group="cloud",
        preset="openai",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        api_key=secret,
    )
    assert res_auth["ok"] is False
    assert res_auth["code"] == "auth_invalid"
    assert res_auth["message_key"] == "diag.auth_invalid"
    assert secret not in json.dumps(res_auth)

    # 3. Redirect blocked (never followed!)
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://evil.example/steal"})

    monkeypatch.setattr(httpx, "Client", _make_client_spy(redirect_handler))
    res_redir = diagnose_vlm_connection(
        group="cloud",
        preset="openai",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        api_key=secret,
    )
    assert res_redir["ok"] is False
    assert res_redir["code"] == "bad_url"

    # 4. No vision model
    def no_vision_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "deepseek-chat"}]})
        return httpx.Response(
            400,
            json={"error": {"message": "Model does not support image_url vision input"}},
        )

    monkeypatch.setattr(httpx, "Client", _make_client_spy(no_vision_handler))
    res_novis = diagnose_vlm_connection(
        group="cloud",
        preset="deepseek",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        api_key=secret,
    )
    assert res_novis["ok"] is False
    assert res_novis["code"] == "no_vision"
    assert res_novis["supports_vision"] is False

    # 5. Local not running & timeout & HTTP /api/config/test-vlm endpoint
    def connect_err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    monkeypatch.setattr(httpx, "Client", _make_client_spy(connect_err_handler))
    res_local = diagnose_vlm_connection(
        group="local",
        preset="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5vl:7b",
    )
    assert res_local["code"] == "local_not_running"

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(httpx, "Client", _make_client_spy(timeout_handler))
    with WebStudioServer(work_root=tmp_path / "w", output_root=tmp_path / "o") as server:
        st, _, bd = _http_request(
            f"{server.url}api/config/test-vlm",
            method="POST",
            headers={"X-VS-Token": server.token, "Content-Type": "application/json"},
            body=json.dumps(
                {
                    "group": "local",
                    "preset": "ollama",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5vl:7b",
                    "probe": "ping",
                }
            ).encode("utf-8"),
        )
        assert st == 200
        parsed = json.loads(bd)
        assert parsed["ok"] is False
        assert parsed["code"] == "timeout"
        assert parsed["message_key"] == "diag.timeout"


def test_origin_and_referer_csrf_hardening(tmp_path: Path) -> None:
    with WebStudioServer(work_root=tmp_path / "w", output_root=tmp_path / "o") as server:
        # 1. Origin: null -> 403
        s_null, _, b_null = _http_request(
            f"{server.url}api/source/check",
            method="POST",
            headers={
                "X-VS-Token": server.token,
                "Origin": "null",
                "Content-Type": "application/json",
            },
            body=json.dumps({"path": str(tmp_path)}).encode("utf-8"),
        )
        assert s_null == 403
        assert json.loads(b_null)["code"] == "origin"

        # 2. Cross-origin Origin -> 403
        s_evil, _, b_evil = _http_request(
            f"{server.url}api/source/check",
            method="POST",
            headers={
                "X-VS-Token": server.token,
                "Origin": "http://evil.example.com",
                "Content-Type": "application/json",
            },
            body=json.dumps({"path": str(tmp_path)}).encode("utf-8"),
        )
        assert s_evil == 403
        assert json.loads(b_evil)["code"] == "origin"

        # 3. Multiple Origin headers -> 403
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
        body = json.dumps({"path": str(tmp_path)}).encode("utf-8")
        conn.putrequest("POST", "/api/source/check", skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{server.port}")
        conn.putheader("X-VS-Token", server.token)
        conn.putheader("Origin", f"http://127.0.0.1:{server.port}")
        conn.putheader("Origin", "http://evil.example")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        resp_body = resp.read()
        conn.close()
        assert resp.status == 403
        assert json.loads(resp_body)["code"] == "origin"

        # 4. Cross-origin Referer -> 403
        s_ref, _, _ = _http_request(
            f"{server.url}api/source/check",
            method="POST",
            headers={
                "X-VS-Token": server.token,
                "Referer": "http://evil.example.com/attack.html",
                "Content-Type": "application/json",
            },
            body=body,
        )
        assert s_ref == 403

        # 5. Same-origin Origin + valid X-VS-Token -> 200
        s_ok, _, _ = _http_request(
            f"{server.url}api/source/check",
            method="POST",
            headers={
                "X-VS-Token": server.token,
                "Origin": f"http://127.0.0.1:{server.port}",
                "Content-Type": "application/json",
            },
            body=body,
        )
        assert s_ok == 200


def test_storage_drives_c_drive_protection_open_and_cache_clean(tmp_path: Path) -> None:
    gib = 1024**3
    drives_mock = [
        {
            "root": "C:\\",
            "label": "System",
            "total_bytes": 256 * gib,
            "free_bytes": 40 * gib,
            "is_system": True,
            "kind": "fixed",
            "writable": True,
        },
        {
            "root": "F:\\",
            "label": "USB",
            "total_bytes": 500 * gib,
            "free_bytes": 450 * gib,
            "is_system": False,
            "kind": "removable",
            "writable": True,
        },
        {
            "root": "E:\\",
            "label": "Data",
            "total_bytes": 1000 * gib,
            "free_bytes": 600 * gib,
            "is_system": False,
            "kind": "fixed",
            "writable": True,
        },
    ]
    res_c = list_storage_drives(
        Path("C:\\Users\\123\\work"),
        Path("C:\\Users\\123\\output"),
        drives_override=drives_mock,
    )
    assert res_c["hint"] == "c_drive"
    assert res_c["suggestion"]["drive"] == "E:\\"
    assert res_c["suggestion"]["work_root"] == "E:\\VideoScribeData\\work"
    assert res_c["suggestion"]["output_root"] == "E:\\VideoScribeData\\output"

    # Cache clean safety invariants
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    output_root.mkdir(parents=True)
    (output_root / "precious.md").write_text("# Keep me", encoding="utf-8")

    uploads_dir = work_root / "_uploads" / "up_1"
    uploads_dir.mkdir(parents=True)
    (uploads_dir / "video.mp4").write_bytes(b"123456")

    def _seed_manifest(name: str, status: str, age_days: int) -> Path:
        jdir = work_root / name
        jdir.mkdir(parents=True)
        (jdir / "big.bin").write_bytes(b"x" * 1024)
        mpath = jdir / "manifest.json"
        mpath.write_text(json.dumps({"job_id": name, "status": status}), encoding="utf-8")
        ts = time.time() - (age_days * 86400)
        os.utime(mpath, (ts, ts))
        os.utime(jdir, (ts, ts))
        return jdir

    old_done = _seed_manifest("old_done", "completed", 40)
    old_cancelled = _seed_manifest("old_cancelled", "cancelled", 40)
    recent_done = _seed_manifest("recent_done", "completed", 5)
    old_awaiting = _seed_manifest("old_awaiting", "awaiting_pick", 40)
    old_paused = _seed_manifest("old_paused", "paused", 40)
    old_running = _seed_manifest("old_running", "running", 40)
    old_active_override = _seed_manifest("old_active_override", "completed", 40)

    insp = inspect_reclaimable_cache(
        work_root, older_than_days=30, active_job_ids={"old_active_override"}
    )
    assert set(insp["reclaimable_jobs"]) == {"old_done", "old_cancelled"}

    cleaned = clean_reclaimable_cache(
        work_root,
        older_than_days=30,
        active_job_ids={"old_active_override"},
        output_root=output_root,
    )
    assert set(cleaned["deleted_jobs"]) == {"old_done", "old_cancelled"}
    assert cleaned["freed_bytes"] >= 2048
    assert not old_done.exists()
    assert not old_cancelled.exists()
    assert recent_done.exists()
    assert old_awaiting.exists()
    assert old_paused.exists()
    assert old_running.exists()
    assert old_active_override.exists()
    assert uploads_dir.exists()
    assert (output_root / "precious.md").is_file()

    # Open symbolic targets & traversal rejection
    opened_paths: list[Path] = []
    (output_root / "job_abc").mkdir(parents=True)
    open_storage_target(
        "work", work_root=work_root, output_root=output_root, opener=opened_paths.append
    )
    open_storage_target(
        "job_output",
        work_root=work_root,
        output_root=output_root,
        job_id="job_abc",
        opener=opened_paths.append,
    )
    assert opened_paths == [work_root.resolve(), (output_root / "job_abc").resolve()]

    with pytest.raises(ValueError):
        open_storage_target(
            "C:\\Windows",
            work_root=work_root,
            output_root=output_root,
            opener=opened_paths.append,
        )
    with pytest.raises(ValueError):
        open_storage_target(
            "job_output",
            work_root=work_root,
            output_root=output_root,
            job_id="../work",
            opener=opened_paths.append,
        )

    # HTTP PUT /api/storage + persistence across restart + POST /api/storage/open
    cfg_dir = tmp_path / "srv_cfg"
    new_work = tmp_path / "new_work"
    new_out = tmp_path / "new_out"
    http_opened: list[Path] = []
    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        config_dir=cfg_dir,
        storage_opener=http_opened.append,
    ) as server:
        headers = {"X-VS-Token": server.token, "Content-Type": "application/json"}
        s_dr, _, _ = _http_request(
            f"{server.url}api/storage/drives", headers={"X-VS-Token": server.token}
        )
        assert s_dr == 200

        s_put, _, b_put = _http_request(
            f"{server.url}api/storage",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {"work_root": str(new_work), "output_root": str(new_out)}
            ).encode("utf-8"),
        )
        assert s_put == 200
        assert json.loads(b_put)["ok"] is True
        assert new_work.is_dir() and new_out.is_dir()

        s_bad, _, _ = _http_request(
            f"{server.url}api/storage",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {"work_root": "relative/path", "output_root": str(new_out)}
            ).encode("utf-8"),
        )
        assert s_bad == 400

        s_open, _, _ = _http_request(
            f"{server.url}api/storage/open",
            method="POST",
            headers=headers,
            body=json.dumps({"target": "output"}).encode("utf-8"),
        )
        assert s_open == 200
        assert http_opened == [new_out.resolve()]

    # Restart server pointing to same config_dir -> restores new_work & new_out
    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        config_dir=cfg_dir,
    ) as server2:
        assert server2.work_root == new_work.resolve()
        assert server2.output_root == new_out.resolve()


def test_two_stage_scan_frame_picker_idempotency_and_reexport(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    cfg_dir = tmp_path / "cfg"
    img_dir = tmp_path / "photos"
    img_dir.mkdir(parents=True)
    for i in range(3):
        Image.new("RGB", (640, 480), color=(20 * i + 50, 120, 200)).save(img_dir / f"p{i + 1}.png")

    extract_calls: list[dict[str, Any]] = []

    class FakeTwoStagePipeline(VideoScribePipeline):
        def scan_images(  # type: ignore[override]
            self,
            inputs,
            *,
            job_id=None,
            work_dir=None,
            final_status=JobStatus.PAUSED,
            **kw,
        ):
            wdir = Path(work_dir)
            _, kfs = _seed_scanned_job(
                work_root,
                job_id=job_id or "j1",
                frame_count=3,
                size=(640, 480),
                status=final_status,
            )
            store = JobStore(wdir)
            return type(
                "ScanRes",
                (),
                {
                    "job_id": job_id,
                    "work_dir": wdir,
                    "keyframes": kfs,
                    "manifest": store.load_manifest(),
                },
            )()

        def extract_from_scan(  # type: ignore[override]
            self,
            job_id=None,
            *,
            work_dir=None,
            keep_frame_ids,
            roi_norm=None,
            output_dir=None,
            export_options=None,
            **kw,
        ):
            extract_calls.append(
                {
                    "job_id": job_id,
                    "keep": list(keep_frame_ids),
                    "roi": list(roi_norm or []),
                }
            )
            wdir = Path(work_dir)
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            prov = ProvenanceRef(
                frame_ids=list(keep_frame_ids),
                timestamp_start=5.0,
                timestamp_end=15.0,
                batch_id="batch_0000",
            )
            doc = MergedDocument(
                job_id=str(job_id),
                title="Picked Doc",
                source_video="photos",
                detected_mode=MotionMode.PAGE_FLIP,
                blocks=[
                    DocumentBlock(
                        block_id="blk_00001",
                        block_type=BlockType.HEADING,
                        heading_level=1,
                        text="Picked Title",
                        order_index=0,
                        provenance=prov,
                    ),
                    DocumentBlock(
                        block_id="blk_00002",
                        block_type=BlockType.PARAGRAPH,
                        text="Body from picked frames.",
                        order_index=1,
                        provenance=prov,
                    ),
                ],
            )
            store = JobStore(wdir)
            store.save_merged_document(doc)
            return self.reexport_job(
                str(job_id),
                work_dir=wdir,
                output_dir=out,
                export_options=export_options,
                isolate_format_errors=True,
            )

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        config_dir=cfg_dir,
        pipeline_factory=FakeTwoStagePipeline,
    ) as server:
        headers = {"X-VS-Token": server.token, "Content-Type": "application/json"}

        # 1. action="direct" without AI configured -> 409 ai_not_ready
        s_dir, _, b_dir = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers=headers,
            body=json.dumps({"source": {"path": str(img_dir)}, "action": "direct"}).encode("utf-8"),
        )
        assert s_dir == 409
        assert json.loads(b_dir)["code"] == "ai_not_ready"

        # 2. action="scan" without AI configured -> 202 -> awaiting_pick
        s_scan, _, b_scan = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers=headers,
            body=json.dumps(
                {
                    "job_id": "pick_job",
                    "source": {"path": str(img_dir)},
                    "action": "scan",
                }
            ).encode("utf-8"),
        )
        assert s_scan == 202

        deadline = time.monotonic() + 5.0
        job_detail: dict[str, Any] = {}
        while time.monotonic() < deadline:
            _, _, b_det = _http_request(
                f"{server.url}api/jobs/pick_job", headers={"X-VS-Token": server.token}
            )
            job_detail = json.loads(b_det)
            if job_detail["status"] == "awaiting_pick":
                break
            time.sleep(0.05)
        assert job_detail["status"] == "awaiting_pick"

        # 3. GET /frames pagination & quality badges
        s_fr, _, b_fr = _http_request(
            f"{server.url}api/jobs/pick_job/frames?offset=0&limit=2",
            headers={"X-VS-Token": server.token},
        )
        assert s_fr == 200
        fr = json.loads(b_fr)
        assert fr["total"] == 3
        assert len(fr["frames"]) == 2
        assert fr["frames"][0]["quality"] == "sharp"
        assert fr["frames"][0]["recommended_keep"] is True
        assert fr["frames"][1]["quality"] == "blur"
        assert fr["frames"][1]["recommended_keep"] is False
        assert fr["roi"]["suggested_trim"] == [0.0, 0.075, 1.0, 0.925]

        # 4. Thumb clamping, invalid width 400, atomic cache, Cache-Control, /full
        s_bad_w, _, _ = _http_request(
            f"{server.url}api/jobs/pick_job/frames/kf_000001/thumb?w=notint",
            headers={"X-VS-Token": server.token},
        )
        assert s_bad_w == 400

        s_th_small, h_th, b_th = _http_request(
            f"{server.url}api/jobs/pick_job/frames/kf_000001/thumb?w=16",
            headers={"X-VS-Token": server.token},
        )
        assert s_th_small == 200
        assert h_th.get("Cache-Control") == "private, max-age=3600"
        assert (work_root / "pick_job" / "thumbs" / "kf_000001_w64.jpg").is_file()

        s_th_big, _, _ = _http_request(
            f"{server.url}api/jobs/pick_job/frames/kf_000001/thumb?w=2000",
            headers={"X-VS-Token": server.token},
        )
        assert s_th_big == 200
        assert (work_root / "pick_job" / "thumbs" / "kf_000001_w640.jpg").is_file()

        s_full, h_full, b_full = _http_request(
            f"{server.url}api/jobs/pick_job/frames/kf_000001/full",
            headers={"X-VS-Token": server.token},
        )
        assert s_full == 200
        assert h_full.get("Cache-Control") == "private, max-age=3600"
        assert b_full.startswith(b"\x89PNG")

        # 5. confirm-extract validation errors & 409 ai_not_ready preserving awaiting_pick
        s_no_idem, _, _ = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers=headers,
            body=json.dumps({"basis": "keep", "frame_ids": ["kf_000001"]}).encode("utf-8"),
        )
        assert s_no_idem == 400

        s_small_roi, _, b_small_roi = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "k-roi"},
            body=json.dumps(
                {
                    "basis": "keep",
                    "frame_ids": ["kf_000001"],
                    "roi_norm": [0.1, 0.1, 0.12, 0.5],
                }
            ).encode("utf-8"),
        )
        assert s_small_roi == 400
        assert json.loads(b_small_roi)["code"] == "roi_too_small"

        s_unk, _, b_unk = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "k-unk"},
            body=json.dumps({"basis": "keep", "frame_ids": ["kf_999999"]}).encode("utf-8"),
        )
        assert s_unk == 400
        assert json.loads(b_unk)["code"] == "unknown_frames"

        s_empty, _, b_empty = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "k-emp"},
            body=json.dumps(
                {
                    "basis": "skip",
                    "frame_ids": ["kf_000001", "kf_000002", "kf_000003"],
                }
            ).encode("utf-8"),
        )
        assert s_empty == 400
        assert json.loads(b_empty)["code"] == "empty_selection"

        s_noai, _, b_noai = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "k-noai"},
            body=json.dumps(
                {
                    "basis": "skip",
                    "frame_ids": ["kf_000002"],
                    "roi_norm": [0.0, 0.06, 1.0, 0.94],
                }
            ).encode("utf-8"),
        )
        assert s_noai == 409
        assert json.loads(b_noai)["code"] == "ai_not_ready"

        # 6. Configure AI via PUT /api/config, then confirm-extract with Idempotency-Key
        s_cfg, _, _ = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {
                    "vlm": {
                        "group": "cloud",
                        "preset": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model": "gpt-4o-mini",
                        "api_key": "sk-test-confirm-extract-1234",
                    }
                }
            ).encode("utf-8"),
        )
        assert s_cfg == 200

        confirm_body = json.dumps(
            {
                "basis": "skip",
                "frame_ids": ["kf_000002"],
                "roi_norm": [0.0, 0.06, 1.0, 0.94],
                "formats": ["md"],
            }
        ).encode("utf-8")
        s_c1, _, b_c1 = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "idem-1"},
            body=confirm_body,
        )
        assert s_c1 == 202

        # Same Idempotency-Key + same payload -> replay 202
        s_c2, _, b_c2 = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "idem-1"},
            body=confirm_body,
        )
        assert s_c2 == 202
        assert json.loads(b_c2) == json.loads(b_c1)

        # Same Idempotency-Key + different payload -> 409 idempotency_conflict
        s_c3, _, b_c3 = _http_request(
            f"{server.url}api/jobs/pick_job/confirm-extract",
            method="POST",
            headers={**headers, "Idempotency-Key": "idem-1"},
            body=json.dumps(
                {"basis": "keep", "frame_ids": ["kf_000001"], "formats": ["md"]}
            ).encode("utf-8"),
        )
        assert s_c3 == 409
        assert json.loads(b_c3)["code"] == "idempotency_conflict"

        # Wait for extraction completion
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _, _, b_det = _http_request(
                f"{server.url}api/jobs/pick_job", headers={"X-VS-Token": server.token}
            )
            job_detail = json.loads(b_det)
            if job_detail["status"] == "completed":
                break
            time.sleep(0.05)
        assert job_detail["status"] == "completed"
        assert len(extract_calls) == 1
        assert extract_calls[0]["keep"] == ["kf_000001", "kf_000003"]

        # 7. Zero-VLM POST /api/jobs/{id}/export for obsidian + notion + download allowlist
        s_exp, _, b_exp = _http_request(
            f"{server.url}api/jobs/pick_job/export",
            method="POST",
            headers=headers,
            body=json.dumps({"formats": ["obsidian", "notion"]}).encode("utf-8"),
        )
        assert s_exp == 200
        exp_data = json.loads(b_exp)
        fmts_ok = {a["fmt"]: a for a in exp_data["artifacts"]}
        assert fmts_ok["obsidian"]["state"] == "ok"
        assert fmts_ok["notion"]["state"] == "ok"

        obs_name = fmts_ok["obsidian"]["filename"]
        s_dl, h_dl, b_dl = _http_request(
            f"{server.url}api/jobs/pick_job/artifacts/{urllib.parse.quote(obs_name)}",
            headers={"X-VS-Token": server.token},
        )
        assert s_dl == 200
        assert h_dl.get("Content-Type") == "application/zip"
        assert b_dl.startswith(b"PK")

        # Forbidden internal files stay blocked
        for blocked in ("frame_selection.json", "export_artifacts.json", "state.db"):
            s_blk, _, _ = _http_request(
                f"{server.url}api/jobs/pick_job/artifacts/{blocked}",
                headers={"X-VS-Token": server.token},
            )
            assert s_blk == 403


def test_extract_from_scan_roi_cache_invalidation_and_coordinate_alignment(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    output_dir = tmp_path / "out"
    work_dir, _ = _seed_scanned_job(work_root, job_id="roi_job", frame_count=2, size=(800, 600))

    seen_calls: list[list[tuple[str, tuple[int, int]]]] = []

    class RecordingRecognizer(RecognizerBackend):
        async def recognize_batch(
            self,
            batch_id: str,
            batch_index: int,
            keyframes: list[KeyframeRecord],
            anchor: BatchAnchorContext | None = None,
        ) -> BatchRecognitionResult:
            sizes: list[tuple[str, tuple[int, int]]] = []
            for kf in keyframes:
                with Image.open(kf.image_path) as im:
                    sizes.append((kf.frame_id, im.size))
            seen_calls.append(sizes)
            return BatchRecognitionResult(
                batch_id=batch_id,
                batch_index=batch_index,
                frame_ids=[kf.frame_id for kf in keyframes],
                blocks=[
                    DocumentBlock(
                        block_id=f"b_{batch_index}",
                        block_type=BlockType.FIGURE,
                        text="Red Box Figure",
                        figure_type=FigureType.DIAGRAM,
                        # Coordinates in the cropped frame [0.2, 0.1, 0.8, 0.9]
                        figure_bbox=NormBBox(x1=0.2, y1=0.1, x2=0.8, y2=0.9),
                        figure_frame_id=keyframes[0].frame_id,
                        order_index=0,
                        provenance=ProvenanceRef(
                            frame_ids=[kf.frame_id for kf in keyframes],
                            timestamp_start=keyframes[0].timestamp_sec,
                            timestamp_end=keyframes[-1].timestamp_sec,
                            batch_id=batch_id,
                        ),
                    )
                ],
            )

    cfg = AppConfig()
    cfg = cfg.model_copy(
        update={
            "stitching": cfg.stitching.model_copy(update={"enable_llm_arbiter": False}),
            "export": ExportOptions(formats=[ExportFormat.MARKDOWN]),
        }
    )
    pipeline = VideoScribePipeline(cfg, work_root=work_root, recognizer=RecordingRecognizer())

    # 1. Crop to [0.1, 0.2, 0.9, 0.8] -> 640x360
    res1 = pipeline.extract_from_scan(
        "roi_job",
        keep_frame_ids=["kf_000001"],
        roi_norm=[0.1, 0.2, 0.9, 0.8],
        output_dir=output_dir,
        generate_report=False,
    )
    assert len(seen_calls) == 1
    assert seen_calls[0] == [("kf_000001", (640, 360))]
    # Original keyframe stays untouched at 800x600
    with Image.open(work_dir / "keyframes" / "kf_000001.png") as orig:
        assert orig.size == (800, 600)
    with Image.open(work_dir / "selected_frames" / "kf_000001.png") as cropped:
        assert cropped.size == (640, 360)

    # Verify cropped figure asset matches cropped coordinates (640*0.6 x 360*0.8 = 384x288)
    fig_blk = next(b for b in res1.document.blocks if b.block_type == BlockType.FIGURE)
    assert fig_blk.figure_asset_path
    fig_file = output_dir / fig_blk.figure_asset_path
    assert fig_file.is_file()
    with Image.open(fig_file) as fig_img:
        assert fig_img.size == (384, 288)

    # 2. Re-run with SAME ROI -> SQLite batch cache reused (0 new VLM calls!)
    pipeline.extract_from_scan(
        "roi_job",
        keep_frame_ids=["kf_000001"],
        roi_norm=[0.1, 0.2, 0.9, 0.8],
        output_dir=output_dir,
        generate_report=False,
    )
    assert len(seen_calls) == 1

    # 3. Switch to DIFFERENT ROI [0.0, 0.0, 1.0, 1.0] -> invalidates SQLite batch cache!
    pipeline.extract_from_scan(
        "roi_job",
        keep_frame_ids=["kf_000001"],
        roi_norm=[0.0, 0.0, 1.0, 1.0],
        output_dir=output_dir,
        generate_report=False,
    )
    assert len(seen_calls) == 2
    assert seen_calls[1] == [("kf_000001", (800, 600))]


def test_mcp_clients_and_install_endpoints_with_zero_secrets(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_appdata = tmp_path / "appdata"
    cursor_cfg = fake_home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
    cursor_cfg.write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8"
    )

    windsurf_cfg = fake_home / ".codeium" / "windsurf" / "mcp_config.json"
    windsurf_cfg.parent.mkdir(parents=True, exist_ok=True)
    windsurf_cfg.write_text("{malformed-json", encoding="utf-8")

    data_root = tmp_path / "VideoScribeData"
    data_root.mkdir(parents=True)
    secret = "sk-never-in-mcp-config-9999"
    cfg = AppConfig()
    cfg = cfg.model_copy(
        update={"recognition": cfg.recognition.model_copy(update={"api_key": secret})}
    )

    with WebStudioServer(
        config=cfg,
        work_root=data_root / "work",
        output_root=data_root / "output",
        config_dir=tmp_path / "cfg",
        mcp_platform="win32",
        mcp_home_dir=fake_home,
        mcp_appdata_dir=fake_appdata,
    ) as server:
        headers = {"X-VS-Token": server.token, "Content-Type": "application/json"}

        s_cl, _, b_cl = _http_request(
            f"{server.url}api/mcp/clients", headers={"X-VS-Token": server.token}
        )
        assert s_cl == 200
        clients = {c["id"]: c for c in json.loads(b_cl)["clients"]}
        assert clients["cursor"]["status"] == "not_configured"
        assert clients["windsurf"]["status"] == "parse_error"
        assert secret not in b_cl.decode("utf-8")

        # Dry run touches nothing
        s_dry, _, b_dry = _http_request(
            f"{server.url}api/mcp/install",
            method="POST",
            headers=headers,
            body=json.dumps(
                {"client_id": "cursor", "data_root": str(data_root), "dry_run": True}
            ).encode("utf-8"),
        )
        assert s_dry == 200
        dry = json.loads(b_dry)
        assert dry["ok"] is True
        assert "video-scribe" in dry["snippet"]
        assert "video-scribe" not in cursor_cfg.read_text(encoding="utf-8")
        assert secret not in b_dry.decode("utf-8")

        # Real install backs up original, merges entry, contains zero secrets
        s_inst, _, b_inst = _http_request(
            f"{server.url}api/mcp/install",
            method="POST",
            headers=headers,
            body=json.dumps(
                {"client_id": "cursor", "data_root": str(data_root), "dry_run": False}
            ).encode("utf-8"),
        )
        assert s_inst == 200
        inst = json.loads(b_inst)
        assert inst["ok"] is True
        assert inst["backup_path_hint"] is not None
        updated_cursor = json.loads(cursor_cfg.read_text(encoding="utf-8"))
        assert "other" in updated_cursor["mcpServers"]
        assert "video-scribe" in updated_cursor["mcpServers"]
        assert secret not in cursor_cfg.read_text(encoding="utf-8")

        # Malformed file -> 409 parse_error, untouched
        s_bad, _, b_bad = _http_request(
            f"{server.url}api/mcp/install",
            method="POST",
            headers=headers,
            body=json.dumps(
                {"client_id": "windsurf", "data_root": str(data_root), "dry_run": False}
            ).encode("utf-8"),
        )
        assert s_bad == 409
        assert json.loads(b_bad)["code"] == "parse_error"
        assert windsurf_cfg.read_text(encoding="utf-8") == "{malformed-json"


def test_phase13_p1_wiring_paths_controls_and_failed_artifacts(tmp_path: Path) -> None:
    """Regression test for Phase 13 Red-Team P1 fixes (paths, rescan/pause/resume, failed arts)."""
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    cfg_dir = tmp_path / "cfg"

    img1 = tmp_path / "page_01.png"
    img2 = tmp_path / "page_02.png"
    Image.new("RGB", (320, 200), (240, 240, 240)).save(img1)
    Image.new("RGB", (320, 200), (220, 220, 240)).save(img2)

    class FakeP1Pipeline(VideoScribePipeline):
        def scan_images(  # type: ignore[override]
            self,
            inputs,
            *,
            job_id=None,
            work_dir=None,
            final_status=JobStatus.PAUSED,
            **kw,
        ):
            wdir = Path(work_dir)
            _, kfs = _seed_scanned_job(
                work_root,
                job_id=job_id or "j_p1",
                frame_count=2,
                size=(320, 200),
                status=final_status,
            )
            store = JobStore(wdir)
            return type(
                "ScanRes",
                (),
                {
                    "job_id": job_id,
                    "work_dir": wdir,
                    "keyframes": kfs,
                    "manifest": store.load_manifest(),
                },
            )()

        def extract_from_scan(  # type: ignore[override]
            self,
            job_id=None,
            *,
            work_dir=None,
            keep_frame_ids,
            roi_norm=None,
            output_dir=None,
            export_options=None,
            **kw,
        ):
            wdir = Path(work_dir)
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            md_path = out / "p1_doc.md"
            md_path.write_text("# P1 Test\n", encoding="utf-8")
            prov = ProvenanceRef(
                frame_ids=list(keep_frame_ids),
                timestamp_start_sec=0.0,
                timestamp_end_sec=1.0,
            )
            doc = MergedDocument(
                job_id=str(job_id),
                title="P1 Test",
                source_video=str(img1),
                blocks=[
                    DocumentBlock(
                        block_id="b1",
                        block_type=BlockType.HEADING,
                        heading_level=1,
                        text="P1 Test",
                        order_index=0,
                        provenance=prov,
                    )
                ],
            )
            (wdir / "merged_document.json").write_text(
                doc.model_dump_json(indent=2), encoding="utf-8"
            )
            store = JobStore(wdir)
            store.update_manifest(status=JobStatus.COMPLETED)
            exp_res = ExportResult(
                output_dir=str(out),
                artifacts=[
                    ExportArtifact(
                        format=ExportFormat.MARKDOWN,
                        path=str(md_path),
                        size_bytes=md_path.stat().st_size,
                        engine="markdown",
                    )
                ],
            )
            return type(
                "PipeRes",
                (),
                {
                    "job_id": job_id,
                    "work_dir": wdir,
                    "manifest": store.load_manifest(),
                    "keyframes": store.load_keyframes(),
                    "batches": [],
                    "document": doc,
                    "export_result": exp_res,
                },
            )()

    def _wait_status(base_url: str, token: str, jid: str, targets: set[str]) -> dict[str, Any]:
        deadline = time.monotonic() + 15.0
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            st, _, raw = _http_request(
                f"{base_url}api/jobs/{jid}",
                headers={"X-VS-Token": token},
            )
            assert st == 200
            last = json.loads(raw)
            if last.get("status") in targets:
                return last
            time.sleep(0.05)
        raise AssertionError(f"Job {jid} never reached {targets}; last={last}")

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        config_dir=cfg_dir,
        pipeline_factory=lambda cfg, **kw: FakeP1Pipeline(cfg, **kw),
    ) as server:
        headers = {"X-VS-Token": server.token, "Content-Type": "application/json"}

        # P1-2: top-level `paths` list (sent by studio.html multi-line path input) works
        s_sub, _, b_sub = _http_request(
            f"{server.url}api/jobs",
            method="POST",
            headers=headers,
            body=json.dumps(
                {
                    "action": "scan",
                    "source_kind": "images",
                    "paths": [str(img1), str(img2)],
                }
            ).encode("utf-8"),
        )
        assert s_sub == 202, b_sub.decode("utf-8")
        job_id = json.loads(b_sub)["job_id"]
        job = _wait_status(server.url, server.token, job_id, {"awaiting_pick"})
        assert job["status"] == "awaiting_pick"

        # P1-3: rescan (valid + roi_too_small), pause, and resume endpoints exist & work
        s_small, _, b_small = _http_request(
            f"{server.url}api/jobs/{job_id}/rescan",
            method="POST",
            headers=headers,
            body=json.dumps({"roi_norm": [0.1, 0.1, 0.12, 0.5]}).encode("utf-8"),
        )
        assert s_small == 400
        assert json.loads(b_small)["code"] == "roi_too_small"

        s_rescan, _, b_rescan = _http_request(
            f"{server.url}api/jobs/{job_id}/rescan",
            method="POST",
            headers=headers,
            body=json.dumps({"roi_norm": [0.05, 0.08, 0.95, 0.92]}).encode("utf-8"),
        )
        assert s_rescan == 202
        assert json.loads(b_rescan)["status"] == "awaiting_pick"

        s_pause, _, b_pause = _http_request(
            f"{server.url}api/jobs/{job_id}/pause",
            method="POST",
            headers=headers,
            body=b"{}",
        )
        assert s_pause == 200
        assert json.loads(b_pause)["status"] == "paused"

        # Resume without AI configured returns 409 ai_not_ready
        s_res_noai, _, b_res_noai = _http_request(
            f"{server.url}api/jobs/{job_id}/resume",
            method="POST",
            headers=headers,
            body=b"{}",
        )
        assert s_res_noai == 409
        assert json.loads(b_res_noai)["code"] == "ai_not_ready"

        # Configure local Ollama -> resume succeeds (202)
        s_cfg, _, _ = _http_request(
            f"{server.url}api/config",
            method="PUT",
            headers=headers,
            body=json.dumps(
                {
                    "vlm": {
                        "group": "local",
                        "preset": "ollama",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "model": "qwen2.5vl:7b",
                    }
                }
            ).encode("utf-8"),
        )
        assert s_cfg == 200

        s_res, _, b_res = _http_request(
            f"{server.url}api/jobs/{job_id}/resume",
            method="POST",
            headers=headers,
            body=b"{}",
        )
        assert s_res == 202, b_res.decode("utf-8")
        done = _wait_status(server.url, server.token, job_id, {"completed", "failed"})
        assert done["status"] == "completed", done.get("error") or done

        # P1-4: failed format entry in export_artifacts.json surfaces in GET /api/jobs/{id}
        (work_root / job_id / "export_artifacts.json").write_text(
            json.dumps(
                {
                    "artifacts": [
                        {
                            "fmt": "pdf",
                            "state": "failed",
                            "reason": "Headless browser missing",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        s_det, _, b_det = _http_request(
            f"{server.url}api/jobs/{job_id}",
            headers={"X-VS-Token": server.token},
        )
        assert s_det == 200
        detail = json.loads(b_det)
        failed_pdf = [
            art
            for art in detail["artifacts"]
            if art.get("fmt") == "pdf" and art.get("state") == "failed"
        ]
        assert len(failed_pdf) == 1
        assert "Headless browser" in failed_pdf[0]["reason"]

    # P1-1: verify studio.html frame double-click uses frame.id (not undefined f.id)
    studio_src = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "video_scribe"
        / "web"
        / "templates"
        / "studio.html"
    ).read_text(encoding="utf-8")
    assert "state.skipSet[frame.id]" in studio_src
    assert "setFrameKeep(idx, Boolean(state.skipSet[f.id]))" not in studio_src
    # Dragged/selected files must satisfy hasComposeMaterial() before lazy upload runs
    assert "if (state.files.length) return true;" in studio_src
    assert "if (state.uploadId && state.files.length) return true;" not in studio_src
    # Explicit color-scheme prevents dark-OS unchecked checkboxes in light theme
    assert "color-scheme: light;" in studio_src

    # Cloud presets must cover major Chinese & global vision providers with official URLs
    from video_scribe.web.settings_store import PRESETS_BY_ID, STUDIO_PRESETS

    cloud_ids = {p["id"] for p in STUDIO_PRESETS if p["group"] == "cloud"}
    assert {
        "qwen",
        "zhipu",
        "volcengine",
        "siliconflow",
        "moonshot",
        "stepfun",
        "hunyuan",
        "gemini",
        "openai",
        "openrouter",
        "opencode_zen",
        "opencode_go",
        "xai",
        "groq",
        "together",
        "deepseek",
        "custom",
    }.issubset(cloud_ids)
    for pid in (
        "qwen",
        "zhipu",
        "volcengine",
        "siliconflow",
        "gemini",
        "openai",
        "openrouter",
        "opencode_zen",
        "opencode_go",
    ):
        assert PRESETS_BY_ID[pid]["base_url"].startswith("https://")
        assert PRESETS_BY_ID[pid]["models"]
        assert PRESETS_BY_ID[pid].get("key_url", "").startswith("https://")

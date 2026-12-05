"""Phase 14 Stage 2 · M2 tests: http_security, zero circular imports, AST DoD, monkeypatches."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from http import HTTPStatus
from pathlib import Path

import pytest
from PIL import Image

from video_scribe.config import RecognitionConfig
from video_scribe.ingest.extractor import ExtractionOutcome
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.recognition.openai_vlm import VLMHealthCheck
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
    VideoMeta,
)
from video_scribe.web import http_security
from video_scribe.web.job_models import apply_recognition_overrides
from video_scribe.web.server import WebStudioServer

REPO_ROOT = Path(__file__).resolve().parents[2]

M2_MODULES: tuple[str, ...] = (
    "src/video_scribe/web/__init__.py",
    "src/video_scribe/web/http_security.py",
    "src/video_scribe/export/review_server.py",
    "src/video_scribe/web/job_models.py",
    "src/video_scribe/web/job_store_views.py",
    "src/video_scribe/web/job_execution.py",
    "src/video_scribe/web/job_manager.py",
    "src/video_scribe/web/routes_config.py",
    "src/video_scribe/web/routes_storage_mcp.py",
    "src/video_scribe/web/routes_jobs.py",
    "src/video_scribe/web/server.py",
    "src/video_scribe/pipeline_common.py",
    "src/video_scribe/pipeline_import_export.py",
    "src/video_scribe/pipeline_revision.py",
    "src/video_scribe/pipeline_scan_extract.py",
    "src/video_scribe/pipeline.py",
)

EXPECTED_M2_HIDDENIMPORTS: tuple[str, ...] = (
    "video_scribe.web.http_security",
    "video_scribe.web.job_models",
    "video_scribe.web.job_store_views",
    "video_scribe.web.job_execution",
    "video_scribe.web.job_manager",
    "video_scribe.web.routes_config",
    "video_scribe.web.routes_storage_mcp",
    "video_scribe.web.routes_jobs",
    "video_scribe.pipeline",
    "video_scribe.pipeline_common",
    "video_scribe.pipeline_import_export",
    "video_scribe.pipeline_revision",
    "video_scribe.pipeline_scan_extract",
)


def _run_fresh_python(code: str) -> str:
    env = os.environ.copy()
    env.setdefault("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    src_str = str(REPO_ROOT / "src")
    current_pp = env.get("PYTHONPATH", "")
    if src_str not in current_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_str}{os.pathsep}{current_pp}" if current_pp else src_str
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, (
        f"Subprocess failed ({completed.returncode}):\nSTDOUT:\n{completed.stdout}\n"
        f"STDERR:\n{completed.stderr}"
    )
    return completed.stdout.strip()


# ----------------------------------------------------------------- http_security


def test_http_security_host_token_and_origin() -> None:
    allowed = http_security.build_allowed_hosts(
        "0.0.0.0",
        80,
        allow_bare_loopback=True,
        extra_hosts=["devbox.local"],
        env_hosts="studio.local:8080",
    )
    assert "127.0.0.1:80" in allowed
    assert "localhost" in allowed
    assert "[::1]" in allowed
    assert "devbox.local:80" in allowed
    assert "studio.local:8080" in allowed

    assert http_security.is_valid_host(["LOCALHOST"], allowed)
    assert not http_security.is_valid_host(None, allowed)
    assert not http_security.is_valid_host(["localhost:80", "127.0.0.1:80"], allowed)
    assert not http_security.is_valid_host(["evil.com"], allowed)

    assert http_security.is_valid_token("secret-123", "secret-123")
    assert not http_security.is_valid_token(None, "secret-123")
    assert not http_security.is_valid_token("secret-124", "secret-123")

    hosts = ["127.0.0.1:8123"]
    assert http_security.is_valid_origin(["http://127.0.0.1:8123"], None, hosts)
    assert http_security.is_valid_origin(["http://127.0.0.1:8123/"], None, hosts)
    assert not http_security.is_valid_origin(["null"], None, hosts)
    assert not http_security.is_valid_origin(["https://127.0.0.1:8123"], None, hosts)
    assert not http_security.is_valid_origin(["http://127.0.0.1:8123/app"], None, hosts)
    assert not http_security.is_valid_origin(["http://127.0.0.1:8123?x=1"], None, hosts)
    assert not http_security.is_valid_origin(
        ["http://127.0.0.1:8123", "http://127.0.0.1:8123"], None, hosts
    )
    assert not http_security.is_valid_origin(["http://evil.com:8123"], None, hosts)
    assert http_security.is_valid_origin(None, ["http://127.0.0.1:8123/report.html"], hosts)
    assert not http_security.is_valid_origin(None, ["http://evil.com/x"], hosts)
    assert not http_security.is_valid_origin(
        None, ["http://127.0.0.1:8123/", "http://127.0.0.1:8123/"], hosts
    )
    assert http_security.is_valid_origin(None, None, hosts)


def test_http_security_json_headers_static_and_atomic_write(tmp_path: Path) -> None:
    assert http_security.has_unsafe_json_keys({"a": [{"__proto__": 1}]})
    assert http_security.has_unsafe_json_keys({"nested": {"constructor": {}}})
    assert http_security.has_unsafe_json_keys([[{"prototype": True}]])
    assert not http_security.has_unsafe_json_keys({"items": [{"id": "b1", "text": "ok"}]})

    assert http_security.validate_content_length_headers(
        ["chunked"], ["10"], max_bytes=100
    )[1] == (HTTPStatus.BAD_REQUEST, {"error": "transfer_encoding_not_supported"})
    assert http_security.validate_content_length_headers(
        None, None, max_bytes=100, require_header=True
    )[1] == (HTTPStatus.LENGTH_REQUIRED, {"error": "content_length_required"})
    assert http_security.validate_content_length_headers(
        None, None, max_bytes=100, require_header=False
    ) == (0, None)
    assert http_security.validate_content_length_headers(
        None, ["0"], max_bytes=100, require_positive=True
    )[1] == (HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
    assert http_security.validate_content_length_headers(
        None, ["101"], max_bytes=100
    )[1] == (HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload_too_large"})
    assert http_security.validate_content_length_headers(None, ["42"], max_bytes=100) == (42, None)

    serve_root = tmp_path / "serve_root"
    serve_root.mkdir()
    assets = serve_root / "assets"
    assets.mkdir()
    ok_file = assets / "fig_001.png"
    ok_file.write_bytes(b"png")
    review_json = serve_root / "review.json"
    review_json.write_text("{}", encoding="utf-8")
    state_db = serve_root / "state.db"
    state_db.write_bytes(b"sqlite")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")

    status, resolved = http_security.resolve_allowlisted_static_path(
        serve_root,
        "/assets/fig_001.png",
        allowed_dirs={"assets"},
        allowed_root_files={"review.json"},
        forbidden_top_names={"state.db"},
        require_leading_slash=True,
    )
    assert status == HTTPStatus.OK and resolved == ok_file.resolve()
    assert http_security.resolve_allowlisted_static_path(
        serve_root,
        "/review.json",
        allowed_dirs={"assets"},
        allowed_root_files={"review.json"},
        forbidden_top_names={"state.db"},
        require_leading_slash=True,
    ) == (HTTPStatus.OK, review_json.resolve())
    assert http_security.resolve_allowlisted_static_path(
        serve_root, "assets/fig_001.png", require_leading_slash=True
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root,
        "/assets/%2e%2e/outside.txt",
        allowed_dirs={"assets"},
        require_leading_slash=True,
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root, "/assets/bad\x00.png", allowed_dirs={"assets"}
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root, "/state.db", forbidden_top_names={"state.db"}
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root, "/assets/missing.png", allowed_dirs={"assets"}
    ) == (HTTPStatus.NOT_FOUND, None)

    for link_path, target, allowed_roots in (
        (assets / "escape_outside.png", outside_file, frozenset()),
        (assets / "escape_sibling.png", state_db, frozenset()),
        (serve_root / "root_escape.json", state_db, frozenset({"root_escape.json"})),
    ):
        try:
            link_path.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            if (
                sys.platform == "win32"
                and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
            ):
                pytest.fail(
                    "H-T11 requires Windows symlink privilege when "
                    f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
                )
            break
        else:
            req_path = f"/{link_path.relative_to(serve_root).as_posix()}"
            assert http_security.resolve_allowlisted_static_path(
                serve_root,
                req_path,
                allowed_dirs={"assets"},
                allowed_root_files=allowed_roots,
                forbidden_top_names={"state.db"},
                require_leading_slash=True,
            ) == (HTTPStatus.FORBIDDEN, None)

    assert http_security.guess_mime_type(Path("chart.svg")) == "image/svg+xml"
    assert (
        http_security.guess_mime_type(Path("doc.md"), {".md": "text/markdown"})
        == "text/markdown"
    )

    dumped = http_security.safe_json_for_script({"x": "</script>\u2028\u2029&>"})
    assert "</script>" not in dumped
    assert "\\u003c/script\\u003e" in dumped
    assert "\\u2028" in dumped and "\\u2029" in dumped
    html = http_security.inject_json_script_tag(
        "<html><body><h1>Hi</h1></body></html>", "cfg", {"k": "v"}
    )
    assert '<script id="cfg" type="application/json">{"k":"v"}</script>\n</body>' in html

    out_json = tmp_path / "sub" / "data.json"
    mtime = http_security.atomic_write_json(out_json, {"中文": True})
    assert mtime > 0
    assert json.loads(out_json.read_text(encoding="utf-8")) == {"中文": True}
    assert [p.name for p in out_json.parent.iterdir()] == ["data.json"]


def test_http_security_static_symlink_escape_guards_via_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_root = tmp_path / "serve_root"
    assets = serve_root / "assets"
    report_thumbs = serve_root / "report_thumbs"
    external_assets = tmp_path / "external_assets"
    for directory in (assets, report_thumbs, external_assets):
        directory.mkdir(parents=True)

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside", encoding="utf-8")
    state_db = serve_root / "state.db"
    state_db.write_bytes(b"db")
    (external_assets / "fig.png").write_bytes(b"ext")

    esc_out = assets / "escape_outside.png"
    esc_sib = assets / "escape_sibling.png"
    esc_root = serve_root / "root_escape.json"
    esc_sub_file = report_thumbs / "fig.png"
    for path in (esc_out, esc_sib, esc_root, esc_sub_file):
        path.write_bytes(b"placeholder")

    orig_resolve = Path.resolve
    serve_root_real = orig_resolve(serve_root)
    assets_real = orig_resolve(assets)
    report_thumbs_real = orig_resolve(report_thumbs)
    external_assets_real = orig_resolve(external_assets)
    outside_real = orig_resolve(outside_file)
    state_db_real = orig_resolve(state_db)

    remap = {
        assets_real / "escape_outside.png": outside_real,
        assets_real / "escape_sibling.png": state_db_real,
        serve_root_real / "root_escape.json": state_db_real,
        report_thumbs_real: external_assets_real,
        report_thumbs_real / "fig.png": external_assets_real / "fig.png",
    }

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        actual = orig_resolve(self, strict=strict)
        return remap.get(actual, actual)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    assert http_security.resolve_allowlisted_static_path(
        serve_root,
        "/assets/escape_outside.png",
        allowed_dirs={"assets", "report_thumbs"},
        require_leading_slash=True,
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root,
        "/assets/escape_sibling.png",
        allowed_dirs={"assets", "report_thumbs"},
        require_leading_slash=True,
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root,
        "/root_escape.json",
        allowed_root_files={"root_escape.json"},
        forbidden_top_names={"state.db"},
        require_leading_slash=True,
    ) == (HTTPStatus.FORBIDDEN, None)
    assert http_security.resolve_allowlisted_static_path(
        serve_root,
        "/report_thumbs/fig.png",
        allowed_dirs={"assets", "report_thumbs"},
        require_leading_slash=True,
    ) == (HTTPStatus.FORBIDDEN, None)


# ---------------------------------------------------- Circular imports & lazy init


def test_no_circular_imports_and_lazy_web_exports() -> None:
    out_http = _run_fresh_python(
        "import json, sys, video_scribe.web.http_security as hs; "
        "vs = sorted(m for m in sys.modules "
        "if m == 'video_scribe' or m.startswith('video_scribe.')); "
        "print(json.dumps({'mods': vs, "
        "'has_hs': hasattr(hs, 'SecureLoopbackRequestHandler')}))"
    )
    data_http = json.loads(out_http)
    assert data_http["has_hs"] is True
    assert data_http["mods"] == [
        "video_scribe",
        "video_scribe.web",
        "video_scribe.web.http_security",
    ]

    out_review = _run_fresh_python(
        "import json, sys, video_scribe.export.review_server as rs; "
        "print(json.dumps({'server_loaded': 'video_scribe.web.server' in sys.modules, "
        "'has_srv': hasattr(rs, 'ReviewSyncServer')}))"
    )
    data_review = json.loads(out_review)
    assert data_review["has_srv"] is True
    assert data_review["server_loaded"] is False

    out_lazy = _run_fresh_python(
        "import json, sys, video_scribe.web as web; "
        "before = 'video_scribe.web.server' in sys.modules; "
        "names = [web.STUDIO_TEMPLATE_PATH.name, web.StudioJobRecord.__name__, "
        "web.StudioJobManager.__name__, web.WebStudioServer.__name__]; "
        "after = 'video_scribe.web.server' in sys.modules; "
        "print(json.dumps({'before': before, 'after': after, 'names': names}))"
    )
    data_lazy = json.loads(out_lazy)
    assert data_lazy["before"] is False
    assert data_lazy["after"] is True
    assert data_lazy["names"] == [
        "studio.html",
        "StudioJobRecord",
        "StudioJobManager",
        "WebStudioServer",
    ]


# ----------------------------------------------------------- AST line/fn guardrails


def test_m2_ast_file_and_function_size_guardrails() -> None:
    for rel_path in M2_MODULES:
        file_path = REPO_ROOT / rel_path
        src = file_path.read_text(encoding="utf-8")
        line_count = len(src.splitlines())
        if rel_path == "src/video_scribe/web/server.py":
            assert line_count < 400, f"{rel_path} has {line_count} lines (expected < 400)"
        assert line_count <= 900, f"{rel_path} has {line_count} lines (expected <= 900)"

        tree = ast.parse(src, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_lines = (node.end_lineno or node.lineno) - node.lineno + 1
                assert fn_lines <= 150, (
                    f"{rel_path}:{node.name} has {fn_lines} lines (expected <= 150)"
                )


# ------------------------------------------------ Monkeypatch & isolation contracts


def test_web_server_check_vlm_endpoint_monkeypatch_and_key_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    seen: list[RecognitionConfig] = []

    def _fake_check(rec: RecognitionConfig, *, timeout_sec: float = 10.0) -> VLMHealthCheck:
        seen.append(rec)
        return VLMHealthCheck(
            provider=rec.provider,
            base_url=rec.base_url,
            model=rec.model,
            is_local=False,
            configured=bool(rec.api_key),
            reachable=True,
            model_found=True,
            available_models=[rec.model],
            latency_ms=4.2,
            error=f"leaked {rec.api_key}" if rec.api_key else None,
        )

    monkeypatch.setattr("video_scribe.web.server.check_vlm_endpoint", _fake_check)

    server = WebStudioServer(
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
        config_dir=tmp_path / "cfg",
    )
    try:
        payload = server._check_vlm_payload(
            {
                "provider": "openai_compatible",
                "base_url": "https://api.example.com/v1",
                "model": "gpt-test",
                "api_key": "sk-secret-value",
            }
        )
    finally:
        server.stop()

    assert len(seen) == 1
    assert seen[0].model == "gpt-test"
    assert payload["ok"] is True
    assert "sk-secret-value" not in (payload.get("error") or "")

    # Cross-preset / cross-endpoint isolation
    base = RecognitionConfig(
        provider="openai_compatible",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_key="sk-base-secret",
    )
    switched_provider = apply_recognition_overrides(base, provider="ollama")
    assert switched_provider.provider == "ollama"
    assert switched_provider.api_key == ""

    switched_url = apply_recognition_overrides(base, base_url="https://other.example.com/v1")
    assert switched_url.api_key == ""

    kept_same = apply_recognition_overrides(base, model="gpt-4.1")
    assert kept_same.api_key == "sk-base-secret"

    explicit_new = apply_recognition_overrides(
        base, base_url="https://other.example.com/v1", api_key="sk-override"
    )
    assert explicit_new.api_key == "sk-override"


def test_pipeline_probe_and_extract_keyframes_monkeypatch_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video_file = tmp_path / "lecture.mp4"
    video_file.write_bytes(b"fake-video")
    kf_img = tmp_path / "kf_001.png"
    Image.new("RGB", (64, 48), (255, 255, 255)).save(kf_img)

    meta = VideoMeta(
        path=str(video_file),
        duration_sec=2.0,
        width=64,
        height=48,
        fps=30.0,
        avg_fps=30.0,
        codec="h264",
        file_size_bytes=10,
        sha256_head="deadbeef1234",
    )
    probe_calls: list[Path] = []
    extract_calls: list[Path] = []

    def _fake_probe(path: Path) -> VideoMeta:
        probe_calls.append(Path(path))
        return meta

    def _fake_extract(video_path: Path, work_dir: Path, store, **kwargs) -> ExtractionOutcome:
        extract_calls.append(Path(video_path))
        kf = KeyframeRecord(
            frame_id="kf_0001",
            seq_index=0,
            timestamp_sec=0.5,
            trigger_kind=FrameTriggerKind.INITIAL,
            image_path=str(kf_img),
            width=64,
            height=48,
        )
        store.upsert_keyframe(kf)
        return ExtractionOutcome(
            keyframes=[kf],
            roi=ROIBox(x=0, y=0, width=64, height=48),
            detected_mode=MotionMode.PAGE_FLIP,
            last_segment_index=0,
            scan_size=(64, 48),
        )

    monkeypatch.setattr("video_scribe.pipeline.probe_video", _fake_probe)
    monkeypatch.setattr("video_scribe.pipeline.extract_keyframes", _fake_extract)

    pipeline = VideoScribePipeline(work_root=tmp_path / "work")
    scan_res = pipeline.scan(video_file, job_id="job_m2_hook")

    assert probe_calls == [video_file]
    assert extract_calls == [video_file]
    assert scan_res.plan_path.is_file()
    assert len(scan_res.keyframes) == 1


def test_pyinstaller_spec_includes_m2_modules_and_excludes_mypy() -> None:
    spec_text = (REPO_ROOT / "packaging" / "video_scribe_studio.spec").read_text(encoding="utf-8")
    for mod in EXPECTED_M2_HIDDENIMPORTS:
        assert f'"{mod}"' in spec_text, f"Missing {mod} in spec hiddenimports"
    assert '"mypy"' in spec_text

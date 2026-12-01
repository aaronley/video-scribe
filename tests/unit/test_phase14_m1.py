"""Phase 14 Stage 2 M1: presets, exporter registry, cancellation, Studio presets."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

import video_scribe.cancellation as cancellation_module
from video_scribe.cancellation import (
    CancelToken,
    JobCancelledError,
    run_cancellable_subprocess,
)
from video_scribe.config import (
    PROVIDER_NAMES,
    PROVIDER_OR_PRESET_NAMES,
    PROVIDER_PRESETS,
    AppConfig,
    RecognitionConfig,
    StitchingConfig,
    load_config,
    resolve_provider_or_preset,
)
from video_scribe.export import export_document
from video_scribe.export.registry import (
    ExporterSpec,
    artifact_mime_map,
    get_exporter_spec,
    ordered_exporter_specs,
    register_exporter,
)
from video_scribe.mcp.server import VideoScribeMCPServer
from video_scribe.presets import (
    PRESETS_BY_ID,
    STUDIO_PRESETS,
)
from video_scribe.presets import (
    PROVIDER_NAMES as PRESET_PROVIDER_NAMES,
)
from video_scribe.recognition.base import MockRecognizer
from video_scribe.recognition.batcher import BatchRecognizer
from video_scribe.schemas import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ExportArtifact,
    ExportFormat,
    ExportOptions,
    FrameTriggerKind,
    JobManifest,
    JobStatus,
    KeyframeRecord,
    MergedDocument,
    MotionMode,
    VideoMeta,
)
from video_scribe.state.store import JobStore
from video_scribe.stitching.pipeline import DocumentStitcher
from video_scribe.web.server import (
    _ARTIFACT_MIME_OVERRIDES,
    JobBusyError,
    StudioJobManager,
    StudioJobRecord,
    _is_allowlisted_artifact_name,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
QWEN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def _write_studio_config(
    config_dir: Path,
    *,
    provider: str = "openai_compatible",
    base_url: str = QWEN_BASE_URL,
    model: str = "qwen-vl-max",
    api_key: str = "sk-studio-secret",
) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "vlm": {
            "group": "cloud",
            "preset": "qwen",
            "provider": provider,
            "base_url": base_url,
            "model": model,
            "key_cleared": False,
        }
    }
    (config_dir / "studio_settings.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    (config_dir / "studio.env").write_text(
        f"VIDEO_SCRIBE_VLM_API_KEY={json.dumps(api_key)}\n", encoding="utf-8"
    )
    return config_dir


def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "VIDEO_SCRIBE_VLM_PROVIDER",
        "VIDEO_SCRIBE_VLM_BASE_URL",
        "VIDEO_SCRIBE_VLM_API_KEY",
        "VIDEO_SCRIBE_VLM_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def _keyframes(count: int) -> list[KeyframeRecord]:
    return [
        KeyframeRecord(
            frame_id=f"kf_{index:05d}",
            seq_index=index,
            timestamp_sec=float(index),
            trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
            image_path=f"kf_{index:05d}.png",
            width=320,
            height=180,
        )
        for index in range(count)
    ]


# --------------------------------------------------------------------- presets


def test_preset_catalogue_shape_and_union() -> None:
    assert PRESET_PROVIDER_NAMES == PROVIDER_NAMES == (
        "openai_compatible",
        "ollama",
        "lmstudio",
        "vllm",
        "llama_cpp",
        "sidecar",
    )
    assert len(STUDIO_PRESETS) == 22
    assert len(PRESETS_BY_ID) == 22
    assert STUDIO_PRESETS[0]["id"] == "qwen"
    assert PROVIDER_OR_PRESET_NAMES[:6] == PROVIDER_NAMES
    assert "qwen" in PROVIDER_OR_PRESET_NAMES
    assert len(set(PROVIDER_OR_PRESET_NAMES)) == len(PROVIDER_OR_PRESET_NAMES)


def test_resolve_runtime_provider_cloud_alias_and_normalization() -> None:
    runtime = resolve_provider_or_preset("Ollama")
    assert runtime.provider == "ollama"
    assert runtime.preset_id == "ollama"
    assert runtime.runtime_defaults is PROVIDER_PRESETS["ollama"]

    cloud = resolve_provider_or_preset("QWEN")
    assert cloud.provider == "openai_compatible"
    assert cloud.preset_id == "qwen"
    assert cloud.base_url == QWEN_BASE_URL
    assert cloud.model == "qwen-vl-max"
    assert cloud.runtime_defaults is PROVIDER_PRESETS["openai_compatible"]

    hyphenated = resolve_provider_or_preset("opencode-zen")
    assert hyphenated.preset_id == "opencode_zen"

    custom = resolve_provider_or_preset("custom")
    assert custom.provider == "openai_compatible"
    assert custom.base_url is None
    assert custom.model is None


def test_resolve_rejects_unknown_and_non_string() -> None:
    with pytest.raises(ValueError, match="unknown VLM provider or preset"):
        resolve_provider_or_preset("does-not-exist")
    with pytest.raises(ValueError, match="must be a string"):
        resolve_provider_or_preset(123)  # type: ignore[arg-type]


# ------------------------------------------------------------------- config


def test_recognition_config_accepts_preset_alias_and_keeps_overrides() -> None:
    rec = RecognitionConfig.model_validate({"provider": "qwen"})
    assert rec.provider == "openai_compatible"
    assert rec.base_url == QWEN_BASE_URL
    assert rec.model == "qwen-vl-max"

    explicit = RecognitionConfig.model_validate(
        {
            "provider": "qwen",
            "base_url": "https://proxy.example/v1",
            "model": "my-vl-model",
            "concurrency": 7,
        }
    )
    assert explicit.base_url == "https://proxy.example/v1"
    assert explicit.model == "my-vl-model"
    assert explicit.concurrency == 7

    with pytest.raises(ValidationError):
        RecognitionConfig.model_validate({"provider": "not-a-provider"})


def test_load_config_cloud_preset_overrides_default_openai_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch)
    empty_studio = tmp_path / "empty_studio"
    config = load_config(
        studio_config_dir=empty_studio,
        recognition_overrides={"provider": "qwen"},
    )
    assert config.recognition.provider == "openai_compatible"
    assert config.recognition.base_url == QWEN_BASE_URL
    assert config.recognition.model == "qwen-vl-max"


def test_load_config_preset_switch_isolates_studio_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch)
    studio_dir = _write_studio_config(tmp_path / "studio")

    same = load_config(
        studio_config_dir=studio_dir,
        recognition_overrides={"provider": "qwen"},
    )
    assert same.recognition.base_url == QWEN_BASE_URL
    assert same.recognition.api_key == "sk-studio-secret"

    local = load_config(
        studio_config_dir=studio_dir,
        recognition_overrides={"provider": "ollama"},
    )
    assert local.recognition.provider == "ollama"
    assert local.recognition.base_url == PROVIDER_PRESETS["ollama"]["base_url"]
    assert local.recognition.api_key == ""

    foreign = load_config(
        studio_config_dir=studio_dir,
        recognition_overrides={
            "provider": "qwen",
            "base_url": "https://elsewhere.example/v1",
        },
    )
    assert foreign.recognition.base_url == "https://elsewhere.example/v1"
    assert foreign.recognition.api_key == ""


# ------------------------------------------------------------------ registry


def test_registry_builtin_specs_are_ordered_and_typed() -> None:
    specs = ordered_exporter_specs(list(ExportFormat))
    assert [spec.format for spec in specs] == [
        ExportFormat.MARKDOWN,
        ExportFormat.DOCX,
        ExportFormat.PDF,
        ExportFormat.OBSIDIAN,
        ExportFormat.NOTION,
        ExportFormat.JSON_IR,
    ]
    for spec in specs:
        assert spec.artifact_kind == spec.format.value
        assert get_exporter_spec(spec.format) is spec

    expected = {
        ExportFormat.MARKDOWN: (
            (".md",),
            "text/markdown; charset=utf-8",
            False,
            True,
            True,
        ),
        ExportFormat.DOCX: (
            (".docx",),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            True,
            False,
            True,
        ),
        ExportFormat.PDF: ((".pdf",), "application/pdf", True, False, True),
        ExportFormat.OBSIDIAN: ((".zip",), "application/zip", True, False, True),
        ExportFormat.NOTION: ((".zip",), "application/zip", True, False, True),
        ExportFormat.JSON_IR: (
            (".json",),
            "application/json; charset=utf-8",
            False,
            False,
            False,
        ),
    }
    for spec in specs:
        extensions, mime, png, svg, shared = expected[spec.format]
        assert spec.file_extensions == extensions
        assert {ext: mime for ext in extensions} == dict(spec.mime_types)
        assert spec.requires_mermaid_png is png
        assert spec.requires_mermaid_svg is svg
        assert spec.include_shared_warnings is shared

    mime_map = artifact_mime_map()
    assert mime_map[".md"].startswith("text/markdown")
    assert mime_map[".docx"].startswith("application/vnd.openxmlformats")
    assert mime_map[".pdf"] == "application/pdf"
    assert mime_map[".zip"] == "application/zip"
    assert mime_map[".json"].startswith("application/json")


def test_registry_rejects_duplicates_and_kind_mismatch() -> None:
    original = get_exporter_spec(ExportFormat.MARKDOWN)
    with pytest.raises(ValueError, match="already registered"):
        register_exporter(original)

    bad = ExporterSpec(
        format=ExportFormat.MARKDOWN,
        order=99,
        requires_mermaid_png=False,
        requires_mermaid_svg=False,
        include_shared_warnings=False,
        artifact_kind="wrong",
        file_extensions=(".md",),
        mime_types={".md": "text/markdown"},
        exporter=original.exporter,
    )
    with pytest.raises(ValueError, match="artifact_kind"):
        register_exporter(bad, replace=True)

    replacement = ExporterSpec(
        format=ExportFormat.MARKDOWN,
        order=original.order,
        requires_mermaid_png=original.requires_mermaid_png,
        requires_mermaid_svg=original.requires_mermaid_svg,
        include_shared_warnings=original.include_shared_warnings,
        artifact_kind=original.artifact_kind,
        file_extensions=original.file_extensions,
        mime_types=original.mime_types,
        exporter=original.exporter,
    )
    try:
        register_exporter(replacement, replace=True)
        assert get_exporter_spec(ExportFormat.MARKDOWN) is replacement
    finally:
        register_exporter(original, replace=True)


def test_export_document_honours_cancel_and_dynamic_exporter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = MergedDocument(job_id="job_m1", title="T", source_video="clip.mp4")
    token = CancelToken()
    token.cancel(reason="paused", message="stop")
    with pytest.raises(JobCancelledError) as exc_info:
        export_document(
            doc,
            tmp_path,
            ExportOptions(formats=[ExportFormat.MARKDOWN]),
            cancel_token=token,
        )
    assert exc_info.value.reason == "paused"

    calls: list[dict[str, object]] = []

    def fake_export_pdf(*args: object, **kwargs: object) -> ExportArtifact:
        calls.append({"args": args, "kwargs": kwargs})
        return ExportArtifact(
            format=ExportFormat.PDF,
            path=str(tmp_path / "fake.pdf"),
            size_bytes=1,
            engine="fake",
            assets_count=0,
        )

    import video_scribe.export as export_pkg

    monkeypatch.setattr(export_pkg, "export_pdf", fake_export_pdf)
    result = export_document(
        doc, tmp_path, ExportOptions(formats=[ExportFormat.PDF])
    )
    assert len(calls) == 1
    assert result.artifacts[0].format == ExportFormat.PDF
    assert result.artifacts[0].engine == "fake"


# -------------------------------------------------------------- cancellation


def test_cancel_token_state_is_first_writer_wins() -> None:
    token = CancelToken()
    assert not token.is_cancelled
    token.cancel(reason="paused", message="first")
    token.cancel(reason="shutdown", message="second")
    assert token.is_cancelled
    assert token.reason == "paused"
    assert token.message == "first"
    with pytest.raises(JobCancelledError) as exc_info:
        token.raise_if_cancelled()
    assert exc_info.value.reason == "paused"


def test_async_waiter_is_set_when_pre_cancelled() -> None:
    token = CancelToken()
    token.cancel(reason="cancelled")

    async def scenario() -> bool:
        with token.async_waiter() as event:
            return event.is_set()

    assert asyncio.run(scenario()) is True


def test_async_waiter_wakes_registered_loop() -> None:
    token = CancelToken()

    async def scenario() -> bool:
        with token.async_waiter() as event:
            token.cancel(reason="shutdown", message="wake")
            await asyncio.wait_for(event.wait(), timeout=2.0)
            return event.is_set()

    assert asyncio.run(scenario()) is True


def test_track_process_on_cancelled_token_kills_and_raises() -> None:
    token = CancelToken()
    token.cancel(reason="cancelled")
    proc = __import__("subprocess").Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=sys.platform != "win32",
    )
    try:
        with pytest.raises(JobCancelledError):
            with token.track_process(proc):
                pass
        proc.wait(timeout=10)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()


def test_run_cancellable_subprocess_normal_and_cancelled() -> None:
    token = CancelToken()
    completed = run_cancellable_subprocess(
        token,
        [sys.executable, "-c", "print('ok')"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0
    assert "ok" in completed.stdout

    token.cancel(reason="cancelled")
    with pytest.raises(JobCancelledError):
        run_cancellable_subprocess(
            token,
            [sys.executable, "-c", "print('never')"],
            capture_output=True,
            timeout=30,
        )


# -------------------------------------------------------------------- batcher


def test_batcher_sequential_cancel_before_run(tmp_path: Path) -> None:
    token = CancelToken()
    token.cancel(reason="cancelled")
    batcher = BatchRecognizer(
        MockRecognizer(),
        JobStore(tmp_path / "job"),
        RecognitionConfig(concurrency=1),
        cancel_token=token,
    )
    with pytest.raises(JobCancelledError):
        batcher.run(_keyframes(2))


def test_batcher_concurrent_cancel_stops_inflight_with_grace(tmp_path: Path) -> None:
    class SlowBackend(MockRecognizer):
        def __init__(self) -> None:
            super().__init__(delay_sec=10.0)
            self.closed = 0

        async def aclose(self) -> None:
            self.closed += 1

    backend = SlowBackend()
    token = CancelToken(grace_sec=0.05, shutdown_grace_sec=0.05)
    batcher = BatchRecognizer(
        backend,
        JobStore(tmp_path / "job"),
        RecognitionConfig(
            batch_size_scroll=1,
            concurrency=2,
            use_sequential_anchor=False,
        ),
        cancel_token=token,
    )
    captured: list[BaseException] = []

    def _run() -> None:
        try:
            batcher.run(_keyframes(3))
        except BaseException as exc:  # noqa: BLE001 - asserted below
            captured.append(exc)

    worker = threading.Thread(target=_run)
    worker.start()
    deadline = time.monotonic() + 5.0
    while not backend.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert backend.calls
    token.cancel(reason="paused", message="stop now")
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert captured and isinstance(captured[0], JobCancelledError)
    assert captured[0].reason == "paused"
    assert backend.closed >= 1


# ------------------------------------------------------------------------ web


def _manager(tmp_path: Path) -> StudioJobManager:
    return StudioJobManager(
        base_config=AppConfig(),
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )


def _record(manager: StudioJobManager, job_id: str, status: str) -> StudioJobRecord:
    work_dir = manager._work_root / job_id
    out_dir = manager._output_root / job_id
    record = StudioJobRecord(
        job_id=job_id,
        source_kind="video",
        source_display="clip.mp4",
        source_inputs=[],
        work_dir=work_dir,
        output_dir=out_dir,
        status=status,
        stage=status,
    )
    manager._jobs[job_id] = record
    return record


def test_web_artifact_mime_and_allowlist() -> None:
    assert _ARTIFACT_MIME_OVERRIDES[".pdf"] == "application/pdf"
    assert _ARTIFACT_MIME_OVERRIDES[".md"].startswith("text/markdown")
    for name in (
        "final.md",
        "final.docx",
        "final.pdf",
        "final_obsidian.zip",
        "final_notion.zip",
        "final.ir.json",
        "provenance.json",
        "collection_provenance.json",
    ):
        assert _is_allowlisted_artifact_name(name)
    for name in ("final.zip", "figure.png", "evil.md.exe", "../final.md"):
        assert not _is_allowlisted_artifact_name(name)


def test_web_rescan_conflict_while_token_active(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job_id = "job_m1rescan"
    JobStore(manager._work_root / job_id)
    _record(manager, job_id, "awaiting_pick")
    manager._active_tokens[job_id] = ("run1", CancelToken())
    status, payload = manager.rescan_job(job_id)
    assert status == 409
    assert payload["code"] == "already_running"


def test_web_pause_cancels_token_and_never_reverts_cancelled(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    job_id = "job_m1pause"
    JobStore(manager._work_root / job_id)
    record = _record(manager, job_id, "running")
    token = CancelToken()
    manager._active_tokens[job_id] = ("run1", token)
    result = manager.pause_job(job_id)
    assert result["status"] == "paused"
    assert record.status == "paused"
    assert token.is_cancelled
    assert token.reason == "paused"

    record.status = "cancelled"
    record.stage = "cancelled"
    token2 = CancelToken()
    manager._active_tokens[job_id] = ("run2", token2)
    manager.pause_job(job_id)
    assert token2.is_cancelled
    assert record.status == "cancelled"


def test_web_effective_config_preset_switch_isolates_key(tmp_path: Path) -> None:
    base = AppConfig(
        recognition=RecognitionConfig(
            provider="openai_compatible",
            base_url="https://primary.example/v1",
            model="vl-primary",
            api_key="sk-primary-secret",
        )
    )
    manager = StudioJobManager(
        base_config=base,
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )

    same = manager._effective_recognition_config_for_check({"provider": "qwen"})
    assert same.provider == "openai_compatible"
    assert same.base_url == QWEN_BASE_URL
    assert same.api_key == ""

    local = manager._effective_recognition_config_for_check({"provider": "ollama"})
    assert local.provider == "ollama"
    assert local.base_url == PROVIDER_PRESETS["ollama"]["base_url"]
    assert local.api_key == ""


# ------------------------------------------------------- red-team regressions


class _SlowBackend(MockRecognizer):
    def __init__(self, delay_sec: float) -> None:
        super().__init__(delay_sec=delay_sec)
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


def _run_batcher_until_cancel(
    batcher: BatchRecognizer,
    backend: _SlowBackend,
    token: CancelToken,
    *,
    reason: str,
) -> list[BaseException]:
    captured: list[BaseException] = []

    def _run() -> None:
        try:
            batcher.run(_keyframes(2))
        except BaseException as exc:  # noqa: BLE001 - asserted by caller
            captured.append(exc)

    worker = threading.Thread(target=_run)
    worker.start()
    deadline = time.monotonic() + 5.0
    while not backend.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert backend.calls
    token.cancel(reason=reason, message="stop now")
    worker.join(timeout=10)
    assert not worker.is_alive()
    return captured


def test_batcher_sequential_inflight_cancel_saves_within_grace(
    tmp_path: Path,
) -> None:
    store = JobStore(tmp_path / "job")
    backend = _SlowBackend(delay_sec=0.15)
    token = CancelToken(grace_sec=1.0)
    batcher = BatchRecognizer(
        backend,
        store,
        RecognitionConfig(
            batch_size_scroll=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        cancel_token=token,
    )

    captured = _run_batcher_until_cancel(
        batcher, backend, token, reason="paused"
    )

    assert captured and isinstance(captured[0], JobCancelledError)
    assert captured[0].reason == "paused"
    assert store.load_batch("batch_0000") is not None
    assert backend.closed >= 1


def test_batcher_sequential_cancel_timeout_skips_save(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    backend = _SlowBackend(delay_sec=5.0)
    token = CancelToken(grace_sec=0.05, shutdown_grace_sec=0.05)
    batcher = BatchRecognizer(
        backend,
        store,
        RecognitionConfig(
            batch_size_scroll=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        cancel_token=token,
    )

    captured = _run_batcher_until_cancel(
        batcher, backend, token, reason="paused"
    )

    assert captured and isinstance(captured[0], JobCancelledError)
    assert captured[0].reason == "paused"
    assert store.load_batch("batch_0000") is None
    assert backend.closed >= 1


def test_posix_terminate_process_tree_avoids_self_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeProcess:
        pid = 4242

        def __init__(self) -> None:
            self.terminated = 0
            self.killed = 0

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            self.killed += 1

    monkeypatch.setattr(cancellation_module.sys, "platform", "linux")
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        cancellation_module.os,
        "killpg",
        lambda pgid, sig: killpg_calls.append((pgid, sig)),
        raising=False,
    )

    same_group = _FakeProcess()
    monkeypatch.setattr(
        cancellation_module.os, "getpgid", lambda _pid: 77, raising=False
    )
    monkeypatch.setattr(cancellation_module.os, "getpgrp", lambda: 77, raising=False)
    CancelToken()._terminate_process_tree(same_group)
    assert killpg_calls == []
    assert same_group.terminated == 1
    assert same_group.killed == 0

    other_group = _FakeProcess()
    monkeypatch.setattr(
        cancellation_module.os, "getpgid", lambda _pid: 88, raising=False
    )
    CancelToken()._terminate_process_tree(other_group)
    assert killpg_calls and killpg_calls[0][0] == 88
    assert other_group.terminated == 0


def _job_manifest(job_id: str) -> JobManifest:
    return JobManifest(
        job_id=job_id,
        video_meta=VideoMeta(
            path="clip.mp4",
            duration_sec=1.0,
            width=320,
            height=180,
            fps=30.0,
            avg_fps=30.0,
        ),
        status=JobStatus.RUNNING,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def test_web_cancel_during_unwind_keeps_cancelled_and_reconciles_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    job_id = "job_m1unwind"
    store = JobStore(manager._work_root / job_id)
    store.save_manifest(_job_manifest(job_id))
    record = _record(manager, job_id, "queued")

    started = threading.Event()
    unwinding = threading.Event()
    release = threading.Event()

    def fake_execute(
        _record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        assert cancel_token is not None
        started.set()
        while not cancel_token.is_cancelled:
            time.sleep(0.01)
        unwinding.set()
        release.wait(timeout=5.0)
        raise JobCancelledError("paused", "paused while unwinding")

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    with manager._cond:
        manager._queue.append(job_id)
        manager._ensure_worker_locked()
        manager._cond.notify_all()

    assert started.wait(timeout=5.0)
    manager.pause_job(job_id)
    assert unwinding.wait(timeout=5.0)

    with pytest.raises(JobBusyError):
        manager.export_more(job_id, {"formats": ["md"]})

    manager.cancel_job(job_id)
    assert record.status == "cancelled"
    release.set()

    deadline = time.monotonic() + 5.0
    while job_id in manager._active_tokens and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job_id not in manager._active_tokens
    assert record.status == "cancelled"
    assert record.active_run_id is None
    manifest = store.load_manifest()
    assert manifest is not None and manifest.status == JobStatus.CANCELLED

    manager.stop(timeout=5.0)
    assert manager._worker is not None and not manager._worker.is_alive()


def test_web_cancel_settled_paused_job(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job_id = "job_m1settled"
    JobStore(manager._work_root / job_id)
    record = _record(manager, job_id, "paused")
    manager.cancel_job(job_id)
    assert record.status == "cancelled"
    assert record.stage == "cancelled"


def test_document_stitcher_propagates_job_cancelled(
    tmp_path: Path,
) -> None:
    def raising_arbiter(
        _left: list[DocumentBlock], _right: list[DocumentBlock]
    ) -> tuple[list[DocumentBlock], str]:
        raise JobCancelledError("paused", "arbiter cancelled")

    left = BatchRecognitionResult(
        batch_id="batch_0000",
        batch_index=0,
        frame_ids=["kf_00000"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Gray zone candidate alpha one two three four five six seven.",
            )
        ],
    )
    right = BatchRecognitionResult(
        batch_id="batch_0001",
        batch_index=1,
        frame_ids=["kf_00001"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Gray zone candidate beta eight nine ten eleven twelve.",
            )
        ],
    )
    stitcher = DocumentStitcher(
        config=StitchingConfig(
            dedup_high_threshold=0.85,
            dedup_low_threshold=0.55,
            enable_llm_arbiter=True,
        ),
        arbiter_fn=raising_arbiter,
    )
    with pytest.raises(JobCancelledError):
        stitcher.stitch(
            [left, right],
            job_id="job_m1stitch",
            source_video="clip.mp4",
            detected_mode=MotionMode.SCROLL,
            assets_dir=tmp_path / "assets",
        )


def test_export_document_isolate_errors_propagates_job_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def exploding_export(*_args: object, **_kwargs: object) -> ExportArtifact:
        raise JobCancelledError("paused", "cancelled mid-export")

    monkeypatch.setattr("video_scribe.export.export_markdown", exploding_export)
    document = MergedDocument(job_id="job_m1export", source_video="clip.mp4")
    with pytest.raises(JobCancelledError):
        export_document(
            document,
            tmp_path / "out",
            ExportOptions(formats=[ExportFormat.MARKDOWN]),
            isolate_format_errors=True,
            cancel_token=CancelToken(),
        )


def test_web_base_url_override_clears_stored_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch)
    base = AppConfig(
        recognition=RecognitionConfig(
            provider="openai_compatible",
            base_url="https://primary.example/v1",
            model="vl-primary",
            api_key="sk-primary-secret",
        )
    )
    manager = StudioJobManager(
        base_config=base,
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )
    effective = manager._effective_recognition_config_for_check(
        {"base_url": "https://foreign.example/v1"}
    )
    assert effective.base_url == "https://foreign.example/v1"
    assert effective.api_key == ""


def test_web_canonical_provider_preserves_custom_endpoint(
    tmp_path: Path,
) -> None:
    base = AppConfig(
        recognition=RecognitionConfig(
            provider="ollama",
            base_url="http://192.168.1.9:11434/v1",
            model="custom-vl",
            api_key="local-key",
        )
    )
    manager = StudioJobManager(
        base_config=base,
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )
    job_config = manager._build_job_config({"provider": "ollama"})
    assert job_config.recognition.provider == "ollama"
    assert job_config.recognition.base_url == "http://192.168.1.9:11434/v1"
    assert job_config.recognition.model == "custom-vl"
    assert job_config.recognition.api_key == "local-key"


def test_mcp_canonical_provider_preserves_custom_endpoint(tmp_path: Path) -> None:
    base = AppConfig(
        recognition=RecognitionConfig(
            provider="ollama",
            base_url="http://192.168.1.9:11434/v1",
            model="custom-vl",
            api_key="local-key",
        )
    )
    server = VideoScribeMCPServer(
        config=base,
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )
    job_config = server._build_job_config(provider="ollama")
    assert job_config.recognition.provider == "ollama"
    assert job_config.recognition.base_url == "http://192.168.1.9:11434/v1"
    assert job_config.recognition.model == "custom-vl"
    assert job_config.recognition.api_key == "local-key"


def test_web_resume_during_unwind_runs_second_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = StudioJobManager(
        base_config=AppConfig(
            recognition=RecognitionConfig(
                provider="ollama",
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5vl:7b",
            )
        ),
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )
    job_id = "job_m1resume_unwind"
    work_dir = manager._work_root / job_id
    kf_path = work_dir / "keyframes" / "kf_00000.png"
    kf_path.parent.mkdir(parents=True, exist_ok=True)
    kf_path.write_bytes(b"png")
    store = JobStore(work_dir)
    store.save_manifest(_job_manifest(job_id))
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_00000",
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.INITIAL,
            image_path=str(kf_path),
            width=320,
            height=180,
            sharpness=10.0,
            dhash_hex="0" * 16,
        )
    )
    record = _record(manager, job_id, "queued")

    run1_started = threading.Event()
    run1_unwinding = threading.Event()
    release_run1 = threading.Event()
    run2_completed = threading.Event()
    invocations = 0

    def fake_execute(
        _record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        nonlocal invocations
        invocations += 1
        assert cancel_token is not None
        if invocations == 1:
            run1_started.set()
            while not cancel_token.is_cancelled:
                time.sleep(0.01)
            run1_unwinding.set()
            release_run1.wait(timeout=5.0)
            raise JobCancelledError("paused", "run1 paused while unwinding")
        run2_completed.set()

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    try:
        with manager._cond:
            manager._queue.append(job_id)
            manager._ensure_worker_locked()
            manager._cond.notify_all()

        assert run1_started.wait(timeout=5.0)
        manager.pause_job(job_id)
        assert run1_unwinding.wait(timeout=5.0)

        # Resume while run1 is still unwinding inside its grace window.
        status_code, payload = manager.resume_job(job_id)
        assert int(status_code) == 202
        assert payload["ok"] is True
        assert record.status == "queued"
        assert record.active_run_id is None
        assert job_id in manager._active_tokens

        # Let run1 finish unwinding; it must NOT clobber run2's queued status.
        release_run1.set()
        assert run2_completed.wait(timeout=5.0)

        deadline = time.monotonic() + 5.0
        while record.status != "completed" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert invocations == 2
        assert record.status == "completed"
        assert job_id not in manager._active_tokens
    finally:
        manager.stop(timeout=5.0)

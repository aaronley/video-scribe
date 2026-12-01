"""Phase 14 M3 Track 2: dual-lane Studio queue and same-``job_id`` mutual exclusion."""

from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from video_scribe.cancellation import CancelToken
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.schemas.pipeline import JobManifest, JobStatus
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, VideoMeta
from video_scribe.state.store import JobStore
from video_scribe.web.job_manager import StudioJobManager
from video_scribe.web.job_models import (
    JobBusyError,
    JobLane,
    StudioJobRecord,
    classify_job_lane,
    drain_queued_jobs_for_shutdown,
    pop_next_runnable_job_id,
    remove_all_from_queue,
)


def _manager(tmp_path: Path, **kwargs: Any) -> StudioJobManager:
    kwargs.setdefault("base_config", AppConfig())
    return StudioJobManager(
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
        **kwargs,
    )


def _record(
    manager: StudioJobManager,
    job_id: str,
    *,
    status: str = "queued",
    lane: JobLane = "heavy",
    options: dict[str, Any] | None = None,
) -> StudioJobRecord:
    work_dir = manager._work_root / job_id
    work_dir.mkdir(parents=True, exist_ok=True)
    record = StudioJobRecord(
        job_id=job_id,
        source_kind="video",
        source_display="clip.mp4",
        source_inputs=[],
        work_dir=work_dir,
        output_dir=manager._output_root / job_id,
        status=status,
        stage=status,
        options=options or {},
        lane=lane,
    )
    with manager._cond:
        manager._jobs[job_id] = record
    return record


def _enqueue(manager: StudioJobManager, record: StudioJobRecord) -> None:
    with manager._cond:
        if record.lane == "light":
            manager._light_queue.append(record.job_id)
        else:
            manager._heavy_queue.append(record.job_id)
        manager._ensure_worker_locked(record.lane)
        manager._cond.notify_all()


def _wait_for(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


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


# ------------------------------------------------- lane classification & payloads


def test_classify_job_lane_routes_every_operation() -> None:
    assert classify_job_lane("video", {"operation": "extract", "action": "scan"}) == "light"
    assert classify_job_lane("images", {"operation": "extract", "action": "scan"}) == "light"
    assert classify_job_lane("video", {"operation": "revise_patch"}) == "light"
    assert classify_job_lane("video", {"operation": "revise_vlm"}) == "light"
    assert classify_job_lane("video", {"operation": "extract", "action": "direct"}) == "heavy"
    assert classify_job_lane("video", {"operation": "extract_from_scan"}) == "heavy"
    assert classify_job_lane("batch_collection", {"action": "scan"}) == "heavy"
    assert classify_job_lane("video", {}) == "heavy"


def test_studio_job_record_exposes_lane_and_keeps_existing_keys(tmp_path: Path) -> None:
    record = _record(_manager(tmp_path), "job_lane", lane="light")
    summary = record.to_summary_dict()
    detail = record.to_detail_snapshot()
    assert summary["lane"] == "light"
    assert detail["lane"] == "light"
    for key in (
        "job_id",
        "source_kind",
        "source_display",
        "status",
        "stage",
        "created_at",
        "updated_at",
        "error",
        "historical",
    ):
        assert key in summary
    for key in ("job_id", "status", "stage", "logs", "error", "lane"):
        assert key in detail


# ------------------------------------------------------ pure queue helper contracts


def test_pop_next_runnable_job_id_skips_busy_head_and_prunes_stale() -> None:
    a = StudioJobRecord(
        job_id="job_a",
        source_kind="video",
        source_display="a",
        source_inputs=[],
        work_dir=Path("a"),
        output_dir=Path("a"),
    )
    b = StudioJobRecord(
        job_id="job_b",
        source_kind="video",
        source_display="b",
        source_inputs=[],
        work_dir=Path("b"),
        output_dir=Path("b"),
    )
    stale = StudioJobRecord(
        job_id="job_stale",
        source_kind="video",
        source_display="s",
        source_inputs=[],
        work_dir=Path("s"),
        output_dir=Path("s"),
        status="running",
    )
    queue: deque[str] = deque(["job_missing", "job_stale", "job_a", "job_b"])
    jobs = {"job_a": a, "job_b": b, "job_stale": stale}
    assert pop_next_runnable_job_id(queue, jobs, {"job_a"}) == "job_b"
    assert list(queue) == ["job_a"]
    assert pop_next_runnable_job_id(queue, jobs, {"job_a"}) is None


def test_remove_all_from_queue_and_shutdown_drain(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    heavy = _record(manager, "job_drain_h", options={"patch_path": str(tmp_path / "h.patch")})
    light = _record(
        manager,
        "job_drain_l",
        lane="light",
        options={"operation": "revise_patch", "patch_path": str(tmp_path / "l.patch")},
    )
    Path(str(tmp_path / "h.patch")).write_text("x", encoding="utf-8")
    Path(str(tmp_path / "l.patch")).write_text("y", encoding="utf-8")
    queue: deque[str] = deque(["job_x", "job_drain_h", "job_x", "job_x"])
    assert remove_all_from_queue(queue, "job_x") == 3
    assert list(queue) == ["job_drain_h"]

    with manager._cond:
        manager._heavy_queue.extend(["job_drain_h"])
        manager._light_queue.extend(["job_drain_l"])
    cancelled = manager.begin_shutdown()
    assert set(cancelled) == {"job_drain_h", "job_drain_l"}
    assert heavy.status == "cancelled" and light.status == "cancelled"
    assert not manager._heavy_queue and not manager._light_queue
    assert not (tmp_path / "h.patch").exists()
    assert not (tmp_path / "l.patch").exists()


def test_drain_helper_ignores_missing_and_started_records() -> None:
    jobs: dict[str, StudioJobRecord] = {}
    queue: deque[str] = deque(["job_missing"])
    assert drain_queued_jobs_for_shutdown([queue], jobs) == ([], [])
    assert not queue


# --------------------------------------------------------- anti-starvation / non-HOL


def test_light_lane_completes_while_heavy_job_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    heavy_started = threading.Event()
    release_heavy = threading.Event()
    finished: list[str] = []

    def fake_execute(
        record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        if record.job_id == "job_heavy":
            heavy_started.set()
            release_heavy.wait(timeout=10.0)
        finished.append(record.job_id)

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    heavy = _record(manager, "job_heavy")
    scan = _record(
        manager,
        "job_scan",
        lane="light",
        options={"operation": "extract", "action": "scan"},
    )
    revise = _record(manager, "job_revise", lane="light", options={"operation": "revise_patch"})
    _enqueue(manager, heavy)
    assert heavy_started.wait(timeout=5.0)
    started = time.monotonic()
    _enqueue(manager, scan)
    _enqueue(manager, revise)
    try:
        assert _wait_for(
            lambda: {"job_scan", "job_revise"} <= set(finished), timeout=1.0
        ), finished
        assert time.monotonic() - started < 1.0
        assert heavy.status == "running"
    finally:
        release_heavy.set()
    assert _wait_for(lambda: "job_heavy" in finished)
    manager.stop(timeout=5.0)


def test_busy_queue_head_does_not_block_following_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    finished: list[str] = []

    def fake_execute(
        record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        finished.append(record.job_id)

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    first = _record(manager, "job_a")
    second = _record(manager, "job_b")
    with manager._cond:
        manager._heavy_queue.extend(["job_a", "job_b"])
        manager._running_job_ids.add("job_a")
        manager._ensure_worker_locked()
        manager._cond.notify_all()

    assert _wait_for(lambda: "job_b" in finished)
    assert "job_a" not in finished
    assert first.status == "queued"

    with manager._cond:
        manager._running_job_ids.discard("job_a")
        manager._cond.notify_all()
    assert _wait_for(lambda: "job_a" in finished)
    assert _wait_for(lambda: first.status == "completed" and second.status == "completed")
    manager.stop(timeout=5.0)


# ------------------------------------------------------------ same job_id mutex


def test_export_more_blocks_same_job_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    job_id = "job_export_lock"
    record = _record(manager, job_id, status="completed")
    (record.work_dir / "merged_document.json").write_text("{}", encoding="utf-8")
    JobStore(record.work_dir)
    inside = threading.Event()
    release = threading.Event()

    class _Pipeline:
        def reexport_job(self, *_args: Any, **_kwargs: Any) -> None:
            inside.set()
            release.wait(timeout=10.0)

    monkeypatch.setattr(manager, "_instantiate_pipeline", lambda *_a, **_k: _Pipeline())
    result: dict[str, Any] = {}

    def run_export() -> None:
        result["payload"] = manager.export_more(job_id, {"formats": ["md"]})

    thread = threading.Thread(target=run_export)
    thread.start()
    assert inside.wait(timeout=5.0)
    try:
        with pytest.raises(JobBusyError):
            manager.revise_job(job_id, {"mode": "apply_patch", "patch": {}})
        with pytest.raises(JobBusyError):
            manager.export_more(job_id, {"formats": ["md"]})
        status, payload = manager.confirm_extract(
            job_id, {"basis": "keep", "frame_ids": []}, idempotency_key="m3-key"
        )
        assert int(status) == 409
        assert payload["code"] == "already_running"
        status, payload = manager.rescan_job(job_id)
        assert int(status) == 409
        assert manager.active_job_ids() >= {job_id}
        video_file = tmp_path / "clip.mp4"
        video_file.write_bytes(b"0")
        with pytest.raises(FileExistsError):
            manager.submit(
                {"job_id": job_id, "source_path": str(video_file), "action": "scan"}
            )
    finally:
        release.set()
    thread.join(timeout=5.0)
    assert result["payload"]["ok"] is True
    assert job_id not in manager._running_job_ids


def test_export_more_releases_running_slot_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    job_id = "job_export_fail"
    record = _record(manager, job_id, status="completed")
    (record.work_dir / "merged_document.json").write_text("{}", encoding="utf-8")

    class _Pipeline:
        def reexport_job(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("boom")

    monkeypatch.setattr(manager, "_instantiate_pipeline", lambda *_a, **_k: _Pipeline())
    with pytest.raises(RuntimeError, match="boom"):
        manager.export_more(job_id, {"formats": ["md"]})
    assert job_id not in manager._running_job_ids


def test_export_more_rejected_during_shutdown(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job_id = "job_export_down"
    record = _record(manager, job_id, status="completed")
    (record.work_dir / "merged_document.json").write_text("{}", encoding="utf-8")
    manager.begin_shutdown()
    with pytest.raises(RuntimeError, match="shutting down"):
        manager.export_more(job_id, {"formats": ["md"]})


def test_resume_during_paused_unwind_runs_second_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(
        tmp_path,
        base_config=AppConfig(
            recognition=RecognitionConfig(
                provider="ollama",
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5vl:7b",
            )
        ),
    )
    job_id = "job_m3_resume"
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
    record = _record(manager, job_id, status="queued")

    run1_started = threading.Event()
    run1_unwinding = threading.Event()
    release_run1 = threading.Event()
    run2_done = threading.Event()
    invocations = 0

    def fake_execute(
        record_arg: StudioJobRecord, cancel_token: CancelToken | None = None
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
            from video_scribe.cancellation import JobCancelledError

            raise JobCancelledError("paused", "run1 paused while unwinding")
        run2_done.set()

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    try:
        _enqueue(manager, record)
        assert run1_started.wait(timeout=5.0)
        manager.pause_job(job_id)
        assert run1_unwinding.wait(timeout=5.0)

        status_code, payload = manager.resume_job(job_id)
        assert int(status_code) == 202
        assert payload["ok"] is True
        assert record.status == "queued"
        assert job_id in manager._active_tokens
        assert job_id in manager._running_job_ids

        release_run1.set()
        assert run2_done.wait(timeout=5.0)
        assert _wait_for(lambda: record.status == "completed")
        assert invocations == 2
        assert job_id not in manager._active_tokens
        assert job_id not in manager._running_job_ids
    finally:
        release_run1.set()
        manager.stop(timeout=5.0)


# ------------------------------------------------------- dual-lane control & stop


def test_cancel_and_pause_span_both_lanes_without_duplicates(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    heavy = _record(manager, "job_h_cancel")
    light = _record(manager, "job_l_pause", lane="light")
    running = _record(manager, "job_h_run", status="running")
    heavy_token = CancelToken()
    with manager._cond:
        manager._heavy_queue.extend(["job_h_cancel", "job_h_cancel"])
        manager._light_queue.extend(["job_l_pause", "job_l_pause"])
        manager._active_tokens[running.job_id] = ("run1", heavy_token)
        manager._running_job_ids.add(running.job_id)

    manager.cancel_job(heavy.job_id)
    manager.pause_job(light.job_id)
    manager.cancel_job(running.job_id)

    assert heavy.status == "cancelled"
    assert light.status == "paused"
    assert running.status == "cancelled"
    assert heavy_token.is_cancelled
    assert heavy.job_id not in manager._heavy_queue
    assert light.job_id not in manager._light_queue


def test_stop_with_both_workers_blocked_is_time_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    release = threading.Event()
    started = [threading.Event(), threading.Event()]
    tokens: list[CancelToken] = []

    def fake_execute(
        record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        assert cancel_token is not None
        tokens.append(cancel_token)
        index = 0 if record.lane == "heavy" else 1
        started[index].set()
        release.wait(timeout=10.0)

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    heavy = _record(manager, "job_stop_h")
    light = _record(manager, "job_stop_l", lane="light")
    _enqueue(manager, heavy)
    _enqueue(manager, light)
    try:
        assert started[0].wait(timeout=5.0)
        assert started[1].wait(timeout=5.0)
        began = time.monotonic()
        manager.stop(timeout=0.3)
        elapsed = time.monotonic() - began
        assert elapsed < 0.9, elapsed
        assert all(token.is_cancelled for token in tokens)
        assert not manager._active_tokens
    finally:
        release.set()


# ------------------------------------------------------------- M1/M2 test anchors


def test_legacy_queue_and_worker_anchors_still_drive_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    completed = threading.Event()

    def fake_execute(
        _record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        completed.set()

    monkeypatch.setattr(manager, "_execute_job", fake_execute)
    record = _record(manager, "job_anchor", status="queued")
    assert manager._queue is manager._heavy_queue
    assert manager._worker is None
    try:
        with manager._cond:
            manager._queue.append(record.job_id)
            manager._ensure_worker_locked()
            manager._cond.notify_all()
        assert manager._worker is manager._heavy_worker
        assert manager._worker is not None and manager._worker.is_alive()
        assert manager._light_worker is None
        assert completed.wait(timeout=5.0)
        assert _wait_for(lambda: record.status == "completed")
    finally:
        manager.stop(timeout=5.0)
    assert manager._worker is not None and not manager._worker.is_alive()

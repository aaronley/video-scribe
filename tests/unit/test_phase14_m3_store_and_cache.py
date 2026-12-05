"""Phase 14 M3: SQLite migration framework and recognition cache fingerprints."""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.pipeline_scan_extract import (
    continue_job,
    run_recognition_stage_with_reuse_flag,
)
from video_scribe.recognition.batcher import (
    CACHE_FINGERPRINT_VERSION,
    cache_fingerprint_matches,
    compute_recognition_cache_fingerprint,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state import store as store_module
from video_scribe.state.store import JobStore, SchemaMigration, StateStoreError, utc_now_iso

# --------------------------------------------------------------------------- #
# Hand-built legacy databases and job fixtures
# --------------------------------------------------------------------------- #

_V0_DDL = (
    """
    CREATE TABLE job_manifest (
        job_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE detector_checkpoint (
        segment_index INTEGER PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE keyframes (
        frame_id TEXT PRIMARY KEY,
        seq_index INTEGER NOT NULL,
        segment_index INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE batches (
        batch_id TEXT PRIMARY KEY,
        batch_index INTEGER NOT NULL,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE merged_document (
        job_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)


def _raw_connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    return connection


def _video_meta(work_dir: Path) -> VideoMeta:
    return VideoMeta(
        path=str(work_dir / "source.mp4"),
        duration_sec=6.0,
        width=480,
        height=270,
        fps=6.0,
        avg_fps=6.0,
    )


def _manifest(
    work_dir: Path,
    *,
    job_id: str = "job_m3",
    stage: StageName = StageName.STITCH,
    status: JobStatus = JobStatus.PAUSED,
    last_completed_segment: int = 0,
) -> JobManifest:
    now = utc_now_iso()
    return JobManifest(
        job_id=job_id,
        video_meta=_video_meta(work_dir),
        created_at=now,
        updated_at=now,
        requested_mode=MotionMode.PAGE_FLIP,
        detected_mode=MotionMode.PAGE_FLIP,
        current_stage=stage,
        status=status,
        last_completed_segment=last_completed_segment,
    )


def _keyframes(count: int = 4) -> list[KeyframeRecord]:
    return [
        KeyframeRecord(
            frame_id=f"frame_{index:04d}",
            seq_index=index,
            timestamp_sec=float(index),
            trigger_kind=FrameTriggerKind.PAGE_FLIP,
            image_path=f"keyframes/frame_{index:04d}.png",
            width=480,
            height=270,
        )
        for index in range(count)
    ]


def _provenance(frame_id: str, timestamp: float, batch_id: str) -> ProvenanceRef:
    return ProvenanceRef(
        frame_ids=[frame_id],
        timestamp_start=timestamp,
        timestamp_end=timestamp,
        batch_id=batch_id,
    )


def _batch(
    batch_index: int,
    frame_ids: list[str],
    *,
    model_name: str = "model-a",
    cost_usd: float = 0.0,
    cache_fingerprint: str | None = None,
    text_prefix: str = "legacy",
) -> BatchRecognitionResult:
    blocks = [
        DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text=f"{text_prefix} paragraph {frame_id}",
            provenance=_provenance(frame_id, float(offset), f"batch_{batch_index:04d}"),
        )
        for offset, frame_id in enumerate(frame_ids)
    ]
    return BatchRecognitionResult(
        batch_id=f"batch_{batch_index:04d}",
        batch_index=batch_index,
        frame_ids=list(frame_ids),
        timestamp_start=0.0,
        timestamp_end=float(len(frame_ids) - 1),
        blocks=blocks,
        model_name=model_name,
        cost_usd=cost_usd,
        cache_fingerprint=cache_fingerprint,
    )


def _merged(job_id: str, text_prefix: str) -> MergedDocument:
    return MergedDocument(
        job_id=job_id,
        title="Merged",
        source_video="source.mp4",
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{text_prefix} merged")
        ],
    )


def _build_v0_database(db_path: Path, work_dir: Path) -> dict[str, object]:
    """Create a real pre-M3 database: user_version 0, five tables, live rows."""
    keyframes = _keyframes(2)
    manifest = _manifest(work_dir)
    batch = _batch(0, [record.frame_id for record in keyframes])
    merged = _merged(manifest.job_id, "legacy")
    connection = _raw_connect(db_path)
    try:
        for statement in _V0_DDL:
            connection.execute(statement)
        now = utc_now_iso()
        connection.execute(
            "INSERT INTO job_manifest (job_id, payload, updated_at) VALUES (?, ?, ?)",
            (manifest.job_id, manifest.model_dump_json(), now),
        )
        for record in keyframes:
            connection.execute(
                "INSERT INTO keyframes (frame_id, seq_index, segment_index, payload, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (record.frame_id, record.seq_index, record.segment_index,
                 record.model_dump_json(), now),
            )
        connection.execute(
            "INSERT INTO batches (batch_id, batch_index, payload, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (batch.batch_id, batch.batch_index, batch.model_dump_json(), now),
        )
        connection.execute(
            "INSERT INTO merged_document (job_id, payload, updated_at) VALUES (?, ?, ?)",
            (merged.job_id, merged.model_dump_json(), now),
        )
        connection.execute("PRAGMA user_version = 0")
        connection.commit()
    finally:
        connection.close()
    return {"manifest": manifest, "keyframes": keyframes, "batch": batch, "merged": merged}


def _prepare_job(
    work_dir: Path,
    *,
    job_id: str = "job_m3",
    stage: StageName = StageName.STITCH,
    frames: int = 4,
) -> tuple[JobStore, JobManifest, list[KeyframeRecord]]:
    """Persist a resumable job without touching FFmpeg."""
    work_dir.mkdir(parents=True, exist_ok=True)
    store = JobStore(work_dir)
    manifest = _manifest(work_dir, job_id=job_id, stage=stage)
    store.save_manifest(manifest)
    keyframes = [
        record.model_copy(update={"image_path": str(work_dir / record.image_path)})
        for record in _keyframes(frames)
    ]
    store.upsert_keyframes(keyframes)
    return store, manifest, keyframes


def _recognition(**overrides: object) -> RecognitionConfig:
    base: dict[str, object] = {
        "provider": "openai_compatible",
        "base_url": "https://example.invalid/v1",
        "api_key": "test-key",
        "model": "model-a",
        "batch_size_page": 2,
        "batch_size_scroll": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "max_cost_usd": 0.0003,
    }
    base.update(overrides)
    return RecognitionConfig(**base)  # type: ignore[arg-type]


def _app_config(recognition: RecognitionConfig, ingest: IngestConfig) -> AppConfig:
    return AppConfig(
        ingest=ingest,
        recognition=recognition,
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(
            formats=[ExportFormat.MARKDOWN],
            include_provenance_json=False,
        ),
    )


class _FakeRecognizer:
    def __init__(self, tag: str, *, cost_usd: float = 0.0001) -> None:
        self.tag = tag
        self.cost_usd = cost_usd
        self.calls: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: tuple[KeyframeRecord, ...],
        anchor: object | None = None,
    ) -> BatchRecognitionResult:
        self.calls.append(batch_id)
        blocks = [
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=f"{self.tag} {frame.frame_id}",
                provenance=_provenance(frame.frame_id, frame.timestamp_sec, batch_id),
            )
            for frame in keyframes
        ]
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=[frame.frame_id for frame in keyframes],
            timestamp_start=0.0,
            timestamp_end=0.0,
            blocks=blocks,
            model_name=self.tag,
            cost_usd=self.cost_usd,
        )


def _pipeline(
    config: AppConfig,
    work_root: Path,
    recognizer: _FakeRecognizer,
) -> VideoScribePipeline:
    return VideoScribePipeline(config, work_root=work_root, recognizer=recognizer)


# --------------------------------------------------------------------------- #
# Scenario 1: legacy v0 database migrates forward, keeping history
# --------------------------------------------------------------------------- #


def test_v0_database_migrates_to_v2_and_preserves_history(tmp_path: Path) -> None:
    work_dir = tmp_path / "job"
    work_dir.mkdir()
    db_path = work_dir / "state.db"
    expected = _build_v0_database(db_path, work_dir)

    store = JobStore(work_dir)
    assert store.schema_version() == store_module.SCHEMA_VERSION

    connection = _raw_connect(db_path)
    try:
        assert (
            connection.execute("PRAGMA user_version").fetchone()[0]
            == store_module.SCHEMA_VERSION
        )
        rows = connection.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert [(int(row[0]), str(row[1])) for row in rows] == [
            (1, "baseline_core_tables"),
            (2, "batches_cache_fingerprint"),
            (3, "privacy_shield_tables"),
            (4, "privacy_p2_regions_and_boxes"),
            (5, "privacy_p3_mapping_version"),
            (6, "privacy_p4_audit_lifecycle_events"),
            (7, "privacy_h7_disclosure_state"),
        ]
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(batches)")
        }
        assert "cache_fingerprint" in columns
        indexes = {
            str(row[1]) for row in connection.execute("PRAGMA index_list(batches)")
        }
        assert "idx_batches_fingerprint" in indexes
    finally:
        connection.close()

    manifest = store.load_manifest()
    assert manifest is not None
    assert manifest.job_id == expected["manifest"].job_id  # type: ignore[union-attr]
    assert [record.frame_id for record in store.load_keyframes()] == [
        record.frame_id for record in expected["keyframes"]  # type: ignore[union-attr]
    ]
    batches = store.load_batches()
    assert [batch.batch_id for batch in batches] == ["batch_0000"]
    assert batches[0].blocks == expected["batch"].blocks  # type: ignore[union-attr]
    merged = store.load_merged_document()
    assert merged is not None
    assert merged.blocks == expected["merged"].blocks  # type: ignore[union-attr]

    reopened = JobStore(work_dir)
    assert reopened.schema_version() == store_module.SCHEMA_VERSION
    connection = _raw_connect(db_path)
    try:
        assert (
            connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
            == len(store_module.MIGRATIONS)
        )
    finally:
        connection.close()
    assert reopened.load_merged_document() is not None


# --------------------------------------------------------------------------- #
# Scenario 2: concurrent first open never busy-fails or double-migrates
# --------------------------------------------------------------------------- #


def test_concurrent_first_open_is_serialized(tmp_path: Path) -> None:
    work_dir = tmp_path / "job"
    work_dir.mkdir()
    db_path = work_dir / "state.db"
    _build_v0_database(db_path, work_dir)

    workers = 4
    barrier = threading.Barrier(workers)

    def open_and_report() -> int:
        barrier.wait(timeout=30)
        return JobStore(work_dir).schema_version()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(open_and_report) for _ in range(workers)]
        versions = [future.result(timeout=120) for future in futures]

    assert versions == [store_module.SCHEMA_VERSION] * workers
    connection = _raw_connect(db_path)
    try:
        assert (
            connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
            == len(store_module.MIGRATIONS)
        )
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Scenario 3: future/negative versions and atomic migration rollback
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad_version", [99, -1])
def test_unsupported_user_version_raises(tmp_path: Path, bad_version: int) -> None:
    work_dir = tmp_path / f"job_{bad_version}"
    work_dir.mkdir()
    db_path = work_dir / "state.db"
    connection = _raw_connect(db_path)
    try:
        connection.execute(f"PRAGMA user_version = {bad_version}")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(StateStoreError):
        JobStore(work_dir)


def test_failing_migration_rolls_back_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "job"
    work_dir.mkdir()
    db_path = work_dir / "state.db"
    _build_v0_database(db_path, work_dir)

    def _boom(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE doomed (value INTEGER)")
        raise RuntimeError("simulated migration failure")

    monkeypatch.setattr(
        store_module,
        "MIGRATIONS",
        (
            SchemaMigration(
                version=1,
                name="baseline_core_tables",
                apply=store_module._apply_baseline_core_tables,
            ),
            SchemaMigration(version=2, name="explode", apply=_boom),
        ),
    )

    with pytest.raises(StateStoreError, match="simulated migration failure"):
        JobStore(work_dir)

    connection = _raw_connect(db_path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "doomed" not in tables
        assert "schema_migrations" not in tables
        assert "job_manifest" in tables  # pre-existing v0 table is untouched
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Scenario 4: sessions, savepoints, post-commit mirrors, Windows handles
# --------------------------------------------------------------------------- #


def test_session_reuses_one_connection_and_savepoints_isolate_failures(
    tmp_path: Path,
) -> None:
    store, manifest, _keyframes_list = _prepare_job(tmp_path / "job")
    completed = manifest.model_copy(
        update={"status": JobStatus.COMPLETED, "updated_at": utc_now_iso()}
    )

    with store.session() as outer:
        assert store._thread_state().conn is outer
        with store.session() as inner:
            assert inner is outer
            assert inner.execute("SELECT 1").fetchone()[0] == 1
        with pytest.raises(RuntimeError, match="nested failure"):
            with store.session():
                store.save_manifest(completed)
                raise RuntimeError("nested failure")
        # The outer transaction survives the nested rollback.
        store.save_merged_document(_merged(manifest.job_id, "outer"))
    assert store._thread_state().conn is None

    assert store.load_manifest() is not None
    assert store.load_manifest().status == JobStatus.PAUSED  # type: ignore[union-attr]
    assert store.load_merged_document() is not None
    mirror = json.loads(store.manifest_json_path.read_text(encoding="utf-8"))
    assert mirror["status"] == JobStatus.PAUSED.value


def test_outer_rollback_discards_db_and_mirror(tmp_path: Path) -> None:
    work_dir = tmp_path / "job"
    store = JobStore(work_dir)
    manifest = _manifest(work_dir)

    with pytest.raises(RuntimeError, match="abort"):
        with store:
            store.save_manifest(manifest)
            raise RuntimeError("abort")

    assert not store.manifest_json_path.exists()
    assert store.load_manifest() is None
    assert store._thread_state().conn is None


def test_concurrent_save_batch_is_safe(tmp_path: Path) -> None:
    store, manifest, _ = _prepare_job(tmp_path / "job")
    assert manifest.job_id

    def write(index: int) -> None:
        store.save_batch(
            _batch(index, [f"frame_{index:04d}"], text_prefix="threaded")
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(write, index) for index in range(6)]
        for future in futures:
            future.result(timeout=60)

    batches = store.load_batches()
    assert [batch.batch_index for batch in batches] == list(range(6))
    assert all(batch.frame_ids == [f"frame_{batch.batch_index:04d}"] for batch in batches)


def test_bare_calls_release_windows_file_handles(tmp_path: Path) -> None:
    work_dir = tmp_path / "job"
    JobStore(work_dir).save_manifest(_manifest(work_dir))

    JobStore(work_dir).load_keyframes()
    JobStore(work_dir).summary()
    JobStore(work_dir).load_batches()

    # A leaked sqlite handle would raise PermissionError / WinError 32 here.
    shutil.rmtree(work_dir)
    assert not work_dir.exists()


# --------------------------------------------------------------------------- #
# Scenario 5: cache fingerprint composition
# --------------------------------------------------------------------------- #


def test_cache_fingerprint_is_stable_and_sensitive() -> None:
    base = _recognition()
    baseline = compute_recognition_cache_fingerprint(base)

    assert baseline.startswith(f"{CACHE_FINGERPRINT_VERSION}:")
    assert len(baseline) == len(CACHE_FINGERPRINT_VERSION) + 1 + 32
    assert baseline == compute_recognition_cache_fingerprint(base)
    assert baseline == compute_recognition_cache_fingerprint(
        base.model_copy(
            update={
                "api_key": "other-secret",
                "base_url": "https://elsewhere.invalid/v1",
            }
        )
    )

    variants = [
        base.model_copy(update={"model": "model-b"}),
        base.model_copy(update={"provider": "sidecar"}),
        base.model_copy(update={"photo_enhance": "on"}),
        base.model_copy(update={"image_detail": "low"}),
        base.model_copy(update={"max_image_long_edge": 1024}),
        base.model_copy(update={"temperature": 0.5}),
        base.model_copy(update={"concurrency": 4, "use_sequential_anchor": False}),
    ]
    fingerprints = {compute_recognition_cache_fingerprint(cfg) for cfg in variants}
    assert len(fingerprints) == len(variants)
    assert baseline not in fingerprints

    with_prompt = compute_recognition_cache_fingerprint(base, prompt_text="other prompt")
    with_photo = compute_recognition_cache_fingerprint(base, photo_enhance="off")
    assert with_prompt != baseline
    assert with_photo != baseline
    assert with_photo == compute_recognition_cache_fingerprint(
        base.model_copy(update={"photo_enhance": "off"})
    )


def test_cache_fingerprint_matching_rules() -> None:
    expected = compute_recognition_cache_fingerprint(_recognition())
    assert cache_fingerprint_matches(expected, expected)
    assert cache_fingerprint_matches(None, expected)
    assert cache_fingerprint_matches("", expected)
    assert cache_fingerprint_matches(None, expected, allow_legacy_unfingerprinted=False) is False
    assert cache_fingerprint_matches("v1:stale", expected) is False


# --------------------------------------------------------------------------- #
# Scenario 6: model/settings switch forces re-recognition and re-stitching
# --------------------------------------------------------------------------- #


def _run_model_a(root: Path) -> tuple[JobStore, str]:
    store, manifest, keyframes = _prepare_job(root / "work" / "job_switch")
    fake = _FakeRecognizer("ALPHA")
    pipeline = _pipeline(
        _app_config(_recognition(), IngestConfig()),
        root / "work",
        fake,
    )
    result = continue_job(
        pipeline,
        store,
        manifest,
        Path(manifest.video_meta.path),
        output_dir=root / "out_a",
    )
    assert fake.calls == ["batch_0000", "batch_0001"]
    assert all("ALPHA" in block.text for block in result.document.blocks)
    fingerprint = compute_recognition_cache_fingerprint(
        pipeline._effective_recognition_config()
    )
    assert {batch.cache_fingerprint for batch in store.load_batches()} == {fingerprint}
    assert len(keyframes) == 4
    return store, fingerprint


def test_model_switch_invalidates_cache_and_restitches(tmp_path: Path) -> None:
    root = tmp_path / "switch"
    store, fingerprint_a = _run_model_a(root)
    old_document = store.load_merged_document()
    assert old_document is not None

    fake_b = _FakeRecognizer("BETA")
    pipeline_b = _pipeline(
        _app_config(_recognition(model="model-b"), IngestConfig()),
        root / "work",
        fake_b,
    )
    manifest = store.load_manifest()
    assert manifest is not None
    assert manifest.current_stage == StageName.DONE  # revisable, but cache must miss

    result = continue_job(
        pipeline_b,
        store,
        manifest,
        Path(manifest.video_meta.path),
        output_dir=root / "out_b",
    )

    assert fake_b.calls == ["batch_0000", "batch_0001"]
    fingerprint_b = compute_recognition_cache_fingerprint(
        pipeline_b._effective_recognition_config()
    )
    assert fingerprint_b != fingerprint_a
    assert {batch.cache_fingerprint for batch in store.load_batches()} == {fingerprint_b}
    assert all("BETA" in block.text for block in result.document.blocks)
    assert result.document.blocks != old_document.blocks
    assert store.load_manifest().status == JobStatus.COMPLETED  # type: ignore[union-attr]


def test_interrupted_before_stage_four_does_not_reuse_stale_document(
    tmp_path: Path,
) -> None:
    root = tmp_path / "interrupt"
    store, _fingerprint_a = _run_model_a(root)

    fake_b = _FakeRecognizer("BETA")
    pipeline_b = _pipeline(
        _app_config(_recognition(model="model-b"), IngestConfig()),
        root / "work",
        fake_b,
    )
    keyframes = store.load_keyframes()
    manifest = store.load_manifest()
    assert manifest is not None
    manifest = manifest.model_copy(
        update={"current_stage": StageName.EXTRACT_FRAMES, "status": JobStatus.RUNNING}
    )
    store.save_manifest(manifest)

    _batches, manifest, reused = run_recognition_stage_with_reuse_flag(
        pipeline_b, store, manifest, keyframes
    )
    assert reused is False
    assert fake_b.calls == ["batch_0000", "batch_0001"]

    # Simulate a crash right after Stage 3, before Stage 4.
    interrupted = store.update_manifest(
        current_stage=StageName.RECOGNIZE,
        status=JobStatus.FAILED,
        error_message="simulated interruption",
    )
    assert interrupted is not None

    fake_c = _FakeRecognizer("BETA")
    pipeline_c = _pipeline(
        _app_config(_recognition(model="model-b"), IngestConfig()),
        root / "work",
        fake_c,
    )
    result = continue_job(
        pipeline_c,
        store,
        interrupted,
        Path(interrupted.video_meta.path),
        output_dir=root / "out_c",
    )

    assert fake_c.calls == []  # Stage 3 fully cached for model B
    assert all("BETA" in block.text for block in result.document.blocks)
    assert all("ALPHA" not in block.text for block in result.document.blocks)


# --------------------------------------------------------------------------- #
# Scenario 7: legacy and offline-imported batches resume without VLM calls
# --------------------------------------------------------------------------- #


def test_legacy_unfingerprinted_batches_resume_without_vlm(tmp_path: Path) -> None:
    store, manifest, _ = _prepare_job(tmp_path / "work" / "job_legacy", job_id="job_legacy")
    for index, frame_ids in enumerate((["frame_0000", "frame_0001"], ["frame_0002", "frame_0003"])):
        store.save_batch(_batch(index, frame_ids, text_prefix="legacy"))
    store.save_merged_document(_merged("job_legacy", "legacy"))
    assert {batch.cache_fingerprint for batch in store.load_batches()} == {None}

    completed = store.update_manifest(
        current_stage=StageName.DONE, status=JobStatus.COMPLETED
    )
    assert completed is not None
    fake = _FakeRecognizer("SHOULD-NOT-RUN")
    pipeline = _pipeline(
        _app_config(_recognition(model="brand-new"), IngestConfig()),
        tmp_path / "work",
        fake,
    )
    result = continue_job(
        pipeline,
        store,
        completed,
        Path(completed.video_meta.path),
        output_dir=tmp_path / "out_legacy",
    )

    assert fake.calls == []
    assert all("legacy" in block.text for block in result.document.blocks)
    assert store.load_manifest().status == JobStatus.COMPLETED  # type: ignore[union-attr]


def test_offline_imported_batches_resume_without_vlm(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    store, manifest, keyframes = _prepare_job(
        work_root / "job_import", job_id="job_import", stage=StageName.EXTRACT_FRAMES
    )
    source = tmp_path / "imported.json"
    source.write_text(
        json.dumps(
            {
                "batches": [
                    {
                        "batch_id": f"batch_{index:04d}",
                        "batch_index": index,
                        "frame_ids": [
                            record.frame_id
                            for record in keyframes[index * 2 : index * 2 + 2]
                        ],
                        "timestamp_start": float(index * 2),
                        "timestamp_end": float(index * 2 + 1),
                        "blocks": [
                            {
                                "block_type": "paragraph",
                                "text": f"imported paragraph {index}",
                            }
                        ],
                    }
                    for index in range(2)
                ]
            }
        ),
        encoding="utf-8",
    )
    fake = _FakeRecognizer("SHOULD-NOT-RUN")
    pipeline = _pipeline(_app_config(_recognition(), IngestConfig()), work_root, fake)

    imported = pipeline.import_batches(
        source, job_id="job_import", run_stitch_export=False
    )
    assert len(imported) == 2  # type: ignore[arg-type]
    paused = store.load_manifest()
    assert paused is not None
    assert paused.status == JobStatus.PAUSED
    assert {batch.cache_fingerprint for batch in store.load_batches()} == {None}
    assert manifest.job_id == "job_import"

    result = continue_job(
        pipeline,
        store,
        paused,
        Path(paused.video_meta.path),
        output_dir=tmp_path / "out_import",
    )
    assert fake.calls == []
    assert any("imported paragraph" in block.text for block in result.document.blocks)
    assert store.load_manifest().status == JobStatus.COMPLETED  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# Scenario 8: recognition.photo_enhance is not replaced by ingest.photo_enhance
# --------------------------------------------------------------------------- #


def test_continue_job_keeps_recognition_photo_enhance(tmp_path: Path) -> None:
    store, manifest, _ = _prepare_job(tmp_path / "work" / "job_photo")
    recognition = _recognition(photo_enhance="on")
    ingest = IngestConfig(photo_enhance="off")
    fake = _FakeRecognizer("PHOTO")
    pipeline = _pipeline(_app_config(recognition, ingest), tmp_path / "work", fake)

    assert ingest.photo_enhance != recognition.photo_enhance
    continue_job(
        pipeline,
        store,
        manifest,
        Path(manifest.video_meta.path),
        output_dir=tmp_path / "out_photo",
    )

    expected = compute_recognition_cache_fingerprint(
        pipeline._effective_recognition_config()
    )
    wrong = compute_recognition_cache_fingerprint(
        pipeline._effective_recognition_config(), photo_enhance=ingest.photo_enhance
    )
    assert expected != wrong
    assert {batch.cache_fingerprint for batch in store.load_batches()} == {expected}
    assert fake.calls == ["batch_0000", "batch_0001"]


def test_recognition_stage_accepts_explicit_photo_enhance(tmp_path: Path) -> None:
    store, manifest, keyframes = _prepare_job(tmp_path / "job")
    fake = _FakeRecognizer("EXPLICIT")
    pipeline = _pipeline(
        _app_config(_recognition(photo_enhance="auto"), IngestConfig()),
        tmp_path,
        fake,
    )
    _batches, _manifest_out, reused = run_recognition_stage_with_reuse_flag(
        pipeline, store, manifest, keyframes, photo_enhance="on"
    )
    assert reused is False
    expected = compute_recognition_cache_fingerprint(
        pipeline._effective_recognition_config(), photo_enhance="on"
    )
    assert {batch.cache_fingerprint for batch in store.load_batches()} == {expected}

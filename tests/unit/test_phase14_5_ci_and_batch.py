"""Phase 14.5 CI root-cause fixes (WAL init, 8.3 paths) and batch fingerprint split."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_scribe import batch as batch_module
from video_scribe import batch_merge as batch_merge_module
from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.state import store as store_module
from video_scribe.state.store import JobStore
from video_scribe.web.job_models import resolve_job_dirs

_REPO_SRC = Path(__file__).resolve().parents[2] / "src" / "video_scribe"


def _build_v0_database(db_path: Path) -> None:
    """Create a real pre-M3 database: rollback journal, user_version 0."""
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("PRAGMA user_version = 0")
        connection.commit()
    finally:
        connection.close()


def _journal_mode(db_path: Path) -> str:
    connection = sqlite3.connect(str(db_path))
    try:
        row = connection.execute("PRAGMA journal_mode").fetchone()
    finally:
        connection.close()
    return str(row[0]).lower()


# --------------------------------------------------------------------------- #
# CI root cause 1: concurrent first open of a v0 database must serialize WAL
# --------------------------------------------------------------------------- #


def test_concurrent_first_open_is_serialized_across_rounds(tmp_path: Path) -> None:
    rounds, workers = 10, 6
    for round_index in range(rounds):
        work_dir = tmp_path / f"round_{round_index}" / "job"
        work_dir.mkdir(parents=True)
        db_path = work_dir / "state.db"
        _build_v0_database(db_path)
        barrier = threading.Barrier(workers)

        def open_and_report(
            barrier: threading.Barrier = barrier, work_dir: Path = work_dir
        ) -> int:
            barrier.wait(timeout=60)
            return JobStore(work_dir).schema_version()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(open_and_report) for _ in range(workers)]
            versions = [future.result(timeout=120) for future in futures]

        assert versions == [store_module.SCHEMA_VERSION] * workers
        assert _journal_mode(db_path) == "wal"
        connection = sqlite3.connect(str(db_path))
        try:
            assert (
                connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
                == len(store_module.MIGRATIONS)
            )
        finally:
            connection.close()


def test_wal_switch_failure_closes_connection_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "job"
    work_dir.mkdir()
    db_path = work_dir / "state.db"
    _build_v0_database(db_path)

    def _raise_locked(connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store_module, "_ensure_wal_mode", _raise_locked)

    with pytest.raises(sqlite3.OperationalError):
        JobStore(work_dir)

    # A leaked handle would make this rename fail with WinError 32 on Windows.
    renamed = db_path.with_name("state.db.released")
    db_path.replace(renamed)
    assert renamed.is_file()
    renamed.unlink()


def test_ensure_wal_mode_is_idempotent_and_retries_locked_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "job"
    work_dir.mkdir()
    db_path = work_dir / "state.db"
    _build_v0_database(db_path)

    connection = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        store_module._ensure_wal_mode(connection)
        assert _journal_mode(db_path) == "wal"
        # Second call must short-circuit on the already-WAL header.
        store_module._ensure_wal_mode(connection)
    finally:
        connection.close()

    _build_v0_database(db_path)
    attempts: list[int] = []

    class _FlakyConnection:
        """Duck-typed connection that rejects the first two WAL switches."""

        def __init__(self, real: sqlite3.Connection) -> None:
            self._real = real

        def execute(self, sql: str, *args: object, **kwargs: object) -> sqlite3.Cursor:
            if sql.strip().upper() == "PRAGMA JOURNAL_MODE = WAL":
                attempts.append(len(attempts))
                if len(attempts) < 3:
                    raise sqlite3.OperationalError("database is locked")
            return self._real.execute(sql, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store_module.time, "sleep", lambda _delay: None)
    connection = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        store_module._ensure_wal_mode(_FlakyConnection(connection))  # type: ignore[arg-type]
    finally:
        connection.close()
    assert len(attempts) == 3
    assert _journal_mode(db_path) == "wal"


# --------------------------------------------------------------------------- #
# CI root cause 2: Windows 8.3 short-path TOCTOU in resolve_job_dirs
# --------------------------------------------------------------------------- #


def test_resolve_job_dirs_survives_short_to_long_path_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_root = tmp_path / "RUNNER~1"
    output_root = tmp_path / "out_root"
    output_root.mkdir()
    long_root = tmp_path / "runneradmin"
    long_root.mkdir()
    short_child = work_root / "job_a"
    long_child = long_root / "job_a"
    calls: list[int] = []
    real_resolve = Path.resolve

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == work_root:
            calls.append(1)
            # Pass 1 sees the 8.3 alias; pass 2 sees the expanded long path.
            return work_root if len(calls) == 1 else long_root
        if self == short_child:
            return long_child
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    work_dir, studio_out, _effective = resolve_job_dirs(work_root, output_root, "job_a")
    assert work_dir == long_child
    assert studio_out == (output_root.resolve() / "job_a").resolve()
    assert len(calls) == 2


def test_resolve_job_dirs_rejects_escaping_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "out"
    work_root.mkdir()
    output_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    real_resolve = Path.resolve

    def _always_escape(self: Path, strict: bool = False) -> Path:
        if self == work_root / "job_esc":
            return outside
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _always_escape)

    with pytest.raises(PipelineError, match="escapes work_root"):
        resolve_job_dirs(work_root, output_root, "job_esc")


def test_resolve_job_dirs_rejects_symlinked_child(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "out"
    work_root.mkdir()
    output_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = work_root / "job_link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - Windows without privilege
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation is not permitted on this host")

    with pytest.raises(PipelineError, match="escapes work_root"):
        resolve_job_dirs(work_root, output_root, "job_link")


# --------------------------------------------------------------------------- #
# batch.py fingerprint alignment, re-exports, and line budget
# --------------------------------------------------------------------------- #


def _app_config(*, model: str = "model-a") -> AppConfig:
    return AppConfig(
        ingest=IngestConfig(photo_dewarp="off", photo_enhance="off"),
        recognition=RecognitionConfig(model=model, concurrency=1),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.JSON_IR], prefer_pandoc=False),
    )


def test_extract_options_fingerprint_tracks_recognition_parameters() -> None:
    base = _app_config()
    fingerprint = batch_module._compute_extract_options_fingerprint(
        "video", mode=MotionMode.AUTO, sort_mode="auto", child_config=base
    )
    same = batch_module._compute_extract_options_fingerprint(
        "video", mode=MotionMode.AUTO, sort_mode="auto", child_config=_app_config()
    )
    assert same == fingerprint

    for mutate in (
        lambda cfg: setattr(cfg.recognition, "model", "model-b"),
        lambda cfg: setattr(cfg.recognition, "provider", "other-provider"),
        lambda cfg: setattr(cfg.recognition, "image_detail", "low"),
        lambda cfg: setattr(cfg.recognition, "temperature", 0.7),
        lambda cfg: setattr(cfg.recognition, "max_image_long_edge", 1568),
        lambda cfg: setattr(cfg.recognition, "photo_enhance", "on"),
    ):
        changed = _app_config().model_copy(deep=True)
        mutate(changed)
        assert (
            batch_module._compute_extract_options_fingerprint(
                "video", mode=MotionMode.AUTO, sort_mode="auto", child_config=changed
            )
            != fingerprint
        )

    parallel = _app_config().model_copy(deep=True)
    parallel.recognition.concurrency = 2
    parallel.recognition.use_sequential_anchor = False
    anchored = parallel.model_copy(deep=True)
    anchored.recognition.use_sequential_anchor = True
    assert batch_module._compute_extract_options_fingerprint(
        "video", mode=MotionMode.AUTO, sort_mode="auto", child_config=parallel
    ) != batch_module._compute_extract_options_fingerprint(
        "video", mode=MotionMode.AUTO, sort_mode="auto", child_config=anchored
    )


def test_batch_module_line_budget_and_reexports() -> None:
    for name, budget in (
        ("batch.py", 900),
        ("batch_merge.py", 900),
        ("web/job_models.py", 898),
    ):
        line_count = len((_REPO_SRC / name).read_text(encoding="utf-8").splitlines())
        assert line_count <= budget, f"{name} has {line_count} lines (budget {budget})"

    for symbol in (
        "COLLECTION_PROVENANCE_SCHEMA",
        "SUPPORTED_VIDEO_EXTENSIONS",
        "BatchSourceItem",
        "BatchSourceKind",
        "CompletedSourceEntry",
        "discover_batch_items",
        "load_stitch_decisions",
        "merge_collection_documents",
        "_compute_source_fingerprint",
        "_derive_chapter_title",
        "_ascii_slug",
        "_make_child_job_id",
    ):
        assert getattr(batch_module, symbol) is getattr(batch_merge_module, symbol)


class _CountingRecognizer:
    """Deterministic recognizer that counts every VLM batch it is asked to run."""

    def __init__(self) -> None:
        self.call_count = 0

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        del anchor
        self.call_count += 1
        frame_ids = [kf.frame_id for kf in keyframes]
        timestamps = [kf.timestamp_sec for kf in keyframes]
        start = min(timestamps) if timestamps else 0.0
        end = max(timestamps) if timestamps else 0.0
        prov = ProvenanceRef(
            frame_ids=frame_ids,
            timestamp_start=start,
            timestamp_end=end,
            batch_id=batch_id,
        )
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=frame_ids,
            timestamp_start=start,
            timestamp_end=end,
            blocks=[
                DocumentBlock(
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text=f"Section {batch_index + 1}",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_type=BlockType.PARAGRAPH,
                    text=f"Body text for {frame_ids[0]}",
                    provenance=prov,
                ),
            ],
            model_name="mock-phase14-5",
        )


def _make_png(path: Path, label: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (320, 200), (240, 240, 244))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 20, 300, 180], fill=(248, 248, 246), outline=(40, 40, 40), width=2)
    draw.text((36, 40), label, fill=(20, 20, 20))
    image.save(path, format="PNG")
    return path


def _photo_collection(root: Path) -> Path:
    _make_png(root / "01_intro" / "page_1.png", "Intro page")
    _make_png(root / "02_body" / "page_1.png", "Body page")
    return root


def test_batch_extract_model_switch_invalidates_and_same_params_reuse(
    tmp_path: Path,
) -> None:
    collection_dir = _photo_collection(tmp_path / "collection")
    config = _app_config()
    recognizer = _CountingRecognizer()
    pipeline = VideoScribePipeline(
        config, work_root=tmp_path / "work", recognizer=recognizer
    )

    first = pipeline.batch_extract(
        collection_dir,
        collection_id="col_ci",
        generate_report=False,
    )
    assert all(item.status == "done" for item in first.items)
    assert recognizer.call_count > 0
    first_calls = recognizer.call_count

    second = pipeline.batch_extract(
        collection_dir,
        collection_id="col_ci",
        generate_report=False,
    )
    assert all(item.status == "done" for item in second.items)
    assert recognizer.call_count == first_calls  # same params: zero duplicate VLM calls

    pipeline.config.recognition.model = "model-b"
    third = pipeline.batch_extract(
        collection_dir,
        collection_id="col_ci",
        generate_report=False,
    )
    assert all(item.status == "done" for item in third.items)
    assert recognizer.call_count > first_calls  # model switch re-ran recognition

    reused_fingerprints = {item.extract_options_fingerprint for item in second.items}
    refreshed_fingerprints = {item.extract_options_fingerprint for item in third.items}
    assert reused_fingerprints.isdisjoint(refreshed_fingerprints)

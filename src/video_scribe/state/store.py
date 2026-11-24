"""Atomic SQLite checkpoint store with human-inspectable JSON mirrors."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import DetectorCheckpoint, KeyframeRecord, MotionMode

_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_manifest (
    job_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS detector_checkpoint (
    segment_index INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS keyframes (
    frame_id TEXT PRIMARY KEY,
    seq_index INTEGER NOT NULL,
    segment_index INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_keyframes_seq ON keyframes (seq_index);
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    batch_index INTEGER NOT NULL,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_batches_index ON batches (batch_index);
CREATE TABLE IF NOT EXISTS merged_document (
    job_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class StateStoreError(RuntimeError):
    """Raised when persisted state cannot be read back or validated."""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_json_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a uniquely named temp file + atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class JobStore:
    """SQLite-backed job state for a single ``work/<job_id>`` directory.

    Every mutation is an idempotent upsert guarded by an explicit transaction,
    so a crash at any point can be resumed without duplicate VLM calls or
    duplicate keyframe records.
    """

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.keyframes_dir = self.work_dir / "keyframes"
        self.batches_dir = self.work_dir / "batches"
        self.assets_dir = self.work_dir / "assets"
        for directory in (self.keyframes_dir, self.batches_dir, self.assets_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.state_db_path = self.work_dir / "state.db"
        self.manifest_json_path = self.work_dir / "manifest.json"
        self.merged_document_json_path = self.work_dir / "merged_document.json"
        self._lock = threading.RLock()
        self._initialize()

    # ------------------------------------------------------------------ plumbing
    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.state_db_path), timeout=30.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA synchronous = NORMAL")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def close(self) -> None:
        """Connections are opened per operation; provided for API symmetry."""

    def __enter__(self) -> JobStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------ manifest
    def save_manifest(self, manifest: JobManifest) -> None:
        payload = manifest.model_dump_json()
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO job_manifest (job_id, payload, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (manifest.job_id, payload, utc_now_iso()),
                )
            _write_json_atomic(
                self.manifest_json_path,
                manifest.model_dump_json(indent=2),
            )

    def load_manifest(self) -> JobManifest | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM job_manifest ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        try:
            return JobManifest.model_validate_json(row["payload"])
        except Exception as exc:  # pragma: no cover - corrupt state is exceptional
            raise StateStoreError(f"Corrupt job manifest in {self.state_db_path}") from exc

    def update_manifest(self, **changes: Any) -> JobManifest | None:
        with self._lock:
            manifest = self.load_manifest()
            if manifest is None:
                return None
            data = manifest.model_dump()
            data.update(changes)
            data["updated_at"] = utc_now_iso()
            updated = JobManifest.model_validate(data)
            self.save_manifest(updated)
            return updated

    def set_stage(
        self,
        stage: StageName,
        *,
        status: JobStatus | None = None,
        error_message: str | None = None,
    ) -> JobManifest | None:
        changes: dict[str, Any] = {"current_stage": stage}
        if status is not None:
            changes["status"] = status
        changes["error_message"] = error_message
        return self.update_manifest(**changes)

    def mark_segment_completed(
        self,
        segment_index: int,
        *,
        detected_mode: MotionMode | None = None,
        keyframe_count: int | None = None,
    ) -> JobManifest | None:
        with self._lock:
            manifest = self.load_manifest()
            if manifest is None:
                return None
            changes: dict[str, Any] = {
                "last_completed_segment": max(manifest.last_completed_segment, segment_index),
                "current_stage": StageName.EXTRACT_FRAMES,
            }
            if detected_mode is not None:
                changes["detected_mode"] = detected_mode
            if keyframe_count is not None:
                changes["total_keyframes"] = keyframe_count
            return self.update_manifest(**changes)

    # ------------------------------------------------------------------ checkpoint
    def save_detector_checkpoint(
        self,
        checkpoint: DetectorCheckpoint,
        *,
        segment_index: int | None = None,
    ) -> None:
        index = checkpoint.segment_index if segment_index is None else segment_index
        payload = checkpoint.model_dump_json()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO detector_checkpoint (segment_index, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(segment_index) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (int(index), payload, utc_now_iso()),
            )

    def load_detector_checkpoint(
        self,
        *,
        segment_index: int | None = None,
    ) -> DetectorCheckpoint | None:
        with self._connect() as connection:
            if segment_index is None:
                row = connection.execute(
                    "SELECT payload FROM detector_checkpoint "
                    "ORDER BY segment_index DESC LIMIT 1"
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT payload FROM detector_checkpoint WHERE segment_index = ?",
                    (int(segment_index),),
                ).fetchone()
        if row is None:
            return None
        try:
            return DetectorCheckpoint.model_validate_json(row["payload"])
        except Exception as exc:  # pragma: no cover - corrupt state is exceptional
            raise StateStoreError(f"Corrupt detector checkpoint in {self.state_db_path}") from exc

    def load_detector_checkpoint_at_or_before(
        self,
        segment_index: int,
    ) -> DetectorCheckpoint | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM detector_checkpoint "
                "WHERE segment_index <= ? ORDER BY segment_index DESC LIMIT 1",
                (int(segment_index),),
            ).fetchone()
        if row is None:
            return None
        try:
            return DetectorCheckpoint.model_validate_json(row["payload"])
        except Exception as exc:  # pragma: no cover - corrupt state is exceptional
            raise StateStoreError(f"Corrupt detector checkpoint in {self.state_db_path}") from exc

    # ------------------------------------------------------------------ keyframes
    def upsert_keyframe(self, record: KeyframeRecord) -> None:
        self.upsert_keyframes([record])

    def upsert_keyframes(self, records: Iterable[KeyframeRecord]) -> None:
        rows = [
            (
                record.frame_id,
                record.seq_index,
                record.segment_index,
                record.model_dump_json(),
                utc_now_iso(),
            )
            for record in records
        ]
        if not rows:
            return
        with self._lock, self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO keyframes (frame_id, seq_index, segment_index, payload, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(frame_id) DO UPDATE SET
                    seq_index = excluded.seq_index,
                    segment_index = excluded.segment_index,
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                rows,
            )

    def load_keyframes(self) -> list[KeyframeRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM keyframes ORDER BY seq_index ASC"
            ).fetchall()
        records: list[KeyframeRecord] = []
        for row in rows:
            try:
                records.append(KeyframeRecord.model_validate_json(row["payload"]))
            except Exception as exc:  # pragma: no cover - corrupt state is exceptional
                raise StateStoreError("Corrupt keyframe record in state.db") from exc
        return records

    def next_keyframe_seq(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COALESCE(MAX(seq_index), -1) AS last FROM keyframes")
            return int(row.fetchone()["last"]) + 1

    def delete_keyframes_for_segment(self, segment_index: int) -> int:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM keyframes WHERE segment_index = ?",
                (int(segment_index),),
            ).fetchall()
            cursor = connection.execute(
                "DELETE FROM keyframes WHERE segment_index = ?",
                (int(segment_index),),
            )
            deleted = int(cursor.rowcount)
        for row in rows:
            try:
                record = KeyframeRecord.model_validate_json(row["payload"])
            except Exception:  # pragma: no cover - corrupt state is exceptional
                continue
            Path(record.image_path).unlink(missing_ok=True)
        return deleted

    # ------------------------------------------------------------------ batches
    def save_batch(self, result: BatchRecognitionResult) -> None:
        payload = result.model_dump_json()
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO batches (batch_id, batch_index, payload, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET
                        batch_index = excluded.batch_index,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (result.batch_id, result.batch_index, payload, utc_now_iso()),
                )
            mirror = self.batches_dir / f"batch_{result.batch_index:04d}.json"
            _write_json_atomic(mirror, result.model_dump_json(indent=2))
            self._refresh_batch_aggregates()

    def load_batch(self, batch_id: str) -> BatchRecognitionResult | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        if row is None:
            return None
        return BatchRecognitionResult.model_validate_json(row["payload"])

    def load_batches(self) -> list[BatchRecognitionResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM batches ORDER BY batch_index ASC"
            ).fetchall()
        return [BatchRecognitionResult.model_validate_json(row["payload"]) for row in rows]

    def delete_batches_from_index(self, start_index: int) -> int:
        """Drop cached batches whose index is ``>= start_index`` (superseded re-plan).

        Re-running recognition with a different batch size or keyframe set leaves
        stale rows behind; pruning them keeps cost/manifest aggregates and the
        disk cache consistent with the active batch plan.
        """
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT batch_index FROM batches WHERE batch_index >= ?",
                (int(start_index),),
            ).fetchall()
            cursor = connection.execute(
                "DELETE FROM batches WHERE batch_index >= ?",
                (int(start_index),),
            )
            deleted = int(cursor.rowcount)
        for row in rows:
            mirror = self.batches_dir / f"batch_{int(row['batch_index']):04d}.json"
            mirror.unlink(missing_ok=True)
        if deleted:
            self._refresh_batch_aggregates()
        return deleted

    def _refresh_batch_aggregates(self) -> None:
        batches = self.load_batches()
        self.update_manifest(
            completed_batches=len(batches),
            total_batches=len(batches),
            prompt_tokens_total=sum(batch.prompt_tokens for batch in batches),
            completion_tokens_total=sum(batch.completion_tokens for batch in batches),
            cost_usd_total=round(sum(batch.cost_usd for batch in batches), 6),
        )

    # ------------------------------------------------------------------ document
    def save_merged_document(self, document: MergedDocument) -> None:
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO merged_document (job_id, payload, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (document.job_id, document.model_dump_json(), utc_now_iso()),
                )
            _write_json_atomic(
                self.merged_document_json_path,
                document.model_dump_json(indent=2),
            )

    def load_merged_document(self) -> MergedDocument | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM merged_document ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        try:
            return MergedDocument.model_validate_json(row["payload"])
        except Exception as exc:  # pragma: no cover - corrupt state is exceptional
            raise StateStoreError("Corrupt merged document in state.db") from exc

    # ------------------------------------------------------------------ helpers
    def summary(self) -> dict[str, int | float | str]:
        manifest = self.load_manifest()
        with self._connect() as connection:
            keyframe_count = int(
                connection.execute("SELECT COUNT(*) AS c FROM keyframes").fetchone()["c"]
            )
            batch_count = int(
                connection.execute("SELECT COUNT(*) AS c FROM batches").fetchone()["c"]
            )
        return {
            "job_id": manifest.job_id if manifest else "",
            "stage": str(manifest.current_stage) if manifest else "",
            "status": str(manifest.status) if manifest else "",
            "keyframes": keyframe_count,
            "batches": batch_count,
            "cost_usd": manifest.cost_usd_total if manifest else 0.0,
        }

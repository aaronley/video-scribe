"""Atomic SQLite checkpoint store with versioned migrations and JSON mirrors."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import DetectorCheckpoint, KeyframeRecord, MotionMode

SCHEMA_VERSION: int = 2

_BASELINE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS job_manifest (
        job_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS detector_checkpoint (
        segment_index INTEGER PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS keyframes (
        frame_id TEXT PRIMARY KEY,
        seq_index INTEGER NOT NULL,
        segment_index INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS batches (
        batch_id TEXT PRIMARY KEY,
        batch_index INTEGER NOT NULL,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS merged_document (
        job_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )
    """,
)

_BASELINE_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_keyframes_seq ON keyframes (seq_index)",
    "CREATE INDEX IF NOT EXISTS idx_batches_index ON batches (batch_index)",
)

# Process-wide per-path init locks: two threads opening the same v0 database must
# serialize the WAL switch (SQLite upgrades a shared lock to exclusive and can
# return SQLITE_BUSY without honouring the full busy_timeout on Windows).
_INIT_LOCKS_GUARD = threading.Lock()
_INIT_LOCKS: dict[str, threading.RLock] = {}

_LOCK_RETRY_ATTEMPTS = 8
_LOCK_RETRY_BASE_DELAY = 0.02
_LOCK_RETRY_MAX_DELAY = 2.0


def _is_lock_contention(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _lock_retry_delay(attempt: int) -> float:
    """Exponential backoff with jitter, capped near two seconds."""
    delay = min(_LOCK_RETRY_BASE_DELAY * (1.6**attempt), _LOCK_RETRY_MAX_DELAY)
    return delay * (0.75 + random.random() * 0.5)


def _ensure_wal_mode(connection: sqlite3.Connection) -> None:
    """Switch to WAL only when needed, retrying transient cross-process locks."""
    row = connection.execute("PRAGMA journal_mode").fetchone()
    if row is not None and str(row[0]).strip().lower() == "wal":
        return
    for attempt in range(_LOCK_RETRY_ATTEMPTS):
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if attempt >= _LOCK_RETRY_ATTEMPTS - 1 or not _is_lock_contention(exc):
                raise
            time.sleep(_lock_retry_delay(attempt))


class StateStoreError(RuntimeError):
    """Raised when persisted state cannot be read back or validated."""


@dataclass(frozen=True, slots=True)
class SchemaMigration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


def _apply_baseline_core_tables(connection: sqlite3.Connection) -> None:
    """v1: create the five core tables, their indexes, and the audit table."""
    for statement in _BASELINE_DDL:
        connection.execute(statement)
    for statement in _BASELINE_INDEXES:
        connection.execute(statement)


def _apply_batches_cache_fingerprint(connection: sqlite3.Connection) -> None:
    """v2: add ``batches.cache_fingerprint`` and its lookup index idempotently."""
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(batches)").fetchall()
    }
    if "cache_fingerprint" not in columns:
        connection.execute("ALTER TABLE batches ADD COLUMN cache_fingerprint TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_batches_fingerprint "
        "ON batches (cache_fingerprint)"
    )


MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=1,
        name="baseline_core_tables",
        apply=_apply_baseline_core_tables,
    ),
    SchemaMigration(
        version=2,
        name="batches_cache_fingerprint",
        apply=_apply_batches_cache_fingerprint,
    ),
)

PayloadMigrator = Callable[[dict[str, Any]], dict[str, Any]]
_PAYLOAD_MIGRATORS: dict[str, tuple[PayloadMigrator, ...]] = {
    "job_manifest": (),
    "detector_checkpoint": (),
    "keyframes": (),
    "batches": (),
    "merged_document": (),
}

_ModelT = TypeVar("_ModelT", bound=BaseModel)


def migrate_table_payload(table_name: str, payload_json: str) -> dict[str, Any]:
    """Apply any registered payload migrators for ``table_name`` in order."""
    payload: dict[str, Any] = json.loads(payload_json)
    for migrator in _PAYLOAD_MIGRATORS.get(table_name) or ():
        payload = migrator(payload)
    return payload


def _load_payload(  # noqa: UP047 - PEP 695 syntax is unavailable on Python 3.11
    model: type[_ModelT], table_name: str, payload_json: str
) -> _ModelT:
    """Validate a row payload, using the zero-cost fast path without migrators."""
    if not _PAYLOAD_MIGRATORS.get(table_name):
        return model.model_validate_json(payload_json)
    return model.model_validate(migrate_table_payload(table_name, payload_json))


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _unlink_missing(path: Path) -> None:
    path.unlink(missing_ok=True)


def _write_json_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a uniquely named temp file + atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(slots=True)
class _SessionState:
    """Per-thread connection, savepoint, and deferred mirror-write state."""

    conn: sqlite3.Connection | None = None
    depth: int = 0
    savepoint_seq: int = 0
    in_tx: bool = False
    post_commit: list[Callable[[], None]] = field(default_factory=list)
    enter_stack: list[Any] = field(default_factory=list)


class JobStore:
    """SQLite-backed job state for a single ``work/<job_id>`` directory.

    Every mutation is an idempotent upsert guarded by an explicit transaction,
    so a crash at any point can be resumed without duplicate VLM calls or
    duplicate keyframe records. Connections are cached per thread for the
    duration of ``session()``, keeping nested writes cheap while still closing
    every handle before a bare call returns (Windows file-handle safety).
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
        self._thread_local = threading.local()
        self._initialize()

    # ------------------------------------------------------------------ plumbing
    def _thread_state(self) -> _SessionState:
        state = getattr(self._thread_local, "state", None)
        if state is None:
            state = _SessionState()
            self._thread_local.state = state
        return state

    def _open_connection(self, *, set_wal: bool = False) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(self.state_db_path), timeout=30.0, isolation_level=None
        )
        # Any PRAGMA/WAL failure must close the handle: a leaked handle blocks
        # renames and deletes on Windows (WinError 32).
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            if set_wal:
                _ensure_wal_mode(connection)
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            connection.close()
            raise
        return connection

    def _path_init_lock(self) -> threading.RLock:
        key = os.path.normcase(str(self.state_db_path.resolve()))
        with _INIT_LOCKS_GUARD:
            lock = _INIT_LOCKS.get(key)
            if lock is None:
                lock = threading.RLock()
                _INIT_LOCKS[key] = lock
            return lock

    def _initialize(self) -> None:
        # Lock order is always _INIT_LOCKS_GUARD -> path lock -> self._lock.
        with self._path_init_lock(), self._lock:
            connection = self._open_connection(set_wal=True)
            try:
                self._migrate(connection)
            finally:
                connection.close()

    @staticmethod
    def _read_user_version(connection: sqlite3.Connection) -> int:
        row = connection.execute("PRAGMA user_version").fetchone()
        return int(row[0])

    def _validate_version(self, current: int) -> None:
        if current > SCHEMA_VERSION:
            raise StateStoreError(
                f"Database {SCHEMA_VERSION=} is older than the file's "
                f"user_version={current}; upgrade video-scribe to open it"
            )
        if current < 0:
            raise StateStoreError(f"Illegal user_version={current} in state database")

    def _acquire_migration_lock(self, connection: sqlite3.Connection) -> None:
        """Take the migration write lock, retrying transient lock contention."""
        for attempt in range(_LOCK_RETRY_ATTEMPTS):
            try:
                connection.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.Error as exc:
                retryable = (
                    isinstance(exc, sqlite3.OperationalError)
                    and _is_lock_contention(exc)
                    and attempt < _LOCK_RETRY_ATTEMPTS - 1
                )
                if not retryable:
                    raise StateStoreError(
                        f"Could not acquire a migration lock on {self.state_db_path}"
                    ) from exc
                time.sleep(_lock_retry_delay(attempt))

    def _migrate(self, connection: sqlite3.Connection) -> None:
        current = self._read_user_version(connection)
        self._validate_version(current)
        if current == SCHEMA_VERSION:
            return
        self._acquire_migration_lock(connection)
        try:
            current = self._read_user_version(connection)
            self._validate_version(current)
            for migration in MIGRATIONS:
                if migration.version <= current:
                    continue
                migration.apply(connection)
                connection.execute(
                    "INSERT OR REPLACE INTO schema_migrations "
                    "(version, name, applied_at) VALUES (?, ?, ?)",
                    (int(migration.version), migration.name, utc_now_iso()),
                )
                connection.execute(f"PRAGMA user_version = {int(migration.version)}")
            connection.execute("COMMIT")
        except BaseException as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - rollback is best effort
                pass
            if isinstance(exc, StateStoreError):
                raise
            raise StateStoreError(
                f"Schema migration failed for {self.state_db_path}: {exc}"
            ) from exc

    def schema_version(self) -> int:
        """Return the database's current ``PRAGMA user_version``."""
        with self._connect() as connection:
            return self._read_user_version(connection)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection, reusing this thread's session or a fresh one."""
        state = self._thread_state()
        if state.conn is not None:
            savepoint = f"vs_sp_{state.savepoint_seq}"
            state.savepoint_seq += 1
            state.depth += 1
            mark = len(state.post_commit)
            connection = state.conn
            connection.execute(f"SAVEPOINT {savepoint}")
            try:
                yield connection
            except BaseException:
                del state.post_commit[mark:]
                connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                connection.execute(f"RELEASE SAVEPOINT {savepoint}")
                raise
            else:
                connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            finally:
                state.depth -= 1
            return

        connection = self._open_connection()
        state.conn = connection
        state.depth = 1
        state.savepoint_seq = 0
        state.in_tx = True
        state.post_commit = []
        try:
            connection.execute("BEGIN")
            yield connection
        except BaseException:
            state.post_commit = []
            if state.in_tx:
                state.in_tx = False
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover - rollback is best effort
                    pass
            raise
        else:
            if state.in_tx:
                state.in_tx = False
                connection.execute("COMMIT")
            callbacks = state.post_commit
            state.post_commit = []
            for callback in callbacks:
                callback()
        finally:
            try:
                connection.close()
            finally:
                state.conn = None
                state.depth = 0
                state.savepoint_seq = 0
                state.in_tx = False
                state.post_commit = []

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """Open a reentrant transaction scope for compound read/write work."""
        with self._connect() as connection:
            yield connection

    def _defer_post_commit(self, callback: Callable[[], None]) -> None:
        state = self._thread_state()
        if state.conn is None:  # pragma: no cover - always called inside a scope
            callback()
            return
        state.post_commit.append(callback)

    def close(self) -> None:
        """Close any connection still held by this thread (idempotent)."""
        state = getattr(self._thread_local, "state", None)
        if state is None or state.conn is None:
            return
        connection = state.conn
        try:
            if state.in_tx:
                connection.execute("ROLLBACK")
        except sqlite3.Error:  # pragma: no cover - close is best effort
            pass
        finally:
            state.in_tx = False
            state.post_commit = []
            state.enter_stack.clear()
            state.conn = None
            state.depth = 0
            connection.close()

    def __enter__(self) -> JobStore:
        scope = self.session()
        scope.__enter__()
        self._thread_state().enter_stack.append(scope)
        return self

    def __exit__(self, *exc_info: object) -> None:
        state = self._thread_state()
        if not state.enter_stack:
            self.close()
            return
        scope = state.enter_stack.pop()
        exc_type, exc, tb = (tuple(exc_info) + (None, None, None))[:3]
        scope.__exit__(exc_type, exc, tb)

    # ------------------------------------------------------------------ manifest
    def save_manifest(self, manifest: JobManifest) -> None:
        payload = manifest.model_dump_json()
        mirror_text = manifest.model_dump_json(indent=2)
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
                self._defer_post_commit(
                    lambda: _write_json_atomic(self.manifest_json_path, mirror_text)
                )

    def load_manifest(self) -> JobManifest | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM job_manifest ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        try:
            return _load_payload(JobManifest, "job_manifest", row["payload"])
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
            return _load_payload(DetectorCheckpoint, "detector_checkpoint", row["payload"])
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
            return _load_payload(DetectorCheckpoint, "detector_checkpoint", row["payload"])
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
                records.append(_load_payload(KeyframeRecord, "keyframes", row["payload"]))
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
                record = _load_payload(KeyframeRecord, "keyframes", row["payload"])
            except Exception:  # pragma: no cover - corrupt state is exceptional
                continue
            Path(record.image_path).unlink(missing_ok=True)
        return deleted

    # ------------------------------------------------------------------ batches
    def save_batch(self, result: BatchRecognitionResult) -> None:
        payload = result.model_dump_json()
        mirror_text = result.model_dump_json(indent=2)
        mirror = self.batches_dir / f"batch_{result.batch_index:04d}.json"
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO batches
                        (batch_id, batch_index, payload, cache_fingerprint, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET
                        batch_index = excluded.batch_index,
                        payload = excluded.payload,
                        cache_fingerprint = excluded.cache_fingerprint,
                        updated_at = excluded.updated_at
                    """,
                    (
                        result.batch_id,
                        result.batch_index,
                        payload,
                        result.cache_fingerprint,
                        utc_now_iso(),
                    ),
                )
                self._defer_post_commit(
                    lambda: _write_json_atomic(mirror, mirror_text)
                )
                self._refresh_batch_aggregates()

    def _decode_batch(self, row: sqlite3.Row) -> BatchRecognitionResult:
        try:
            batch = _load_payload(BatchRecognitionResult, "batches", row["payload"])
        except Exception as exc:  # pragma: no cover - corrupt state is exceptional
            raise StateStoreError("Corrupt batch record in state.db") from exc
        column_value = row["cache_fingerprint"]
        if batch.cache_fingerprint is None and column_value:
            batch = batch.model_copy(update={"cache_fingerprint": str(column_value)})
        return batch

    def load_batch(self, batch_id: str) -> BatchRecognitionResult | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload, cache_fingerprint FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        if row is None:
            return None
        return self._decode_batch(row)

    def load_batches(self) -> list[BatchRecognitionResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT payload, cache_fingerprint FROM batches ORDER BY batch_index ASC"
            ).fetchall()
        return [self._decode_batch(row) for row in rows]

    def delete_batches_from_index(self, start_index: int) -> int:
        """Drop cached batches whose index is ``>= start_index`` (superseded re-plan).

        Re-running recognition with a different batch size or keyframe set leaves
        stale rows behind; pruning them keeps cost/manifest aggregates and the
        disk cache consistent with the active batch plan.
        """
        with self._lock:
            with self._connect() as connection:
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
                    self._defer_post_commit(partial(_unlink_missing, mirror))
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
        mirror_text = document.model_dump_json(indent=2)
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
                self._defer_post_commit(
                    lambda: _write_json_atomic(
                        self.merged_document_json_path, mirror_text
                    )
                )

    def load_merged_document(self) -> MergedDocument | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM merged_document ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        try:
            return _load_payload(MergedDocument, "merged_document", row["payload"])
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

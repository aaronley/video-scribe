"""Atomic SQLite checkpoint store with versioned migrations and JSON mirrors."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from video_scribe.privacy.models import TaskRequestBudget

from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument, NormBBox
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedRequest,
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
    ValidationEvidence,
    ValidationResult,
)
from video_scribe.schemas.video import DetectorCheckpoint, KeyframeRecord, MotionMode

SCHEMA_VERSION: int = 7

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


_PRIVACY_TABLE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS privacy_jobs (
        job_id TEXT PRIMARY KEY,
        privacy_mode TEXT NOT NULL CHECK (privacy_mode IN ('standard', 'strict', 'offline')),
        state TEXT NOT NULL,
        source_classification TEXT NOT NULL,
        policy_fingerprint TEXT NOT NULL,
        policy_snapshot_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_authorizations (
        authorization_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        source_classification TEXT NOT NULL,
        grantor_role TEXT NOT NULL CHECK (grantor_role IN ('owner', 'org_admin', 'user_confirmed')),
        payload_json TEXT NOT NULL,
        issued_at_utc TEXT NOT NULL,
        expires_at_utc TEXT NOT NULL,
        revoked_at_utc TEXT,
        FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_artifact_refs (
        artifact_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        frame_id TEXT,
        zone TEXT NOT NULL CHECK (zone IN ('Z0', 'Z1', 'Z2')),
        content_type TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        policy_fingerprint TEXT NOT NULL,
        transform_id TEXT,
        rel_path TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_findings (
        finding_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        frame_id TEXT,
        category TEXT NOT NULL,
        confidence REAL,
        detector_id TEXT NOT NULL,
        detector_version TEXT NOT NULL,
        bbox_json TEXT,
        text_span_json TEXT,
        policy_reason TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_validations (
        validation_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('ALLOW', 'REVIEW', 'LOCAL_ONLY', 'BLOCK')),
        policy_fingerprint TEXT NOT NULL,
        request_sha256 TEXT NOT NULL,
        reason_codes_json TEXT NOT NULL,
        validator_version TEXT NOT NULL,
        checked_at_utc TEXT NOT NULL,
        FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_approvals (
        approval_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        purpose TEXT NOT NULL,
        destination_id TEXT NOT NULL,
        model_id TEXT NOT NULL,
        request_sha256 TEXT NOT NULL,
        policy_fingerprint TEXT NOT NULL,
        authorization_id TEXT NOT NULL,
        validation_id TEXT NOT NULL,
        dispatch_state TEXT NOT NULL DEFAULT 'ISSUED'
            CHECK (dispatch_state IN (
                'ISSUED', 'DISPATCHING', 'COMMITTED', 'UNKNOWN_REQUEST_OUTCOME',
                'DENIED', 'REVOKED', 'EXPIRED'
            )),
        issued_at_utc TEXT NOT NULL,
        expires_at_utc TEXT NOT NULL,
        consumed_at_utc TEXT,
        mac_hex TEXT NOT NULL,
        FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE,
        FOREIGN KEY (authorization_id) REFERENCES privacy_authorizations(authorization_id),
        FOREIGN KEY (validation_id) REFERENCES privacy_validations(validation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_audit_events (
        event_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK (event_type IN (
            'INSPECT', 'VALIDATE', 'APPROVE', 'DISPATCH', 'COMMITTED',
            'DENY', 'REVOKE', 'RESTORE', 'UNKNOWN_REQUEST_OUTCOME',
            'EXPIRE', 'CLEANUP'
        )),
        decision TEXT,
        purpose TEXT,
        destination_id TEXT,
        policy_fingerprint TEXT NOT NULL,
        request_sha256 TEXT,
        approval_id TEXT,
        reason_codes_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
    )
    """,
)

_PRIVACY_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_privacy_auth_job "
    "ON privacy_authorizations (job_id)",
    "CREATE INDEX IF NOT EXISTS idx_privacy_artifacts_job "
    "ON privacy_artifact_refs (job_id)",
    "CREATE INDEX IF NOT EXISTS idx_privacy_findings_job_frame "
    "ON privacy_findings (job_id, frame_id)",
    "CREATE INDEX IF NOT EXISTS idx_privacy_approvals_job_hash "
    "ON privacy_approvals (job_id, request_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_privacy_audit_job_time "
    "ON privacy_audit_events (job_id, created_at_utc)",
)


def _apply_privacy_shield_tables(connection: sqlite3.Connection) -> None:
    """v3: create the seven Privacy Shield tables and their five indexes."""
    for statement in _PRIVACY_TABLE_DDL:
        connection.execute(statement)
    for statement in _PRIVACY_INDEXES:
        connection.execute(statement)


def _apply_privacy_p2_regions_and_boxes(connection: sqlite3.Connection) -> None:
    """v4: persist unreadable_regions and manual_boxes_sha256 for P2 PR-009 and TOCTOU safety."""
    artifact_cols = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(privacy_artifact_refs)").fetchall()
    }
    if "unreadable_regions_json" not in artifact_cols:
        connection.execute(
            "ALTER TABLE privacy_artifact_refs "
            "ADD COLUMN unreadable_regions_json TEXT NOT NULL DEFAULT '[]'"
        )
    if "manual_boxes_sha256" not in artifact_cols:
        connection.execute(
            "ALTER TABLE privacy_artifact_refs "
            "ADD COLUMN manual_boxes_sha256 TEXT NOT NULL DEFAULT ''"
        )

    job_cols = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(privacy_jobs)").fetchall()
    }
    if "manual_boxes_json" not in job_cols:
        connection.execute(
            "ALTER TABLE privacy_jobs "
            "ADD COLUMN manual_boxes_json TEXT NOT NULL DEFAULT '[]'"
        )
    if "manual_boxes_sha256" not in job_cols:
        connection.execute(
            "ALTER TABLE privacy_jobs "
            "ADD COLUMN manual_boxes_sha256 TEXT NOT NULL DEFAULT ''"
        )


def _apply_privacy_p3_mapping_version(connection: sqlite3.Connection) -> None:
    """v5: pin monotonic pseudonymization mapping_version on privacy_jobs (anti-rollback)."""
    job_cols = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(privacy_jobs)").fetchall()
    }
    if "mapping_version" not in job_cols:
        connection.execute(
            "ALTER TABLE privacy_jobs "
            "ADD COLUMN mapping_version INTEGER NOT NULL DEFAULT 0"
        )


def _apply_privacy_p4_audit_lifecycle_events(connection: sqlite3.Connection) -> None:
    """v6: allow EXPIRE/CLEANUP audit events via a transactional table rebuild."""
    connection.execute(
        """
        CREATE TABLE privacy_audit_events_v6 (
            event_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            event_type TEXT NOT NULL CHECK (event_type IN (
                'INSPECT', 'VALIDATE', 'APPROVE', 'DISPATCH', 'COMMITTED',
                'DENY', 'REVOKE', 'RESTORE', 'UNKNOWN_REQUEST_OUTCOME',
                'EXPIRE', 'CLEANUP'
            )),
            decision TEXT,
            purpose TEXT,
            destination_id TEXT,
            policy_fingerprint TEXT NOT NULL,
            request_sha256 TEXT,
            approval_id TEXT,
            reason_codes_json TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        "INSERT INTO privacy_audit_events_v6 "
        "(event_id, job_id, event_type, decision, purpose, destination_id, "
        " policy_fingerprint, request_sha256, approval_id, reason_codes_json, "
        " created_at_utc) "
        "SELECT event_id, job_id, event_type, decision, purpose, destination_id, "
        " policy_fingerprint, request_sha256, approval_id, reason_codes_json, "
        " created_at_utc FROM privacy_audit_events"
    )
    connection.execute("DROP TABLE privacy_audit_events")
    connection.execute(
        "ALTER TABLE privacy_audit_events_v6 RENAME TO privacy_audit_events"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_privacy_audit_job_time "
        "ON privacy_audit_events (job_id, created_at_utc)"
    )
    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise StateStoreError("privacy_audit_events rebuild violated a foreign key")


def _apply_privacy_h7_disclosure_state(connection: sqlite3.Connection) -> None:
    """v7: cumulative disclosure ledger for FR-05 and persisted validation evidence."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS privacy_disclosure_state (
            job_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            processing_profile TEXT NOT NULL,
            payload_profile TEXT NOT NULL,
            policy_fingerprint TEXT NOT NULL,
            requests_sent INTEGER NOT NULL DEFAULT 0,
            blocks_sent INTEGER NOT NULL DEFAULT 0,
            chars_sent INTEGER NOT NULL DEFAULT 0,
            tokens_est_sent INTEGER NOT NULL DEFAULT 0,
            disclosed_block_ids_json TEXT NOT NULL DEFAULT '[]',
            reserved_requests INTEGER NOT NULL DEFAULT 0,
            reserved_blocks INTEGER NOT NULL DEFAULT 0,
            reserved_chars INTEGER NOT NULL DEFAULT 0,
            reserved_tokens_est INTEGER NOT NULL DEFAULT 0,
            reserved_block_ids_json TEXT NOT NULL DEFAULT '[]',
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (job_id, task_id)
        )
        """
    )
    _ensure_privacy_h7_columns(connection)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS privacy_dispatch_reservations (
            approval_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            block_ids_json TEXT NOT NULL DEFAULT '[]',
            chars_delta INTEGER NOT NULL DEFAULT 0,
            tokens_est_delta INTEGER NOT NULL DEFAULT 0,
            created_at_utc TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_privacy_reservations_job "
        "ON privacy_dispatch_reservations (job_id)"
    )


def _ensure_privacy_h7_columns(connection: sqlite3.Connection) -> None:
    """Idempotently add v7 columns for databases migrated before they existed."""
    disclosure_columns = {
        str(row["name"])
        for row in connection.execute(
            "PRAGMA table_info(privacy_disclosure_state)"
        ).fetchall()
    }
    for column, ddl in (
        ("reserved_requests", "INTEGER NOT NULL DEFAULT 0"),
        ("reserved_blocks", "INTEGER NOT NULL DEFAULT 0"),
        ("reserved_chars", "INTEGER NOT NULL DEFAULT 0"),
        ("reserved_tokens_est", "INTEGER NOT NULL DEFAULT 0"),
        ("reserved_block_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if column not in disclosure_columns:
            connection.execute(
                f"ALTER TABLE privacy_disclosure_state ADD COLUMN {column} {ddl}"
            )
    columns = {
        str(row["name"])
        for row in connection.execute("PRAGMA table_info(privacy_validations)").fetchall()
    }
    if "evidence_json" not in columns:
        connection.execute(
            "ALTER TABLE privacy_validations ADD COLUMN evidence_json TEXT"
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
    SchemaMigration(
        version=3,
        name="privacy_shield_tables",
        apply=_apply_privacy_shield_tables,
    ),
    SchemaMigration(
        version=4,
        name="privacy_p2_regions_and_boxes",
        apply=_apply_privacy_p2_regions_and_boxes,
    ),
    SchemaMigration(
        version=5,
        name="privacy_p3_mapping_version",
        apply=_apply_privacy_p3_mapping_version,
    ),
    SchemaMigration(
        version=6,
        name="privacy_p4_audit_lifecycle_events",
        apply=_apply_privacy_p4_audit_lifecycle_events,
    ),
    SchemaMigration(
        version=7,
        name="privacy_h7_disclosure_state",
        apply=_apply_privacy_h7_disclosure_state,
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


def _parse_utc(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp (``Z``, microseconds, offsets) into UTC."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_reason_codes(value: Any) -> list[ReasonCode | str]:
    """Decode stored reason codes, preserving free-form retention tags."""
    try:
        raw = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    codes: list[ReasonCode | str] = []
    for item in raw:
        try:
            codes.append(ReasonCode(str(item)))
        except ValueError:
            codes.append(str(item))
    return codes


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
    immediate_tx: bool = False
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
            _apply_privacy_h7_disclosure_state(connection)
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
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Yield a connection, reusing this thread's session or a fresh one.

        ``immediate=True`` requests a real ``BEGIN IMMEDIATE`` write lock for a
        fresh connection. Reusing an existing transaction cannot upgrade a
        deferred read transaction safely, so callers that need an immediate
        boundary must either already hold one or open a dedicated connection.
        """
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
        state.immediate_tx = bool(immediate)
        state.post_commit = []
        try:
            if immediate:
                self._begin_immediate(connection)
            else:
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
                state.immediate_tx = False
                state.post_commit = []

    @contextmanager
    def session(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Open a reentrant transaction scope for compound read/write work."""
        with self._connect(immediate=immediate) as connection:
            yield connection

    def _begin_immediate(self, connection: sqlite3.Connection) -> None:
        for attempt in range(_LOCK_RETRY_ATTEMPTS):
            try:
                connection.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                if (
                    not _is_lock_contention(exc)
                    or attempt == _LOCK_RETRY_ATTEMPTS - 1
                ):
                    raise
                time.sleep(_lock_retry_delay(attempt))

    @contextmanager
    def _immediate_scope(self) -> Iterator[sqlite3.Connection]:
        """Reuse this thread's immediate write transaction or open a dedicated one."""
        state = self._thread_state()
        if state.conn is not None and state.immediate_tx:
            with self._connect() as connection:
                yield connection
            return
        connection = self._open_connection()
        try:
            self._begin_immediate(connection)
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - rollback is best effort
                pass
            raise
        finally:
            connection.close()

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
        # ADR-06: never persist a full/restored local view into state.db or the mirror.
        privacy_view = document.privacy_view
        if privacy_view is not None and (
            privacy_view.view_kind == "local_full" or privacy_view.restored
        ):
            raise ValueError(
                "refusing to persist local_full/restored privacy view; "
                "only sanitized views may be written to state.db"
            )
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

    # ------------------------------------------------------------------ privacy
    def upsert_privacy_job(
        self,
        job_id: str,
        *,
        privacy_mode: PrivacyMode | str,
        state: str,
        source_classification: SourceClassification | str,
        policy_fingerprint: str,
        policy_snapshot: dict[str, Any] | str | None = None,
    ) -> None:
        mode = privacy_mode.value if isinstance(privacy_mode, PrivacyMode) else str(privacy_mode)
        classification = (
            source_classification.value
            if isinstance(source_classification, SourceClassification)
            else str(source_classification)
        )
        if isinstance(policy_snapshot, str):
            snapshot_json = policy_snapshot
        else:
            snapshot_json = json.dumps(
                policy_snapshot or {}, sort_keys=True, separators=(",", ":")
            )
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_jobs
                    (job_id, privacy_mode, state, source_classification,
                     policy_fingerprint, policy_snapshot_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    privacy_mode = excluded.privacy_mode,
                    state = excluded.state,
                    source_classification = excluded.source_classification,
                    policy_fingerprint = excluded.policy_fingerprint,
                    policy_snapshot_json = excluded.policy_snapshot_json,
                    updated_at = excluded.updated_at
                """,
                (
                    job_id,
                    mode,
                    str(state),
                    classification,
                    policy_fingerprint,
                    snapshot_json,
                    utc_now_iso(),
                ),
            )

    def load_privacy_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM privacy_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        try:
            record["policy_snapshot"] = json.loads(record.pop("policy_snapshot_json"))
        except (TypeError, ValueError):
            record["policy_snapshot"] = {}
            record.pop("policy_snapshot_json", None)
        raw_boxes = record.get("manual_boxes_json")
        try:
            parsed_boxes = json.loads(str(raw_boxes)) if raw_boxes else []
            record["manual_boxes"] = parsed_boxes if isinstance(parsed_boxes, list) else []
        except (TypeError, ValueError):
            record["manual_boxes"] = []
        return record

    def get_privacy_mapping_version(self, job_id: str) -> int:
        """Return the pinned monotonic mapping_version for ``job_id`` (0 if unset)."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT mapping_version FROM privacy_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            return 0
        return int(row["mapping_version"] or 0)

    def advance_privacy_mapping_version(self, job_id: str, version: int) -> int:
        """Atomically advance ``privacy_jobs.mapping_version`` strictly monotonically."""
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError("mapping_version must be an integer >= 1")
        target = int(version)
        if target < 1:
            raise ValueError("mapping_version must be >= 1")
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT mapping_version FROM privacy_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"cannot advance mapping_version: privacy_jobs row missing for {job_id!r}"
                )
            current = int(row["mapping_version"] or 0)
            if target <= current:
                raise ValueError(
                    f"mapping_version rollback rejected for {job_id!r}: "
                    f"{target} <= current {current}"
                )
            connection.execute(
                "UPDATE privacy_jobs SET mapping_version = ?, updated_at = ? WHERE job_id = ?",
                (target, utc_now_iso(), job_id),
            )
        return target

    def save_privacy_manual_boxes(
        self,
        job_id: str,
        boxes: Sequence[Any],
        *,
        validate_frame_ids: bool = True,
    ) -> tuple[str, bool]:
        """Atomically persist manual redaction boxes; invalidate Z1/auth/approvals on change."""
        from video_scribe.config import PrivacyConfig
        from video_scribe.privacy.models import ManualRedactionBox, compute_manual_boxes_sha256

        if len(boxes) > 256:
            raise ValueError("manual_boxes cannot exceed 256 entries per job")

        coerced: list[ManualRedactionBox] = []
        for item in boxes:
            if isinstance(item, ManualRedactionBox):
                coerced.append(item)
            elif isinstance(item, dict):
                raw_bbox = item.get("bbox_norm") or item.get("bbox")
                if raw_bbox is None and all(k in item for k in ("x1", "y1", "x2", "y2")):
                    raw_bbox = {k: item[k] for k in ("x1", "y1", "x2", "y2")}
                if raw_bbox is None:
                    raise ValueError("manual redaction box requires bbox_norm")
                if isinstance(raw_bbox, NormBBox):
                    bbox = raw_bbox
                elif isinstance(raw_bbox, dict):
                    bbox = NormBBox.model_validate(raw_bbox)
                else:
                    coords = [float(v) for v in raw_bbox]
                    if len(coords) != 4:
                        raise ValueError("bbox_norm must contain 4 coordinates")
                    bbox = NormBBox(x1=coords[0], y1=coords[1], x2=coords[2], y2=coords[3])
                coerced.append(
                    ManualRedactionBox(
                        bbox_norm=bbox,
                        category=MarkCategory(str(item.get("category") or MarkCategory.VIS_TEXT)),
                        frame_id=str(item["frame_id"]).strip()
                        if item.get("frame_id") is not None and str(item["frame_id"]).strip()
                        else None,
                        label=str(item.get("label") or ""),
                    )
                )
            else:
                raise ValueError(
                    f"manual_boxes items must be mappings or ManualRedactionBox, "
                    f"got {type(item).__name__}"
                )

        if validate_frame_ids:
            known_frames = {
                str(getattr(kf, "frame_id", "") or "")
                for kf in self.load_keyframes()
                if getattr(kf, "frame_id", None)
            }
            if known_frames:
                for box in coerced:
                    if box.frame_id is not None and box.frame_id not in known_frames:
                        raise ValueError(f"unknown frame_id in manual_boxes: {box.frame_id!r}")

        new_sha = compute_manual_boxes_sha256(coerced)
        serialized = json.dumps(
            [
                {
                    "bbox_norm": [
                        float(box.bbox_norm.x1),
                        float(box.bbox_norm.y1),
                        float(box.bbox_norm.x2),
                        float(box.bbox_norm.y2),
                    ],
                    "category": box.category.value,
                    "frame_id": box.frame_id,
                    "label": box.label,
                }
                for box in coerced
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        now = utc_now_iso()
        changed = False
        with self._lock, self._connect() as connection:
            existing_row = connection.execute(
                "SELECT manual_boxes_sha256 FROM privacy_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if existing_row is None:
                default_cfg = PrivacyConfig.strict_default()
                default_snapshot = json.dumps(
                    default_cfg.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                import hashlib

                default_fp = hashlib.sha256(default_snapshot.encode("utf-8")).hexdigest()
                connection.execute(
                    """
                    INSERT INTO privacy_jobs
                        (job_id, privacy_mode, state, source_classification,
                         policy_fingerprint, policy_snapshot_json, updated_at,
                         manual_boxes_json, manual_boxes_sha256)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        default_cfg.mode.value,
                        "LOCAL_PREPARING",
                        SourceClassification.UNKNOWN.value,
                        default_fp,
                        default_snapshot,
                        now,
                        serialized,
                        new_sha,
                    ),
                )
                changed = bool(coerced)
            else:
                prev_sha = str(existing_row["manual_boxes_sha256"] or "")
                empty_sha = compute_manual_boxes_sha256(())
                normalized_prev = prev_sha or empty_sha
                changed = normalized_prev != new_sha
                if changed:
                    connection.execute(
                        "UPDATE privacy_jobs SET manual_boxes_json = ?, "
                        "manual_boxes_sha256 = ?, state = 'LOCAL_PREPARING', updated_at = ? "
                        "WHERE job_id = ?",
                        (serialized, new_sha, now, job_id),
                    )
                    connection.execute(
                        "DELETE FROM privacy_artifact_refs WHERE job_id = ? AND zone = 'Z1'",
                        (job_id,),
                    )
                    auth_rows = connection.execute(
                        "SELECT authorization_id, payload_json FROM privacy_authorizations "
                        "WHERE job_id = ? AND revoked_at_utc IS NULL",
                        (job_id,),
                    ).fetchall()
                    for arow in auth_rows:
                        auth_id = str(arow["authorization_id"])
                        try:
                            rec = AuthorizationRecord.model_validate_json(
                                str(arow["payload_json"])
                            )
                            updated_json = rec.model_copy(
                                update={"revoked_at_utc": now}
                            ).model_dump_json()
                        except Exception:
                            updated_json = str(arow["payload_json"])
                        connection.execute(
                            "UPDATE privacy_authorizations "
                            "SET revoked_at_utc = ?, payload_json = ? "
                            "WHERE authorization_id = ?",
                            (now, updated_json, auth_id),
                        )
                    connection.execute(
                        "UPDATE privacy_approvals SET dispatch_state = 'REVOKED' "
                        "WHERE job_id = ? AND dispatch_state IN ('ISSUED', 'DISPATCHING')",
                        (job_id,),
                    )
                else:
                    connection.execute(
                        "UPDATE privacy_jobs SET manual_boxes_json = ?, "
                        "manual_boxes_sha256 = ?, updated_at = ? WHERE job_id = ?",
                        (serialized, new_sha, now, job_id),
                    )
        return new_sha, changed

    def load_privacy_manual_boxes(self, job_id: str) -> tuple[tuple[Any, ...], str]:
        """Return persisted ``(ManualRedactionBox tuple, canonical_sha256)`` for ``job_id``."""
        from video_scribe.privacy.models import ManualRedactionBox, compute_manual_boxes_sha256

        with self._connect() as connection:
            row = connection.execute(
                "SELECT manual_boxes_json, manual_boxes_sha256 FROM privacy_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            return (), compute_manual_boxes_sha256(())
        raw_json = str(row["manual_boxes_json"] or "[]")
        try:
            parsed = json.loads(raw_json)
        except ValueError:
            parsed = []
        boxes: list[ManualRedactionBox] = []
        if isinstance(parsed, list):
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                coords = entry.get("bbox_norm")
                if not isinstance(coords, list) or len(coords) != 4:
                    continue
                try:
                    bbox = NormBBox(
                        x1=float(coords[0]),
                        y1=float(coords[1]),
                        x2=float(coords[2]),
                        y2=float(coords[3]),
                    )
                    boxes.append(
                        ManualRedactionBox(
                            bbox_norm=bbox,
                            category=MarkCategory(
                                str(entry.get("category") or MarkCategory.VIS_TEXT)
                            ),
                            frame_id=str(entry["frame_id"]) if entry.get("frame_id") else None,
                            label=str(entry.get("label") or ""),
                        )
                    )
                except Exception:
                    continue
        stored_sha = str(row["manual_boxes_sha256"] or "")
        computed_sha = compute_manual_boxes_sha256(boxes)
        return tuple(boxes), stored_sha or computed_sha

    def save_privacy_authorization(self, authorization: AuthorizationRecord) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_authorizations
                    (authorization_id, job_id, source_classification, grantor_role,
                     payload_json, issued_at_utc, expires_at_utc, revoked_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(authorization_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    source_classification = excluded.source_classification,
                    grantor_role = excluded.grantor_role,
                    payload_json = CASE
                        WHEN privacy_authorizations.revoked_at_utc IS NOT NULL
                        THEN privacy_authorizations.payload_json
                        ELSE excluded.payload_json
                    END,
                    issued_at_utc = excluded.issued_at_utc,
                    expires_at_utc = excluded.expires_at_utc,
                    revoked_at_utc = COALESCE(
                        privacy_authorizations.revoked_at_utc,
                        excluded.revoked_at_utc
                    )
                """,
                (
                    authorization.authorization_id,
                    authorization.job_id,
                    authorization.source_classification.value,
                    authorization.grantor_role,
                    authorization.model_dump_json(),
                    authorization.issued_at_utc,
                    authorization.expires_at_utc,
                    authorization.revoked_at_utc,
                ),
            )

    def load_privacy_authorization(
        self, authorization_id: str
    ) -> AuthorizationRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload_json, revoked_at_utc FROM privacy_authorizations "
                "WHERE authorization_id = ?",
                (authorization_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            record = AuthorizationRecord.model_validate_json(row["payload_json"])
        except Exception as exc:  # pragma: no cover - corrupt state is exceptional
            raise StateStoreError(
                f"Corrupt privacy authorization {authorization_id}"
            ) from exc
        revoked = row["revoked_at_utc"]
        if revoked and record.revoked_at_utc != revoked:
            record = record.model_copy(update={"revoked_at_utc": str(revoked)})
        return record

    def revoke_privacy_authorization(
        self, authorization_id: str, *, revoked_at_utc: str | None = None
    ) -> bool:
        timestamp = revoked_at_utc or utc_now_iso()
        with self._lock, self._connect() as connection:
            record = self.load_privacy_authorization(authorization_id)
            if record is None:
                return False
            updated = record.model_copy(update={"revoked_at_utc": timestamp})
            connection.execute(
                "UPDATE privacy_authorizations SET revoked_at_utc = ?, payload_json = ? "
                "WHERE authorization_id = ?",
                (timestamp, updated.model_dump_json(), authorization_id),
            )
            return True

    def list_privacy_authorizations(self, job_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT authorization_id, job_id, source_classification, grantor_role, "
                "issued_at_utc, expires_at_utc, revoked_at_utc "
                "FROM privacy_authorizations WHERE job_id = ? "
                "ORDER BY issued_at_utc, authorization_id",
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_privacy_artifact_ref(
        self,
        artifact: SanitizedArtifactRef,
        *,
        job_id: str,
        zone: str = "Z1",
        rel_path: str,
        manual_boxes_sha256: str = "",
    ) -> None:
        unreadable_json = json.dumps(
            [
                [float(r.x1), float(r.y1), float(r.x2), float(r.y2)]
                for r in artifact.unreadable_regions
            ],
            separators=(",", ":"),
        )
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_artifact_refs
                    (artifact_id, job_id, source_id, frame_id, zone, content_type,
                     sha256, size_bytes, policy_fingerprint, transform_id, rel_path,
                     created_at, unreadable_regions_json, manual_boxes_sha256)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artifact_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    source_id = excluded.source_id,
                    frame_id = excluded.frame_id,
                    zone = excluded.zone,
                    content_type = excluded.content_type,
                    sha256 = excluded.sha256,
                    size_bytes = excluded.size_bytes,
                    policy_fingerprint = excluded.policy_fingerprint,
                    transform_id = excluded.transform_id,
                    rel_path = excluded.rel_path,
                    created_at = excluded.created_at,
                    unreadable_regions_json = excluded.unreadable_regions_json,
                    manual_boxes_sha256 = excluded.manual_boxes_sha256
                """,
                (
                    artifact.artifact_id,
                    job_id,
                    artifact.source_id,
                    artifact.frame_id,
                    zone,
                    artifact.content_type,
                    artifact.sha256,
                    artifact.size_bytes,
                    artifact.policy_fingerprint,
                    artifact.transform_id,
                    rel_path,
                    utc_now_iso(),
                    unreadable_json,
                    str(manual_boxes_sha256 or ""),
                ),
            )

    def list_privacy_artifact_refs(self, job_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM privacy_artifact_refs WHERE job_id = ? "
                "ORDER BY created_at ASC, artifact_id ASC",
                (job_id,),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_regions = item.get("unreadable_regions_json")
            parsed_regions: list[list[float]] = []
            if raw_regions:
                try:
                    loaded = json.loads(str(raw_regions))
                    if isinstance(loaded, list):
                        for coords in loaded:
                            if isinstance(coords, list) and len(coords) == 4:
                                parsed_regions.append([float(v) for v in coords])
                except (TypeError, ValueError):
                    parsed_regions = []
            item["unreadable_regions"] = parsed_regions
            results.append(item)
        return results

    def delete_privacy_artifact_refs(
        self,
        job_id: str,
        *,
        zone: str | None = None,
        frame_id: str | None = None,
    ) -> int:
        clauses = ["job_id = ?"]
        params: list[Any] = [job_id]
        if zone is not None:
            clauses.append("zone = ?")
            params.append(zone)
        if frame_id is not None:
            clauses.append("frame_id = ?")
            params.append(frame_id)
        sql = "DELETE FROM privacy_artifact_refs WHERE " + " AND ".join(clauses)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(sql, tuple(params))
            return int(cursor.rowcount)

    def save_privacy_findings(
        self, job_id: str, findings: Sequence[PrivacyFinding]
    ) -> None:
        rows = []
        now = utc_now_iso()
        for finding in findings:
            bbox_json = (
                json.dumps(
                    [
                        finding.bbox_norm.x1,
                        finding.bbox_norm.y1,
                        finding.bbox_norm.x2,
                        finding.bbox_norm.y2,
                    ]
                )
                if finding.bbox_norm is not None
                else None
            )
            span_json = (
                json.dumps(list(finding.text_span))
                if finding.text_span is not None
                else None
            )
            rows.append(
                (
                    finding.finding_id,
                    job_id,
                    finding.source.source_id,
                    finding.source.frame_id,
                    finding.category.value,
                    finding.confidence,
                    finding.detector_id,
                    finding.detector_version,
                    bbox_json,
                    span_json,
                    finding.policy_reason.value if finding.policy_reason else None,
                    now,
                )
            )
        if not rows:
            return
        with self._lock, self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO privacy_findings
                    (finding_id, job_id, source_id, frame_id, category, confidence,
                     detector_id, detector_version, bbox_json, text_span_json,
                     policy_reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(finding_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    source_id = excluded.source_id,
                    frame_id = excluded.frame_id,
                    category = excluded.category,
                    confidence = excluded.confidence,
                    detector_id = excluded.detector_id,
                    detector_version = excluded.detector_version,
                    bbox_json = excluded.bbox_json,
                    text_span_json = excluded.text_span_json,
                    policy_reason = excluded.policy_reason,
                    created_at = excluded.created_at
                """,
                rows,
            )

    def replace_privacy_findings(
        self, job_id: str, findings: Sequence[PrivacyFinding]
    ) -> None:
        """Atomically replace all persisted privacy findings for ``job_id``."""
        with self._lock, self._connect() as connection:
            connection.execute(
                "DELETE FROM privacy_findings WHERE job_id = ?",
                (job_id,),
            )
            if findings:
                self.save_privacy_findings(job_id, findings)

    def list_privacy_findings(
        self, job_id: str, *, frame_id: str | None = None
    ) -> list[PrivacyFinding]:
        query = "SELECT * FROM privacy_findings WHERE job_id = ?"
        params: list[Any] = [job_id]
        if frame_id is not None:
            query += " AND frame_id = ?"
            params.append(frame_id)
        query += " ORDER BY created_at ASC, finding_id ASC"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [self._decode_privacy_finding(row) for row in rows]

    @staticmethod
    def _decode_privacy_finding(row: sqlite3.Row) -> PrivacyFinding:
        from video_scribe.schemas.document_ir import NormBBox

        bbox = None
        if row["bbox_json"]:
            try:
                bbox = NormBBox.from_raw(*json.loads(row["bbox_json"]))
            except (TypeError, ValueError):
                bbox = None
        span = tuple(json.loads(row["text_span_json"])) if row["text_span_json"] else None
        return PrivacyFinding(
            finding_id=str(row["finding_id"]),
            source=SourceRef(
                job_id=str(row["job_id"]),
                source_id=str(row["source_id"]),
                frame_id=row["frame_id"],
            ),
            category=MarkCategory(str(row["category"])),
            confidence=None if row["confidence"] is None else float(row["confidence"]),
            detector_id=str(row["detector_id"]),
            detector_version=str(row["detector_version"]),
            bbox_norm=bbox,
            text_span=span,
            policy_reason=(
                ReasonCode(str(row["policy_reason"])) if row["policy_reason"] else None
            ),
        )

    def save_privacy_validation(
        self, validation: ValidationResult, *, job_id: str
    ) -> None:
        reasons = json.dumps([code.value for code in validation.reason_codes])
        evidence_json = (
            validation.evidence.model_dump_json()
            if validation.evidence is not None
            else None
        )
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_validations
                    (validation_id, job_id, decision, policy_fingerprint,
                     request_sha256, reason_codes_json, validator_version,
                     checked_at_utc, evidence_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(validation_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    decision = excluded.decision,
                    policy_fingerprint = excluded.policy_fingerprint,
                    request_sha256 = excluded.request_sha256,
                    reason_codes_json = excluded.reason_codes_json,
                    validator_version = excluded.validator_version,
                    checked_at_utc = excluded.checked_at_utc,
                    evidence_json = excluded.evidence_json
                """,
                (
                    validation.validation_id,
                    job_id,
                    validation.decision.value,
                    validation.policy_fingerprint,
                    validation.request_sha256,
                    reasons,
                    validation.validator_version,
                    validation.checked_at_utc,
                    evidence_json,
                ),
            )

    def load_privacy_validation(self, validation_id: str) -> ValidationResult | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM privacy_validations WHERE validation_id = ?",
                (validation_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            reason_codes = tuple(
                ReasonCode(code) for code in json.loads(row["reason_codes_json"])
            )
        except (TypeError, ValueError):
            reason_codes = ()
        evidence: ValidationEvidence | None = None
        raw_evidence = row["evidence_json"] if "evidence_json" in row.keys() else None
        if raw_evidence:
            try:
                evidence = ValidationEvidence.model_validate_json(str(raw_evidence))
            except Exception as exc:
                raise StateStoreError(
                    f"Corrupt validation evidence for {validation_id!r}: {exc}"
                ) from exc
        return ValidationResult(
            validation_id=str(row["validation_id"]),
            decision=PrivacyDecision(str(row["decision"])),
            policy_fingerprint=str(row["policy_fingerprint"]),
            request_sha256=str(row["request_sha256"]),
            reason_codes=reason_codes,
            validator_version=str(row["validator_version"]),
            checked_at_utc=str(row["checked_at_utc"]),
            evidence=evidence,
        )

    def save_privacy_approval(self, approval: ApprovedRequest) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_approvals
                    (approval_id, job_id, purpose, destination_id, model_id,
                     request_sha256, policy_fingerprint, authorization_id,
                     validation_id, dispatch_state, issued_at_utc, expires_at_utc,
                     consumed_at_utc, mac_hex)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(approval_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    purpose = excluded.purpose,
                    destination_id = excluded.destination_id,
                    model_id = excluded.model_id,
                    request_sha256 = excluded.request_sha256,
                    policy_fingerprint = excluded.policy_fingerprint,
                    authorization_id = excluded.authorization_id,
                    validation_id = excluded.validation_id,
                    dispatch_state = excluded.dispatch_state,
                    issued_at_utc = excluded.issued_at_utc,
                    expires_at_utc = excluded.expires_at_utc,
                    consumed_at_utc = excluded.consumed_at_utc,
                    mac_hex = excluded.mac_hex
                """,
                (
                    approval.approval_id,
                    approval.job_id,
                    approval.purpose.value,
                    approval.destination_id,
                    approval.model_id,
                    approval.request_sha256,
                    approval.policy_fingerprint,
                    approval.authorization_id,
                    approval.validation_id,
                    approval.dispatch_state.value,
                    approval.issued_at_utc,
                    approval.expires_at_utc,
                    approval.consumed_at_utc,
                    approval.mac_hex,
                ),
            )

    def load_privacy_approval(self, approval_id: str) -> ApprovedRequest | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM privacy_approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        if row is None:
            return None
        return ApprovedRequest(
            approval_id=str(row["approval_id"]),
            job_id=str(row["job_id"]),
            purpose=RequestPurpose(str(row["purpose"])),
            destination_id=str(row["destination_id"]),
            model_id=str(row["model_id"]),
            request_sha256=str(row["request_sha256"]),
            policy_fingerprint=str(row["policy_fingerprint"]),
            authorization_id=str(row["authorization_id"]),
            validation_id=str(row["validation_id"]),
            dispatch_state=ApprovalDispatchState(str(row["dispatch_state"])),
            issued_at_utc=str(row["issued_at_utc"]),
            expires_at_utc=str(row["expires_at_utc"]),
            consumed_at_utc=row["consumed_at_utc"],
            mac_hex=str(row["mac_hex"]),
        )

    def list_privacy_approvals(self, job_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT approval_id, job_id, purpose, destination_id, model_id, "
                "authorization_id, dispatch_state, issued_at_utc, expires_at_utc, "
                "consumed_at_utc FROM privacy_approvals WHERE job_id = ? "
                "ORDER BY issued_at_utc, approval_id",
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def transition_approval_state(
        self,
        approval_id: str,
        expected: str,
        new: str,
        *,
        consumed_at_utc: str | None = None,
    ) -> bool:
        """Atomic compare-and-swap on ``privacy_approvals.dispatch_state``."""
        consumed = consumed_at_utc
        if consumed is None and str(new) in {"DISPATCHING", "COMMITTED"}:
            consumed = utc_now_iso()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE privacy_approvals SET dispatch_state = ?, "
                "consumed_at_utc = COALESCE(?, consumed_at_utc) "
                "WHERE approval_id = ? AND dispatch_state = ?",
                (str(new), consumed, approval_id, str(expected)),
            )
            return int(cursor.rowcount) == 1

    def revoke_job_approvals(self, job_id: str, *, state: str = "REVOKED") -> int:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE privacy_approvals SET dispatch_state = ? "
                "WHERE job_id = ? AND dispatch_state IN ('ISSUED', 'DISPATCHING')",
                (str(state), job_id),
            )
            return int(cursor.rowcount)

    def recover_stale_dispatching_privacy_approvals(
        self,
        *,
        job_id: str | None = None,
        now_utc: datetime | None = None,
        stale_after_seconds: int = 300,
    ) -> int:
        """Fail closed on approvals stranded in ``DISPATCHING`` (crash recovery).

        A crashed or ambiguous dispatch may or may not have reached the wire, so
        its reserved disclosure budget is conservatively committed rather than
        released back to ``reserved = 0``.
        """
        now = now_utc or datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        now = now.astimezone(UTC)
        query = (
            "SELECT approval_id, job_id, issued_at_utc, expires_at_utc, "
            "consumed_at_utc FROM privacy_approvals "
            "WHERE dispatch_state = 'DISPATCHING'"
        )
        params: list[Any] = []
        if job_id is not None:
            query += " AND job_id = ?"
            params.append(job_id)
        recovered = 0
        with self._lock, self.session(immediate=True) as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
            for row in rows:
                reference = _parse_utc(
                    str(row["consumed_at_utc"] or row["issued_at_utc"] or "")
                )
                expires = _parse_utc(str(row["expires_at_utc"] or ""))
                expired = expires is not None and expires <= now
                stale = reference is None or (
                    now - reference
                ).total_seconds() >= stale_after_seconds
                if not (expired or stale):
                    continue
                approval_id = str(row["approval_id"])
                cursor = connection.execute(
                    "UPDATE privacy_approvals SET dispatch_state = ? "
                    "WHERE approval_id = ? AND dispatch_state = 'DISPATCHING'",
                    (
                        ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME.value,
                        approval_id,
                    ),
                )
                if int(cursor.rowcount) != 1:
                    continue
                recovered += 1
                reservation = self.load_privacy_dispatch_reservation(approval_id)
                if reservation is None:
                    continue
                self.consume_privacy_disclosure_budget(
                    reservation["job_id"],
                    reservation["task_id"],
                    block_ids=reservation["block_ids"],
                    chars_delta=reservation["chars_delta"],
                    tokens_est_delta=reservation["tokens_est_delta"],
                )
                connection.execute(
                    "DELETE FROM privacy_dispatch_reservations WHERE approval_id = ?",
                    (approval_id,),
                )
        return recovered

    def revoke_privacy_authorizations_and_approvals(
        self,
        job_id: str,
        *,
        authorization_id: str | None = None,
        revoked_at_utc: str | None = None,
    ) -> tuple[int, int]:
        """Revoke authorizations and pending approvals in one transaction.

        Both the SQL ``revoked_at_utc`` column and the JSON payload mirror are
        updated, so no reader can observe a stale unrevoked authorization.
        """
        timestamp = revoked_at_utc or utc_now_iso()
        auth_sql = (
            "SELECT authorization_id, payload_json FROM privacy_authorizations "
            "WHERE job_id = ? AND revoked_at_utc IS NULL"
        )
        auth_params: list[Any] = [job_id]
        if authorization_id is not None:
            auth_sql += " AND authorization_id = ?"
            auth_params.append(str(authorization_id))
        approval_sql = (
            "UPDATE privacy_approvals SET dispatch_state = 'REVOKED' "
            "WHERE job_id = ? AND dispatch_state IN ('ISSUED', 'DISPATCHING')"
        )
        approval_params: list[Any] = [job_id]
        if authorization_id is not None:
            approval_sql += " AND authorization_id = ?"
            approval_params.append(str(authorization_id))
        with self._lock, self._connect() as connection:
            rows = connection.execute(auth_sql, tuple(auth_params)).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                payload["revoked_at_utc"] = timestamp
                connection.execute(
                    "UPDATE privacy_authorizations SET revoked_at_utc = ?, "
                    "payload_json = ? WHERE authorization_id = ?",
                    (
                        timestamp,
                        json.dumps(payload, sort_keys=True, separators=(",", ":")),
                        str(row["authorization_id"]),
                    ),
                )
            cursor = connection.execute(approval_sql, tuple(approval_params))
            return len(rows), int(cursor.rowcount)

    def expire_stale_privacy_approvals(
        self,
        job_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
        now_utc: str | None = None,
    ) -> int:
        """Mark ISSUED approvals whose expiry has passed as EXPIRED.

        Comparison is done in Python on parsed UTC instants; unparseable expiry
        values are treated as expired (fail closed). An ``EXPIRE`` audit event is
        appended only when the job row exists, because the audit table cascades
        from ``privacy_jobs``.
        """
        if now_utc is not None:
            now = _parse_utc(now_utc) or datetime.now(UTC)
        elif clock is not None:
            now = clock()
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            now = now.astimezone(UTC)
        else:
            now = datetime.now(UTC)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT approval_id, expires_at_utc FROM privacy_approvals "
                "WHERE job_id = ? AND dispatch_state = 'ISSUED'",
                (job_id,),
            ).fetchall()
            expired: list[str] = []
            for row in rows:
                parsed = _parse_utc(str(row["expires_at_utc"] or ""))
                if parsed is None or parsed <= now:
                    expired.append(str(row["approval_id"]))
            if not expired:
                return 0
            placeholders = ",".join("?" for _ in expired)
            cursor = connection.execute(
                f"UPDATE privacy_approvals SET dispatch_state = 'EXPIRED' "
                f"WHERE approval_id IN ({placeholders}) AND dispatch_state = 'ISSUED'",
                tuple(expired),
            )
            count = int(cursor.rowcount)
            job = connection.execute(
                "SELECT policy_fingerprint FROM privacy_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if count and job is not None:
                self.append_privacy_audit_event(
                    job_id=job_id,
                    event_type="EXPIRE",
                    policy_fingerprint=str(job["policy_fingerprint"]),
                    reason_codes=(ReasonCode.APPROVAL_EXPIRED,),
                    created_at_utc=now.isoformat(timespec="seconds"),
                )
            return count

    def update_privacy_job_state(self, job_id: str, state: str) -> bool:
        """Update only the lifecycle state and timestamp (never the snapshot)."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE privacy_jobs SET state = ?, updated_at = ? WHERE job_id = ?",
                (str(state), utc_now_iso(), job_id),
            )
            return int(cursor.rowcount) == 1

    def clear_privacy_audit_events(self, job_id: str) -> int:
        """Delete every audit event for *job_id* (opt-out retention cleanup)."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM privacy_audit_events WHERE job_id = ?",
                (job_id,),
            )
            return int(cursor.rowcount)

    def append_privacy_audit_event(
        self,
        *,
        job_id: str,
        event_type: str,
        policy_fingerprint: str,
        decision: str | None = None,
        purpose: str | None = None,
        destination_id: str | None = None,
        request_sha256: str | None = None,
        approval_id: str | None = None,
        reason_codes: Sequence[ReasonCode | str] = (),
        created_at_utc: str | None = None,
        event_id: str | None = None,
    ) -> str:
        identifier = event_id or uuid.uuid4().hex
        reasons = json.dumps(
            [code.value if isinstance(code, ReasonCode) else str(code) for code in reason_codes]
        )
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_audit_events
                    (event_id, job_id, event_type, decision, purpose, destination_id,
                     policy_fingerprint, request_sha256, approval_id,
                     reason_codes_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    job_id,
                    str(event_type),
                    decision,
                    purpose,
                    destination_id,
                    policy_fingerprint,
                    request_sha256,
                    approval_id,
                    reasons,
                    created_at_utc or utc_now_iso(),
                ),
            )
        return identifier

    def list_privacy_audit_events(
        self, job_id: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT * FROM privacy_audit_events WHERE job_id = ? "
            "ORDER BY created_at_utc ASC, event_id ASC"
        )
        params: list[Any] = [job_id]
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            record = dict(row)
            record["reason_codes"] = _parse_reason_codes(
                record.get("reason_codes_json")
            )
            record.pop("reason_codes_json", None)
            events.append(record)
        return events

    # ------------------------------------------------------------------ helpers
    def load_privacy_disclosure_state(
        self, job_id: str, task_id: str | None = None
    ) -> dict[str, Any]:
        """Return aggregated job-level (or task-level) cumulative disclosure state."""
        with self._connect() as connection:
            if task_id is None:
                rows = connection.execute(
                    "SELECT * FROM privacy_disclosure_state WHERE job_id = ? "
                    "ORDER BY task_id",
                    (job_id,),
                ).fetchall()
            else:
                row = connection.execute(
                    "SELECT * FROM privacy_disclosure_state "
                    "WHERE job_id = ? AND task_id = ?",
                    (job_id, task_id),
                ).fetchone()
                rows = [] if row is None else [row]
        return self._summarize_disclosure_rows(job_id, task_id, rows)

    @staticmethod
    def _decode_disclosed_block_ids(raw: Any) -> set[str]:
        if not raw:
            return set()
        try:
            parsed = json.loads(str(raw))
        except (TypeError, ValueError):
            return set()
        if not isinstance(parsed, list):
            return set()
        return {str(item) for item in parsed if isinstance(item, str) and item}

    @staticmethod
    def _summarize_disclosure_rows(
        job_id: str,
        task_id: str | None,
        rows: Sequence[Any],
    ) -> dict[str, Any]:
        disclosed: set[str] = set()
        reserved_ids: set[str] = set()
        requests_sent = 0
        chars_sent = 0
        tokens_est_sent = 0
        reserved_requests = 0
        reserved_chars = 0
        reserved_tokens_est = 0
        processing_profiles: set[str] = set()
        payload_profiles: set[str] = set()
        fingerprints: set[str] = set()
        updated_at = ""
        for row in rows:
            disclosed |= JobStore._decode_disclosed_block_ids(
                row["disclosed_block_ids_json"]
            )
            reserved_ids |= JobStore._decode_disclosed_block_ids(
                row["reserved_block_ids_json"]
            )
            requests_sent += int(row["requests_sent"] or 0)
            chars_sent += int(row["chars_sent"] or 0)
            tokens_est_sent += int(row["tokens_est_sent"] or 0)
            reserved_requests += int(row["reserved_requests"] or 0)
            reserved_chars += int(row["reserved_chars"] or 0)
            reserved_tokens_est += int(row["reserved_tokens_est"] or 0)
            processing_profiles.add(str(row["processing_profile"]))
            payload_profiles.add(str(row["payload_profile"]))
            fingerprints.add(str(row["policy_fingerprint"]))
            updated_at = max(updated_at, str(row["updated_at_utc"] or ""))
        total_ids = disclosed | reserved_ids
        return {
            "job_id": job_id,
            "task_id": task_id,
            "processing_profile": (
                next(iter(processing_profiles)) if len(processing_profiles) == 1 else ""
            ),
            "payload_profile": (
                next(iter(payload_profiles)) if len(payload_profiles) == 1 else ""
            ),
            "policy_fingerprint": (
                next(iter(fingerprints)) if len(fingerprints) == 1 else ""
            ),
            "requests_sent": requests_sent,
            "blocks_sent": len(disclosed),
            "chars_sent": chars_sent,
            "tokens_est_sent": tokens_est_sent,
            "disclosed_block_ids": sorted(disclosed),
            "reserved_requests": reserved_requests,
            "reserved_blocks": len(reserved_ids),
            "reserved_chars": reserved_chars,
            "reserved_tokens_est": reserved_tokens_est,
            "reserved_block_ids": sorted(reserved_ids),
            "total_requests": requests_sent + reserved_requests,
            "total_blocks": len(total_ids),
            "total_chars": chars_sent + reserved_chars,
            "total_tokens_est": tokens_est_sent + reserved_tokens_est,
            "total_block_ids": sorted(total_ids),
            "updated_at_utc": updated_at,
        }

    def reserve_privacy_disclosure_budget(
        self,
        *,
        job_id: str,
        task_id: str,
        processing_profile: str,
        payload_profile: str,
        policy_fingerprint: str,
        block_ids: Sequence[str],
        chars_delta: int,
        tokens_est_delta: int,
        budget: TaskRequestBudget,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Atomically reserve one request against the whole-job cumulative budget (FR-05)."""
        requested_ids = tuple(dict.fromkeys(str(item) for item in block_ids if str(item)))
        if len(requested_ids) > budget.max_blocks_per_request:
            return (
                False,
                "max_blocks_per_request",
                self.load_privacy_disclosure_state(job_id),
            )
        if chars_delta < 0 or tokens_est_delta < 0:
            raise ValueError("disclosure deltas must be non-negative")
        with self._lock:
            state = self._thread_state()
            if state.conn is not None and state.immediate_tx:
                with self._connect() as connection:
                    return self._reserve_disclosure_locked(
                        connection,
                        job_id=job_id,
                        task_id=task_id,
                        processing_profile=processing_profile,
                        payload_profile=payload_profile,
                        policy_fingerprint=policy_fingerprint,
                        requested_ids=requested_ids,
                        chars_delta=int(chars_delta),
                        tokens_est_delta=int(tokens_est_delta),
                        budget=budget,
                    )
            with self._immediate_scope() as connection:
                return self._reserve_disclosure_locked(
                    connection,
                    job_id=job_id,
                    task_id=task_id,
                    processing_profile=processing_profile,
                    payload_profile=payload_profile,
                    policy_fingerprint=policy_fingerprint,
                    requested_ids=requested_ids,
                    chars_delta=int(chars_delta),
                    tokens_est_delta=int(tokens_est_delta),
                    budget=budget,
                )

    def _reserve_disclosure_locked(
        self,
        connection: sqlite3.Connection,
        *,
        job_id: str,
        task_id: str,
        processing_profile: str,
        payload_profile: str,
        policy_fingerprint: str,
        requested_ids: tuple[str, ...],
        chars_delta: int,
        tokens_est_delta: int,
        budget: TaskRequestBudget,
    ) -> tuple[bool, str, dict[str, Any]]:
        rows = connection.execute(
            "SELECT * FROM privacy_disclosure_state WHERE job_id = ?", (job_id,)
        ).fetchall()
        current = self._summarize_disclosure_rows(job_id, None, rows)
        union_ids = set(current["total_block_ids"]) | set(requested_ids)
        reason = ""
        if current["total_requests"] + 1 > budget.max_requests:
            reason = "max_requests"
        elif len(union_ids) > budget.max_total_blocks:
            reason = "max_total_blocks"
        elif current["total_chars"] + chars_delta > budget.max_total_chars:
            reason = "max_total_chars"
        elif (
            current["total_tokens_est"] + tokens_est_delta
            > budget.max_total_tokens_est
        ):
            reason = "max_total_tokens_est"
        if reason:
            return False, reason, current

        task_row = next(
            (row for row in rows if str(row["task_id"]) == task_id), None
        )
        task_ids = (
            self._decode_disclosed_block_ids(task_row["reserved_block_ids_json"])
            if task_row is not None
            else set()
        )
        task_ids |= set(requested_ids)
        now = utc_now_iso()
        if task_row is None:
            connection.execute(
                """
                INSERT INTO privacy_disclosure_state
                    (job_id, task_id, processing_profile, payload_profile,
                     policy_fingerprint, requests_sent, blocks_sent, chars_sent,
                     tokens_est_sent, disclosed_block_ids_json, reserved_requests,
                     reserved_blocks, reserved_chars, reserved_tokens_est,
                     reserved_block_ids_json, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, '[]', 1, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    task_id,
                    processing_profile,
                    payload_profile,
                    policy_fingerprint,
                    len(task_ids),
                    chars_delta,
                    tokens_est_delta,
                    json.dumps(sorted(task_ids), separators=(",", ":")),
                    now,
                ),
            )
        else:
            connection.execute(
                """
                UPDATE privacy_disclosure_state SET
                    processing_profile = ?,
                    payload_profile = ?,
                    policy_fingerprint = ?,
                    reserved_requests = reserved_requests + 1,
                    reserved_blocks = ?,
                    reserved_chars = reserved_chars + ?,
                    reserved_tokens_est = reserved_tokens_est + ?,
                    reserved_block_ids_json = ?,
                    updated_at_utc = ?
                WHERE job_id = ? AND task_id = ?
                """,
                (
                    processing_profile,
                    payload_profile,
                    policy_fingerprint,
                    len(task_ids),
                    chars_delta,
                    tokens_est_delta,
                    json.dumps(sorted(task_ids), separators=(",", ":")),
                    now,
                    job_id,
                    task_id,
                ),
            )
        updated_rows = connection.execute(
            "SELECT * FROM privacy_disclosure_state WHERE job_id = ?", (job_id,)
        ).fetchall()
        return (
            True,
            "OK",
            self._summarize_disclosure_rows(job_id, None, updated_rows),
        )

    def consume_privacy_disclosure_budget(
        self,
        job_id: str,
        task_id: str,
        *,
        block_ids: Sequence[str],
        chars_delta: int,
        tokens_est_delta: int,
    ) -> dict[str, Any]:
        """Move a reserved dispatch into the committed disclosure ledger (FR-05)."""
        requested_ids = tuple(dict.fromkeys(str(item) for item in block_ids if str(item)))
        if chars_delta < 0 or tokens_est_delta < 0:
            raise ValueError("disclosure deltas must be non-negative")
        with self._lock, self._immediate_scope() as connection:
            row = connection.execute(
                "SELECT * FROM privacy_disclosure_state "
                "WHERE job_id = ? AND task_id = ?",
                (job_id, task_id),
            ).fetchone()
            if row is None:
                return self._summarize_disclosure_rows(job_id, None, ())
            reserved_ids = self._decode_disclosed_block_ids(
                row["reserved_block_ids_json"]
            )
            remaining_ids = reserved_ids - set(requested_ids)
            disclosed_ids = self._decode_disclosed_block_ids(
                row["disclosed_block_ids_json"]
            ) | set(requested_ids)
            connection.execute(
                """
                UPDATE privacy_disclosure_state SET
                    requests_sent = requests_sent + 1,
                    blocks_sent = ?,
                    chars_sent = chars_sent + ?,
                    tokens_est_sent = tokens_est_sent + ?,
                    disclosed_block_ids_json = ?,
                    reserved_requests = MAX(reserved_requests - 1, 0),
                    reserved_blocks = ?,
                    reserved_chars = MAX(reserved_chars - ?, 0),
                    reserved_tokens_est = MAX(reserved_tokens_est - ?, 0),
                    reserved_block_ids_json = ?,
                    updated_at_utc = ?
                WHERE job_id = ? AND task_id = ?
                """,
                (
                    len(disclosed_ids),
                    int(chars_delta),
                    int(tokens_est_delta),
                    json.dumps(sorted(disclosed_ids), separators=(",", ":")),
                    len(remaining_ids),
                    int(chars_delta),
                    int(tokens_est_delta),
                    json.dumps(sorted(remaining_ids), separators=(",", ":")),
                    utc_now_iso(),
                    job_id,
                    task_id,
                ),
            )
            updated_rows = connection.execute(
                "SELECT * FROM privacy_disclosure_state WHERE job_id = ?", (job_id,)
            ).fetchall()
            return self._summarize_disclosure_rows(job_id, None, updated_rows)

    def release_privacy_disclosure_budget(
        self,
        job_id: str,
        task_id: str,
        *,
        block_ids: Sequence[str],
        chars_delta: int,
        tokens_est_delta: int,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Release reserved budget only for a provably pre-wire failure.

        When ``approval_id`` is supplied, the remaining reserved block ids are
        re-derived from the other active reservations for the same task, so a
        concurrent reservation that overlaps the released one is preserved.
        """
        requested_ids = tuple(dict.fromkeys(str(item) for item in block_ids if str(item)))
        if chars_delta < 0 or tokens_est_delta < 0:
            raise ValueError("disclosure deltas must be non-negative")
        with self._lock, self._immediate_scope() as connection:
            remaining_ids: set[str] | None = None
            if approval_id is not None:
                connection.execute(
                    "DELETE FROM privacy_dispatch_reservations WHERE approval_id = ?",
                    (approval_id,),
                )
                remaining_ids = set()
                sibling_rows = connection.execute(
                    "SELECT block_ids_json FROM privacy_dispatch_reservations "
                    "WHERE job_id = ? AND task_id = ?",
                    (job_id, task_id),
                ).fetchall()
                for sibling in sibling_rows:
                    remaining_ids |= self._decode_disclosed_block_ids(
                        sibling["block_ids_json"]
                    )
            row = connection.execute(
                "SELECT * FROM privacy_disclosure_state "
                "WHERE job_id = ? AND task_id = ?",
                (job_id, task_id),
            ).fetchone()
            if row is None:
                return self._summarize_disclosure_rows(job_id, None, ())
            reserved_ids = self._decode_disclosed_block_ids(
                row["reserved_block_ids_json"]
            )
            if remaining_ids is None:
                remaining_ids = reserved_ids - set(requested_ids)
            connection.execute(
                """
                UPDATE privacy_disclosure_state SET
                    reserved_requests = MAX(reserved_requests - 1, 0),
                    reserved_blocks = ?,
                    reserved_chars = MAX(reserved_chars - ?, 0),
                    reserved_tokens_est = MAX(reserved_tokens_est - ?, 0),
                    reserved_block_ids_json = ?,
                    updated_at_utc = ?
                WHERE job_id = ? AND task_id = ?
                """,
                (
                    len(remaining_ids),
                    int(chars_delta),
                    int(tokens_est_delta),
                    json.dumps(sorted(remaining_ids), separators=(",", ":")),
                    utc_now_iso(),
                    job_id,
                    task_id,
                ),
            )
            updated_rows = connection.execute(
                "SELECT * FROM privacy_disclosure_state WHERE job_id = ?", (job_id,)
            ).fetchall()
            return self._summarize_disclosure_rows(job_id, None, updated_rows)

    def save_privacy_dispatch_reservation(
        self,
        approval_id: str,
        *,
        job_id: str,
        task_id: str,
        block_ids: Sequence[str],
        chars_delta: int,
        tokens_est_delta: int,
    ) -> None:
        """Persist which reservation a DISPATCHING approval owns (crash recovery)."""
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO privacy_dispatch_reservations
                    (approval_id, job_id, task_id, block_ids_json, chars_delta,
                     tokens_est_delta, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(approval_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    task_id = excluded.task_id,
                    block_ids_json = excluded.block_ids_json,
                    chars_delta = excluded.chars_delta,
                    tokens_est_delta = excluded.tokens_est_delta,
                    created_at_utc = excluded.created_at_utc
                """,
                (
                    approval_id,
                    job_id,
                    task_id,
                    json.dumps(list(block_ids), separators=(",", ":")),
                    int(chars_delta),
                    int(tokens_est_delta),
                    utc_now_iso(),
                ),
            )

    def load_privacy_dispatch_reservation(
        self, approval_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM privacy_dispatch_reservations WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "approval_id": str(row["approval_id"]),
            "job_id": str(row["job_id"]),
            "task_id": str(row["task_id"]),
            "block_ids": sorted(
                self._decode_disclosed_block_ids(row["block_ids_json"])
            ),
            "chars_delta": int(row["chars_delta"] or 0),
            "tokens_est_delta": int(row["tokens_est_delta"] or 0),
        }

    def delete_privacy_dispatch_reservation(self, approval_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "DELETE FROM privacy_dispatch_reservations WHERE approval_id = ?",
                (approval_id,),
            )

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

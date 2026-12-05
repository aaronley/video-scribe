"""Z0 / Z1 retention cleanup with a hardened, best-effort secure delete.

The module reconciles two independent sources of truth:

* the SQLite checkpoint database (``state.db``) and its artifact references;
* the filesystem zone layout documented by the P4 contract.

``dry_run`` never creates or migrates a database: it reads snapshots through a
read-only SQLite URI and tolerates pre-privacy (v1/v2) databases with missing
tables. Real runs use :class:`JobStore` so every mutation is transactional.

Deletion is deliberately conservative: only zone-whitelisted relative paths are
touched, symlinks are unlinked (never followed), and files are zero-overwritten
in 64 KiB chunks before ``fsync``/``unlink``. The report always carries the
PR-020 limitation note because SSD wear levelling, CoW filesystems and journal
replay can retain copies outside application control.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from video_scribe.config import (
    PrivacyConfig,
    PrivacyRetentionConfig,
    tighten_with_org_policy,
)
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.state.store import JobStore

__all__ = [
    "DELETION_LIMITATION_NOTE",
    "STORAGE_ERASURE_DISCLAIMER",
    "JobRetentionCleanupReport",
    "RetentionZoneResult",
    "WorkRootCleanupReport",
    "cleanup_crash_residual_temp_files",
    "run_job_retention_cleanup",
    "run_work_root_retention_cleanup",
    "secure_delete_file",
]

DELETION_LIMITATION_NOTE = (
    "PR-020: secure delete is best effort. Zero overwriting does not guarantee "
    "physical erasure on SSD wear-levelled media, copy-on-write filesystems, "
    "backups, snapshots or journal replay outside this application's control."
)

STORAGE_ERASURE_DISCLAIMER = (
    "PR-020: software deletion removes operating-system directory references and "
    "overwrites file content where the platform supports it, but cannot guarantee "
    "physical erasure on SSD wear-levelling, NVMe flash translation layers, or "
    "copy-on-write filesystems (APFS/ZFS/Btrfs) and NTFS snapshots or backups."
)

_CHUNK_SIZE = 64 * 1024
_REPARSE_POINT_ATTRIBUTE = 0x0400
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

Z0_DIRECTORIES = ("keyframes", "selected_frames", "thumbs")
Z0_FILES = (
    "batches_plan.json",
    "image_sources.json",
    "asr_transcript.json",
    "revision_plan.json",
    "revision_cache.json",
)
Z1_PREFIX = "privacy/candidates/"
_PROTECTED_FILES = frozenset(
    {"state.db", "state.db-wal", "state.db-shm", "manifest.json", "merged_document.json"}
)
_PROTECTED_DIRECTORIES = ("batches/", "assets/", "output/", "output_local_full/")

ZoneName = Literal["Z0", "Z1"]


class RetentionZoneResult(BaseModel):
    """Outcome of one retention zone (Z0 assets or Z1 derived candidates)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    zone: ZoneName
    retention_days: int
    eligible: bool = False
    skipped_active: bool = False
    file_count: int = 0
    bytes_freed: int = 0
    deleted_paths: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


class JobRetentionCleanupReport(BaseModel):
    """Per-job retention report, safe to surface in CLI and Studio."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str
    job_label: str
    dry_run: bool
    requested_zone: str
    active: bool = False
    skipped_active: bool = False
    z0: RetentionZoneResult
    z1: RetentionZoneResult
    state_rolled_back: bool = False
    authorizations_revoked: int = 0
    approvals_revoked: int = 0
    audit_events_deleted: int = 0
    deletion_limitation_note: str = DELETION_LIMITATION_NOTE


class WorkRootCleanupReport(BaseModel):
    """Aggregate report for a whole ``work/`` root."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_root: str
    dry_run: bool
    requested_zone: str
    jobs: tuple[JobRetentionCleanupReport, ...] = ()
    skipped: tuple[str, ...] = ()
    deletion_limitation_note: str = DELETION_LIMITATION_NOTE


def _is_reparse(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT_ATTRIBUTE)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode) or _is_reparse(os.lstat(path))
    except OSError:
        return False


def _safe_relative(value: str) -> str | None:
    """Normalize a stored relative path, rejecting absolute/escaping values."""
    text = str(value or "").replace("\\", "/").strip()
    if not text or text.startswith("/") or _DRIVE_PREFIX_RE.match(text):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _lexical_within(root: Path, target: Path) -> bool:
    try:
        target.relative_to(root)
    except ValueError:
        return False
    return True


def _validate_parents(root: Path, target: Path) -> None:
    root_abs = Path(os.path.abspath(root))
    target_abs = Path(os.path.abspath(target))
    if _is_link_or_reparse(root_abs):
        raise ValueError("Refusing to traverse a symlink or reparse point root")
    if target_abs == root_abs or not _lexical_within(root_abs, target_abs):
        raise ValueError("Path escapes the retention root")
    parts = target_abs.relative_to(root_abs).parts
    current = root_abs
    for part in parts[:-1]:
        current = current / part
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode) or _is_reparse(st):
            raise ValueError("Refusing to traverse a symlink or reparse point")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError("Retention path parent is not a directory")


def secure_delete_file(path: Path, *, root: Path) -> int:
    """Zero-overwrite and unlink one file; return the overwritten byte count.

    Symlinks (and NTFS reparse points) are unlinked themselves and never
    followed. Any parent that is a symlink, reparse point or outside ``root``
    raises ``ValueError`` before a single byte is touched.
    """
    target = Path(path)
    root_path = Path(root)
    _validate_parents(root_path, target)
    st = os.lstat(target)
    if stat.S_ISLNK(st.st_mode) or _is_reparse(st):
        os.unlink(target)
        return 0
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Refusing to delete a non-regular file")
    size = int(st.st_size)
    zeros = b"\x00" * _CHUNK_SIZE
    with open(target, "r+b", buffering=0) as handle:
        remaining = size
        while remaining > 0:
            piece = min(_CHUNK_SIZE, remaining)
            handle.write(zeros[:piece])
            remaining -= piece
        handle.flush()
        os.fsync(handle.fileno())
    os.unlink(target)
    return size


_CRASH_RESIDUAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\..*\.tmp$"),
    re.compile(r"^\.studio_patch_.*\.json$"),
    re.compile(r"^\.patch.*\.tmp$"),
)


def cleanup_crash_residual_temp_files(job_dir: Path, *, dry_run: bool = False) -> list[str]:
    """Remove only known crash-leftover temp files from a job directory.

    Both the job directory and its ``privacy`` subdirectory are scanned
    non-recursively. Symlinks and NTFS reparse points are skipped, never
    followed. The whitelist is intentionally narrow: ``state.db``,
    ``mappings.enc``, ``keyframes/``, ``manifest.json``,
    ``merged_document.json`` and Z0 originals are never candidates.
    """
    root = Path(job_dir)
    if _is_link_or_reparse(root):
        raise ValueError(
            "Refusing to clean crash residuals in a symlink or reparse point job directory"
        )
    if not root.is_dir():
        return []
    cleaned: list[str] = []
    scan_dirs: list[tuple[Path, str]] = [(root, "")]
    privacy_dir = root / "privacy"
    if privacy_dir.is_dir() and not _is_link_or_reparse(privacy_dir):
        scan_dirs.append((privacy_dir, "privacy/"))
    for directory, prefix in scan_dirs:
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name)
        except OSError:
            continue
        for entry in entries:
            try:
                st = os.lstat(entry)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or _is_reparse(st):
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if not any(pattern.match(entry.name) for pattern in _CRASH_RESIDUAL_PATTERNS):
                continue
            if not dry_run:
                try:
                    entry.unlink()
                except OSError:
                    continue
            cleaned.append(f"{prefix}{entry.name}")
    return cleaned


def _read_only_metadata(job_dir: Path) -> dict[str, object]:
    """Read job metadata without creating or migrating a database."""
    info: dict[str, object] = {
        "job_id": job_dir.name,
        "state": None,
        "updated_at": None,
        "policy_fingerprint": None,
        "policy_snapshot": None,
        "manifest_updated_at": None,
        "artifacts": [],
    }
    db_path = job_dir / "state.db"
    if not db_path.is_file():
        return info
    uri = f"file:{db_path.as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return info
    try:
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            row = connection.execute(
                "SELECT job_id, state, updated_at, policy_fingerprint, policy_snapshot_json "
                "FROM privacy_jobs LIMIT 1"
            ).fetchone()
            if row is not None:
                info["job_id"] = str(row["job_id"])
                info["state"] = str(row["state"])
                info["updated_at"] = str(row["updated_at"])
                info["policy_fingerprint"] = str(row["policy_fingerprint"])
                raw_snap = row["policy_snapshot_json"]
                if isinstance(raw_snap, str) and raw_snap.strip():
                    try:
                        parsed_snap = json.loads(raw_snap)
                        if isinstance(parsed_snap, dict):
                            info["policy_snapshot"] = parsed_snap
                    except ValueError:
                        pass
        except sqlite3.OperationalError:
            pass
        try:
            row = connection.execute(
                "SELECT job_id, updated_at FROM job_manifest "
                "ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                if info["job_id"] == job_dir.name:
                    info["job_id"] = str(row["job_id"])
                info["manifest_updated_at"] = str(row["updated_at"])
        except sqlite3.OperationalError:
            pass
        try:
            rows = connection.execute(
                "SELECT zone, rel_path, size_bytes FROM privacy_artifact_refs"
            ).fetchall()
            info["artifacts"] = [
                {
                    "zone": str(row["zone"]),
                    "rel_path": str(row["rel_path"]),
                    "size_bytes": int(row["size_bytes"] or 0),
                }
                for row in rows
            ]
        except sqlite3.OperationalError:
            pass
    except sqlite3.Error:
        return info
    finally:
        connection.close()
    return info


def _artifact_rel(ref: dict[str, object], zone: ZoneName) -> str | None:
    if str(ref.get("zone")) != zone:
        return None
    rel = _safe_relative(str(ref.get("rel_path") or ""))
    if rel is None:
        return None
    if zone == "Z1":
        return rel if rel.startswith(Z1_PREFIX) else None
    if rel in _PROTECTED_FILES or any(rel.startswith(prefix) for prefix in _PROTECTED_DIRECTORIES):
        return None
    return rel


def _collect_zone_files(
    job_dir: Path,
    zone: ZoneName,
    artifacts: Sequence[dict[str, object]],
) -> list[Path]:
    collected: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            return
        seen.add(key)
        if _is_link_or_reparse(path):
            collected.append(path)
            return
        try:
            if path.is_file():
                collected.append(path)
        except OSError:
            return

    def walk(directory: Path) -> None:
        if _is_link_or_reparse(directory) or not directory.is_dir():
            return
        for current, dirnames, filenames in os.walk(directory, followlinks=False):
            current_path = Path(current)
            dirnames[:] = [
                name
                for name in dirnames
                if not _is_link_or_reparse(current_path / name)
            ]
            for name in filenames:
                add(current_path / name)

    if zone == "Z1":
        walk(job_dir / "privacy" / "candidates")
    else:
        for name in Z0_DIRECTORIES:
            walk(job_dir / name)
        for name in Z0_FILES:
            add(job_dir / name)
        privacy_dir = job_dir / "privacy"
        add(privacy_dir / "mappings.enc")
        if privacy_dir.is_dir() and not _is_link_or_reparse(privacy_dir):
            for candidate in sorted(privacy_dir.glob("*.enc.tmp")):
                add(candidate)

    for ref in artifacts:
        rel = _artifact_rel(ref, zone)
        if rel is not None:
            add(job_dir / rel)
    return collected


def _file_size(path: Path) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode) or _is_reparse(st):
        return 0
    return int(st.st_size) if stat.S_ISREG(st.st_mode) else 0


def _parse_moment(value: object) -> datetime | None:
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


def _last_activity(
    metadata: dict[str, object],
    files: Sequence[Path],
) -> datetime | None:
    instants: list[datetime] = []
    for key in ("updated_at", "manifest_updated_at"):
        parsed = _parse_moment(metadata.get(key))
        if parsed is not None:
            instants.append(parsed)
    for path in files:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        instants.append(datetime.fromtimestamp(st.st_mtime, UTC))
    return max(instants) if instants else None


def _retention_window(
    effective_privacy: PrivacyConfig | None,
    *,
    policy_snapshot: object = None,
) -> PrivacyRetentionConfig:
    """Return the effective monotonically tightened retention config."""
    base = effective_privacy or PrivacyConfig()
    if isinstance(policy_snapshot, dict) and policy_snapshot:
        try:
            stored = PrivacyConfig.model_validate(policy_snapshot)
        except Exception:
            stored = None
        if stored is not None:
            tightened_retention = PrivacyRetentionConfig(
                z0_retention_days=min(
                    base.retention.z0_retention_days, stored.retention.z0_retention_days
                ),
                z1_retention_days=min(
                    base.retention.z1_retention_days, stored.retention.z1_retention_days
                ),
                keep_audit_events=base.retention.keep_audit_events,
            )
            base = base.model_copy(update={"retention": tightened_retention})
    try:
        active, status = load_active_org_policy_with_status()
    except Exception:  # pragma: no cover - governance already fails closed
        active, status = None, None
    if status is not None and status.locked_failure:
        return base.retention.model_copy(update={"keep_audit_events": True})
    if active is not None:
        base = tighten_with_org_policy(base, active)
    return base.retention


def _zone_days(retention: PrivacyRetentionConfig, zone: ZoneName) -> int:
    return (
        int(retention.z0_retention_days)
        if zone == "Z0"
        else int(retention.z1_retention_days)
    )


def _is_eligible(
    last_activity: datetime | None,
    now: datetime,
    days: int,
    force: bool,
) -> bool:
    if force or days == 0:
        return True
    if last_activity is None:
        return True
    return now - last_activity >= timedelta(days=days)


def _empty_zone(zone: ZoneName, days: int, *, skipped_active: bool = False) -> RetentionZoneResult:
    return RetentionZoneResult(
        zone=zone,
        retention_days=days,
        eligible=False,
        skipped_active=skipped_active,
    )


def run_job_retention_cleanup(
    job_dir: Path,
    *,
    zone: str = "all",
    dry_run: bool = False,
    force: bool = False,
    clock: Callable[[], datetime] | None = None,
    active: bool = False,
    effective_privacy: PrivacyConfig | None = None,
    job_label: str | None = None,
) -> JobRetentionCleanupReport:
    """Plan or execute Z0/Z1 retention cleanup for one job directory."""
    job_path = Path(job_dir)
    requested = str(zone).lower()
    if requested not in {"z0", "z1", "all"}:
        raise ValueError(f"Unknown retention zone: {zone}")
    now = clock() if clock is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    now = now.astimezone(UTC)

    if _is_link_or_reparse(job_path):
        retention = _retention_window(effective_privacy, policy_snapshot=None)
        refusal = ("Refusing to follow symlink or reparse point job directory",)
        return JobRetentionCleanupReport(
            job_id=job_path.name,
            job_label=job_label or job_path.name,
            dry_run=dry_run,
            requested_zone=requested,
            active=active,
            skipped_active=active,
            z0=RetentionZoneResult(
                zone="Z0",
                retention_days=_zone_days(retention, "Z0"),
                eligible=False,
                errors=refusal if requested in {"z0", "all"} else (),
            ),
            z1=RetentionZoneResult(
                zone="Z1",
                retention_days=_zone_days(retention, "Z1"),
                eligible=False,
                errors=refusal if requested in {"z1", "all"} else (),
            ),
        )

    metadata = _read_only_metadata(job_path)
    job_id = str(metadata["job_id"])
    raw_artifacts = metadata.get("artifacts")
    artifacts = list(raw_artifacts) if isinstance(raw_artifacts, list) else []
    retention = _retention_window(
        effective_privacy, policy_snapshot=metadata.get("policy_snapshot")
    )

    zones: tuple[ZoneName, ...]
    if requested == "z0":
        zones = ("Z0",)
    elif requested == "z1":
        zones = ("Z1",)
    else:
        zones = ("Z0", "Z1")

    results: dict[ZoneName, RetentionZoneResult] = {}
    files_by_zone: dict[ZoneName, list[Path]] = {}
    for candidate_zone in ("Z0", "Z1"):
        days = _zone_days(retention, candidate_zone)
        if candidate_zone not in zones:
            results[candidate_zone] = _empty_zone(candidate_zone, days)
            continue
        files = _collect_zone_files(job_path, candidate_zone, artifacts)
        files_by_zone[candidate_zone] = files
        if active:
            results[candidate_zone] = _empty_zone(
                candidate_zone, days, skipped_active=True
            )
            continue
        last_activity = _last_activity(metadata, files)
        eligible = _is_eligible(last_activity, now, days, force)
        if not eligible:
            results[candidate_zone] = RetentionZoneResult(
                zone=candidate_zone,
                retention_days=days,
                eligible=False,
                file_count=len(files),
            )
            continue

        deleted: list[str] = []
        errors: list[str] = []
        bytes_freed = 0
        if dry_run:
            for path in files:
                deleted.append(_display_path(job_path, path))
                bytes_freed += _file_size(path)
        else:
            for path in files:
                try:
                    bytes_freed += secure_delete_file(path, root=job_path)
                    deleted.append(_display_path(job_path, path))
                except (OSError, ValueError) as exc:
                    errors.append(f"{_display_path(job_path, path)}: {exc}")
        results[candidate_zone] = RetentionZoneResult(
            zone=candidate_zone,
            retention_days=days,
            eligible=True,
            file_count=len(files),
            bytes_freed=bytes_freed,
            deleted_paths=tuple(deleted),
            errors=tuple(errors),
        )

    state_rolled_back = False
    authorizations_revoked = 0
    approvals_revoked = 0
    audit_events_deleted = 0
    if not active and not dry_run and (job_path / "state.db").is_file():
        store = JobStore(job_path)
        job_row = store.load_privacy_job(job_id)
        if any(results[z].eligible for z in zones):
            for candidate_zone in zones:
                if not results[candidate_zone].eligible:
                    continue
                if candidate_zone == "Z1":
                    candidates_dir = job_path / "privacy" / "candidates"
                    try:
                        if candidates_dir.is_dir() and not _is_link_or_reparse(
                            candidates_dir
                        ) and not any(candidates_dir.iterdir()):
                            candidates_dir.rmdir()
                    except OSError:
                        pass
                store.delete_privacy_artifact_refs(job_id, zone=candidate_zone)
                if candidate_zone == "Z0":
                    revoked_auth, revoked_approvals = (
                        store.revoke_privacy_authorizations_and_approvals(job_id)
                    )
                    authorizations_revoked += revoked_auth
                    approvals_revoked += revoked_approvals
                else:
                    approvals_revoked += store.revoke_job_approvals(job_id)
            if job_row is not None and str(job_row.get("state")) not in {
                "BLOCKED",
                "CANCELLED",
            }:
                state_rolled_back = store.update_privacy_job_state(
                    job_id, "LOCAL_PREPARING"
                )
        if job_row is not None:
            if retention.keep_audit_events:
                if any(results[z].eligible for z in zones):
                    store.append_privacy_audit_event(
                        job_id=job_id,
                        event_type="CLEANUP",
                        policy_fingerprint=str(job_row.get("policy_fingerprint") or ""),
                        reason_codes=(f"RETENTION_{'+'.join(zones)}",),
                        created_at_utc=now.isoformat(timespec="seconds"),
                    )
            else:
                audit_events_deleted = store.clear_privacy_audit_events(job_id)

    return JobRetentionCleanupReport(
        job_id=job_id,
        job_label=job_label or job_path.name,
        dry_run=dry_run,
        requested_zone=requested,
        active=active,
        skipped_active=active,
        z0=results["Z0"],
        z1=results["Z1"],
        state_rolled_back=state_rolled_back,
        authorizations_revoked=authorizations_revoked,
        approvals_revoked=approvals_revoked,
        audit_events_deleted=audit_events_deleted,
    )


def _display_path(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _looks_like_job(path: Path) -> bool:
    return (
        (path / "state.db").exists()
        or (path / "manifest.json").exists()
        or (path / "privacy").is_dir()
    )


def run_work_root_retention_cleanup(
    work_root: Path,
    *,
    zone: str = "all",
    dry_run: bool = False,
    force: bool = False,
    clock: Callable[[], datetime] | None = None,
    active_job_ids: Iterable[str] = (),
    effective_privacy: PrivacyConfig | None = None,
) -> WorkRootCleanupReport:
    """Walk a ``work/`` root, including collection ``items/<child_job_id>`` jobs."""
    root = Path(work_root)
    requested = str(zone).lower()
    active = {str(value) for value in active_job_ids}
    jobs: list[JobRetentionCleanupReport] = []
    skipped: list[str] = []
    if not root.is_dir():
        return WorkRootCleanupReport(
            work_root=str(root), dry_run=dry_run, requested_zone=requested, skipped=()
        )

    def consider(path: Path, label: str, *, parent_id: str | None = None) -> None:
        if _is_link_or_reparse(path) or not path.is_dir():
            skipped.append(label)
            return
        if not _looks_like_job(path):
            skipped.append(label)
            return
        is_active = (
            label in active
            or path.name in active
            or (parent_id is not None and parent_id in active)
        )
        jobs.append(
            run_job_retention_cleanup(
                path,
                zone=requested,
                dry_run=dry_run,
                force=force,
                clock=clock,
                active=is_active,
                effective_privacy=effective_privacy,
                job_label=label,
            )
        )

    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        name = entry.name
        if name.startswith(".") or name.startswith("_") or name == "_uploads":
            skipped.append(name)
            continue
        if _is_link_or_reparse(entry) or not entry.is_dir():
            skipped.append(name)
            continue
        consider(entry, name)
        items_dir = entry / "items"
        if _is_link_or_reparse(items_dir) or not items_dir.is_dir():
            continue
        for child in sorted(items_dir.iterdir(), key=lambda item: item.name):
            consider(child, f"{name}/items/{child.name}", parent_id=name)

    return WorkRootCleanupReport(
        work_root=str(root),
        dry_run=dry_run,
        requested_zone=requested,
        jobs=tuple(jobs),
        skipped=tuple(skipped),
    )

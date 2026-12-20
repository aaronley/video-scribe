"""Cross-process exclusive lock for mutating operations on a job work directory."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from video_scribe.privacy._shared import is_link_or_reparse
from video_scribe.state.store import StateStoreError

JOB_LOCK_FILENAME = ".job.lock"


class JobLockedError(StateStoreError):
    """Raised when another thread or process already owns the job work directory."""


@dataclass
class _ActiveLock:
    thread_id: int
    depth: int
    fd: int
    operation: str


_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, _ActiveLock] = {}


def _canonical_lock_key(lock_path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(lock_path)))


def _try_os_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _release_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _read_holder_hint(lock_path: Path) -> str:
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return raw[:160]


def _write_holder_hint(fd: int, operation: str) -> None:
    note = f"pid={os.getpid()} tid={threading.get_ident()} op={operation}\n".encode(
        "utf-8", errors="replace"
    )
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, note)
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        pass


def _open_lock_fd(lock_path: Path) -> int:
    if is_link_or_reparse(lock_path):
        raise JobLockedError(
            f"Refusing to acquire job lock on symlink/reparse point: {lock_path}"
        )
    flags = os.O_RDWR | os.O_CREAT
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b" ")
            os.lseek(fd, 0, os.SEEK_SET)
    except Exception:
        os.close(fd)
        raise
    return fd


@contextmanager
def acquire_job_lock(
    work_dir: Path | str,
    *,
    operation: str = "pipeline",
    timeout_sec: float = 0.0,
) -> Iterator[Path]:
    """Acquire an exclusive cross-process + cross-thread lock on ``<work_dir>/.job.lock``.

    Re-entrant within the same thread so nested pipeline stages (e.g. ``extract``
    calling ``export`` or ``revise``) do not self-deadlock, while concurrent calls
    from another thread or OS process fail fast with :class:`JobLockedError`.
    """
    target_dir = Path(work_dir)
    if target_dir.exists() and is_link_or_reparse(target_dir):
        raise JobLockedError(
            f"Refusing to lock symlink/reparse job directory: {target_dir}"
        )
    target_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_dir / JOB_LOCK_FILENAME
    key = _canonical_lock_key(lock_path)
    tid = threading.get_ident()
    deadline = time.monotonic() + max(0.0, float(timeout_sec))

    while True:
        with _PROCESS_LOCKS_GUARD:
            existing = _PROCESS_LOCKS.get(key)
            if existing is not None and existing.thread_id == tid:
                existing.depth += 1
                reentrant = True
                break
            if existing is None:
                fd = _open_lock_fd(lock_path)
                if _try_os_lock(fd):
                    _write_holder_hint(fd, operation)
                    _PROCESS_LOCKS[key] = _ActiveLock(
                        thread_id=tid,
                        depth=1,
                        fd=fd,
                        operation=operation,
                    )
                    reentrant = False
                    break
                os.close(fd)
            holder_op = existing.operation if existing is not None else ""

        if time.monotonic() >= deadline:
            hint = _read_holder_hint(lock_path)
            detail = f" ({hint})" if hint else (f" (op={holder_op})" if holder_op else "")
            raise JobLockedError(
                f"Job work directory is currently locked by another active operation: "
                f"{target_dir}{detail}"
            )
        time.sleep(0.02)

    try:
        yield lock_path
    finally:
        with _PROCESS_LOCKS_GUARD:
            active = _PROCESS_LOCKS.get(key)
            if active is not None and active.thread_id == tid:
                active.depth -= 1
                if active.depth <= 0:
                    _PROCESS_LOCKS.pop(key, None)
                    _release_os_lock(active.fd)
                    try:
                        os.close(active.fd)
                    except OSError:
                        pass
            elif not reentrant:  # pragma: no cover - defensive invariant
                pass


__all__ = ["JOB_LOCK_FILENAME", "JobLockedError", "acquire_job_lock"]

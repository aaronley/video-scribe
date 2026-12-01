"""Cooperative cancellation for long-running extraction, recognition and export work."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Literal

CancelReason = Literal["cancelled", "paused", "shutdown"]


class JobCancelledError(RuntimeError):
    """Raised when a job is cancelled, paused, or the server is shutting down."""

    def __init__(self, reason: CancelReason = "cancelled", message: str = "") -> None:
        self.reason: CancelReason = reason
        self.detail = message or f"Job {reason}"
        super().__init__(self.detail)


class CancelToken:
    """Thread-safe cancellation flag that can also wake async waiters and kill children."""

    def __init__(self, *, grace_sec: float = 5.0, shutdown_grace_sec: float = 3.0) -> None:
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._reason: CancelReason | None = None
        self._message = ""
        self._shutdown_requested = False
        self._processes: set[subprocess.Popen[Any]] = set()
        self._async_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._grace_sec = float(grace_sec)
        self._shutdown_grace_sec = float(shutdown_grace_sec)

    # ------------------------------------------------------------------ state
    @property
    def reason(self) -> CancelReason | None:
        with self._lock:
            return self._reason

    @property
    def message(self) -> str:
        with self._lock:
            return self._message

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def shutdown_requested(self) -> bool:
        with self._lock:
            return self._shutdown_requested

    @property
    def grace_sec(self) -> float:
        with self._lock:
            return self._shutdown_grace_sec if self._shutdown_requested else self._grace_sec

    def _error(self) -> JobCancelledError:
        with self._lock:
            reason: CancelReason = self._reason or "cancelled"
            return JobCancelledError(reason, self._message)

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise self._error()

    # Alias used by a few call sites for readability.
    check = raise_if_cancelled

    # ------------------------------------------------------------------ cancel
    def cancel(
        self,
        reason: CancelReason = "cancelled",
        message: str = "",
        *,
        terminate_processes: bool = True,
    ) -> None:
        """Mark the token cancelled without holding the lock while waking workers."""
        with self._lock:
            if reason == "shutdown":
                self._shutdown_requested = True
            if self._event.is_set():
                return
            self._reason = reason
            self._message = message
            self._event.set()
            waiters = list(self._async_waiters)
            processes = list(self._processes)
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # The event loop has already been closed; nothing left to wake.
                continue
        if terminate_processes and processes:
            self.terminate_active_processes(grace_sec=1.0)

    @contextmanager
    def async_waiter(self) -> Iterator[asyncio.Event]:
        """Register an ``asyncio.Event`` that is set when this token is cancelled.

        Must be entered from a running event loop. Zero polling is required:
        cancellation is delivered via ``loop.call_soon_threadsafe``.
        """
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        with self._lock:
            if self._event.is_set():
                event.set()
            else:
                self._async_waiters.append((loop, event))
        try:
            yield event
        finally:
            with self._lock:
                try:
                    self._async_waiters.remove((loop, event))
                except ValueError:
                    pass

    # ------------------------------------------------------------------ processes
    def register_process(self, process: subprocess.Popen[Any]) -> None:
        """Register a child process; if already cancelled, kill it and raise."""
        with self._lock:
            already_cancelled = self._event.is_set()
            if not already_cancelled:
                self._processes.add(process)
        if already_cancelled:
            self._terminate_process_tree(process, force=True)
            raise self._error()

    def unregister_process(self, process: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._processes.discard(process)

    @contextmanager
    def track_process(self, process: subprocess.Popen[Any]) -> Iterator[subprocess.Popen[Any]]:
        self.register_process(process)
        try:
            yield process
        finally:
            with self._lock:
                self._processes.discard(process)

    def _terminate_process_tree(
        self, process: subprocess.Popen[Any], *, force: bool = False
    ) -> None:
        if process.poll() is not None:
            return
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=5.0,
                    check=False,
                )
                if process.poll() is not None:
                    return
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                process.kill()
            except OSError:
                pass
            return
        try:
            pgid = os.getpgid(process.pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL if force else signal.SIGTERM)
                return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            if force:
                process.kill()
            else:
                process.terminate()
        except OSError:
            pass

    def terminate_active_processes(self, grace_sec: float = 1.0) -> int:
        """Terminate registered child processes, escalating after a shared grace period."""
        with self._lock:
            processes = [proc for proc in self._processes if proc.poll() is None]
        if not processes:
            return 0
        deadline = time.monotonic() + max(0.0, float(grace_sec))
        for process in processes:
            self._terminate_process_tree(process, force=False)
        for process in processes:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                self._terminate_process_tree(process, force=True)
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass
        return len(processes)


def raise_if_cancelled(token: CancelToken | None) -> None:
    """Convenience guard for call sites that accept an optional token."""
    if token is not None:
        token.raise_if_cancelled()


def run_cancellable_subprocess(
    token: CancelToken,
    args: Sequence[str],
    *,
    timeout: float | None = None,
    input: bytes | None = None,
    capture_output: bool = False,
    check: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run``-like helper that kills the process tree on cancellation."""
    popen_kwargs: dict[str, Any] = dict(kwargs)
    if capture_output:
        popen_kwargs.setdefault("stdout", subprocess.PIPE)
        popen_kwargs.setdefault("stderr", subprocess.PIPE)
    if sys.platform == "win32":
        popen_kwargs.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        popen_kwargs.setdefault("start_new_session", True)

    token.raise_if_cancelled()
    process = subprocess.Popen(list(args), **popen_kwargs)
    try:
        token.register_process(process)
    except BaseException:
        try:
            process.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        raise
    try:
        try:
            stdout, stderr = process.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            token._terminate_process_tree(process, force=True)
            try:
                process.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            if token.is_cancelled:
                raise token._error() from None
            raise
    finally:
        token.unregister_process(process)

    if token.is_cancelled:
        raise token._error()

    completed = subprocess.CompletedProcess(
        list(args), process.returncode, stdout=stdout, stderr=stderr
    )
    if check and completed.returncode != 0:
        raise subprocess.CalledProcessError(
            completed.returncode, completed.args, output=completed.stdout, stderr=completed.stderr
        )
    return completed
